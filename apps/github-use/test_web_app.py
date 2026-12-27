"""Browser handoff and service reads through the broker. All GitHub responses are synthetic."""
from base64 import urlsafe_b64encode
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import broker
import github_read as gh
from test_github_use import Fixture, KEYS, SHA, zipped

CONTROL, READ = 3, 4
SESSION = "a" * 64
ORIGIN = "https://devops.example.org"
PERMS = {"metadata": "read", "contents": "read"}
INSTALL = dict(id=81, app_id=42, app_slug="loom-test", suspended_at=None, repository_selection="selected",
               permissions=PERMS, account=dict(type="Organization", login="Org", id=17))
REPO = dict(id=71, full_name="Org/Demo", private=True, default_branch="trunk")
OTHER = dict(REPO, id=72, full_name="Org/Other")
QUERY = {"repository": "org/demo"}


class WebApp(Fixture):
    def setUp(self):
        super().setUp()
        self.web = dict(origin=ORIGIN, slug="loom-test", state_dir=str(self.home / "private"),
                        control_key_file=str(self.home / "3.key"), read_key_file=str(self.home / "4.key"),
                        client_secret_file=str(self.home / "5.key"))
        self.config.update(web_app=self.web, principals=[])
        self.write()
        self.installs = [INSTALL]
        self.install = INSTALL
        self.user_repos = [REPO]
        self.current = [OTHER, REPO]
        self.https.side_effect = self.upstream
        mock = patch("github_read.app_jwt", return_value="signed-app")
        mock.start()
        self.addCleanup(mock.stop)
        self.challenge = None

    def upstream(self, host, path, *, token="", post=None, download=False):
        if host == "github.com":
            self.assertEqual(path, "/login/oauth/access_token")
            self.assertEqual(post["redirect_uri"], ORIGIN + "/github/callback")
            self.assertEqual(post["client_secret"], KEYS[5])
            self.assertEqual(post["client_id"], self.config["client_id"])
            self.assertEqual(post["code"], "user-code")
            key = hashlib.sha256(post["code_verifier"].encode()).digest()
            self.assertEqual(urlsafe_b64encode(key).rstrip(b"=").decode(), self.challenge)
            return {"access_token": "user-access", "token_type": "bearer"}
        self.assertEqual(host, gh.API_HOST)
        if path == "/user/installations?per_page=100&page=1":
            self.assertEqual(token, "user-access")
            return dict(installations=self.installs, total_count=len(self.installs))
        if path == "/app/installations/81":
            self.assertEqual(token, "signed-app")
            if self.install is None:
                raise gh.Failure("NOT_FOUND")
            return self.install
        for uri, expected, rows in [("/user/installations/81/repositories", "user-access", self.user_repos),
                                    ("/installation/repositories", "metadata-only", self.current)]:
            if path.startswith(uri + "?"):
                self.assertEqual(token, expected)
                page = int(parse_qs(urlsplit(path).query)["page"][0])
                self.assertEqual(path, f"{uri}?per_page=100&page={page}")
                return dict(repositories=rows[(page - 1)*100:page*100], total_count=len(rows))
        if path == "/app/installations/81/access_tokens":
            self.assertEqual(token, "signed-app")
            if post == {"permissions": {"metadata": "read"}}:
                return dict(token="metadata-only", permissions={"metadata": "read"})
            self.assertEqual(post, {"permissions": PERMS, "repository_ids": [REPO["id"]]})
            if REPO not in self.current:
                raise gh.Failure("ACCESS_DENIED")
            return dict(token="scoped-token")
        self.assertEqual(token, "scoped-token")
        if path == "/repos/org/demo":
            return REPO
        if path == "/repos/org/demo/commits/trunk":
            return {"sha": SHA}
        if path == "/repos/org/demo/zipball/" + SHA:
            self.assertTrue(download)
            return zipped()
        self.fail("Unexpected GitHub request")

    def control(self, action, **args):
        return self.call("app_" + action, args, CONTROL)

    def callback(self, existing=False, iid=81):
        start = self.control("start", session=SESSION, existing=existing)
        if not existing:
            url = urlsplit(start["url"])
            self.assertEqual((url.scheme, url.netloc, url.path),
                             ("https", "github.com", "/apps/loom-test/installations/new"))
            setup = dict(state=parse_qs(url.query)["state"][0], session=SESSION,
                         setup_action="install", installation_id=iid)
            start = self.control("finish", **setup)
            with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
                self.control("finish", **setup)
        url = urlsplit(start["url"])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "github.com", "/login/oauth/authorize"))
        args = parse_qs(url.query)
        self.assertEqual(args["code_challenge_method"], ["S256"])
        self.challenge = args["code_challenge"][0]
        return dict(session=SESSION, state=args["state"][0], code="user-code")

    def connect(self):
        return self.control("finish", **self.callback())

    def test_two_managers_and_service_read(self):
        self.assertFalse(self.control("status")["connected"])
        self.assertEqual(self.call("status", key=READ), {"mode": "anonymous", "authenticated": False})
        callback = self.callback()
        self.broker = broker.Broker(self.path)
        port = self.server()
        status, _, body = self.post(port, "app_finish", callback, key=CONTROL)
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result, dict(connected=True, slug="loom-test", owner="Org", installation_id=81,
                                      repositories=[dict(full_name="Org/Demo", default_branch="trunk")]))
        self.assertEqual(self.post(port, "app_finish", callback, key=CONTROL)[0], 410)
        self.assertEqual(self.control("status"), result)
        self.https.reset_mock()
        self.assertEqual(self.call("status", key=READ), {"mode": "installation", "authenticated": True})
        self.assertTrue(self.call("app_access", QUERY, READ)["allowed"])
        self.assertFalse(self.call("app_access", dict(repository="Org/Other"), READ)["allowed"])
        self.assertEqual(self.post(port, "resolve", {"repository": "Org/Other"}, key=READ)[0], 403)
        self.https.assert_not_called()
        status, _, body = self.post(port, "resolve", dict(QUERY, ref="trunk"), key=READ)
        self.assertEqual((status, json.loads(body)["commit"]), (200, SHA))
        self.assertEqual(self.post(port, "archive", dict(QUERY, commit=SHA), key=READ)[2], zipped())
        state = Path(self.web["state_dir"], "installation.sqlite3").read_bytes()
        for token in [b"user-code", b"user-access", b"scoped-token", KEYS[5].encode(), callback["state"].encode()]:
            self.assertNotIn(token, state)

    def test_wrong_session_expiry_and_forged_installation(self):
        start = self.control("start", session=SESSION)
        state = parse_qs(urlsplit(start["url"]).query)["state"][0]
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.control("finish", session="b"*64, state=state, installation_id=81)
        with patch("web_app.time.time", return_value=10**11):
            with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
                self.control("finish", session=SESSION, state=state, installation_id=81)
        self.https.assert_not_called()
        callback = self.callback(iid=82)
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.control("finish", **callback)
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.control("finish", **callback)
        self.assertFalse(self.control("status")["connected"])

    def test_existing_install_and_authorization_limits(self):
        self.installs = [INSTALL, dict(INSTALL, id=82)]
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.control("finish", **self.callback(existing=True))
        self.installs = [INSTALL]
        self.assertTrue(self.control("finish", **self.callback(existing=True))["connected"])
        for override in (dict(app_id=17), dict(account=dict(INSTALL["account"], id=18)),
                         dict(suspended_at="now"), dict(permissions=dict(PERMS, contents="write"))):
            self.install = dict(INSTALL, **override)
            with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
                self.connect()
        self.install = INSTALL
        self.web["owner_id"] = 99
        self.write()
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.connect()

    def test_pagination_intersection_and_revocation(self):
        self.current = [dict(REPO, id=1000+i, full_name=f"Org/P{i}") for i in range(101)] + [REPO]
        self.user_repos = [OTHER] + self.current
        self.assertEqual(len(self.connect()["repositories"]), 102)
        self.current = [OTHER, REPO]
        self.assertEqual(len(self.control("status")["repositories"]), 1)
        self.current = [dict(REPO, id=99)]
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.call("resolve", QUERY, READ)
        self.assertFalse(self.control("status")["connected"])
        self.assertFalse(self.call("app_access", QUERY, READ)["allowed"])
        self.current = [REPO]
        self.connect()
        self.install = None
        self.assertFalse(self.control("status")["connected"])
        self.assertFalse(self.call("status", key=READ)["authenticated"])

    def test_keys_are_disjoint(self):
        for key, action in [(READ, "app_start"), (READ, "app_status"), (READ, "login"), (READ, "search"),
                            (CONTROL, "resolve"), (CONTROL, "status"), (0, "app_status")]:
            with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
                self.call(action, key=key)
        self.web["read_key_file"] = self.web["control_key_file"]
        self.write()
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.control("status")
        self.config["principals"] = [self.personal]
        self.web["control_key_file"] = self.personal["reader_key_file"]
        self.write()
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.call("app_status", key=1)
        self.https.assert_not_called()

    def test_disconnect_wins_during_authorization_or_read(self):
        self.connect()
        callback = self.callback()
        def disconnect(host, path, **args):
            if path == "/login/oauth/access_token" or path == "/repos/org/demo":
                self.control("disconnect")
            return self.upstream(host, path, **args)
        self.https.side_effect = disconnect
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.control("finish", **callback)
        self.assertFalse(self.control("status")["connected"])
        self.https.side_effect = self.upstream
        self.connect()
        self.https.side_effect = disconnect
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.call("resolve", dict(QUERY, ref="trunk"), READ)
        self.assertFalse(self.control("status")["connected"])

    def test_control_key_revoked_before_binding(self):
        def during_oauth(host, path, **args):
            if path == "/login/oauth/access_token":
                Path(self.web["control_key_file"]).unlink()
            return self.upstream(host, path, **args)

        self.https.side_effect = during_oauth
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.connect()
        self.assertFalse(self.call("app_access", QUERY, READ)["allowed"])

    def test_local_routing_before_first_registration(self):
        self.config = {"web_app": {k: v for k, v in self.web.items() if k not in ("slug", "client_secret_file")},
                       "principals": []}
        self.write()
        self.assertTrue(self.control("status")["registration_required"])
        self.assertFalse(self.call("status", key=READ)["authenticated"])
        self.assertFalse(self.call("app_access", QUERY, READ)["allowed"])
        self.https.assert_not_called()


if __name__ == "__main__":
    unittest.main()
