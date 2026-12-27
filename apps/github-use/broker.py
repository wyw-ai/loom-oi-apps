"""Loopback-only GitHub broker. Run separately from the OIC stdio worker."""
import argparse
from dataclasses import dataclass, field
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import threading
import time

import web_app
import web_manifest
from github_read import (ACCOUNT, DOWNLOADS, KEY, LOGIN, QUERIES, Download, Failure, Reader,
                         https, installation_token, matches, read_key, repository, require, validate)


DEVICE_URL = "https://github.com/login/device"
STATUS = {"BAD_REQUEST": 400, "ACCESS_DENIED": 403, "NOT_FOUND": 404, "AUTH_REQUIRED": 401,
          "LOGIN_EXPIRED": 410, "LOGIN_DENIED": 403, "RATE_LIMITED": 429, "TOO_LARGE": 413,
          "UNAVAILABLE": 503}


@dataclass
class Session:
    mode: str = "anonymous"
    login: str = ""
    token: str = field(default="", repr=False)
    expires: float = math.inf
    device_code: str = field(default="", repr=False)
    user_code: str = field(default="", repr=False)
    interval: int = 5
    next_poll: float = 0

    def status(self, principal):
        methods = []
        if not principal.get("installation_id") and "login" in principal["actions"]:
            if principal.get("device"):
                methods.append("device")
            if principal.get("gh_login"):
                methods.append("gh_cli")
        output = dict(mode=self.mode, authenticated=self.mode != "anonymous", login=self.login,
                      methods=methods, pending=bool(self.device_code))
        if "gh_cli" in methods:
            output["gh_login"] = principal["gh_login"]
        if self.device_code:
            output.update(user_code=self.user_code, verification_uri=DEVICE_URL,
                          expires_in=max(0, math.ceil(self.expires - time.monotonic())), interval=self.interval)
        return output


