"""Dedicated GitHub App connection for one site. The broker owns all GitHub credentials."""
from base64 import urlsafe_b64encode
from contextlib import contextmanager
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
import time
from urllib.parse import urlencode, urlsplit

import github_read as gh
from github_read import Failure, matches, number, repository, require


CONTROL = {"app_start", "app_finish", "app_status", "app_disconnect"}
READ = {"status", "app_access", "inspect", "resolve", "release"} | gh.DOWNLOADS
MAX_REPOS = 5000
TTL = 600


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def callback(web):
    origin = web["origin"]
    url = urlsplit(origin)
    require(matches(r"[A-Za-z0-9.-]+|::1", url.hostname) and "@" not in url.netloc
            and (url.port is None or 0 < url.port <= 65535)
            and (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")))
            and origin == f"{url.scheme}://{url.netloc}", "ACCESS_DENIED")
    return origin + "/github/callback"


def directory(web):
    path = Path(web["state_dir"])
    require(path.is_absolute() and not path.is_symlink(), "ACCESS_DENIED")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def pages(path, field, token):
    """Construct requests locally. Never send credentials to Link header targets."""
    seen = 0
    for page in range(1, MAX_REPOS // 100 + 1):
        result = gh.https(gh.API_HOST, f"{path}?per_page=100&page={page}", token=token)
        rows, count = result[field], result["total_count"]
        require(type(count) is int and 0 <= count <= MAX_REPOS, "TOO_LARGE")
        require(isinstance(rows, list) and len(rows) <= 100, "UNAVAILABLE")
        yield from rows
        seen += len(rows)
        if seen == count:
            return
        require(seen < count and rows, "UNAVAILABLE")
    raise Failure("TOO_LARGE")


def verify_installation(config, item, iid):
    if "owner_id" in config["web_app"]:
        require(number(item["account"]["id"]) == config["web_app"]["owner_id"], "ACCESS_DENIED")
    require(number(item["id"]) == iid and number(item["app_id"]) == int(config["app_id"])
            and item["app_slug"] == config["web_app"]["slug"] and item["suspended_at"] is None
            and item["repository_selection"] in ("all", "selected")
            and item["account"]["type"] in ("User", "Organization")
            and matches(gh.LOGIN, item["account"]["login"]) and "--" not in item["account"]["login"],
            "ACCESS_DENIED")
    granted = item["permissions"]
    require(granted.get("contents") == "read" and set(granted) <= {"contents", "metadata", "actions"}
            and all(v == "read" for v in granted.values()), "ACCESS_DENIED")


def inventory(config, iid, owner_id, approved):
    """List current installation metadata, intersect by both immutable IDs and names."""
    signed = gh.app_jwt(config)
    base = f"/app/installations/{iid}"
    install = gh.https(gh.API_HOST, base, token=signed)
    verify_installation(config, install, iid)
    require(install["account"]["id"] == owner_id, "ACCESS_DENIED")
    owner = install["account"]["login"]
    perms = {"metadata": "read"}
    auth = gh.https(gh.API_HOST, base + "/access_tokens", token=signed, post={"permissions": perms})
    require(auth["token"] and auth["permissions"] == perms, "ACCESS_DENIED")
    rows = []
    for repo in pages("/installation/repositories", "repositories", auth["token"]):
        name = repo["full_name"]
        if approved.get(repository(name)) != number(repo["id"]):
            continue
        require(name.split("/")[0].lower() == owner.lower(), "ACCESS_DENIED")
        rows.append(dict(full_name=name, default_branch=repo["default_branch"]))
    rows.sort(key=lambda r: r["full_name"].lower())
    return dict(connected=True, slug=config["web_app"]["slug"], installation_id=iid,
                owner=owner, repositories=rows), "actions" in install["permissions"]


class WebApp:
    """One current installation and one pending handoff per broker state directory."""

    scope = None

    def __init__(self, config, recheck):
        self.config = config
        self.recheck = recheck
        web = config["web_app"]
        self.slug = web["slug"]
        require(matches(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,99}", self.slug)
                and matches(r"[a-zA-Z0-9_.-]{1,128}", config["client_id"])
                and str(config["app_id"]).isdigit() and Path(config["private_key_file"]).is_absolute()
                and Path(web["client_secret_file"]).is_absolute(),
                "ACCESS_DENIED")
        self.callback = callback(web)
        self.secret = web["client_secret_file"]
        self.app = [self.callback, self.slug, config["client_id"], str(config["app_id"]), web.get("owner_id")]
        self.db = directory(web) / "installation.sqlite3"
        require(not self.db.is_symlink(), "ACCESS_DENIED")
        if not self.db.exists():
            self.db.touch(mode=0o600)

    @contextmanager
    def transaction(self):
        # The directory is private to github-use. No network requests inside transactions.
        db = sqlite3.connect(self.db, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            yield db
            db.commit()
        finally:
            db.close()

    def save(self, db, key, value):
        db.execute("INSERT OR REPLACE INTO state VALUES(?,?)",
                   (key, json.dumps(dict(value, app=self.app))))

    def load(self, db, key="binding"):
        row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        value = json.loads(row[0]) if row else {}
        return value if value.get("app") == self.app else {}

    def disconnected(self):
        return dict(connected=False, slug=self.slug, repositories=[])

    def start(self, db, session, iid=None, *, install=False, expires=None):
        state = secrets.token_urlsafe(32)
        flow = dict(session=session, state=digest(state), expires=expires or time.time() + TTL, scope=self.scope)
        if install:
            url = f"https://github.com/apps/{self.slug}/installations/new?state={state}"
        else:
            verifier = secrets.token_urlsafe(48)
            flow.update(verifier=verifier, installation_id=iid)
            challenge = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            url = "https://github.com/login/oauth/authorize?" + urlencode(dict(
                client_id=self.config["client_id"], redirect_uri=self.callback, state=state,
                code_challenge=challenge, code_challenge_method="S256"))
        self.save(db, "flow", flow)
        return {"url": url}

    def user_installation(self, flow, code):
        oauth = gh.https("github.com", "/login/oauth/access_token", post=dict(
            client_id=self.config["client_id"], client_secret=gh.read_key(self.secret),
            code=code, redirect_uri=self.callback, code_verifier=flow["verifier"]))
        token = oauth.get("access_token")
        require(token and oauth.get("token_type", "").lower() == "bearer", "LOGIN_DENIED")
        iid = flow["installation_id"]
        owner = self.config["web_app"].get("owner_id")
        choices = [item for item in pages("/user/installations", "installations", token)
                   if item["app_id"] == int(self.config["app_id"]) and (iid is None or item["id"] == iid)
                   and (owner is None or item["account"]["id"] == owner)]
        require(len(choices) == 1, "ACCESS_DENIED")
        install = choices[0]
        iid = number(install["id"])
        verify_installation(self.config, install, iid)
        return install, token

    def confirm(self, flow, code):
        install, token = self.user_installation(flow, code)
        iid = install["id"]
        owner_id = number(install["account"]["id"])
        path = f"/user/installations/{iid}/repositories"
        approved = {repository(r["full_name"]): number(r["id"]) for r in pages(path, "repositories", token)}
        result, actions = inventory(self.config, iid, owner_id, approved)
        require(result["repositories"], "ACCESS_DENIED")
        names = {repository(row["full_name"]) for row in result["repositories"]}
        binding = dict(installation_id=iid, owner_id=owner_id, actions=actions,
                       approved={name: approved[name] for name in names},
                       generation=secrets.token_hex(16))
        self.commit_binding(flow, binding)
        return result

    def commit_binding(self, flow, binding):
        self.recheck()
        with self.transaction() as db:
            require(self.load(db, "flow").get("claim") == flow["claim"]
                    and time.time() < flow["expires"], "LOGIN_EXPIRED")
            self.store_binding(db, binding)
            db.execute("DELETE FROM state WHERE key='flow'")

    def store_binding(self, db, binding):
        self.save(db, "binding", binding)

    def finish(self, data):
        require(set(data) <= {"session", "state", "installation_id", "code", "setup_action"}
                and matches(r"[A-Za-z0-9_-]{43}", data.get("state")))
        with self.transaction() as db:
            flow = self.load(db, "flow")
            require(flow.get("expires", 0) > time.time() and flow.get("scope") == self.scope
                    and hmac.compare_digest(flow["session"], data["session"])
                    and hmac.compare_digest(flow.get("state", ""), digest(data["state"])), "LOGIN_EXPIRED")
            if "verifier" not in flow:
                # The setup URL identifies a candidate only. Always perform a separate PKCE exchange.
                require(data.get("setup_action", "install") in ("install", "update")
                        and type(data.get("installation_id")) is int and data["installation_id"] > 0,
                        "LOGIN_DENIED")
                return self.start(db, flow["session"], data["installation_id"], expires=flow["expires"])
            require(set(data) == {"session", "state", "code"}
                    and matches(r"[a-zA-Z0-9_-]{1,256}", data["code"]), "LOGIN_DENIED")
            # Consume before exchanging the code. A disconnect or replacement invalidates the claim.
            flow["claim"] = secrets.token_hex(32)
            self.save(db, "flow", {"claim": flow["claim"]})
        return self.confirm(flow, data["code"])

    def status(self):
        """Refresh approved repos. Newly granted repos require a fresh user attestation."""
        with self.transaction() as db:
            binding = self.load(db)
        if not binding:
            return self.disconnected()
        try:
            result, actions = inventory(self.config, binding["installation_id"],
                                        binding["owner_id"], binding["approved"])
        except Failure as exc:
            if exc.code not in ("NOT_FOUND", "ACCESS_DENIED"):
                raise
            result, actions = self.disconnected(), False
        names = {repository(row["full_name"]) for row in result["repositories"]}
        self.recheck()
        with self.transaction() as db:
            require(self.load(db) == binding, "ACCESS_DENIED")
            if not names:
                db.execute("DELETE FROM state WHERE key='binding'")
                return self.disconnected()
            if names != set(binding["approved"]) or (binding["actions"] and not actions):
                binding["approved"] = {name: binding["approved"][name] for name in names}
                binding["actions"] = actions and binding["actions"]
                binding["generation"] = secrets.token_hex(16)
                self.save(db, "binding", binding)
        return result

    def control(self, action, data):
        require(isinstance(data, dict))
        if action in ("app_status", "app_disconnect"):
            require(not data)
            if action == "app_status":
                return self.status()
            with self.transaction() as db:
                db.execute("DELETE FROM state")
            return self.disconnected()
        require(matches(r"[0-9a-f]{64}", data.get("session")))
        if action == "app_start":
            require(set(data) <= {"session", "existing"} and type(data.get("existing", False)) is bool)
            with self.transaction() as db:
                return self.start(db, data["session"], self.load(db).get("installation_id"),
                                  install=not data.get("existing"))
        require(action == "app_finish")
        return self.finish(data)

    def read(self, action, data):
        """Use one-repository tokens only. No GitHub calls for local routing hints."""
        with self.transaction() as db:
            binding = self.load(db)
        if action == "app_access":
            require(isinstance(data, dict) and set(data) == {"repository"})
            return dict(allowed=repository(data["repository"]) in binding.get("approved", {}))
        gh.validate(action, data)
        if action == "status":
            return dict(authenticated=bool(binding), mode="installation" if binding else "anonymous")
        repo = repository(data["repository"])
        require(repo in binding.get("approved", {}) and (action != "artifact" or binding["actions"]),
                "ACCESS_DENIED")
        token = gh.installation_token(self.config, binding["installation_id"], repo, action,
                                      repo_id=binding["approved"][repo])
        require(token, "AUTH_REQUIRED")
        result = gh.Reader(token=token, allowed=[repo]).read(action, data)
        with self.transaction() as db:
            require(self.load(db) == binding, "ACCESS_DENIED")
        return result
