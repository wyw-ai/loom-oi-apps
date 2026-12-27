"""First-time DevOps GitHub App registration, executed only by the trusted broker."""
import argparse
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import sys
import time
from urllib.parse import urlsplit

from github_read import API_HOST, KEY, LOGIN, Failure, https, matches, number, require
from register import SERVICE, private_file, save
from web_app import TTL, callback, digest, directory


def pending(config):
    return ("web_app" in config
            and not {"app_id", "client_id", "private_key_file"}.intersection(config)
            and not {"slug", "client_secret_file", "owner_id"}.intersection(config["web_app"]))


def resolve(config):
    """The bootstrap config may be mounted read-only. Only the broker sees this directory."""
    if not pending(config):
        return config
    web = config["web_app"]
    root = directory(web) / "registration"
    require(not root.is_symlink(), "ACCESS_DENIED")
    if not root.exists():
        return config
    app = json.loads((root / "registration.json").read_bytes())
    require(app["callback"] == callback(web), "ACCESS_DENIED")
    if "owner" in app:
        require(matches(LOGIN, app["owner"]) and app["kind"] in ("personal", "organization"), "ACCESS_DENIED")
        web = dict(web, owner=app["owner"], kind=app["kind"])
    return dict(config, app_id=app["app_id"], client_id=app["client_id"],
                private_key_file=str(root / "app.pem"),
                web_app=dict(web, slug=app["slug"], owner_id=app["owner_id"],
                             client_secret_file=str(root / "client.secret")))


def _start(root, redirect, data, *, managed=False):
    require(set(data) <= {"session", "organization"})
    org = data.get("organization")
    if "organization" in data:
        require(matches(LOGIN, org) and "--" not in org)
    for old in root.glob("manifest-*.json"):
        try:
            if old.stat().st_mtime < time.time() - TTL:
                old.unlink()
        except FileNotFoundError:
            pass
    state = secrets.token_urlsafe(32)
    ticket = dict(session=data["session"], organization=org, callback=redirect,
                  managed=managed, expires=time.time() + TTL)
    save(root / f"manifest-{digest(state)}.json", ticket)
    prefix = f"/organizations/{org}" if org else ""
    origin = redirect.removesuffix("/github/callback")
    manifest = dict(name="Loom DevOps " + secrets.token_hex(4), url=origin,
                    hook_attributes=dict(url=origin + "/github/webhook", active=False),
                    public=False, default_permissions={"contents": "read"}, default_events=[],
                    request_oauth_on_install=False, redirect_url=redirect,
                    setup_url=redirect, callback_urls=[redirect])
    return dict(url=f"https://github.com{prefix}/settings/apps/new?state={state}", manifest=manifest)


def _convert(ticket, code):
    app = https(API_HOST, f"/app-manifests/{code}/conversions", post={})
    org, owner = ticket["organization"], app["owner"]
    require(matches(LOGIN, owner["login"]) and "--" not in owner["login"]
            and owner["type"] == ("Organization" if org else "User")
            and (not org or owner["login"].lower() == org.lower()), "ACCESS_DENIED")
    require(app["permissions"] in ({"contents": "read"}, {"metadata": "read", "contents": "read"})
            and not app.get("events") and app.get("public", False) is False, "ACCESS_DENIED")
    slug = app.get("slug")
    if slug is None:
        # Use only the canonical GitHub app URL, never a guessed slug from a display name.
        url = app.get("html_url")
        require(isinstance(url, str) and url.startswith("https://github.com/apps/"), "UNAVAILABLE")
        slug = url.removeprefix("https://github.com/apps/")
    require(matches(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,99}", slug)
            and matches(r"[a-zA-Z0-9_.-]{1,128}", app["client_id"])
            and matches(KEY, app["client_secret"])
            and app["pem"].startswith(("-----BEGIN RSA PRIVATE KEY-----", "-----BEGIN PRIVATE KEY-----")),
            "UNAVAILABLE")
    registration = dict(app_id=number(app["id"]), slug=slug, client_id=app["client_id"],
                        owner=owner["login"], kind="organization" if org else "personal",
                        owner_id=number(owner["id"]), callback=ticket["callback"])
    return registration, app["pem"], app["client_secret"]


def _finish(root, redirect, data, *, destination=None):
    require(set(data) == {"session", "state", "code"}
            and matches(r"[A-Za-z0-9_-]{43}", data["state"])
            and matches(r"[a-zA-Z0-9_-]{16,128}", data["code"]))
    nonce = digest(data["state"])
    staging = root / (f"registering-{nonce}" if destination else "registering")
    flow = root / f"manifest-{nonce}.json"
    try:
        ticket = json.loads(flow.read_bytes())
        require(ticket["expires"] > time.time() and ticket["callback"] == redirect
                and ticket.get("managed", False) == bool(destination)
                and hmac.compare_digest(ticket["session"], data["session"]), "LOGIN_EXPIRED")
        staging.mkdir(mode=0o700)
    except FileNotFoundError:
        raise Failure("LOGIN_EXPIRED") from None
    except FileExistsError:
        raise Failure("ACCESS_DENIED") from None
    try:
        target = root / "registration"
        if not destination:
            require(not target.exists() and not target.is_symlink(), "ACCESS_DENIED")
        try:
            flow.unlink()  # Consume before making the one-time GitHub request.
        except FileNotFoundError:
            raise Failure("LOGIN_EXPIRED") from None
        record, pem, secret = _convert(ticket, data["code"])
        private_file(staging / "app.pem", pem)
        private_file(staging / "client.secret", secret + "\n")
        save(staging / "registration.json", record)
        if destination:
            target = destination(record) / "registration"
            require(not target.exists() and not target.is_symlink(), "ACCESS_DENIED")
        staging.rename(target)  # Publish only after every private file is closed.
        return target.parent, ticket["expires"]
    except Exception:
        # Keep a partial key set private for the operator if storage failed.
        if not any(staging.iterdir()):
            staging.rmdir()
        raise


