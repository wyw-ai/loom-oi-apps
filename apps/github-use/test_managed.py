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
from test_github_use import SHA, zipped
from test_web_manifest import APP, CODE, ORIGIN, OWNER, SESSION
import web_app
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
        self.assertEqual(status, (200, dict(authorizations=[])))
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
        row, = a.call(control, "app_status", {})["authorizations"]
        self.assertFalse(row["connected"])
        registration = json.loads((self.state / "apps" / row["id"] / "registration/registration.json").read_bytes())
        self.assertEqual(registration["callback"], ORIGIN + "/github/callback")
        oauth = query(a.call(control, "app_finish", dict(state=query(install)["state"], session=SESSION,
                                                       setup_action="install", installation_id=81)))
        self.assertEqual(oauth["redirect_uri"], registration["callback"])
        self.assertEqual(oauth["code_challenge_method"], "S256")
        item = dict(id=81, account=OWNER, app_id=APP["id"], app_slug="loom-test", permissions=APP["permissions"],
                    repository_selection="selected", suspended_at=None)
        repo = dict(id=17, full_name="example/Project", default_branch="trunk", private=True)

        def api(host, path, *, token="", post=None, download=False):
            if host == "github.com":
                self.assertEqual(path, "/login/oauth/access_token")
                challenge = urlsafe_b64encode(sha256(post["code_verifier"].encode()).digest()).rstrip(b"=")
                self.assertEqual(challenge.decode(), oauth["code_challenge"])
                self.assertEqual(post["client_secret"], APP["client_secret"])
                return dict(access_token="temporary-user-token", token_type="bearer")
            self.assertEqual(host, "api.github.com")
            if path == "/user/installations?per_page=100&page=1":
                self.assertEqual(token, "temporary-user-token")
                return dict(total_count=1, installations=[item])
            if path in {"/app/installations/81", "/repos/example/project/installation"}:
                self.verify_jwt(a.openssl, pem, token)
                return item
            if path == "/app/installations/81/access_tokens":
                self.verify_jwt(a.openssl, pem, token)
                self.assertEqual(post, dict(permissions=APP["permissions"], repositories=["project"]))
                return dict(token="temporary-installation-token", permissions=post["permissions"], repositories=[repo])
            self.assertEqual(token, "temporary-installation-token")
            if path == "/repos/example/project":
                return repo
            self.assertEqual(path, "/repos/example/project/commits/HEAD")
            return dict(sha=SHA)

        with patch.object(gh, "https", side_effect=api) as network:
            result = b.call(control, "app_finish", dict(session=SESSION, state=oauth["state"], code="oauth-code"))
            self.assertEqual(result, dict(authorizations=[dict(row, connected=True, installation_id=81,
                                                               scope="installation")]))
            self.assertNotIn("repositories", json.dumps(result))
            network.reset_mock()
            restarted = managed.ManagedBroker(self.state, ORIGIN)
            self.assertEqual(restarted.call(control, "app_status", {}), result)
            self.assertTrue(a.call(reader, "status", {})["authenticated"])
            network.assert_not_called()
            self.assertEqual(a.call(reader, "resolve", dict(repository=repo["full_name"]))["commit"], SHA)
            self.assertEqual(a.call(control, "app_disconnect", dict(id=row["id"])), dict(authorizations=[row]))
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


