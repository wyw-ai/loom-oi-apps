"""Offline tests for DevOps' process contract and the shared GitHub App handoff."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import github_read as gh
import managed
from test_web_manifest import APP, CODE, ORIGIN, OWNER, SESSION
import web_manifest


def query(result):
    return {k: v[0] for k, v in parse_qs(urlsplit(result["url"]).query).items()}


def auth(info, role):
    return "Bearer " + gh.read_key(info[role + "_key_file"])


class ManagedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve() / "site"

    def launch(self, origin):
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "PROGRAMFILES", "PATH", "LANG"}}
        child = subprocess.Popen([sys.executable, "-B", "-S", managed.__file__,
                                  "--state", self.state, "--origin", origin],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env)
        self.addCleanup(self.stop, child)
        return child

    def stop(self, child):
        if child.stdin.closed:
            return
        child.stdin.close()
        try:
            code = child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            raise
        finally:
            with child.stdout, child.stderr:
                out, err = child.stdout.read(), child.stderr.read()
        self.assertEqual((code, out, err), (0, b"", b""))

    def post(self, info, action, data, role="control"):
        url = urlsplit(info["base_url"])
        self.assertEqual((url.scheme, url.hostname), ("http", "127.0.0.1"))
        conn = HTTPConnection(url.hostname, url.port, timeout=5)
        try:
            conn.request("POST", "/v1/" + action, json.dumps(data),
                         {"Content-Type": "application/json", "Authorization": auth(info, role)})
            with conn.getresponse() as reply:
                return reply.status, json.loads(reply.read())
        finally:
            conn.close()

    def test_concurrent_first_start_and_parent_eof(self):
        origin = "http://localhost:9080"
        first, second = self.launch(origin), self.launch(origin)
        one, two = [json.loads(child.stdout.readline()) for child in (first, second)]
        self.assertNotEqual(one["base_url"], two["base_url"])
        self.assertEqual(set(one), {"base_url", "control_key_file", "read_key_file"})
        for role in ("control", "read"):
            path = one[role + "_key_file"]
            self.assertEqual(path, str(self.state / "manager" / (role + ".key")))
            self.assertEqual(path, two[role + "_key_file"])
            self.assertNotIn(auth(one, role)[7:], json.dumps(one))
            if os.name != "nt":
                self.assertFalse(Path(path).stat().st_mode & 0o077)
        self.assertNotEqual(auth(one, "control"), auth(one, "read"))
        status = self.post(one, "app_status", {})
        self.assertEqual(status, (200, dict(registration_required=True, connected=False, repositories=[])))
        self.assertEqual(self.post(two, "app_status", {}, "read")[0], 403)
        self.assertEqual(self.post(one, "status", {}, "read"), (200, dict(authenticated=False, mode="anonymous")))
        code, start = self.post(one, "app_start", dict(session=SESSION))
        self.assertEqual(code, 200)
        self.assertEqual(start["manifest"]["redirect_url"], origin + "/github/callback")
        self.stop(first)
        self.assertEqual(self.post(two, "app_status", {}), status)
        self.assertEqual(self.post(two, "app_finish", dict(state=query(start)["state"], code=CODE,
                                                         session="e" * 64))[0], 410)

    def test_reject_invalid_state_and_preserve_existing_keys(self):
        with self.assertRaises(gh.Failure):
            managed.manager_keys(Path("relative"))
        if os.name != "nt":
            self.state.mkdir()
            self.state.chmod(0o755)
            with self.assertRaises(gh.Failure):
                managed.manager_keys(self.state)
            self.state.chmod(0o700)
        keys = managed.manager_keys(self.state)
        original = auth(keys, "read")
        Path(keys["control_key_file"]).unlink()
        with self.assertRaises(FileNotFoundError):
            managed.manager_keys(self.state)
        self.assertEqual(auth(keys, "read"), original)

    def test_registration_install_oauth_and_restart(self):
        a, b = (managed.ManagedBroker(self.state, ORIGIN) for _ in range(2))
        control, reader = auth(a.keys, "control"), auth(b.keys, "read")
        start = a.call(control, "app_start", dict(session=SESSION, organization=OWNER["login"]))
        pem = subprocess.run([a.openssl, "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
                             capture_output=True, timeout=20, check=True).stdout
        app = dict(APP, pem=pem.decode(), html_url="https://github.com/apps/loom-test")
        del app["slug"]
        with patch.object(web_manifest, "https", return_value=app):
            install = b.call(control, "app_finish", dict(state=query(start)["state"], session=SESSION, code=CODE))
        self.assertEqual(urlsplit(install["url"]).path, "/apps/loom-test/installations/new")
        registration = json.loads((self.state / "registration/registration.json").read_bytes())
        self.assertEqual(registration["callback"], ORIGIN + "/github/callback")
        oauth = query(a.call(control, "app_finish", dict(state=query(install)["state"], session=SESSION,
                                                       setup_action="install", installation_id=81)))
        self.assertEqual(oauth["redirect_uri"], registration["callback"])
        self.assertEqual(oauth["code_challenge_method"], "S256")
        item = dict(id=81, account=OWNER, app_id=APP["id"], app_slug="loom-test", permissions=APP["permissions"],
                    repository_selection="selected", suspended_at=None)
        repo = dict(id=17, full_name="example/Project", default_branch="trunk")

        def api(host, path, *, token="", post=None):
            if host == "github.com":
                self.assertEqual(path, "/login/oauth/access_token")
                challenge = urlsafe_b64encode(sha256(post["code_verifier"].encode()).digest()).rstrip(b"=")
                self.assertEqual(challenge.decode(), oauth["code_challenge"])
                self.assertEqual(post["client_secret"], APP["client_secret"])
                return dict(access_token="temporary-user-token", token_type="bearer")
            self.assertEqual(host, "api.github.com")
            if path.startswith("/user/"):
                self.assertEqual(token, "temporary-user-token")
                if path.startswith("/user/installations?"):
                    return dict(total_count=1, installations=[item])
                self.assertTrue(path.startswith("/user/installations/81/repositories?"))
            elif path.startswith("/app/"):
                self.verify_jwt(a.openssl, pem, token)
                if path == "/app/installations/81":
                    return item
                self.assertEqual(path, "/app/installations/81/access_tokens")
                self.assertEqual(post, dict(permissions={"metadata": "read"}))
                return dict(token="temporary-installation-token", **post)
            else:
                self.assertTrue(path.startswith("/installation/repositories?"))
                self.assertEqual(token, "temporary-installation-token")
            return dict(total_count=1, repositories=[repo])

        with patch.object(gh, "https", side_effect=api):
            result = b.call(control, "app_finish", dict(session=SESSION, state=oauth["state"], code="oauth-code"))
            self.assertEqual(result["repositories"], [dict(full_name="example/Project", default_branch="trunk")])
            restarted = managed.ManagedBroker(self.state, ORIGIN)
            self.assertEqual(restarted.call(control, "app_status", {}), result)
            self.assertTrue(a.call(reader, "status", {})["authenticated"])
            self.assertFalse(a.call(control, "app_disconnect", {})["connected"])
            self.assertFalse(b.call(reader, "status", {})["authenticated"])
        with self.assertRaises(gh.Failure):
            managed.ManagedBroker(self.state, "https://other.example.org").config()

    def verify_jwt(self, openssl, pem, token):
        header, claims, signature = token.split(".")
        self.assertEqual(json.loads(urlsafe_b64decode(header + "=="))["alg"], "RS256")
        payload = json.loads(urlsafe_b64decode(claims + "=="))
        self.assertEqual(payload["iss"], str(APP["id"]))
        self.assertLess(payload["iat"], time.time())
        self.assertTrue(time.time() < payload["exp"] < time.time() + 600)
        public = self.state / "test-public.pem"
        subprocess.run([openssl, "pkey", "-pubout", "-out", public], input=pem, check=True, timeout=10)
        sig = self.state / "test.sig"
        sig.write_bytes(urlsafe_b64decode(signature + "=="))
        subprocess.run([openssl, "dgst", "-sha256", "-verify", public, "-signature", sig],
                       input=(header + "." + claims).encode(), capture_output=True, timeout=10, check=True)


if __name__ == "__main__":
    unittest.main()
