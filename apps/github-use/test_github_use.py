"""Offline protocol, capability and GitHub response tests. No live identities."""
import io
import json
from http.client import HTTPConnection
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import zipfile

import broker
import github_read as github
import worker


ROOT = Path(__file__).resolve().parent
SHA = "ab" * 20
NAME = "sample/project"
BASE = "/repos/" + NAME
PROJECT = dict(full_name=NAME, default_branch="main", description="sample", private=True)
PRIVATE = dict(repository=NAME)
REF = dict(repository=NAME, commit=SHA)
CLI = dict(method="gh_cli", confirm=True)
ACTIONS = sorted(github.QUERIES | github.ACCOUNT | github.DOWNLOADS)
KEYS = [c * 40 for c in "abcdef"]
LOGIN = dict(verification_uri=broker.DEVICE_URL, device_code="device-secret",
             user_code="ABCD-ABCD", expires_in=600, interval=5)
SESSION = dict(access_token="user-secret", token_type="bearer", expires_in=300)


def zipped():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("sample-project-main/index.html", b"demo")
        z.comment = SHA.encode()
    return out.getvalue()


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        paths = []
        for n, key in enumerate(KEYS):
            path = self.home / f"{n}.key"
            path.write_text(key, "ascii")
            paths.append(str(path))
        self.personal = dict(id="alice", gh_login="Alice", device=True, repositories=[NAME],
                             key_file=paths[0], reader_key_file=paths[1], fetch_key_file=paths[2], actions=ACTIONS)
        self.service = dict(id="service", installation_id=81, repositories=[NAME], key_file=paths[3],
                            actions=["status", "resolve", "archive", "release_asset", "artifact"])
        self.guest = dict(id="guest", repositories=["*"], key_file=paths[4],
                          actions=["inspect", "search", "status"])
        self.path = self.home / "broker.json"
        self.config = dict(client_id="Iv1.example", app_id=42, private_key_file=paths[5],
                           principals=[self.personal, self.service, self.guest])
        self.write()
        self.broker = broker.Broker(self.path)
        for target in ("broker.https", "github_read.https", "github_read.gh"):
            p = patch(target, side_effect=AssertionError("Unexpected upstream call"))
            setattr(self, {"broker.https": "oauth", "github_read.https": "https", "github_read.gh": "gh"}[target],
                    p.start())
            self.addCleanup(p.stop)

    def write(self):
        self.path.write_text(json.dumps(self.config), encoding="utf8")

    def call(self, action, data=None, key=0):
        return self.broker.call("Bearer " + KEYS[key], action, data or {})

    def login(self):
        self.gh.side_effect = [dict(login="Alice")]
        result = self.call("login", CLI)
        self.assertTrue(result["authenticated"])
        self.assertEqual(result["login"], "Alice")
        return result

    def server(self):
        server = broker.Server(self.broker, 0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        return server.server_port

    def post(self, port, action, payload, key=0, extra=None):
        headers = {"Authorization": "Bearer " + KEYS[key], "Content-Type": "application/json"}
        headers.update(extra or {})
        conn = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("POST", "/v1/" + action, json.dumps(payload).encode(), headers)
            with conn.getresponse() as r:
                self.assertEqual(r.getheader("Cache-Control"), "no-store")
                return r.status, r.headers, r.read()
        finally:
            conn.close()


class Access(Fixture):
    def test_login_and_role_boundaries(self):
        self.assertFalse(self.call("status")["authenticated"])
        for data in ({"method": "gh_cli"}, dict(CLI, confirm=1), dict(CLI, token="unsafe")):
            with self.assertRaisesRegex(github.Failure, "BAD_REQUEST"):
                self.call("login", data)
        self.gh.assert_not_called()
        self.login()
        self.assertFalse(self.call("status", key=4)["authenticated"])
        self.assertEqual(self.call("status", key=2), dict(mode="gh_cli", authenticated=True))
        for key, action in ((1, "login"), (1, "poll"), (1, "status"), (1, "archive"),
                            (2, "logout"), (2, "login"), (2, "poll"), (2, "search"), (3, "login")):
            with self.assertRaisesRegex(github.Failure, "ACCESS_DENIED"):
                self.call(action, key=key)
        self.assertEqual(self.call("status", key=3)["mode"], "installation")
        self.assertFalse(self.call("logout")["authenticated"])
        self.assertEqual(self.call("status", key=3)["mode"], "installation")
        self.assertFalse(self.call("status", key=2)["authenticated"])

    def test_account_switch_and_stale_results(self):
        self.login()
        self.gh.side_effect = [dict(login="Alice"), PROJECT, dict(login="Other")]
        with self.assertRaisesRegex(github.Failure, "AUTH_REQUIRED"):
            self.call("inspect", PRIVATE)
        self.assertFalse(self.call("status")["authenticated"])
        self.login()

        def during_read(path, download):
            if path == "/user":
                return {"login": "Alice"}
            self.call("logout")
            return PROJECT

        self.gh.side_effect = during_read
        with self.assertRaisesRegex(github.Failure, "ACCESS_DENIED"):
            self.call("inspect", PRIVATE)

    def test_revocation_and_ambiguous_keys(self):
        self.login()
        self.personal["repositories"] = ["example/demo"]
        self.write()
        self.assertFalse(self.call("status")["authenticated"])
        with self.assertRaisesRegex(github.Failure, "ACCESS_DENIED"):
            self.call("inspect", PRIVATE)
        self.guest["key_file"] = self.personal["key_file"]
        self.write()
        with self.assertRaisesRegex(github.Failure, "ACCESS_DENIED"):
            self.call("status")
        Path(self.personal["key_file"]).unlink()
        with self.assertRaisesRegex(github.Failure, "ACCESS_DENIED"):
            self.call("inspect", PRIVATE, 1)
        self.assertTrue(self.call("status", key=3)["authenticated"])

    def test_device_poll_and_expiry(self):
        self.oauth.side_effect = [LOGIN, dict(error="authorization_pending"), dict(error="slow_down"), SESSION]
        self.https.side_effect = [dict(login="Alice"), PROJECT]
        with patch("broker.time.monotonic", return_value=0) as clock:
            start = self.call("login", {"method": "device"})
            self.assertTrue(start["pending"])
            self.assertEqual(self.call("status")["user_code"], LOGIN["user_code"])
            self.assertEqual(set(self.call("status", key=2)), {"mode", "authenticated"})
            self.assertNotIn("device-secret", json.dumps(start))
            self.assertTrue(self.call("poll")["pending"])
            self.assertEqual(self.oauth.call_count, 1)
            clock.return_value = 5
            self.assertTrue(self.call("poll")["pending"])
            clock.return_value = 10
            self.assertEqual(self.call("poll")["interval"], 10)
            clock.return_value = 20
            done = self.call("poll")
            self.assertEqual(done["mode"], "github_app")
            self.assertNotIn("secret", json.dumps(done))
            self.assertTrue(self.call("inspect", PRIVATE, 1)["private"])
            self.assertEqual(self.https.call_args.kwargs["token"], SESSION["access_token"])
            clock.return_value = 321
            self.assertFalse(self.call("status")["authenticated"])

    def test_device_denied_and_expired(self):
        self.oauth.side_effect = [LOGIN, dict(error="access_denied"), LOGIN]
        with patch("broker.time.monotonic", return_value=10) as clock:
            self.call("login", {"method": "device"})
            clock.return_value = 15
            with self.assertRaisesRegex(github.Failure, "LOGIN_DENIED"):
                self.call("poll")
            self.call("login", {"method": "device"})
            clock.return_value = 700
            with self.assertRaisesRegex(github.Failure, "LOGIN_EXPIRED"):
                self.call("poll")

    def test_installation_limits(self):
        jwt = Mock()
        jwt.encode.return_value = "signed-app"
        self.https.side_effect = [dict(token="installation-token"), PROJECT, {"sha": SHA}]
        with patch.dict(sys.modules, jwt=jwt):
            result = self.call("resolve", PRIVATE, 3)
        self.assertEqual(result["commit"], SHA)
        mint, metadata, resolve = self.https.call_args_list
        self.assertEqual(mint.args, ("api.github.com", "/app/installations/81/access_tokens"))
        self.assertEqual(mint.kwargs["post"], {"repositories": ["project"],
                                                "permissions": {"metadata": "read", "contents": "read"}})
        self.assertEqual(metadata.kwargs["token"], "installation-token")
        self.assertEqual(resolve.args[1], BASE + "/commits/HEAD")
        self.service["repositories"] = ["*"]
        self.write()
        with self.assertRaisesRegex(github.Failure, "ACCESS_DENIED"):
            self.call("status", key=3)

    def test_reject_broader_installation_token_before_read(self):
        for extra in (dict(permissions={"contents": "write"}), dict(repositories=[PROJECT, PROJECT]),
                      dict(repositories=[dict(PROJECT, full_name="other/project")])):
            self.https.reset_mock()
            self.https.side_effect = [dict(token="overbroad", **extra)]
            with patch("github_read.app_jwt", return_value="signed-app"), self.assertRaisesRegex(
                    github.Failure, "ACCESS_DENIED"):
                self.call("resolve", PRIVATE, 3)
            self.https.assert_called_once()


class Read(Fixture):
    def test_anonymous_metadata_and_search(self):
        public = dict(PROJECT, private=False)
        self.https.side_effect = [public, {"items": [public, dict(PROJECT, full_name="other/name")]},
                                  public, dict(tag_name="v1", name="demo", published_at="", prerelease=False,
                                               assets=[dict(name="a", size=42, url="private")])]
        self.assertFalse(self.call("inspect", PRIVATE)["private"])
        self.assertEqual(self.https.call_args.kwargs["token"], "")
        result = self.call("search", dict(query="sample", page=2))
        self.assertEqual([r["repository"] for r in result["items"]], [NAME])
        self.assertEqual(self.call("release", PRIVATE)["assets"], [dict(name="a", size=42)])

    def test_forbid_unspecified_targets_and_credentials(self):
        for action, payload in (
                ("inspect", {"repository": "https://github.com/sample/project"}),
                ("inspect", dict(PRIVATE, token="secret")), ("inspect", dict(PRIVATE, subject="bob")),
                ("inspect", {"repository": "sample/.."}), ("resolve", dict(PRIVATE, ref="../bad")),
                ("resolve", dict(PRIVATE, ref="foo/.git")), ("release", dict(PRIVATE, tag="a?b")),
                ("archive", dict(REF, commit="HEAD")), ("archive", dict(REF, url="https://example.org")),
                ("artifact", dict(REF, workflow="../build.yml", artifact="site")),
                ("release_asset", dict(REF, artifact="unapproved.zip")),
                ("search", dict(query="https://example.net"))):
            with self.subTest(payload=payload), self.assertRaisesRegex(github.Failure, "BAD_REQUEST"):
                self.call(action, payload)
        self.https.assert_not_called()

    def test_http_zip_run_and_redaction(self):
        port = self.server()
        self.login()
        run = dict(id=15, head_sha=SHA, event="push", repository=PROJECT, head_repository=PROJECT,
                   path=".github/workflows/build.yml", status="completed", conclusion="success")
        artifact = dict(id=9, name="site", expired=False, size_in_bytes=100,
                        workflow_run={"id": 15, "head_sha": SHA})
        args = dict(REF, artifact="site", workflow="build.yml")
        user = dict(login="Alice")
        self.gh.side_effect = [user, PROJECT, dict(workflow_runs=[run]), dict(artifacts=[artifact]),
                               zipped(), user]
        status, headers, body = self.post(port, "artifact", args, key=2)
        self.assertEqual((status, headers["X-GitHub-Run-Id"]), (200, "15"))
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(body)))
        for bad in (dict(event="pull_request"), dict(head_repository={"full_name": "fork/project"}),
                    dict(path=".github/workflows/other.yml"), dict(head_sha="a" * 40), dict(conclusion="failure")):
            with self.subTest(bad=bad):
                self.gh.side_effect = [user, PROJECT, dict(workflow_runs=[dict(run, **bad)])]
                self.assertEqual(self.post(port, "artifact", args)[0], 404)
        self.gh.side_effect = [user, PROJECT, dict(workflow_runs=[run]),
                               dict(artifacts=[dict(artifact, expired=True)])]
        self.assertEqual(self.post(port, "artifact", args)[0], 404)
        self.gh.side_effect = OSError("sensitive header")
        self.assertEqual(json.loads(self.post(port, "inspect", PRIVATE)[2]), {"code": "UNAVAILABLE"})
        self.assertEqual(self.post(port, "status", {}, extra={"Origin": "https://example.org"})[0], 403)

    def test_archive_release_and_tag_mismatch(self):
        tag = "loom-ci-" + SHA
        asset = dict(id=5, name="manager.zip", size=3, state="uploaded")
        release = dict(tag_name=tag, draft=False, assets=[asset])
        self.https.side_effect = [PROJECT, zipped(), PROJECT, release, dict(sha=SHA), b"zip",
                                  PROJECT, release, dict(sha="a" * 40)]
        self.assertEqual(self.call("archive", REF).mime, "application/zip")
        request = dict(REF, artifact=asset["name"])
        self.assertEqual(self.call("release_asset", request).body, b"zip")
        with self.assertRaisesRegex(github.Failure, "NOT_FOUND"):
            self.call("release_asset", request)

    def test_archive_revision_and_release_digest(self):
        wrong = zipped()[:-40] + b"0" * 40
        asset = dict(id=7, name="manager.zip", size=3, state="uploaded", digest="sha256:" + "0" * 64)
        release = dict(tag_name="loom-ci-" + SHA, draft=False, assets=[asset])
        self.https.side_effect = [PROJECT, wrong, PROJECT, release, dict(sha=SHA), b"zip"]
        with self.assertRaisesRegex(github.Failure, "UNAVAILABLE"):
            self.call("archive", REF)
        with self.assertRaisesRegex(github.Failure, "UNAVAILABLE"):
            self.call("release_asset", dict(REF, artifact=asset["name"]))

    def test_release_assets_are_bound_to_the_official_repository(self):
        expected = {
            "wyw-ai/loom-chat": {"chat-server.zip"},
            "wyw-ai/loom-oi": {"ois", "oic", "oic-source.json", "oic-SHA256SUMS"},
            "wyw-ai/loom-remote-agent": {"loom-harness"},
        }
        for repo, names in expected.items():
            for name in names:
                data = dict(repository=repo, commit=SHA, artifact=name)
                asset = dict(id=7, name=name, size=3, state="uploaded")
                release = dict(tag_name="loom-ci-" + SHA, draft=False, assets=[asset])
                self.https.side_effect = [dict(PROJECT, full_name=repo), release, dict(sha=SHA), b"ELF"]
                self.assertEqual(github.Reader().read("release_asset", data).body, b"ELF")
                for other in (set(expected) - {repo}) | {"other/loom-oi", "other/loom-chat"}:
                    with self.assertRaisesRegex(github.Failure, "BAD_REQUEST"):
                        github.validate("release_asset", dict(data, repository=other))

    def test_worker_oi_process(self):
        port = self.server()
        self.login()
        self.gh.side_effect = [dict(login="Alice"), PROJECT, dict(login="Alice")]
        grant = dict(instance_ref="sample", identity="user", actions=["inspect"],
                     reader_key_file=self.personal["reader_key_file"])
        frames = [
            dict(type="start", protocol=1, config=dict(port=port, grants=[grant])),
            dict(type="invoke", handler="inspect", input=PRIVATE, call_id="ok",
                 context=dict(instance_ref="sample", access_identity="user")),
            dict(type="invoke", handler="inspect", input=PRIVATE, call_id="other",
                 context=dict(instance_ref="sample", access_identity="another")),
            dict(type="invoke", handler="logout", input={}, call_id="admin",
                 context=dict(instance_ref="sample", access_identity="user")),
        ]
        result = subprocess.run([sys.executable, "-B", "worker.py"], cwd=ROOT, capture_output=True,
                                input=b"".join(json.dumps(x).encode() + b"\n" for x in frames),
                                timeout=8, check=True)
        self.assertNotIn(KEYS[1].encode(), result.stdout + result.stderr)
        ready, *replies = map(json.loads, result.stdout.splitlines())
        self.assertEqual(set(ready["handlers"]), github.QUERIES)
        replies = {r["call_id"]: r for r in replies}
        self.assertEqual(replies["ok"]["result"]["repository"], NAME)
        for cid in ("admin", "other"):
            self.assertEqual(replies[cid]["error"]["code"], "ACCESS_DENIED")

    def test_anonymous_worker(self):
        self.https.side_effect = [dict(PROJECT, private=False)]
        frame = dict(handler="inspect", input=PRIVATE, context=dict(instance_ref="one", access_identity="a"))
        self.assertFalse(worker.execute({}, frame)["private"])
        self.assertEqual(self.https.call_args.kwargs["token"], "")


