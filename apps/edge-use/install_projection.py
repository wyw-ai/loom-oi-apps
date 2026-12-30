#!/usr/bin/env python3
"""Install one independently named read-only edge-use projection on Linux."""

import argparse
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
UNIT_DIR = Path("/etc/systemd/system")
SYSTEMCTL = "/usr/bin/systemctl"
ENTRY = b'''"""Per-connection, read-only systemd credential reader."""
import json
import os
from pathlib import Path
import runpy

directory = Path(os.environ["CREDENTIALS_DIRECTORY"])
cfg = json.loads((directory / "projection").read_bytes())
cfg["file"] = str(directory / "gateway")
serve = runpy.run_path(str(Path(__file__).with_name("adapters.py")))["serve"]
serve(cfg)
'''


class InstallError(Exception):
    pass


def check(ok, code="invalid_profile"):
    if not ok:
        raise InstallError(code)


def validate(profile):
    check(set(profile) == {"name", "user", "adapter"})
    check(re.fullmatch(r"[a-z][a-z0-9-]{0,15}-edge-adapter", profile["name"]))
    check(re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", profile["user"]) and profile["user"] != "root")
    adapter = profile["adapter"]
    path = adapter["file"]
    check(re.fullmatch(r"/(?:etc|opt|srv|var)/[A-Za-z0-9/._-]+", path)
          and ".." not in path and Path(path).as_posix() == path)
    if adapter["driver"] == "caddy":
        check(set(adapter) == {"driver", "file", "handlers"})
        check(isinstance(adapter["handlers"], list) and adapter["handlers"])
        unique = set()
        for rule in adapter["handlers"]:
            check(set(rule) == {"matcher", "host", "upstreams"})
            check(re.fullmatch(r"[A-Za-z0-9_-]+", rule["matcher"]) and rule["matcher"] not in unique)
            unique.add(rule["matcher"])
            check(re.fullmatch(r"(?:\*\.)?[A-Za-z0-9.-]+", rule["host"]))
            check(isinstance(rule["upstreams"], list) and rule["upstreams"])
            for endpoint in rule["upstreams"]:
                check(re.fullmatch(r"[A-Za-z0-9.-]+:[0-9]+", endpoint))
                port = int(endpoint.split(":")[-1])
                check(1 <= port <= 65535 and port not in (22, 65533))
    else:
        check(adapter["driver"] == "nginx" and set(adapter) - {"public_proxy", "origin"} == {"driver", "file", "hosts"})
        check(type(adapter.get("public_proxy", False)) is bool)
        if "origin" in adapter:
            from adapters import nginx_origin
            try:
                nginx_origin(adapter)
            except ValueError:
                raise InstallError("invalid_origin") from None
        check(isinstance(adapter["hosts"], list) and adapter["hosts"] and
              all(re.fullmatch(r"[a-z0-9.-]+", h) for h in adapter["hosts"]))


def render(profile):
    validate(profile)
    name, user = profile["name"], profile["user"]
    root = Path("/opt") / name
    policy = dict(profile["adapter"])
    source = policy.pop("file")
    service = f"""[Unit]
Description=Read-only local gateway projection

[Service]
Type=exec
DynamicUser=yes
LoadCredential=gateway:{source}
LoadCredential=projection:{root.as_posix()}/projection.json
ExecStart=/usr/bin/python3 -IB {root.as_posix()}/entry.py
StandardInput=socket
StandardOutput=socket
NoNewPrivileges=yes
PrivateNetwork=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
RuntimeMaxSec=8
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX
"""
    listener = f"""[Unit]
Description=Private edge-use gateway projection

[Socket]
ListenStream=/run/{name}.sock
SocketMode=0600
SocketUser={user}
Accept=yes
TriggerLimitIntervalSec=2
TriggerLimitBurst=120

[Install]
WantedBy=sockets.target
"""
    return {
        root / "entry.py": (ENTRY, 0o644),
        root / "adapters.py": ((ROOT / "adapters.py").read_bytes(), 0o644),
        root / "projection.json": (json.dumps(policy, sort_keys=True).encode(), 0o600),
        UNIT_DIR / (name + "@.service"): (service.encode(), 0o644),
        UNIT_DIR / (name + ".socket"): (listener.encode(), 0o644),
    }


def trusted(path, *, directory=False):
    meta = path.lstat()
    check((stat.S_ISDIR if directory else stat.S_ISREG)(meta.st_mode)
          and meta.st_uid == 0 and not meta.st_mode & 0o022
          and path.resolve(strict=True) == path, "untrusted_file")


def existing(root, files):
    if not root.exists():
        check(not root.is_symlink() and not any(os.path.lexists(f) for f in files), "conflict")
        return False
    trusted(root, directory=True)
    check(set(root.iterdir()) == {f for f in files if f.parent == root}, "conflict")
    for path, (data, mode) in files.items():
        trusted(path)
        check(stat.S_IMODE(path.stat().st_mode) == mode and path.read_bytes() == data, "conflict")
    return True


def systemctl(*args, optional=False):
    status = subprocess.run([SYSTEMCTL, *args], capture_output=True, timeout=30, check=False,
                            env={"PATH": "/usr/bin:/usr/sbin", "LC_ALL": "C"})
    check(optional or status.returncode == 0, "systemd_error")
    return status


def check_unit(name, installed):
    for suffix in (".socket", "@.service"):
        unit = name + suffix
        sample = unit.replace("@.", "@probe.")
        info = systemctl("show", "--all", "--property=FragmentPath,DropInPaths,LoadState",
                         sample, optional=True)
        values = dict(line.split("=", 1) for line in info.stdout.decode().splitlines() if "=" in line)
        if values.get("LoadState") == "not-found":
            check(not installed, "unit_not_loaded")
        else:
            check(installed and values.get("LoadState") == "loaded"
                  and values.get("FragmentPath") == str(UNIT_DIR / unit)
                  and values.get("DropInPaths") == "", "unit_conflict")


def verify_socket(path, uid, fingerprint):
    status = path.lstat()
    check(stat.S_ISSOCK(status.st_mode) and status.st_uid == uid and
          stat.S_IMODE(status.st_mode) == 0o600, "invalid_socket")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(10)
        client.connect(str(path))
        client.sendall(b'{"action":"inspect"}\n')
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as f:
            response = json.loads(f.readline(1 << 20))
    check(response.get("ok") and response["data"]["fingerprint"] == fingerprint, "projection_mismatch")
    return len(response["data"]["resources"])


def install(files, root, name, verify):
    unit = name + ".socket"
    created = []
    root.mkdir(mode=0o755)
    try:
        root.chmod(0o755)
        for path, (data, mode) in files.items():
            with path.open("xb") as f:
                created.append(path)
                f.write(data)
                f.flush()
                os.fchmod(f.fileno(), mode)
                os.fsync(f.fileno())
        systemctl("daemon-reload")
        check_unit(name, True)
        systemctl("enable", "--now", unit)
        return verify()
    except Exception:
        if UNIT_DIR / unit in created:
            systemctl("disable", "--now", unit, optional=True)
        for path in reversed(created):
            path.unlink(missing_ok=True)
        root.rmdir()
        systemctl("daemon-reload", optional=True)
        raise

def run(command, path):
    check(sys.platform == "linux" and os.geteuid() == 0, "requires_linux_root")
    import pwd

    trusted(path)
    check(path.stat().st_size < 65536)
    trusted(ROOT / "adapters.py")
    sys.path.insert(0, str(ROOT))
    profile = json.loads(path.read_bytes())
    files = render(profile)
    name, user = profile["name"], profile["user"]
    root = Path("/opt") / name
    sock = Path("/run") / (name + ".sock")
    uid = pwd.getpwnam(user).pw_uid
    check(uid > 0, "invalid_service_user")
    for directory in (root.parent, sock.parent, UNIT_DIR):
        trusted(directory, directory=True)
    source = Path(profile["adapter"]["file"])
    trusted(source)
    check(source.stat().st_size + path.stat().st_size < (1 << 20), "gateway_too_large")
    from adapters import Adapter
    live = Adapter(profile["adapter"]).inspect()
    present = existing(root, files)
    check_unit(name, present)
    if not present:
        check(not os.path.lexists(sock), "socket_conflict")
    info = dict(name=name, driver=profile["adapter"]["driver"],
                adapter={"socket": str(sock)}, fingerprint=live["fingerprint"],
                resources=len(live["resources"]), changes=[] if present else list(map(str, files)))

    def verify():
        systemctl("is-enabled", "--quiet", name + ".socket")
        systemctl("is-active", "--quiet", name + ".socket")
        count = verify_socket(sock, uid, live["fingerprint"])
        check(count == info["resources"], "projection_mismatch")
        return dict(info, status="verified")

    if command == "plan":
        return dict(info, status="unchanged" if present else "ready")
    if present:
        return verify()
    check(command == "install", "not_installed")
    return install(files, root, name, verify)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "install", "check"))
    parser.add_argument("--config", type=Path, required=True, help="Absolute root-managed JSON profile")
    args = parser.parse_args()
    try:
        result = run(args.command, args.config)
    except InstallError as exc:
        result = dict(status="blocked", code=str(exc))
    except KeyError:
        result = dict(status="blocked", code="unknown_user_or_missing_fields")
    except Exception:
        result = dict(status="blocked", code="projection_unavailable")
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] == "blocked")


if __name__ == "__main__":
    sys.exit(main())