def dispatch(config, action, data):
    """Return None only when the caller should reload config and start installation."""
    require(pending(config) and isinstance(data, dict), "ACCESS_DENIED")
    web = config["web_app"]
    root, redirect = directory(web), callback(web)
    require(not (root / "registration").exists(), "ACCESS_DENIED")
    if action == "app_status":
        require(not data)
        return dict(registration_required=True, connected=False, repositories=[])
    require(matches(r"[0-9a-f]{64}", data.get("session")))
    if action == "app_start":
        require(not (root / "registering").exists(), "UNAVAILABLE")
        return _start(root, redirect, data)
    require(action == "app_finish")
    _finish(root, redirect, data)


def _origin(value):
    value = value.removesuffix("/").lower()
    callback({"origin": value})
    parsed = urlsplit(value)
    # Browsers omit default ports and normalize other ports in Origin.
    host = "[::1]" if parsed.hostname == "::1" else parsed.hostname
    standard = 443 if parsed.scheme == "https" else 80
    port = "" if parsed.port in (None, standard) else f":{parsed.port}"
    return f"{parsed.scheme}://{host}{port}"


def setup(out, origin, *, port=8765, admins=None, readers=None, manager_dir=None, base_url=None):
    """Generate two independent machine credentials and a separate broker-only state tree."""
    out = out.expanduser().absolute()
    if os.name == "nt":
        require(sys.version_info >= (3, 12, 4) or (3, 11, 10) <= sys.version_info < (3, 12))
        require(not str(out).startswith("\\\\"))
    require(out.resolve() == out and not any((p / ".git").exists() for p in out.parents))
    require(type(port) is int and 1 <= port <= 65535)
    admins, readers = admins or ["admin"], readers or []
    require(all(matches(r"[a-zA-Z0-9_.:-]{1,128}", name) for name in admins + readers)
            and len(set(admins + readers)) == len(admins + readers))
    origin = _origin(origin)
    base_url = _origin(base_url or f"http://127.0.0.1:{port}")
    # The Manager only sends machine keys over plain HTTP to numeric loopback addresses.
    require(urlsplit(base_url).scheme == "https" or urlsplit(base_url).hostname in ("127.0.0.1", "::1"))
    mount = out / "manager"
    if manager_dir:
        mount = PurePosixPath(manager_dir) if manager_dir.startswith("/") else Path(manager_dir)
        require(mount.is_absolute() and ".." not in mount.parts)
    out.mkdir(mode=0o700)
    manager = out / "manager"
    manager.mkdir(mode=0o700)
    (out / "state").mkdir(mode=0o700)
    for key in ("control.key", "read.key"):
        private_file(manager / key, secrets.token_urlsafe(32) + "\n")
    web = dict(origin=origin, state_dir=str(out / "state"), control_key_file=str(manager / "control.key"),
               read_key_file=str(manager / "read.key"))
    save(out / "broker.json", dict(web_app=web, principals=[], port=port))
    bindings = dict(base_url=base_url, services={SERVICE: dict(key_file=str(mount / "read.key"))},
                    web_app=dict(origin=origin, control_key_file=str(mount / "control.key"),
                                 service=SERVICE, admins=admins, readers=readers))
    save(manager / "bindings.json", bindings)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="New private directory outside a repository")
    parser.add_argument("--origin", required=True, help="Exact DevOps browser origin, e.g. https://devops.example.org")
    parser.add_argument("--admin", action="append", help="DevOps actor managing the binding, repeatable (default admin)")
    parser.add_argument("--reader", action="append", help="Additional DevOps actor permitted to read, repeatable")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--base-url", help="HTTPS address for a remote Manager, defaults to broker loopback")
    parser.add_argument("--manager-dir", help="Manager-side absolute path to the mounted manager directory")
    args = parser.parse_args()
    try:
        from jwt.algorithms import RSAAlgorithm  # Ensure broker support before registration.
    except ImportError:
        raise SystemExit("请先执行 python -m pip install -r requirements.txt。") from None
    try:
        out = setup(args.out, args.origin, port=args.port, admins=args.admin, readers=args.reader,
                    manager_dir=args.manager_dir, base_url=args.base_url)
    except (OSError, Failure, ValueError):
        raise SystemExit("请核对站点网址、授权人、端口和路径。新目录须位于仓库外且不存在。") from None
    print('python -B broker.py --config "' + str(out / "broker.json") + '"')
    print("管理台配置文件", out / "manager" / "bindings.json")


if __name__ == "__main__":
    main()
