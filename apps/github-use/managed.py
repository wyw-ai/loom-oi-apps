"""Private loopback GitHub App broker for a single DevOps Manager process."""
import argparse
from base64 import urlsafe_b64encode
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading

from broker import Broker, Server
import github_read as gh
from github_read import Failure, matches, number, read_key, repository, require
from register import private_file
from web_app import WebApp, callback, digest, verify_installation
import web_manifest


def openssl():
    program = shutil.which("openssl")
    if not program and os.name == "nt":
        # Git for Windows does not normally put its Unix tools on PATH.
        bundled = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/usr/bin/openssl.exe"
        if bundled.is_file():
            program = str(bundled)
    require(program, "UNAVAILABLE")
    return program


def manager_keys(state):
    """Publish both machine keys together, even when replicas start concurrently."""
    require(state.is_absolute() and state.resolve() == state and not state.is_symlink())
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        require(state.stat().st_uid == os.geteuid() and not state.stat().st_mode & 0o077)
    manager = state / "manager"
    if not manager.exists():
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            staging = Path(tmp) / "manager"
            staging.mkdir(mode=0o700)
            for name in ("control.key", "read.key"):
                private_file(staging / name, secrets.token_urlsafe(32) + "\n")
            try:
                staging.rename(manager)
            except OSError:
                if not manager.is_dir():
                    raise
    read, control = manager / "read.key", manager / "control.key"
    require(not manager.is_symlink() and not read.is_symlink() and not control.is_symlink())
    require(read_key(str(read)) != read_key(str(control)))
    return dict(read_key_file=str(read), control_key_file=str(control))


def identity(item):
    account = item["account"]
    return dict(owner=account["login"], kind="organization" if account["type"] == "Organization" else "personal")


class ManagedApp(WebApp):
    """One private registration. Never treat an old approved-name map as an installation grant."""

    scope = "installation"

    def __init__(self, ident, config, recheck):
        self.ident = ident
        super().__init__(config, recheck)

    def binding(self, db):
        return self.load(db, "grant") or self.load(db, "binding")

    def snapshot(self):
        web = self.config["web_app"]
        with self.transaction() as db:
            binding = self.binding(db)
            account = self.load(db, "identity") or web
        row = dict(id=self.ident, slug=self.slug, connected=bool(binding), kind=account.get("kind", "unknown"))
        owner = account.get("owner")
        if binding:
            row.update(installation_id=number(binding["installation_id"]),
                       scope="installation" if binding.get("scope") == self.scope else "legacy")
            if not owner and binding.get("approved"):
                owner = repository(next(iter(binding["approved"]))).split("/")[0]
        if owner:
            row["owner"] = owner
        return row, binding

    def disconnect(self):
        with self.transaction() as db:
            # Keep old registrations recognizable even if the approved names were the only owner hint.
            approved = self.binding(db).get("approved")
            if approved and not self.load(db, "identity"):
                self.save(db, "identity", dict(owner=repository(next(iter(approved))).split("/")[0]))
            db.execute("DELETE FROM state WHERE key IN ('binding', 'grant', 'flow')")

    def confirm(self, flow, code):
        user_view, _ = self.user_installation(flow, code)
        iid = user_view["id"]
        install = gh.https(gh.API_HOST, f"/app/installations/{iid}", token=gh.app_jwt(self.config))
        verify_installation(self.config, install, iid)
        account = identity(install)
        require(account == identity(user_view)
                and account["kind"] == self.config["web_app"].get("kind", account["kind"])
                and install["permissions"] == user_view["permissions"]
                and install["repository_selection"] == user_view["repository_selection"], "ACCESS_DENIED")
        self.commit_binding(flow, dict(installation_id=iid, owner_id=install["account"]["id"],
                                       scope=self.scope, actions="actions" in install["permissions"],
                                       generation=secrets.token_hex(16), **account))

    def store_binding(self, db, binding):
        # A legacy replica must never interpret a new grant as its own inventory.
        db.execute("DELETE FROM state WHERE key='binding'")
        self.save(db, "grant", binding)
        self.save(db, "identity", dict(owner=binding["owner"], kind=binding["kind"]))

    def check(self, repo, binding, action):
        """An installation lookup is specific to this repository, even for 'all' grants."""
        iid = number(binding["installation_id"])
        if binding.get("scope") != self.scope and repo not in binding.get("approved", {}):
            return "scope"
        if action == "artifact" and not binding["actions"]:
            return "scope"
        signed = gh.app_jwt(self.config)
        try:
            install = gh.https(gh.API_HOST, f"/repos/{repo}/installation", token=signed)
        except Failure as exc:
            if exc.code != "NOT_FOUND":
                raise
            # Only a missing repo needs a second lookup to distinguish uninstall from limited scope.
            current = gh.https(gh.API_HOST, f"/app/installations/{iid}", token=signed)
            verify_installation(self.config, current, iid)
            return "scope"
        verify_installation(self.config, install, iid)
        owner = identity(install)
        require(install["account"]["id"] == binding["owner_id"]
                and owner["owner"].lower() == repo.split("/")[0]
                and owner["kind"] == binding.get("kind", owner["kind"]), "ACCESS_DENIED")
        if action == "artifact" and install["permissions"].get("actions") != "read":
            return "scope"
        if binding.get("scope") != self.scope:
            # Legacy registration.json omitted the account type. Cache just this verified identity.
            with self.transaction() as db:
                require(self.binding(db) == binding, "ACCESS_DENIED")
                if self.load(db, "identity").get("kind") != owner["kind"]:
                    self.save(db, "identity", owner)

    def request(self, action, data, row, binding):
        repo = repository(data["repository"])
        access = action == "app_access"
        details = dict(id=self.ident, owner=row["owner"], kind=row["kind"])
        if not binding:
            require(access, "ACCESS_DENIED")
            return dict(details, allowed=False, reason="disconnected")
        details["installation_id"] = binding["installation_id"]
        details["scope"] = row["scope"]
        try:
            reason = self.check(repo, binding, action)
        except Failure as exc:
            if not access or exc.code not in {"NOT_FOUND", "ACCESS_DENIED", "AUTH_REQUIRED"}:
                raise
            reason = "disconnected"
        if reason:
            require(access, "ACCESS_DENIED")
            return dict(details, allowed=False, reason=reason)

        # A name alone cannot prove that a legacy repository hasn't been deleted and recreated.
        legacy = row["scope"] == "legacy"
        if not access or legacy:
            repo_id = number(binding["approved"][repo]) if legacy else None
            operation = "inspect" if access else action
            try:
                token = gh.installation_token(self.config, binding["installation_id"], repo, operation,
                                              repo_id=repo_id)
                require(token, "AUTH_REQUIRED")
                result = gh.Reader(token=token, allowed=[repo], repo_id=repo_id).read(operation, data)
            except Failure as exc:
                if access and exc.code in {"NOT_FOUND", "ACCESS_DENIED"}:
                    return dict(details, allowed=False, reason="scope")
                raise
        with self.transaction() as db:
            require(self.binding(db) == binding, "ACCESS_DENIED")
            if legacy and access:
                account = self.load(db, "identity")
                details.update(owner=account["owner"], kind=account["kind"])
        return dict(details, allowed=True) if access else result