class SiteTest(unittest.TestCase):
    """Each replica sees the same private state but has no in-process knowledge of the other."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve() / "site"
        self.one, self.two = (managed.ManagedBroker(self.state, ORIGIN) for _ in range(2))
        self.control = auth(self.one.keys, "control")
        self.reader = auth(self.two.keys, "read")
        self.manifest = self.enterContext(patch.object(web_manifest, "https"))
        self.network = self.enterContext(patch.object(gh, "https", side_effect=AssertionError("unexpected request")))
        self.enterContext(patch.object(gh, "app_jwt", side_effect=lambda cfg: f"jwt-{cfg['app_id']}"))

    def admin(self, name, **data):
        return self.one.call(self.control, "app_" + name, data)

    def read(self, name, repo, **data):
        return self.two.call(self.reader, name, dict(repository=repo, **data))

    def rows(self):
        return {row.get("owner", ""): row for row in self.admin("status")["authorizations"]}

    def register(self, login, n, personal=False):
        owner = dict(login=login, id=100+n, type="User" if personal else "Organization")
        app = dict(APP, id=200+n, slug=f"app-{n}", owner=owner, client_id=f"client-{n}")
        start = self.admin("start", session=SESSION, **({} if personal else dict(organization=login)))
        self.assertFalse(start["manifest"]["public"])
        self.manifest.return_value = app
        callback = dict(state=query(start)["state"], session=SESSION, code=CODE)
        install = self.two.call(self.control, "app_finish", callback)
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.admin("finish", **callback)
        self.assertEqual(urlsplit(install["url"]).path, f"/apps/app-{n}/installations/new")
        item = dict(id=300+n, account=owner, app_id=app["id"], app_slug=app["slug"],
                    permissions=APP["permissions"], repository_selection="all" if personal else "selected",
                    suspended_at=None)
        return item, install

    def authorize(self, item, install):
        callback = dict(state=query(install)["state"], session=SESSION, installation_id=item["id"])
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.admin("finish", **dict(callback, session="a"*64))
        oauth = self.admin("finish", **callback)
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.admin("finish", **callback)
        return oauth

    def confirm(self, item, oauth, visible=None):
        self.network.reset_mock()
        self.network.side_effect = [
            dict(access_token="temporary-user-token", token_type="bearer"),
            dict(total_count=1, installations=[visible or item]), item]
        callback = dict(state=query(oauth)["state"], session=SESSION, code="oauth-code")
        try:
            result = self.two.call(self.control, "app_finish", callback)
        finally:
            with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
                self.admin("finish", **callback)
        exchange, verify, app_view = self.network.call_args_list
        self.assertEqual(exchange.kwargs["post"]["client_id"], query(oauth)["client_id"])
        self.assertEqual(verify.args[1], "/user/installations?per_page=100&page=1")
        self.assertEqual(verify.kwargs["token"], "temporary-user-token")
        self.assertEqual(app_view.args[1], f"/app/installations/{item['id']}")
        self.assertEqual(app_view.kwargs["token"], f"jwt-{item['app_id']}")
        self.assertNotIn("repositories", json.dumps(result))
        self.assertEqual(result, self.admin("status"))

    def connect(self, login="Alice", n=1, personal=True):
        item, install = self.register(login, n, personal)
        self.confirm(item, self.authorize(item, install))
        return item

    def test_three_independent_flows_and_reads(self):
        owners = ("Alice", "TeamOne", "TeamTwo")
        pending = [self.register(name, n, n == 0) for n, name in enumerate(owners)]
        flows = [self.authorize(*entry) for entry in reversed(pending)]
        for (item, _), oauth in zip(pending, reversed(flows)):
            self.confirm(item, oauth)
        rows = self.rows()
        self.assertEqual(set(rows), set(owners))
        self.assertEqual(len({r["id"] for r in rows.values()}), 3)
        self.assertEqual(rows["Alice"]["kind"], "personal")
        self.assertEqual(rows["TeamOne"]["kind"], "organization")
        self.two = managed.ManagedBroker(self.state, ORIGIN)
        for n, login in enumerate(owners):
            item = pending[n][0]
            repo = f"{login}/Project"
            self.network.side_effect = [item, dict(token="scoped-token"),
                                        dict(id=99, full_name=repo, private=True, default_branch="main"), zipped()]
            self.network.reset_mock()
            self.assertEqual(self.read("archive", repo, commit=SHA).body[-40:], SHA.encode())
            check, mint, inspect, archive = self.network.call_args_list
            self.assertEqual(check.args[1], f"/repos/{login.lower()}/project/installation")
            self.assertEqual(check.kwargs["token"], f"jwt-{200+n}")
            self.assertEqual(mint.args[1], f"/app/installations/{300+n}/access_tokens")
            self.assertEqual(mint.kwargs["post"], dict(permissions=APP["permissions"], repositories=["project"]))
            self.assertEqual((inspect.kwargs["token"], archive.kwargs["token"]), ("scoped-token", "scoped-token"))
        self.admin("disconnect", id=rows["TeamOne"]["id"])
        self.assertEqual(self.read("app_access", "teamone/Project")["reason"], "disconnected")
        self.assertEqual(self.read("app_access", "Other/Project"), dict(allowed=False, reason="unmatched"))
        self.assertTrue(self.rows()["Alice"]["connected"])
        self.assertTrue(self.rows()["TeamTwo"]["connected"])
        self.network.side_effect = [pending[2][0]]
        self.assertTrue(self.read("app_access", "TEAMTWO/Project")["allowed"])
        for path in self.state.glob("apps/*/installation.sqlite3"):
            for sensitive in (b"Project", b"project", b"scoped-token", b"temporary-user-token", b"oauth-code"):
                self.assertNotIn(sensitive, path.read_bytes())

    def test_permission_changes_are_live_and_outages_do_not_remove_grants(self):
        item = self.connect("Team", 1, False)
        before = self.rows()
        self.network.side_effect = [gh.Failure("NOT_FOUND"), item, item, gh.Failure("NOT_FOUND"), item]
        repo = "team/another"
        self.assertEqual(self.read("app_access", repo)["reason"], "scope")
        self.assertTrue(self.read("app_access", repo)["allowed"])
        self.assertEqual(self.read("app_access", repo)["reason"], "scope")
        for change in (dict(id=999), dict(account=dict(item["account"], id=98)), dict(app_id=99),
                       dict(account=dict(item["account"], login="another")), dict(suspended_at="yesterday"),
                       dict(permissions=dict(contents="write"))):
            self.network.side_effect = [dict(item, **change)]
            self.assertFalse(self.read("app_access", repo)["allowed"])
            self.network.side_effect = [dict(item, **change)]
            with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
                self.read("resolve", repo)
        self.network.side_effect = [gh.Failure("NOT_FOUND"), gh.Failure("NOT_FOUND")]
        self.assertEqual(self.read("app_access", repo)["reason"], "disconnected")
        for error in ("UNAVAILABLE", "RATE_LIMITED"):
            self.network.side_effect = gh.Failure(error)
            with self.assertRaisesRegex(gh.Failure, error):
                self.read("app_access", repo)
            self.assertEqual(self.rows(), before)
        self.network.reset_mock()
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.read("artifact", repo, artifact="test", workflow="build.yml", commit=SHA)
        self.network.assert_not_called()

    def test_pending_reuse_conflicting_owners_and_invalid_input(self):
        item, original = self.register("Team", 7)
        retry = self.admin("start", session=SESSION, organization="TEAM")
        self.assertEqual(urlsplit(retry["url"]).path, urlsplit(original["url"]).path)
        self.assertNotIn("manifest", retry)
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.admin("finish", state=query(original)["state"], session=SESSION, installation_id=item["id"])
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.confirm(item, self.authorize(item, retry), visible=dict(item, id=888))
        row = self.rows()["Team"]
        self.assertFalse(row["connected"])
        oauth = self.admin("start", session=SESSION, id=row["id"], existing=True)
        self.confirm(item, oauth)
        before = self.rows()
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.admin("start", session=SESSION, organization="Team")
        for invalid in (dict(id="../bad"), dict(id=row["id"], organization="other"),
                        dict(existing=True), dict(id=row["id"], existing="yes"), dict(organization="../bad")):
            with self.assertRaisesRegex(gh.Failure, "BAD_REQUEST"):
                self.admin("start", session=SESSION, **invalid)
        for invalid in ({}, dict(id=[]), dict(id="missing"), dict(id=row["id"], owner="other")):
            with self.assertRaisesRegex(gh.Failure, "BAD_REQUEST"):
                self.admin("disconnect", **invalid)
        with self.assertRaisesRegex(gh.Failure, "BAD_REQUEST"):
            self.read("app_access", "Team/Repo", id=row["id"])
        self.assertEqual(self.rows(), before)

    def test_manifest_does_not_extend_install_and_oauth_deadline(self):
        with patch("web_manifest.time.time", return_value=1000) as now:
            start = self.admin("start", session=SESSION, organization=OWNER["login"])
            self.manifest.return_value = APP
            now.return_value = 1500
            install = self.admin("finish", session=SESSION, code=CODE, state=query(start)["state"])
            oauth = self.admin("finish", session=SESSION, installation_id=81, state=query(install)["state"])
            now.return_value = 1601
            with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
                self.admin("finish", session=SESSION, code=CODE, state=query(oauth)["state"])
        self.network.assert_not_called()
        self.assertFalse(self.rows()[OWNER["login"]]["connected"])

    def test_inconsistent_installation_views_do_not_replace_existing_binding(self):
        item = self.connect()
        before = self.rows()
        changed = dict(item, permissions=dict(item["permissions"], actions="read"))
        oauth = self.admin("start", session=SESSION, id=before["Alice"]["id"], existing=True)
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.confirm(changed, oauth, visible=item)
        self.assertEqual(self.rows(), before)

    def test_disconnect_invalidates_pending_exchange_and_inflight_download(self):
        item = self.connect()
        ident = self.rows()["Alice"]["id"]
        oauth = self.admin("start", session=SESSION, id=ident, existing=True)

        def disconnect(host, path, **args):
            if path == "/login/oauth/access_token":
                self.admin("disconnect", id=ident)
                return dict(access_token="temporary-user-token", token_type="bearer")
            if path.startswith("/user/installations?"):
                return dict(total_count=1, installations=[item])
            if path in {"/app/installations/301", "/repos/alice/project/installation"}:
                return item
            if path == "/app/installations/301/access_tokens":
                return dict(token="scoped-token")
            self.assertEqual(path, "/repos/alice/project")
            self.admin("disconnect", id=ident)
            return dict(full_name="Alice/Project", private=True, default_branch="main")

        self.network.side_effect = disconnect
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.two.call(self.control, "app_finish", dict(session=SESSION, state=query(oauth)["state"], code=CODE))
        self.assertFalse(self.rows()["Alice"]["connected"])
        self.confirm(item, self.admin("start", session=SESSION, id=ident, existing=True))
        self.network.side_effect = disconnect
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.read("inspect", "alice/project")
        self.assertFalse(self.rows()["Alice"]["connected"])

    def legacy_registration(self):
        # Reconstruct the original on-disk format, including the missing owner login and type.
        root = self.state / "registration"
        root.mkdir(mode=0o700)
        registration = dict(owner_id=9, slug=APP["slug"], app_id=APP["id"], client_id=APP["client_id"],
                            callback=ORIGIN + "/github/callback")
        web_manifest.save(root / "registration.json", registration)
        web_manifest.private_file(root / "app.pem", APP["pem"])
        web_manifest.private_file(root / "client.secret", APP["client_secret"])
        return registration

    def test_disconnected_old_registration_retains_reauthentication_path(self):
        self.legacy_registration()
        row, = self.admin("status")["authorizations"]
        self.assertEqual(row, dict(id="legacy", kind="unknown", slug=APP["slug"], connected=False))
        install = self.admin("start", session=SESSION, id=row["id"])
        self.assertEqual(urlsplit(install["url"]).path, "/apps/loom-test/installations/new")
        oauth = self.admin("start", session=SESSION, id=row["id"], existing=True)
        self.assertEqual(query(oauth)["client_id"], APP["client_id"])
        item = dict(id=81, account=dict(type="User", login="Alice", id=9), app_id=APP["id"], app_slug=APP["slug"],
                    permissions=APP["permissions"], repository_selection="all", suspended_at=None)
        self.confirm(item, oauth)
        self.assertEqual(self.rows()["Alice"]["id"], "legacy")
        self.assertEqual(self.rows()["Alice"]["kind"], "personal")
        self.manifest.assert_not_called()

    def test_distinct_personal_owners_and_duplicate_do_not_replace_keys(self):
        self.connect("Alice")
        self.connect("Bob", 2)
        rows = self.rows()
        self.assertEqual(set(rows), {"Alice", "Bob"})
        before = self.one.registrations()
        ticket = self.admin("start", session=SESSION)
        self.manifest.return_value = dict(APP, id=999, owner=dict(login="Alice", id=101, type="User"))
        with self.assertRaisesRegex(gh.Failure, "ACCESS_DENIED"):
            self.admin("finish", session=SESSION, code=CODE, state=query(ticket)["state"])
        self.assertEqual(self.one.registrations(), before)
        self.assertEqual(self.rows(), rows)

    def test_upgrade_keeps_legacy_id_and_name_limits_until_confirmed(self):
        registration = self.legacy_registration()
        original = web_app.WebApp(web_manifest.resolve(self.one.config()), lambda: None)
        old = dict(installation_id=81, owner_id=9, generation="old", actions=False, approved={"alice/old": 17})
        with original.transaction() as db:
            original.save(db, "binding", old)
            pending = original.start(db, SESSION, 81)
        self.one = managed.ManagedBroker(self.state, ORIGIN)
        self.assertEqual(self.rows()["alice"], dict(id="legacy", owner="alice", slug=APP["slug"], kind="unknown",
                                                     installation_id=81, connected=True, scope="legacy"))
        with self.assertRaisesRegex(gh.Failure, "LOGIN_EXPIRED"):
            self.admin("finish", session=SESSION, state=query(pending)["state"], code=CODE)
        denied = self.read("app_access", "Alice/New")
        self.assertEqual((denied["reason"], denied["scope"]), ("scope", "legacy"))
        self.network.assert_not_called()
        self.connect("Team", 2, False)
        item = dict(id=81, account=dict(type="User", login="Alice", id=9), app_id=APP["id"], app_slug=APP["slug"],
                    permissions=APP["permissions"], repository_selection="all", suspended_at=None)
        for rid in (17, 18):
            self.network.reset_mock()
            self.network.side_effect = [item, dict(token="scoped-token"),
                                        dict(id=rid, full_name="Alice/Old", private=True, default_branch="main")]
            self.assertEqual(self.read("app_access", "alice/old")["allowed"], rid == 17)
            mint = self.network.call_args_list[1].kwargs["post"]
            self.assertEqual(mint, dict(repository_ids=[17], permissions=dict(metadata="read")))
        self.assertEqual(self.rows()["Alice"]["kind"], "personal")
        self.assertEqual(self.read("app_access", "alice/new")["reason"], "scope")
        with original.transaction() as db:
            self.assertEqual(original.load(db)["approved"], old["approved"])
        self.confirm(item, self.admin("start", session=SESSION, id="legacy", existing=True))
        self.assertEqual(self.rows()["Alice"]["scope"], "installation")
        self.network.side_effect = [item]
        self.assertTrue(self.read("app_access", "alice/new")["allowed"])
        with original.transaction() as db:
            self.assertFalse(original.load(db))
        self.admin("disconnect", id="legacy")
        self.assertTrue(self.rows()["Team"]["connected"])
        self.assertFalse(self.rows()["Alice"]["connected"])
        self.assertEqual(json.loads((self.state / "registration/registration.json").read_bytes()), registration)


if __name__ == "__main__":
    unittest.main()