class Account:
    def __init__(self, config, principal):
        self.principal = principal
        self.client_id = config.get("client_id")
        self.lock = threading.Lock()
        self.session = Session(mode="installation" if principal.get("installation_id") else "anonymous")

    def current(self, polling=False):
        if time.monotonic() >= self.session.expires:
            self.session = Session()
            if polling:
                raise Failure("LOGIN_EXPIRED")
        return self.session

    def control(self, action, data):
        principal = self.principal
        with self.lock:
            session = self.current(action == "poll")
            if action != "status":
                require(session.mode != "installation", "ACCESS_DENIED")
            if action == "logout":
                self.session = Session()
            elif action == "login":
                method = data["method"]
                require(method in session.status(principal)["methods"], "ACCESS_DENIED")
                if method == "gh_cli":
                    login = Reader(gh_login=principal["gh_login"]).user()
                    self.session = Session(mode="gh_cli", login=login)
                else:
                    self.begin_device()
            elif action == "poll":
                self.poll(session)
            return self.session.status(principal)

    def begin_device(self):
        reply = https("github.com", "/login/device/code", post={"client_id": self.client_id})
        require(reply["verification_uri"] == DEVICE_URL and matches(r"[A-Z0-9-]{4,32}", reply["user_code"])
                and reply["device_code"] and 0 < reply["expires_in"] <= 1800, "UNAVAILABLE")
        interval = max(5, int(reply.get("interval", 5)))
        now = time.monotonic()
        self.session = Session(device_code=reply["device_code"], user_code=reply["user_code"],
                               expires=now + reply["expires_in"], interval=interval, next_poll=now + interval)

    def poll(self, session):
        if not session.device_code:
            require(session.mode != "anonymous", "LOGIN_EXPIRED")
            return
        if time.monotonic() < session.next_poll:
            return
        session.next_poll = time.monotonic() + session.interval
        result = https("github.com", "/login/oauth/access_token",
                       post={"client_id": self.client_id, "device_code": session.device_code,
                             "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        error = result.get("error")
        if error == "authorization_pending":
            return
        if error == "slow_down":
            session.interval += 5
            session.next_poll = time.monotonic() + session.interval
            return
        self.session = Session()
        if error:
            raise Failure("LOGIN_EXPIRED" if error == "expired_token" else "LOGIN_DENIED")
        token = result["access_token"]
        require(token and result.get("token_type", "").lower() == "bearer", "LOGIN_DENIED")
        login = Reader(token=token).user()
        expiry = time.monotonic() + min(28800, int(result.get("expires_in", 28800)))
        self.session = Session(mode="github_app", login=login, token=token, expires=expiry)


def policy(config, principal):
    """A personal login and an installation grant never share an identity."""
    require(matches(r"[A-Za-z0-9._:-]{1,128}", principal["id"]), "ACCESS_DENIED")
    require(isinstance(principal["actions"], list)
            and set(principal["actions"]) <= ACCOUNT | QUERIES | DOWNLOADS, "ACCESS_DENIED")
    repos = principal["repositories"]
    require(isinstance(repos, list) and repos, "ACCESS_DENIED")
    if repos != ["*"]:
        for repo in repos:
            repository(repo)
    if "installation_id" in principal:
        require(type(principal["installation_id"]) is int and principal["installation_id"] > 0
                and str(config["app_id"]).isdigit() and Path(config["private_key_file"]).is_absolute()
                and "*" not in repos and not principal.get("device") and not principal.get("gh_login")
                and set(principal["actions"]) <= (QUERIES - {"search"}) | DOWNLOADS | {"status"},
                "ACCESS_DENIED")
    if "gh_login" in principal:
        require(matches(LOGIN, principal["gh_login"]), "ACCESS_DENIED")
    if "device" in principal:
        require(type(principal["device"]) is bool
                and (not principal["device"] or matches(r"[a-zA-Z0-9_.-]{1,128}", config["client_id"])),
                "ACCESS_DENIED")


class Broker:
    def __init__(self, path):
        self.path = Path(path)
        self.accounts = {}
        self.lock = threading.Lock()

    def config(self):
        result = json.loads(self.path.read_bytes())
        require(isinstance(result["principals"], list), "ACCESS_DENIED")
        return web_manifest.resolve(result) if "web_app" in result else result

    def authorize(self, auth, action):
        """Reload and fail closed on ACL edits, deleted keys and key collisions."""
        require(matches("Bearer " + KEY, auth), "ACCESS_DENIED")
        with self.lock:
            config = self.config()
            active = {}
            match = None
            role = "control"
            for p in config["principals"]:
                policy(config, p)
                try:
                    key = read_key(p["key_file"])
                except FileNotFoundError:
                    continue
                ident = p["id"]
                require(ident not in active, "ACCESS_DENIED")
                stamp = hashlib.sha256(json.dumps([p, key, config.get("client_id"), config.get("app_id"),
                                                   config.get("private_key_file")], sort_keys=True).encode()).digest()
                previous = self.accounts.get(ident)
                active[ident] = previous if previous and previous[0] == stamp else (stamp, Account(config, p))
                if hmac.compare_digest(key, auth[7:]):
                    require(match is None, "ACCESS_DENIED")
                    match = active[ident][1]
                # A worker and a deployment fetcher can share a subject's
                # session without receiving its control-plane authority.
                for name, actions in (("reader_key_file", QUERIES),
                                      ("fetch_key_file", DOWNLOADS | {"status", "inspect", "release", "resolve"})):
                    if name not in p:
                        continue
                    try:
                        restricted = read_key(p[name])
                    except FileNotFoundError:
                        continue
                    if hmac.compare_digest(restricted, auth[7:]):
                        require(match is None and action in actions, "ACCESS_DENIED")
                        match = active[ident][1]
                        role = name
            self.accounts = active
            if "web_app" in config:
                for key_file, actions in (("control_key_file", web_app.CONTROL), ("read_key_file", web_app.READ)):
                    try:
                        key = read_key(config["web_app"][key_file])
                    except FileNotFoundError:
                        continue
                    if hmac.compare_digest(key, auth[7:]):
                        require(match is None and role == "control" and action in actions, "ACCESS_DENIED")
                        role = key_file
                if match is None and role != "control":
                    return config, None, role
            require(match and action in match.principal["actions"], "ACCESS_DENIED")
            return config, match, role

    def web_call(self, auth, action, data, config, role):
        if web_manifest.pending(config):
            if role == "read_key_file":
                if action == "status" and data == {}:
                    return dict(mode="anonymous", authenticated=False)
                if action == "app_access" and isinstance(data, dict) and set(data) == {"repository"}:
                    repository(data["repository"])
                    return dict(allowed=False)
                raise Failure("ACCESS_DENIED")
            result = web_manifest.dispatch(config, action, data)
            if result is not None:
                return result
            # Re-read the newly registered GitHub App, then continue the same browser flow.
            config, match, updated_role = self.authorize(auth, action)
            require(match is None and updated_role == role and not web_manifest.pending(config), "ACCESS_DENIED")
            action, data = "app_start", {"session": data["session"]}
        def recheck():
            require(self.authorize(auth, action) == (config, None, role), "ACCESS_DENIED")

        app = web_app.WebApp(config, recheck)
        if role == "control_key_file":
            result = app.control(action, data)
        else:
            result = app.read(action, data)
        recheck()
        return result

    def call(self, auth, action, data):
        config, account, role = self.authorize(auth, action)
        if account is None:
            return self.web_call(auth, action, data, config, role)
        validate(action, data)
        if action in ACCOUNT:
            result = account.control(action, data)
            if action == "status" and role == "fetch_key_file":
                return {k: result[k] for k in ("mode", "authenticated")}
            return result
        p = account.principal
        allowed = [r.lower() for r in p["repositories"]]
        if "repository" in data:
            repo = repository(data["repository"])
            require("*" in allowed or repo in allowed, "ACCESS_DENIED")
        with account.lock:
            session = account.current()
        token = session.token
        if session.mode == "installation":
            token = installation_token(config, p["installation_id"], repo, action)
            require(token, "AUTH_REQUIRED")
        cli = session.login if session.mode == "gh_cli" else ""
        try:
            result = Reader(token=token, gh_login=cli, allowed=allowed).read(action, data)
        except Failure as exc:
            if exc.code == "AUTH_REQUIRED" and session.mode in {"github_app", "gh_cli"}:
                with account.lock:
                    if account.session is session:
                        account.session = Session()
            raise
        # Do not deliver a private response after a concurrent logout or ACL change.
        require(self.authorize(auth, action)[1:] == (account, role), "ACCESS_DENIED")
        with account.lock:
            require(session is account.current(), "ACCESS_DENIED")
        return result


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            require(not self.headers.get_all("Origin") and not self.headers.get_all("Transfer-Encoding")
                    and len(self.headers.get_all("Authorization", [])) == 1, "ACCESS_DENIED")
            require(matches(r"/v1/[a-z_]+", self.path)
                    and self.headers.get_content_type() == "application/json"
                    and len(self.headers.get_all("Content-Length", [])) == 1)
            length = self.headers["Content-Length"]
            require(matches(r"[0-9]{1,5}", length) and 0 < int(length) <= 8192)
            try:
                data = json.loads(self.rfile.read(int(length)))
            except (ValueError, RecursionError):
                raise Failure("BAD_REQUEST") from None
            result = self.server.broker.call(self.headers["Authorization"], self.path[4:], data)
            if isinstance(result, Download):
                return self.reply(200, result.body, result.mime, result.run_id)
            self.reply(200, json.dumps(result).encode())
        except Failure as exc:
            self.reply(STATUS[exc.code], json.dumps({"code": exc.code}).encode())
        except Exception:
            # Avoid reflecting upstream bodies, credentials, signed URLs or subprocess details.
            self.reply(503, b'{"code":"UNAVAILABLE"}')

    def reply(self, status, body, mime="application/json", run_id=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if run_id is not None:
            self.send_header("X-GitHub-Run-Id", str(run_id))
        self.end_headers()
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    def __init__(self, broker, port):
        self.broker = broker
        self.capacity = threading.BoundedSemaphore(8)
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, request, client_address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, *args):
        try:
            super().process_request_thread(*args)
        finally:
            self.capacity.release()

    def handle_error(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    try:
        broker = Broker(args.config)
        config = broker.config()
        for principal in config["principals"]:
            policy(config, principal)
        with Server(broker, config.get("port", 8765)) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return
    except Exception:
        raise SystemExit("Cannot start github-use. Check local configuration and port.") from None


if __name__ == "__main__":
    main()