class Transport(unittest.TestCase):
    @patch("github_read.HTTPSConnection")
    def test_recover_handshake_but_never_replay_posted_code(self, open_conn):
        handshake, connected = Mock(), Mock()
        open_conn.side_effect = [handshake, connected]
        handshake.connect.side_effect = ssl.SSLEOFError()
        connected.getresponse.side_effect = ConnectionResetError()
        with self.assertRaisesRegex(github.Failure, "UNAVAILABLE"):
            github.https("github.com", "/login/oauth/access_token", post=dict(code="one-time"))
        handshake.request.assert_not_called()
        connected.request.assert_called_once()
        self.assertEqual(open_conn.call_count, 2)
        self.assertEqual(connected.request.call_args.args[0], "POST")

    @patch("github_read.HTTPSConnection")
    def test_get_recovers_from_disconnect_but_never_ignores_certificate_errors(self, open_conn):
        first, second, failed = Mock(), Mock(), Mock()
        open_conn.side_effect = [first, second, failed]
        first.getresponse.side_effect = ConnectionResetError()
        response = second.getresponse.return_value = io.BytesIO(b"{}")
        response.status, response.length = 200, 2
        self.assertEqual(github.https(github.API_HOST, BASE), {})
        failed.connect.side_effect = ssl.SSLCertVerificationError()
        with self.assertRaisesRegex(github.Failure, "UNAVAILABLE"):
            github.https(github.API_HOST, BASE)
        failed.request.assert_not_called()
        self.assertEqual(open_conn.call_count, 3)

    @patch("github_read.HTTPSConnection")
    def test_secondary_rate_limit_is_not_a_revocation(self, open_conn):
        response = open_conn.return_value.getresponse.return_value = io.BytesIO()
        response.status = 403
        response.getheader = {"Retry-After": "30"}.get
        with self.assertRaisesRegex(github.Failure, "RATE_LIMITED"):
            github.https(github.API_HOST, BASE)
        self.assertEqual(open_conn.call_count, 1)

    @patch("github_read.HTTPSConnection")
    def test_signed_redirect_drops_auth(self, open_conn):
        first, second = Mock(), Mock()
        open_conn.side_effect = [first, second]
        first.getresponse.return_value = io.BytesIO()
        response = first.getresponse.return_value
        response.status = 302
        response.getheader = Mock(return_value="https://codeload.github.com/archive?sig=ephemeral")
        second.getresponse.return_value = io.BytesIO(b"zip")
        second.getresponse.return_value.status = 200
        second.getresponse.return_value.length = 3
        body = github.https("api.github.com", BASE + "/zipball/" + SHA, token="private", download=True)
        self.assertEqual(body, b"zip")
        self.assertIn("Authorization", first.request.call_args.args[3])
        self.assertEqual(first.request.call_args.args[3]["Accept"], github.JSON_MIME)
        self.assertNotIn("Authorization", second.request.call_args.args[3])
        self.assertEqual(github.accept(BASE + "/releases/assets/1"), github.BINARY)

    @patch("github_read.HTTPSConnection")
    def test_bad_redirect(self, open_conn):
        response = io.BytesIO()
        open_conn.return_value.getresponse.return_value = response
        response.status = 302
        response.getheader = Mock(return_value="https://codeload.github.com.other.invalid/secret")
        with self.assertRaisesRegex(github.Failure, "UNAVAILABLE"):
            github.https("api.github.com", BASE + "/zipball/" + SHA, token="private", download=True)
        self.assertEqual(open_conn.call_count, 1)

    @patch("github_read.subprocess.Popen")
    def test_gh_environment_and_no_shell(self, popen):
        proc = popen.return_value.__enter__.return_value
        proc.stdout.read.return_value = b'{"login":"Alice"}'
        proc.wait.return_value = 0
        with patch.dict("os.environ", GH_TOKEN="never", GITHUB_TOKEN="never",
                        GH_HOST="invalid", LOOM_GITHUB_KEY="never"):
            self.assertEqual(github.gh("/user")["login"], "Alice")
        args, opts = popen.call_args
        self.assertFalse(opts.get("shell"))
        self.assertEqual(args[0][:6], ["gh", "api", "--hostname", "github.com", "--method", "GET"])
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "LOOM_GITHUB_KEY"):
            self.assertNotIn(key, opts["env"])


if __name__ == "__main__":
    unittest.main()
