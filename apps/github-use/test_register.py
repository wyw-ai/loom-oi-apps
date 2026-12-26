"""Local manifest wizard tests. Every GitHub call and every signing operation is mocked."""
from contextlib import redirect_stderr
import html
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import broker
import register


PLAN = dict(type="Organization", owner="example", repositories=["example/tool", "example/core"],
            actions=False, port=8765)
OWNER = dict(login="example", id=16, type="Organization")
PERMISSIONS = {"metadata": "read", "contents": "read"}
APP = dict(id=71, slug="loom-reader", owner=OWNER, permissions=PERMISSIONS,
           pem="-----BEGIN RSA PRIVATE KEY-----\nfake-key\n-----END RSA PRIVATE KEY-----\n",
           client_id="Iv1.local", client_secret="ignored-secret", webhook_secret="ignored-webhook")
INSTALL = dict(app_id=71, id=112, account=OWNER, suspended_at=None, permissions=PERMISSIONS,
               repository_selection="selected")
ACCESS = {"token": "test-installation-token", "permissions": {"metadata": "read"}}
INVENTORY = {"total_count": 2, "repositories": [{"full_name": repo} for repo in PLAN["repositories"]]}
CODE = "temporary-code-example"


class WizardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.upstream = self.enterContext(patch("register.https", side_effect=AssertionError("unexpected call")))
        self.sign = self.enterContext(patch("register.app_jwt", return_value="test-signed-jwt"))
        self.w = self.enterContext(register.Wizard(self.out, PLAN))
        thread = threading.Thread(target=self.w.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(self.w.shutdown)

    def request(self, path, *, body=None, headers=None, cookie=True):
        h = {} if headers is None else dict(headers)
        if cookie:
            h.setdefault("Cookie", self.w.cookie)
        if body is not None:
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
            h.setdefault("Origin", self.w.origin)
        conn = HTTPConnection("127.0.0.1", self.w.server_port, timeout=3)
        try:
            conn.request("GET" if body is None else "POST", path, body, h)
            with conn.getresponse() as reply:
                self.assertEqual(reply.getheader("Cache-Control"), "no-store")
                self.assertEqual(reply.getheader("X-Frame-Options"), "DENY")
                text = reply.read().decode()
                for sensitive in ("fake-key", "ignored-secret", "ignored-webhook", "test-signed-jwt",
                                  "test-installation-token", CODE):
                    self.assertNotIn(sensitive, text + str(reply.headers))
                return reply.status, reply.headers, text
        finally:
            conn.close()

    def launch(self):
        status, headers, body = self.request("/", cookie=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], self.w.prefix)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", headers["Set-Cookie"])
        status, _, text = self.request(self.w.prefix)
        self.assertEqual(status, 200)
        return text

    def convert(self):
        self.launch()
        self.upstream.side_effect = [APP]
        path = self.w.prefix + "callback?code=" + CODE + "&state=" + self.w.state
        status, headers, body = self.request(path)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], self.w.prefix)
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.upstream.assert_called_once_with("api.github.com", f"/app-manifests/{CODE}/conversions", post={})
        self.assertEqual(self.request(path)[0], 403)
        self.assertIn("https://github.com/apps/loom-reader/installations/new", self.request(self.w.prefix)[2])

    def verify(self, **kwargs):
        return self.request(self.w.prefix + "verify", body="csrf=" + self.w.csrf, **kwargs)

    def test_manifest_and_personal_flow(self):
        page = self.launch()
        self.assertIn("https://github.com/organizations/example/settings/apps/new?state=", page)
        manifest = json.loads(html.unescape(re.search(r'name="manifest" value="([^"]+)"', page)[1]))
        self.assertEqual(manifest["redirect_url"], self.w.origin + self.w.prefix + "callback")
        self.assertEqual(manifest["default_permissions"], {"contents": "read"})
        self.assertFalse(manifest["public"] or manifest["request_oauth_on_install"])
        self.assertNotIn("setup_url", manifest)
        self.assertNotIn("callback_urls", manifest)
        user = dict(PLAN, type="User", actions=True)
        personal = register.form(user, self.w.origin + "/callback", "unique")
        self.assertIn("https://github.com/settings/apps/new?state=unique", personal)
        self.assertIn('"actions": "read"', html.unescape(personal))
        self.assertNotIn("write", personal)
        self.upstream.assert_not_called()

    def test_end_to_end_broker_and_service_config(self):
        logs = io.StringIO()
        with redirect_stderr(logs):
            self.convert()
            self.upstream.side_effect = [INSTALL, ACCESS, INVENTORY]
            status, _, body = self.verify()
            self.assertEqual(status, 200)
            self.assertIn("已核对安装", body)
            self.assertTrue(self.w.done)
            self.assertEqual(self.verify()[0], 403)
        self.assertEqual(logs.getvalue(), "")
        self.assertEqual(self.upstream.call_args_list[-2].kwargs["post"],
                         {"permissions": {"metadata": "read"}, "repositories": ["tool", "core"]})
        self.assertEqual(self.upstream.call_args_list[-1].kwargs["token"], ACCESS["token"])
        cfg = json.loads((self.out / "broker.json").read_bytes())
        installed = cfg["principals"][0]
        self.assertEqual(installed["installation_id"], 112)
        self.assertNotIn("artifact", installed["actions"])
        self.assertEqual((self.out / "app.pem").read_text(), APP["pem"])
        key = (self.out / "site-release.key").read_text().strip()
        bound = json.loads((self.out / "bindings.json").read_bytes())
        self.assertEqual(bound["services"]["site-release"]["key_file"], installed["key_file"])
        self.assertEqual(bound["base_url"], "http://127.0.0.1:8765")
        client = broker.Broker(self.out / "broker.json")
        self.assertEqual(client.call("Bearer " + key, "status", {})["mode"], "installation")
        for file in self.out.iterdir():
            if os.name != "nt":
                self.assertEqual(file.stat().st_mode & 0o077, 0)
            text = file.read_text()
            for sensitive in ("ignored-secret", "ignored-webhook", "test-installation-token", CODE):
                self.assertNotIn(sensitive, text)
            if file.suffix == ".json":
                self.assertNotIn(key, text)
                self.assertNotIn("fake-key", text)

    def test_cross_site_and_callback_state(self):
        self.assertEqual(self.request("/", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request("/", headers={"Host": "not-local.invalid"})[0], 403)
        self.launch()
        route = self.w.prefix + "callback?code=" + CODE + "&state="
        self.assertEqual(self.request(route + self.w.state, cookie=False)[0], 403)
        self.assertEqual(self.request(route + "invalid")[0], 403)
        self.assertEqual(self.request(route + self.w.state + "&code=duplicate")[0], 403)
        self.assertEqual(self.request(self.w.prefix + "verify?installation_id=3")[0], 403)
        self.assertEqual(self.verify()[0], 403)
        self.w.deadline = time.monotonic() - 1
        self.assertEqual(self.request(route + self.w.state)[0], 403)
        self.upstream.assert_not_called()

    def test_form_and_resumed_installation(self):
        self.convert()
        self.assertEqual(self.verify(headers={"Origin": "https://foreign.invalid"})[0], 403)
        self.assertEqual(self.verify(cookie=False)[0], 403)
        self.assertEqual(self.request(self.w.prefix + "verify", body="csrf=bogus")[0], 403)
        saved = json.loads((self.out / "registration.json").read_text())
        with register.Wizard(self.out, saved) as resumed:
            self.assertIsNone(resumed.state)
            self.assertNotEqual(resumed.csrf, self.w.csrf)
            self.assertIn(b"/installations/new", resumed.render())
        self.assertEqual(self.upstream.call_count, 1)

    def test_org_wide_installation_only_enables_requested_repositories(self):
        self.convert()
        self.upstream.side_effect = [dict(INSTALL,repository_selection="all"), ACCESS, INVENTORY]
        self.assertIn("已核对安装",self.verify()[2])
        self.assertEqual(self.upstream.call_args_list[-2].kwargs["post"]["repositories"], ["tool","core"])
        cfg = json.loads((self.out / "broker.json").read_bytes())
        self.assertEqual(cfg["principals"][0]["repositories"], PLAN["repositories"])

    def test_reject_overbroad_or_different_installation_then_retry(self):
        self.convert()
        for replies in (
                [dict(INSTALL, app_id=5)], [dict(INSTALL, account=dict(OWNER, id=999))],
                [dict(INSTALL, account=dict(OWNER, login="other"))],
                [dict(INSTALL, permissions={"contents": "write"})],
                [dict(INSTALL, permissions=dict(PERMISSIONS, actions="read"))],
                [dict(INSTALL, repository_selection="unknown")], [dict(INSTALL, suspended_at="now")],
                [INSTALL, dict(ACCESS, permissions=PERMISSIONS)],
                [INSTALL, ACCESS, dict(INVENTORY, total_count=3)],
                [INSTALL, ACCESS, dict(INVENTORY, repositories=[{"full_name": "other/project"}])]):
            self.upstream.side_effect = replies
            self.verify()
            self.assertFalse(self.w.done)
            self.assertFalse((self.out / "site-release.key").exists())
            self.assertFalse((self.out / "broker.json").exists())
        self.upstream.side_effect = [INSTALL, ACCESS, INVENTORY]
        self.verify()
        self.assertTrue(self.w.done)

    def test_bad_owner_or_permissions_never_save_secrets(self):
        for upstream in (dict(APP, owner=dict(OWNER, type="User")), dict(APP, permissions={"contents": "write"})):
            self.upstream.side_effect = [upstream]
            with self.assertRaises(register.Failure):
                register.convert(self.out, PLAN, CODE)
            self.assertFalse(list(self.out.iterdir()))

    def test_actions_opt_in_and_no_overwrite(self):
        permissions = dict(PERMISSIONS, actions="read")
        self.upstream.side_effect = [dict(APP, permissions=permissions),
                                     dict(INSTALL, permissions=permissions), ACCESS, INVENTORY]
        plan = register.convert(self.out, dict(PLAN, actions=True), CODE)
        register.activate(self.out, plan)
        cfg = json.loads((self.out / "broker.json").read_bytes())
        self.assertIn("artifact", cfg["principals"][0]["actions"])
        with self.assertRaises(FileExistsError):
            register.private_file(self.out / "app.pem", "do not replace")
        self.assertEqual((self.out / "app.pem").read_text(), APP["pem"])

    def test_invalid_settings(self):
        for p in (dict(PLAN, repositories=["other/one"]), dict(PLAN, owner="https://example.org"),
                  dict(PLAN, repositories=["example/tool", "example/Tool"]),
                  dict(PLAN, repositories=["example/*"]), dict(PLAN, port=0)):
            with self.assertRaises(register.Failure):
                register.validate(p)


if __name__ == "__main__":
    unittest.main()
