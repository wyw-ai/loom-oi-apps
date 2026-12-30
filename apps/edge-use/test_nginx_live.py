"""Opt-in Linux integration test. Run only inside a fresh network namespace."""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_nginx_switch import HOSTS, Ledger, SITE, settings
import nginx_switch as ng


class Backend(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.server.reject_proxy and self.headers.get("X-Probe-Scope") == "controlled":
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            for i in range(600 if self.path == "/stream" else 1):
                self.wfile.write((self.server.tag + self.server.phase + "\n").encode())
                self.wfile.flush()
                if self.path == "/stream":
                    time.sleep(.1)
        except OSError:
            pass


@contextlib.contextmanager
def backend(tag):
    with ThreadingHTTPServer(("127.0.0.1", 0), Backend) as server:
        server.tag = tag
        server.phase = ""
        server.reject_proxy = False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server, "127.0.0.1:" + str(server.server_port)
        finally:
            server.shutdown()
            thread.join()


@contextlib.contextmanager
def request(host, path):
    with socket.create_connection(("127.0.0.1", 443), timeout=4) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as conn:
            conn.sendall(f"GET {path} HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
            with conn.makefile("rb") as stream:
                if b" 200 " not in stream.readline():
                    raise RuntimeError("invalid response")
                while stream.readline() not in (b"", b"\r\n"):
                    pass
                yield stream


def serve(root, cfg):
    """Create only isolated fixtures and an explicit default virtual host."""
    policy = cfg["switch"]
    cert, key = root / "test.crt", root / "test.key"
    subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-x509", "-nodes", "-days", "1",
                    "-subj", "/CN=test", "-addext", "subjectAltName=" + ",".join(
                        "DNS:" + h for h in [*HOSTS, "other.example.org"]),
                    "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    main = Path(policy["main"])
    main.write_text(f"""
pid {policy["pid"]};
worker_processes 1;
error_log {root}/nginx.log;
events {{}}
http {{
    ssl_certificate {cert};
    ssl_certificate_key {key};
    access_log off;
    proxy_buffering off;
    server {{
        listen 443 ssl default_server;
        server_name other.example.org;
        location / {{ proxy_pass http://{cfg["origin"]["members"][0]}; }}
    }}
    include sites/*;
}}
""")
    time.sleep(.1)
    # The default SSL port must be unused in this isolated namespace.
    with socket.socket() as listener:
        listener.bind(("0.0.0.0", 443))
    subprocess.run([policy["binary"], "-c", str(main)], check=True, timeout=6)
    return cert


@unittest.skipUnless(os.getenv("EDGE_NGINX_INTEGRATION") == "1", "requires isolated Linux loopback only")
class LiveSwitch(Ledger, unittest.TestCase):
    def test_graceful_reload_and_exact_restore(self):
        self.assertEqual([name for _, name in socket.if_nameindex()], ["lo"])
        self.assertEqual(os.geteuid(), 0)
        with tempfile.TemporaryDirectory() as folder, backend("old") as (previous, old), backend("new") as (next_origin, new):
            root = Path(folder).resolve()
            cfg = settings(root)
            cfg["origin"]["members"] = [old, new]
            cfg["switch"]["binary"] = shutil.which("nginx")
            self.assertTrue(cfg["switch"]["binary"])
            self.init_ledger(root, cfg)
            self.path.parent.mkdir()
            source = SITE.replace(b"127.0.0.1:21001", old.encode())
            source = source.replace(b"proxy_pass", b"proxy_set_header X-Probe-Scope controlled; proxy_pass")
            self.path.write_bytes(source)
            policy = ng.Switch(cfg)
            cert = serve(root, cfg)
            master = int(policy.pid.read_text())
            with patch.dict(os.environ, SSL_CERT_FILE=str(cert)):
                try:
                    self.assertGreater(master, 1)
                    self.assertTrue(os.path.samefile(f"/proc/{master}/exe", policy.binary))
                    self.adopt()
                    with request(HOSTS[0], "/stream") as stream, request("other.example.org", "/stream") as other:
                        self.assertEqual(stream.readline(), b"old\n")
                        self.assertEqual(other.readline(), b"old\n")
                        switch = self.ask("preview", intent="upsert", resources=[self.intended(new)])
                        self.assertEqual(self.path.read_bytes(), source)
                        self.assertEqual(self.apply(switch)["status"], "succeeded")
                        self.assertEqual(self.path.read_bytes(), source.replace(old.encode(), new.encode()))
                        self.assertEqual(int(policy.pid.read_text()), master)
                        for host in HOSTS:
                            with request(host, "/") as fresh:
                                self.assertEqual(fresh.readline(), b"new\n")
                        with request("other.example.org", "/") as fresh:
                            self.assertEqual(fresh.readline(), b"old\n")
                        self.assertEqual(self.apply(self.ask("rollback", revision=1))["status"], "succeeded")
                        self.assertEqual(self.path.read_bytes(), source)
                        with request(HOSTS[0], "/") as fresh:
                            self.assertEqual(fresh.readline(), b"old\n")
                        self.assertEqual(int(policy.pid.read_text()), master)
                        # Direct origin probes still pass, but Nginx requests
                        # through the candidate fail. The writer must revert.
                        next_origin.reject_proxy = True
                        refused = self.ask("preview", intent="upsert", resources=[self.intended(new)])
                        self.assertEqual(self.apply(refused)["status"], "failed")
                        self.assertEqual(self.path.read_bytes(), source)
                        self.assertEqual(int(policy.pid.read_text()), master)
                        with request(HOSTS[1], "/") as fresh:
                            self.assertEqual(fresh.readline(), b"old\n")
                        # A buffered frame sent before the switch cannot satisfy this.
                        previous.phase = "-restored"
                        for held in (stream, other):
                            line = held.readline()
                            while line == b"old\n":
                                line = held.readline()
                            self.assertEqual(line, b"old-restored\n")
                finally:
                    if master > 1 and os.path.samefile(f"/proc/{master}/exe", policy.binary):
                        os.kill(master, signal.SIGQUIT)
                        for _ in range(50):
                            if not policy.pid.exists():
                                break
                            time.sleep(.1)
                        self.assertFalse(policy.pid.exists())
