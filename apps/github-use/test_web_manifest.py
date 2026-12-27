"""Offline registration through two broker instances sharing the same private directory."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import broker
import github_read as gh
import web_manifest as wm


ORIGIN = "https://devops.example.org"
CALLBACK = ORIGIN + "/github/callback"
SESSION = "f" * 64
CODE = "temporary-code-only"
OWNER = dict(login="example", type="Organization", id=9)
APP = dict(id=6, slug="loom-test", owner=OWNER, permissions=dict(contents="read", metadata="read"),
           client_id="Iv1.test", client_secret="fake-secret-" * 3, webhook_secret="discard-me",
           pem="-----BEGIN RSA PRIVATE KEY-----\nnot-a-real-key\n-----END RSA PRIVATE KEY-----")


class ManifestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = wm.setup(self.tmp / "site", ORIGIN)
        self.cfg = self.root / "broker.json"
        self.control = "Bearer " + gh.read_key(str(self.root / "manager/control.key"))
        self.reader = "Bearer " + gh.read_key(str(self.root / "manager/read.key"))
        self.exchange = self.enterContext(patch.object(wm, "https", return_value=APP))
        self.network = self.enterContext(patch.object(gh, "https", side_effect=AssertionError("unexpected network")))

    def rpc(self, action, body=None, *, auth=None):
        return broker.Broker(self.cfg).call(auth or self.control, action, body or {})

    def start(self, org="example"):
        args = {"session": SESSION}
        if org:
            args["organization"] = org
        result = self.rpc("app_start", args)
        url = urlsplit(result["url"])
        self.assertEqual(url.scheme, "https")
        self.assertEqual(url.netloc, "github.com")
        self.assertEqual(url.path, (f"/organizations/{org}" if org else "") + "/settings/apps/new")
        self.assertEqual(result["manifest"]["default_permissions"], {"contents": "read"})
        self.assertEqual(result["manifest"]["hook_attributes"], dict(url=ORIGIN + "/github/webhook", active=False))
        self.assertFalse(result["manifest"]["public"])
        self.assertFalse(result["manifest"]["request_oauth_on_install"])
        self.assertEqual(result["manifest"]["redirect_url"], CALLBACK)
        self.assertEqual(result["manifest"]["setup_url"], CALLBACK)
        self.assertEqual(result["manifest"]["callback_urls"], [CALLBACK])
        self.assertNotIn("secret", json.dumps(result))
        state, = parse_qs(url.query)["state"]
        return dict(session=SESSION, code=CODE, state=state)

    def test_bootstrap_managed_mount(self):
        bindings = json.loads((self.root / "manager/bindings.json").read_bytes())
        self.assertEqual(bindings["web_app"]["admins"], ["admin"])
        self.assertEqual(bindings["web_app"]["readers"], [])
        self.assertEqual(bindings["base_url"], "http://127.0.0.1:8765")
        self.assertNotEqual(self.control, self.reader)
        self.assertTrue(self.rpc("app_status")["registration_required"])
        self.assertFalse(self.rpc("status", auth=self.reader)["authenticated"])
        self.assertFalse(self.rpc("app_access", {"repository": "example/tool"}, auth=self.reader)["allowed"])
        with self.assertRaises(gh.Failure):
            self.rpc("app_start", dict(session=SESSION), auth=self.reader)
        with self.assertRaises(gh.Failure):
            self.rpc("resolve", {"repository": "example/tool"}, auth=self.reader)
        with self.assertRaises(FileExistsError):
            wm.setup(self.root, ORIGIN)
        folder = wm.setup(self.tmp / "remote", ORIGIN, admins=["boss"], readers=["operator"], port=8156,
                          manager_dir="/run/github", base_url="https://broker.example.org")
        remote = json.loads((folder / "manager/bindings.json").read_bytes())
        self.assertEqual(remote["web_app"], dict(origin=ORIGIN, control_key_file="/run/github/control.key",
                                                service="site-release", admins=["boss"], readers=["operator"]))
        self.assertEqual(remote["services"]["site-release"]["key_file"], "/run/github/read.key")
        self.assertEqual(remote["base_url"], "https://broker.example.org")
        self.assertEqual(json.loads((folder / "broker.json").read_bytes())["port"], 8156)

    def test_registration_is_durable_and_immediately_starts_installation(self):
        before = self.cfg.read_bytes()
        ticket = self.start()
        result = self.rpc("app_finish", ticket)
        self.assertRegex(result["url"], r"^https://github.com/apps/loom-test/installations/new\?state=[\w-]{43}$")
        self.exchange.assert_called_once_with("api.github.com", f"/app-manifests/{CODE}/conversions", post={})
        self.assertEqual(self.cfg.read_bytes(), before)
        config = broker.Broker(self.cfg).config()
        self.assertEqual(config["app_id"], 6)
        self.assertEqual(config["web_app"]["owner_id"], 9)
        self.assertEqual(gh.read_key(config["web_app"]["client_secret_file"]), APP["client_secret"])
        self.assertEqual(Path(config["private_key_file"]).read_text(), APP["pem"])
        status = self.rpc("app_status")
        self.assertEqual(status, dict(connected=False, slug="loom-test", repositories=[]))
        for value in [APP["pem"], APP["client_secret"], APP["webhook_secret"], CODE, self.control, self.reader]:
            self.assertNotIn(value, json.dumps([result, config, status]))
        if os.name != "nt":
            for f in [self.root, *self.root.iterdir(), *self.root.glob("manager/*"),
                      self.root / "state/registration", *self.root.glob("state/registration/*")]:
                self.assertEqual(f.stat().st_mode & 0o077, 0, str(f))
        with self.assertRaises(gh.Failure):
            self.rpc("app_finish", ticket)
        self.exchange.assert_called_once()

    def test_personal_owner_and_least_privilege(self):
        self.exchange.return_value = dict(APP, owner=dict(OWNER, type="User"))
        with self.assertRaises(gh.Failure):
            self.rpc("app_finish", self.start())
        self.rpc("app_finish", self.start(None))
        self.assertEqual(self.rpc("app_status")["slug"], "loom-test")

    def test_mismatch_and_failed_or_replayed_callback(self):
        ticket = self.start()
        for changes in [dict(session="b"*64), dict(code="../bad"), dict(state="z"*43),
                        dict(installation_id=1), dict(owner="other")]:
            with self.assertRaises(gh.Failure):
                self.rpc("app_finish", dict(ticket, **changes))
        with patch.object(wm.time, "time", return_value=100000000000), self.assertRaises(gh.Failure):
            self.rpc("app_finish", ticket)
        self.exchange.assert_not_called()
        for app in [dict(APP, owner=dict(OWNER, login="other")), dict(APP, permissions={"contents": "write"}),
                    dict(APP, permissions=dict(contents="read", actions="read")), dict(APP, public=True),
                    dict(APP, slug="bad/slug"), dict(APP, owner=dict(OWNER, id=-1)),
                    dict(APP, slug=None, html_url="https://example.org/apps/bad"),
                    dict(APP, slug=None, html_url="https://github.com/apps/bad?path=1")]:
            ticket = self.start()
            self.exchange.return_value = app
            count = self.exchange.call_count
            for _ in range(2):
                with self.assertRaises(gh.Failure):
                    self.rpc("app_finish", ticket)
            self.assertEqual(self.exchange.call_count, count + 1)
            self.assertFalse((self.root / "state/registration").exists())

    def test_concurrent_creation_does_not_overwrite(self):
        inflight = threading.Event()
        unblock = threading.Event()

        def exchange(*args, **kwargs):
            inflight.set()
            self.assertTrue(unblock.wait(3))
            return APP

        one, two = self.start(), self.start("other")
        self.exchange.side_effect = exchange
        with ThreadPoolExecutor(1) as workers:
            first = workers.submit(self.rpc, "app_finish", one)
            self.assertTrue(inflight.wait(3))
            try:
                with self.assertRaises(gh.Failure):
                    self.rpc("app_finish", two)
            finally:
                unblock.set()
            first.result()
        self.assertEqual(self.exchange.call_count, 1)
        self.assertEqual(broker.Broker(self.cfg).config()["web_app"]["owner_id"], 9)

    def test_invalid_origin_or_organization(self):
        self.assertEqual(wm._origin("https://DEVOPS.example.org:443/"), ORIGIN)
        self.assertEqual(wm._origin("http://[::1]:8765"), "http://[::1]:8765")
        self.assertEqual(wm._origin("http://localhost:8765"), "http://localhost:8765")
        with self.assertRaises(gh.Failure):
            wm.setup(self.tmp / "untrusted", ORIGIN, base_url="http://localhost:8765")
        for origin in ("http://devops.example.org", "https://host/foreign", "https://name@host",
                       "https://devops.example.org?q=1", "https://host#x", "https://@host", "https://host:0"):
            with self.assertRaises((ValueError, gh.Failure)):
                wm.setup(self.tmp / "untrusted", origin)
        for org in ("-bad", "not--ok", "../name", "bad?name", "owner/sub", "org#frag"):
            with self.assertRaises(gh.Failure):
                self.start(org)
        self.exchange.assert_not_called()


if __name__ == "__main__":
    unittest.main()
