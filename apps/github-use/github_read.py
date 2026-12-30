"""Constrained GitHub reads shared by the OI worker and its local broker."""
from dataclasses import dataclass
import hashlib
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
from ssl import SSLCertVerificationError
import subprocess
import threading
import time
from urllib.parse import quote, urlencode, urlsplit


QUERIES = {"inspect", "search", "resolve", "release"}
DOWNLOADS = {"archive", "artifact", "release_asset"}
ACCOUNT = {"status", "login", "poll", "logout"}
RELEASE_FILES = {"source.json", "SHA256SUMS", "bootstrap.json", "bootstrap-SHA256SUMS",
                 "manager.zip", "loom-devops-base.zip", "devops-host-linux-amd64.zip"}
PROJECT_RELEASE_FILES = {
    "wyw-ai/loom-chat": {"chat-server.zip"},
    "wyw-ai/loom-oi": {"ois", "oic", "oic-source.json", "oic-SHA256SUMS"},
    "wyw-ai/loom-remote-agent": {"loom-harness"},
}
LIMIT = 64 << 20
API_HOST = "api.github.com"
JSON_MIME = "application/vnd.github+json"
ZIP_MIME = "application/zip"
BINARY = "application/octet-stream"
LOGIN = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
REPOSITORY = LOGIN + r"/[A-Za-z0-9_.-]{1,100}"
WORKFLOW = r"[A-Za-z0-9_.-]{1,100}\.ya?ml"
ARTIFACT = r"[A-Za-z0-9_.-]{1,100}"
KEY = r"[A-Za-z0-9_-]{32,128}"