class ManagedBroker(Broker):
    def __init__(self, state, origin):
        super().__init__(state)
        self.origin = web_manifest._origin(origin)
        self.openssl = openssl()
        self.keys = manager_keys(state)
        self.apps_path = self.path / "apps"
        require(not self.apps_path.is_symlink(), "ACCESS_DENIED")
        self.apps_path.mkdir(mode=0o700, exist_ok=True)
        # Refuse a changed public origin at startup, including after a rolling upgrade.
        self.registrations()

    def config(self):
        web = dict(self.keys, origin=self.origin, state_dir=str(self.path))
        return dict(principals=[], web_app=web, sign_jwt=self.sign_jwt)

    def registrations(self):
        """The original root registration and all newly published private registrations."""
        configs = {}
        paths = [self.path] + sorted(p for p in self.apps_path.iterdir() if matches(r"[a-f0-9]{32}", p.name))
        for path in paths:
            config = self.config()
            config["web_app"]["state_dir"] = str(path)
            config = web_manifest.resolve(config)
            if not web_manifest.pending(config):
                if path != self.path:
                    require(path.name == digest(str(number(config["web_app"]["owner_id"])))[:32], "ACCESS_DENIED")
                configs["legacy" if path == self.path else path.name] = config
        return configs

    def destination(self, record):
        # Atomic publication at a deterministic path prevents two simultaneous callbacks for
        # the same immutable owner ID from replacing credentials, even across replicas.
        for cfg in self.registrations().values():
            require(cfg["web_app"]["owner_id"] != record["owner_id"], "ACCESS_DENIED")
        path = self.apps_path / digest(str(record["owner_id"]))[:32]
        require(not path.is_symlink(), "ACCESS_DENIED")
        path.mkdir(mode=0o700, exist_ok=True)
        return path

    def web_call(self, auth, action, data, config, role):
        require(isinstance(data, dict))

        def recheck():
            require(self.authorize(auth, action) == (config, None, role), "ACCESS_DENIED")

        def create_app(ident, registration):
            def recheck_registration():
                recheck()
                require(self.registrations().get(ident) == registration, "ACCESS_DENIED")
            return ManagedApp(ident, registration, recheck_registration)

        available = {k: create_app(k, v) for k, v in self.registrations().items()}
        if role == "control_key_file":
            result = self.control(available, action, data, create_app)
            if result is None:
                result = dict(authorizations=[app.snapshot()[0] for app in available.values()])
        else:
            result = self.read(available, action, data)
        recheck()
        return result

    def control(self, apps, action, data, create_app):
        if action == "app_status":
            require(not data)
            return
        if action == "app_disconnect":
            require(set(data) == {"id"} and isinstance(data["id"], str) and data["id"] in apps)
            apps[data["id"]].disconnect()
            return

        session = data.get("session")
        require(matches(r"[0-9a-f]{64}", session))
        redirect = callback(self.config()["web_app"])
        if action == "app_start":
            if "id" in data:
                require(set(data) <= {"session", "id", "existing"} and type(data.get("existing", False)) is bool
                        and isinstance(data["id"], str) and data["id"] in apps)
                app = apps[data["id"]]
            else:
                require(set(data) <= {"session", "organization"})
                org = data.get("organization")
                if "organization" in data:
                    require(matches(gh.LOGIN, org) and "--" not in org)
                app, row, _ = self.find(apps, org.lower()) if org else (None, None, None)
                if not app:
                    return web_manifest._start(self.path, redirect, data, managed=True)
                require(not row["connected"] and row["kind"] != "personal", "ACCESS_DENIED")
            with app.transaction() as db:
                return app.start(db, session, app.binding(db).get("installation_id"), install=not data.get("existing"))

        require(action == "app_finish" and matches(r"[A-Za-z0-9_-]{43}", data.get("state")))
        hashed = digest(data["state"])
        if (self.path / f"manifest-{hashed}.json").is_file():
            path, expires = web_manifest._finish(self.path, redirect, data, destination=self.destination)
            app = create_app(path.name, self.registrations()[path.name])
            app.recheck()
            with app.transaction() as db:
                return app.start(db, session, install=True, expires=expires)
        for app in apps.values():
            with app.transaction() as db:
                state = app.load(db, "flow").get("state", "")
            if hmac.compare_digest(state, hashed):
                return app.finish(data)
        raise Failure("LOGIN_EXPIRED")

    @staticmethod
    def find(apps, owner):
        match = (None, None, None)
        for app in apps.values():
            row, binding = app.snapshot()
            if row.get("owner", "").lower() == owner:
                require(match[0] is None, "ACCESS_DENIED")
                match = app, row, binding
        return match

    def read(self, apps, action, data):
        if action == "app_access":
            require(set(data) == {"repository"})
        else:
            gh.validate(action, data)
        if action == "status":
            connected = any(app.snapshot()[0]["connected"] for app in apps.values())
            return dict(authenticated=connected, mode="installation" if connected else "anonymous")
        owner = repository(data["repository"]).split("/")[0]
        app, row, binding = self.find(apps, owner)
        if not app:
            require(action == "app_access", "ACCESS_DENIED")
            return dict(allowed=False, reason="unmatched")
        result = app.request(action, data, row, binding)
        app.recheck()
        return result

    def sign_jwt(self, claims, key):
        """Use system OpenSSL for RS256. Only the public JWT header and claims go over stdin."""
        def encode(data):
            return urlsafe_b64encode(data).rstrip(b"=")

        header = encode(b'{"alg":"RS256","typ":"JWT"}')
        payload = encode(json.dumps(claims, separators=(",", ":")).encode("ascii"))
        message = header + b"." + payload
        result = subprocess.run([self.openssl, "dgst", "-sha256", "-sign", str(key), "-passin", "pass:"],
                                input=message, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                check=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return (message + b"." + encode(result.stdout)).decode("ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="Absolute private site directory")
    parser.add_argument("--origin", required=True, help="Exact public DevOps browser origin")
    args = parser.parse_args()
    try:
        broker = ManagedBroker(args.state, args.origin)
        broker.config()
        with Server(broker, 0) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
            thread.start()
            try:
                print(json.dumps(dict(broker.keys, base_url=f"http://127.0.0.1:{server.server_port}")), flush=True)
                while sys.stdin.buffer.read(4096):
                    pass
            finally:
                server.shutdown()
                thread.join()
    except (Failure, OSError, ValueError, KeyError):
        raise SystemExit("Cannot start github-use. Check the origin, private state directory and OpenSSL.") from None


if __name__ == "__main__":
    main()
