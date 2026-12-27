"""Private loopback GitHub App broker for a single DevOps Manager process."""
import argparse
from base64 import urlsafe_b64encode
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
from github_read import Failure, read_key, require
from register import private_file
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


class ManagedBroker(Broker):
    def __init__(self, state, origin):
        super().__init__(state)
        self.origin = web_manifest._origin(origin)
        self.openssl = openssl()
        self.keys = manager_keys(state)

    def config(self):
        # Every request sees registrations published by any other Manager.
        web = dict(self.keys, origin=self.origin, state_dir=str(self.path))
        return web_manifest.resolve(dict(principals=[], web_app=web, sign_jwt=self.sign_jwt))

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