class Failure(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def require(test, code="BAD_REQUEST"):
    if not test:
        raise Failure(code)


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def read_key(path):
    require(isinstance(path, str) and Path(path).is_absolute(), "ACCESS_DENIED")
    value = Path(path).read_text("ascii").strip()
    require(matches(KEY, value), "ACCESS_DENIED")
    return value


def repository(name):
    require(matches(REPOSITORY, name))
    owner, project = name.split("/")
    require("--" not in owner and project not in {".", ".."} and not project.lower().endswith(".git"))
    return name.lower()


def revision(ref):
    require(matches(r"[A-Za-z0-9._/-]{1,160}", ref)
            and ".." not in ref and all(p and not p.startswith((".", "-"))
            and not p.endswith((".", ".lock")) for p in ref.split("/")))
    return quote(ref, safe="")


def validate(action, data):
    """Reject unknown fields before any network call, including on the local API."""
    require(isinstance(data, dict))
    if action in {"status", "poll", "logout"}:
        require(not data)
    elif action == "login":
        require(data == {"method": "device"} or
                (set(data) == {"method", "confirm"} and data["method"] == "gh_cli"
                 and data["confirm"] is True))
    elif action == "search":
        require(set(data) <= {"query", "page"} and matches(r"[\w. /-]{1,100}", data.get("query"))
                and data["query"].strip() and type(data.get("page", 1)) is int
                and 1 <= data.get("page", 1) <= 50)
    else:
        repository(data.get("repository"))
        if action == "inspect":
            require(set(data) == {"repository"})
        elif action in {"resolve", "release"}:
            field = "ref" if action == "resolve" else "tag"
            require(set(data) <= {"repository", field})
            if field in data:
                revision(data[field])
        else:
            require(action in DOWNLOADS and matches(r"[a-fA-F0-9]{40}", data.get("commit")))
            fields = {"repository", "commit"}
            if action == "artifact":
                fields.update(("artifact", "workflow"))
                require(matches(WORKFLOW, data.get("workflow")) and matches(ARTIFACT, data.get("artifact"))
                        and data["artifact"] not in {".", ".."})
            elif action == "release_asset":
                fields.add("artifact")
                name = data.get("artifact")
                require(isinstance(name, str) and (name in RELEASE_FILES
                        or name in PROJECT_RELEASE_FILES.get(repository(data["repository"]), ())))
            require(set(data) == fields)


def accept(path):
    # Only the release-asset endpoint requires binary content negotiation.
    # The archive and Actions redirect endpoints reject octet-stream with 415.
    return BINARY if "/releases/assets/" in path else JSON_MIME


def _request(host, path, body, headers, download):
    """Retry a dropped TLS handshake once. Never repeat a possibly transmitted POST."""
    for attempt in range(2):
        conn = HTTPSConnection(host, timeout=60 if download else 20)
        connected = False
        try:
            conn.connect()
            connected = True
            conn.request("POST" if body is not None else "GET", path, body, headers)
            return conn, conn.getresponse()
        except (OSError, HTTPException) as exc:
            conn.close()
            if attempt or (connected and body is not None) or isinstance(exc, SSLCertVerificationError):
                raise Failure("UNAVAILABLE") from None


def https(host, path, *, token="", post=None, download=False, follow=True):
    """Only the first API response may redirect an archive. Never forward auth."""
    headers = {"User-Agent": "Loom-github-use", "Accept": accept(path) if follow else "*/*"}
    if token:
        require(host == API_HOST, "ACCESS_DENIED")
        headers["Authorization"] = "Bearer " + token
    if host == "github.com":
        headers["Accept"] = "application/json"
    body = None
    if post is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(post).encode()
    conn, response = _request(host, path, body, headers, download)
    try:
        with response:
            if download and follow and response.status in {302, 307}:
                uri = urlsplit(response.getheader("Location", ""))
                target = uri.netloc.lower()
                require(uri.scheme == "https" and not uri.fragment and (
                    target in {"codeload.github.com", "release-assets.githubusercontent.com",
                               "objects.githubusercontent.com"}
                    or matches(r"[a-z0-9-]+\.blob\.core\.windows\.net", target)
                ), "UNAVAILABLE")
                return https(target, uri.path + ("?" + uri.query if uri.query else ""),
                             download=True, follow=False)
            if response.status == 429 or (response.status == 403 and
                    (response.getheader("X-RateLimit-Remaining") == "0" or response.getheader("Retry-After"))):
                raise Failure("RATE_LIMITED")
            if response.status not in {200, 201}:
                raise Failure({401: "AUTH_REQUIRED", 403: "ACCESS_DENIED", 404: "NOT_FOUND",
                               410: "NOT_FOUND"}.get(response.status, "UNAVAILABLE"))
            limit = LIMIT if download else 8 << 20
            length = response.length
            require(length is None or length <= limit, "TOO_LARGE")
            raw = response.read(limit + 1)
            require(len(raw) <= limit, "TOO_LARGE")
            require(length is None or length == len(raw), "UNAVAILABLE")
            return raw if download else json.loads(raw)
    except (OSError, HTTPException, ValueError):
        raise Failure("UNAVAILABLE") from None
    finally:
        conn.close()


def gh(path, download=False):
    """Pinned gh api GET. No credential extraction, shell, stderr or account switching."""
    keys = ("HOME", "PATH", "PATHEXT", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "SYSTEMROOT",
            "USERNAME", "USER", "LANG", "LC_ALL", "TEMP", "TMP", "TMPDIR", "XDG_CONFIG_HOME",
            "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_NO_EXTENSION_UPDATE_NOTIFIER="1")
    args = ["gh", "api", "--hostname", "github.com", "--method", "GET",
            "-H", "Accept: " + accept(path), path]
    limit = LIMIT if download else 8 << 20
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        watchdog = threading.Timer(90 if download else 30, proc.kill)
        watchdog.start()
        try:
            raw = proc.stdout.read(limit + 1)
            require(len(raw) <= limit, "TOO_LARGE")
            if proc.wait() != 0:
                raise Failure("AUTH_REQUIRED" if path == "/user" else "NOT_FOUND")
            return raw if download else json.loads(raw)
        finally:
            if proc.poll() is None:
                proc.kill()
            watchdog.cancel()


def app_jwt(config):
    """Sign locally. The private key never leaves the administrator's host."""
    now = int(time.time())
    claims = {"iat": now - 60, "exp": now + 480, "iss": str(config["app_id"])}
    key = Path(config["private_key_file"])
    if "sign_jwt" in config:
        return config["sign_jwt"](claims, key)
    import jwt  # Optional PyJWT[crypto] dependency for standalone installation principals.
    return jwt.encode(claims, key.read_bytes(), algorithm="RS256")


def installation_token(config, installation_id, repo, action, *, repo_id=None):
    """Mint short-lived, one-repository, read-only installation access."""
    signed = app_jwt(config)
    permissions = {"metadata": "read"}
    if action != "inspect":
        permissions["actions" if action == "artifact" else "contents"] = "read"
    scope = ({"repository_ids": [number(repo_id)]} if repo_id is not None
             else {"repositories": [repo.split("/")[1]]})
    reply = https(API_HOST, f"/app/installations/{installation_id}/access_tokens", token=signed,
                  post={**scope, "permissions": permissions})
    if "permissions" in reply:
        require(reply["permissions"] == permissions, "ACCESS_DENIED")
    if "repositories" in reply:
        rows = reply["repositories"]
        require(isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
                and repository(rows[0]["full_name"]) == repo
                and (repo_id is None or number(rows[0]["id"]) == repo_id), "ACCESS_DENIED")
    return reply["token"]


def overview(repo):
    require(type(repo.get("private")) is bool, "UNAVAILABLE")
    repository(repo.get("full_name"))
    return dict(repository=repo["full_name"], private=repo["private"],
                default_branch=repo["default_branch"], description=(repo.get("description") or "")[:512])


def number(value):
    require(type(value) is int and value > 0, "UNAVAILABLE")
    return value


def check_digest(metadata, body):
    digest = metadata.get("digest")
    if digest:
        require(digest == "sha256:" + hashlib.sha256(body).hexdigest(), "UNAVAILABLE")


@dataclass
class Download:
    body: bytes
    mime: str
    run_id: int | None = None


class Reader:
    def __init__(self, *, token="", gh_login="", allowed=("*",), repo_id=None):
        self.token = token
        self.gh_login = gh_login
        self.allowed = allowed
        self.repo_id = repo_id

    def api(self, path, download=False):
        if self.gh_login:
            return gh(path, download)
        return https(API_HOST, path, token=self.token, download=download)

    def user(self):
        login = self.api("/user")["login"]
        require(matches(LOGIN, login), "AUTH_REQUIRED")
        if self.gh_login:
            require(login.lower() == self.gh_login.lower(), "AUTH_REQUIRED")
        return login

    def permits(self, name):
        return "*" in self.allowed or repository(name) in self.allowed

    def read(self, action, data):
        validate(action, data)
        require(action in QUERIES | DOWNLOADS)
        if self.gh_login:
            self.user()
        result = self.query(action, data)
        if self.gh_login:
            self.user()
        return result

    def query(self, action, data):
        if action == "search":
            q = urlencode(dict(q=data["query"], per_page=20, page=data.get("page", 1)))
            items = self.api("/search/repositories?" + q)["items"]
            return {"items": [overview(r) for r in items if self.permits(r["full_name"])]}
        repo = repository(data["repository"])
        require(self.permits(repo), "ACCESS_DENIED")
        base = "/repos/" + repo
        item = self.api(base)
        if self.repo_id is not None:
            require(number(item["id"]) == self.repo_id, "ACCESS_DENIED")
        details = overview(item)
        require(details["repository"].lower() == repo, "ACCESS_DENIED")
        if action == "inspect":
            return details
        if action == "resolve":
            ref = data.get("ref", "HEAD")
            sha = self.api(base + "/commits/" + revision(ref))["sha"]
            require(matches(r"[a-f0-9]{40}", sha)
                    and (not matches(r"[a-fA-F0-9]{40}", ref) or sha == ref.lower()), "NOT_FOUND")
            return dict(repository=details["repository"], private=details["private"], commit=sha)
        if action == "release":
            path = "tags/" + revision(data["tag"]) if "tag" in data else "latest"
            release = self.api(base + "/releases/" + path)
            return dict(repository=details["repository"], tag=release["tag_name"],
                        name=release["name"], published_at=release["published_at"],
                        prerelease=release["prerelease"],
                        assets=[dict(name=a["name"], size=a["size"]) for a in release["assets"][:100]])
        commit = data["commit"].lower()
        if action == "archive":
            body = self.api(f"{base}/zipball/{commit}", True)
            # git archive records the full commit as the ZIP end-record comment.
            require(body[-62:-58] == b"PK\x05\x06" and body[-42:] == b"\x28\x00" + commit.encode(),
                    "UNAVAILABLE")
            return Download(body, ZIP_MIME)
        if action == "release_asset":
            tag = "loom-ci-" + commit
            release = self.api(base + "/releases/tags/" + tag)
            require(release["tag_name"] == tag and not release["draft"] and
                    self.api(base + "/commits/" + tag)["sha"] == commit, "NOT_FOUND")
            assets = [a for a in release["assets"] if a["name"] == data["artifact"] and a["state"] == "uploaded"]
            require(len(assets) == 1, "NOT_FOUND")
            asset = assets[0]
            require(0 < asset["size"] <= LIMIT, "TOO_LARGE")
            raw = self.api(f"{base}/releases/assets/{number(asset['id'])}", True)
            require(len(raw) == asset["size"], "UNAVAILABLE")
            check_digest(asset, raw)
            return Download(raw, ZIP_MIME if data["artifact"].endswith(".zip") else BINARY)
        return self.artifact(repo, data["workflow"], commit, data["artifact"])

    def artifact(self, repo, workflow, commit, artifact):
        base = f"/repos/{repo}/actions"
        query = urlencode(dict(event="push", status="success", head_sha=commit, per_page=100))
        runs = self.api(f"{base}/workflows/{workflow}/runs?{query}")["workflow_runs"]
        for run in runs:
            if (run["head_sha"] != commit or run["status"] != "completed" or run["conclusion"] != "success"
                    or run["event"] != "push" or run["path"] != ".github/workflows/" + workflow
                    or run["repository"]["full_name"].lower() != repo
                    or (run.get("head_repository") or {}).get("full_name", "").lower() != repo):
                continue
            run_id = number(run["id"])
            query = urlencode(dict(name=artifact, per_page=100))
            rows = self.api(f"{base}/runs/{run_id}/artifacts?{query}")["artifacts"]
            matches = [a for a in rows if a["name"] == artifact and a["expired"] is False
                       and a["workflow_run"]["id"] == run_id and a["workflow_run"]["head_sha"] == commit]
            require(len(matches) == 1, "NOT_FOUND")
            item = matches[0]
            require(0 < item["size_in_bytes"] <= LIMIT, "TOO_LARGE")
            body = self.api(f"{base}/artifacts/{number(item['id'])}/zip", True)
            check_digest(item, body)
            return Download(body, ZIP_MIME, run_id)
        raise Failure("NOT_FOUND")
