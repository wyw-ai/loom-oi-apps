import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from builds import ACTIONS, Builder, CHUNK, Rejected, TAIL, command_env

HERE = Path(__file__).resolve().parent
CALLER = dict(ois_instance_id="ois_a", instance_ref="inst-test", access_identity="consumer:inst-test:test")
SCRIPT = """
from pathlib import Path
import sys
import time

print("starting", flush=True)
if len(sys.argv) > 1:
    if sys.argv[1] == "slow":
        time.sleep(30)
    elif sys.argv[1] == "fail":
        sys.exit(42)
    elif sys.argv[1] == "modified":
        Path('build.py').write_text('')
    elif sys.argv[1] == "missing":
        sys.exit(0)
    elif sys.argv[1] == "loud":
        print('a' * 120000)
Path("dist").mkdir()
Path("dist/file.bin").write_bytes(bytes(range(256)) * 2000)
print("done")
"""


class CommandEnvTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows PowerShell module discovery")
    def test_windows_powershell_ignores_only_inherited_pwsh_builtins(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "pwsh.exe").touch()
            custom = [str(root / "private"), str(root / "site" / "Modules")]
            path = os.pathsep.join([custom[0], str(root / "Modules"), custom[1]])
            with patch.dict(os.environ, PSMODULEPATH=path):
                shell = [str(root / "PowerShell.EXE")]
                self.assertEqual(command_env(shell, {})["PSMODULEPATH"], os.pathsep.join(custom))
                self.assertEqual(command_env(["pwsh.exe"], {})["PSMODULEPATH"], path)
                self.assertEqual(command_env(["cmd.exe"], {})["PSMODULEPATH"], path)
                env = command_env(shell, {"PSModulePath": path})
                self.assertNotIn("PSMODULEPATH", env)
                self.assertEqual(env["PSModulePath"], path)
                self.assertEqual(os.environ["PSMODULEPATH"], path)


class BuildTest(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, "-c", "user.name=Test",
                                        "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
                                        *args], stderr=subprocess.PIPE, text=True).strip()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "source"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        (self.repo / "build.py").write_text(SCRIPT, encoding="utf8")
        self.git("add", "build.py")
        self.git("commit", "-m", "sample")
        self.args = dict(job_id="build-1", recipe="demo", repository="team/demo",
                         commit=self.git("rev-parse", "HEAD"))
        self.recipe = dict(checkout=str(self.repo), repository="team/demo", refs=["refs/heads/main"],
                           command=[sys.executable, "-B", "build.py"], outputs=["dist/file.bin"])
        self.config = dict(state_dir=str(root / "state"), recipes={"demo": self.recipe})
        self.builder = Builder(self.config)
        self.addCleanup(lambda: self.builder.close())

    def call(self, action, params=None, **kwargs):
        return self.builder.invoke(action, params if params is not None else dict(job_id="build-1", **kwargs),
                                   CALLER)

    def submit(self, *command, **kwargs):
        self.recipe["command"].extend(command)
        args = dict(self.args, **kwargs)
        self.assertEqual(self.call("build", args)["state"], "queued")

    def restart(self):
        self.builder.close()
        self.builder = Builder(self.config)

    def add_remote(self):
        upstream = self.repo.parent / "upstream"
        self.git("clone", "--no-hardlinks", ".", str(upstream))
        self.git("remote", "add", "origin", str(upstream))
        self.git("fetch", "origin")
        self.recipe.update(refs=["refs/remotes/origin/main"], fetch={"remote": "origin"})
        self.restart()
        return str(upstream)

    def wait(self, job_id="build-1", started=False):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            job = self.call("status", dict(job_id=job_id))
            if started and "starting" in self.call("logs", dict(job_id=job_id))["text"]:
                return
            if not started and job["state"] not in ("running", "queued"):
                return job
            time.sleep(.04)
        self.fail("timed out")

    def test_fresh_checkout_immutable_chunks_and_replay_after_restart(self):
        (self.repo / "build.py").write_text("raise AssertionError('dirty checkout')")
        self.submit()
        result = self.wait()
        self.assertEqual(result["state"], "succeeded", result)
        data = bytes(range(256)) * 2000
        self.assertEqual(result["artifacts"], [dict(name="file.bin", size=len(data),
                                                  sha256=hashlib.sha256(data).hexdigest())])
        self.assertIn("done", self.call("logs")["text"])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertIn("dirty checkout", (self.repo / "build.py").read_text())
        self.restart()
        self.assertEqual(self.call("build", self.args), result)
        self.assertEqual(self.call("cancel"), result)
        chunks = [self.call("read_artifact", name="file.bin", offset=pos)["data"]
                  for pos in range(0, len(data), CHUNK)]
        self.assertEqual(b"".join(base64.b64decode(c) for c in chunks), data)
        self.assertEqual(self.call("read_artifact", name="file.bin", offset=len(data))["data"], "")
        for args in [dict(limit=CHUNK + 1), dict(offset=-1), dict(offset=len(data) + 1),
                     dict(name="../build.log"), dict(limit=True), dict(limit=0)]:
            with self.subTest(args=args), self.assertRaises(Rejected):
                self.call("read_artifact", **dict({"name": "file.bin"}, **args))

    def test_opt_in_version_is_pinned_and_isolated_from_other_jobs(self):
        args = dict(self.args, version="2026.1230.5")
        with self.assertRaisesRegex(Rejected, "VERSION_MISMATCH"):
            self.call("build", args)
        self.recipe.update(versioned=True, command=[sys.executable, "-c",
            "import os,pathlib;p=pathlib.Path('dist');p.mkdir();"
            "(p/'file.bin').write_bytes(os.environ['LOOM_BUILD_VERSION'].encode())"])
        self.restart()
        for value in ("0.3.04", "1.2.3/other", None):
            with self.assertRaises(Rejected):
                self.call("build", dict(args, version=value))
        with self.assertRaisesRegex(Rejected, "VERSION_MISMATCH"):
            self.call("build", self.args)
        self.call("build", args)
        job = self.wait()
        self.assertEqual(job["version"], args["version"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(job["artifacts"][0]["sha256"], hashlib.sha256(args["version"].encode()).hexdigest())
        self.assertNotIn("env", self.recipe)
        for other in (self.args, dict(args, version="1.2.3")):
            with self.assertRaisesRegex(Rejected, "JOB_CONFLICT"):
                self.call("build", other)

    def test_busy_retries_and_cancellation(self):
        self.submit("slow")
        self.wait(started=True)
        self.assertEqual(self.call("capabilities", {})["busy"], 1)
        self.assertEqual(self.call("build", self.args)["state"], "running")
        with self.assertRaisesRegex(Rejected, "JOB_CONFLICT"):
            self.call("build", dict(self.args, commit="f" * 40))
        with self.assertRaisesRegex(Rejected, "NODE_BUSY"):
            self.call("build", dict(self.args, job_id="other"))
        self.call("cancel")
        self.assertEqual(self.wait()["state"], "cancelled")
        self.assertEqual(self.call("capabilities", {})["busy"], 0)
        self.assertEqual(self.call("build", self.args)["state"], "cancelled")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_timeout(self):
        self.recipe["timeout_seconds"] = 1
        self.submit("slow")
        self.assertEqual(self.wait()["error"], "BUILD_TIMEOUT")

    def test_fetch_updates_only_approved_branches_and_rechecks_tip(self):
        remote = self.add_remote()
        # Some Git versions create this alias on the initial fetch. Make the
        # fixture deterministic and check that the alias stays symbolic.
        self.git("remote", "set-head", "origin", "main")
        self.git("-C", remote, "commit", "--allow-empty", "-m", "next version")
        latest = self.git("-C", remote, "rev-parse", "HEAD")
        self.git("-C", remote, "branch", "private")
        self.git("-C", remote, "tag", "unrelated")
        self.assertEqual(self.git("rev-parse", "origin/main"), self.args["commit"])
        self.submit(commit=latest)
        self.assertEqual(self.wait()["state"], "succeeded")
        self.assertEqual(self.git("rev-parse", "origin/main"), latest)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.args["commit"])
        refs = self.git("for-each-ref", "--format=%(refname):%(symref)", "refs/remotes/", "refs/tags/")
        self.assertEqual(refs.splitlines(), ["refs/remotes/origin/HEAD:refs/remotes/origin/main",
                                            "refs/remotes/origin/main:"])
        self.submit(job_id="old")
        self.assertEqual(self.wait("old")["error"], "COMMIT_DENIED")

    def test_fetch_failure_never_uses_cached_tip_or_replays_after_restart(self):
        self.add_remote()
        self.submit()
        done = self.wait()
        self.assertEqual(done["state"], "succeeded")
        self.git("remote", "set-url", "origin", str(self.repo.parent / "unreachable"))
        self.restart()
        self.assertEqual(self.call("build", self.args), done)
        self.submit(job_id="lost")
        self.assertEqual(self.wait("lost")["error"], "FETCH_FAILED")
        self.assertEqual(self.call("logs", dict(job_id="lost")), dict(text=""))
        self.git("remote", "remove", "origin")
        self.submit(job_id="removed")
        self.assertEqual(self.wait("removed")["error"], "FETCH_REMOTE_MISSING")

    def test_fetch_timeout_is_bounded(self):
        self.add_remote()
        with socket.socket() as stalled:
            stalled.bind(("127.0.0.1", 0))
            stalled.listen()
            self.git("remote", "set-url", "origin", f"git://127.0.0.1:{stalled.getsockname()[1]}/repo")
            self.recipe["fetch"]["timeout_seconds"] = 1
            self.restart()
            self.submit()
            self.assertEqual(self.wait()["error"], "FETCH_TIMEOUT")

    def test_rejects_nonlocal_fetch_settings_and_symbolic_destinations(self):
        self.add_remote()
        for change in [dict(fetch={"remote": remote}) for remote in (
                "", "../nearby", "file:///repo", "user@site:test", "--all", "no-such-remote")] + [
                    dict(fetch={"remote": "origin", "timeout_seconds": 301}),
                    dict(fetch={"remote": "origin", "url": "https://example.invalid"}),
                    dict(refs=["refs/heads/main"]), dict(refs=["refs/remotes/other/main"]),
                    dict(refs=["refs/remotes/origin/HEAD"])]:
            with self.subTest(change=change), self.assertRaises(Rejected):
                Builder(dict(self.config, recipes={"demo": dict(self.recipe, **change)}))
        self.git("symbolic-ref", "refs/remotes/origin/main", "refs/heads/main")
        self.submit()
        self.assertEqual(self.wait()["error"], "FETCH_REF_INVALID")

    def test_rejects_unapproved_commits_and_supplied_commands(self):
        for args in [dict(repository="unrelated/demo"), dict(command=["anything"]),
                     dict(recipe="missing"), dict(job_id="../demo"), dict(commit="refs/heads/main"),
                     dict(commit="-a" * 20), dict(env={}), dict(fetch={"remote": "origin"}),
                     dict(remote="origin"), dict(url="file:///outside")]:
            with self.subTest(args=args), self.assertRaises(Rejected):
                self.call("build", dict(self.args, **args))
        # A valid SHA from an older commit on the approved branch is still denied.
        self.git("commit", "--allow-empty", "-m", "new tip")
        self.submit()
        self.assertEqual(self.wait()["error"], "COMMIT_DENIED")
        self.assertEqual(self.call("logs"), dict(text=""))

    def test_results_scoped_to_authenticated_ois_caller(self):
        self.submit()
        self.assertEqual(self.wait()["state"], "succeeded")
        self.restart()
        for context in [None, {}, dict(CALLER, access_identity="anonymous:inst-test"),
                        dict(CALLER, access_identity="connection:other:anonymous:inst-test"),
                        dict(CALLER, access_identity="consumer:inst-test:other"),
                        dict(CALLER, instance_ref="inst-other"), dict(CALLER, ois_instance_id="ois_b")]:
            for action in ("status", "logs", "cancel", "read_artifact"):
                with self.subTest(action=action, context=context), self.assertRaises(Rejected):
                    self.builder.invoke(action, dict(job_id="build-1"), context)
        other = dict(CALLER, ois_instance_id="ois_b")
        args = dict(self.args, commit="e" * 40)
        self.assertEqual(self.builder.invoke("build", args, other)["state"], "queued")
        deadline = time.monotonic() + 10
        while self.call("capabilities", {})["busy"] and time.monotonic() < deadline:
            time.sleep(.05)
        self.restart()
        self.assertEqual(self.builder.invoke("status", dict(job_id="build-1"), other)["error"], "COMMIT_DENIED")
        self.assertEqual(self.call("status")["state"], "succeeded")

    def test_failures_do_not_publish_artifacts(self):
        for mode, code in (("modified", "SOURCE_CHANGED"), ("missing", "INVALID_OUTPUT"),
                           ("fail", "COMMAND_EXIT_42")):
            with self.subTest(mode=mode):
                self.recipe["command"] = [sys.executable, "-B", "build.py", mode]
                self.submit(job_id=mode)
                result = self.wait(mode)
                self.assertEqual((result["state"], result["error"], result["artifacts"]),
                                 ("failed", code, []))

    def test_log_tail(self):
        self.submit("loud")
        self.wait()
        self.assertEqual(len(self.call("logs")["text"]), TAIL)
        self.assertIn("done", self.call("logs")["text"])

    def test_worker_lock_and_crash_recovery(self):
        with self.assertRaises(OSError):
            Builder(self.config)
        self.submit()
        self.wait()
        self.builder.close()
        record = next(Path(self.config["state_dir"]).glob("*/job.json"))
        record.write_text(json.dumps(dict(self.args, state="running", artifacts=[])), encoding="utf8")
        self.builder = Builder(self.config)
        self.assertEqual(self.call("build", self.args)["error"], "WORKER_INTERRUPTED")
        self.assertEqual(self.call("status")["state"], "failed")
        self.assertEqual(self.call("capabilities", {})["busy"], 0)

    def test_invalid_config(self):
        for change in [dict(outputs=["../outside"]), dict(outputs=["one/a", "two/A"]),
                       dict(outputs=["/outside"]), dict(command="unsafe"),
                       dict(refs=["main"]), dict(refs=["refs/heads/main~2"])]:
            with self.subTest(change=change), self.assertRaises(Rejected):
                Builder(dict(self.config, recipes={"invalid": dict(self.recipe, **change)}))

    def test_manifest_and_stdio(self):
        manifest = json.loads((HERE / "app.yaml").read_text(encoding="utf8"))
        self.assertEqual(set(manifest["actions"]), set(ACTIONS))
        config = dict(self.config, enabled=False, state_dir=self.config["state_dir"] + "-test")
        frames = [dict(type="start", protocol=1, config=config),
                  dict(type="invoke", call_id="a", handler="capabilities", input={}, context=CALLER),
                  dict(type="invoke", call_id="b", handler="build", input=self.args, context=CALLER)]
        data = "".join(json.dumps(f) + "\n" for f in frames)
        result = subprocess.run([sys.executable, "-I", "-B", str(HERE / "worker.py")],
                                input=data.encode(), capture_output=True, check=True, timeout=12)
        ready, caps, blocked = map(json.loads, result.stdout.splitlines())
        self.assertEqual(ready["handlers"], list(ACTIONS))
        self.assertEqual((caps["call_id"], caps["result"]["recipes"]), ("a", ["demo"]))
        self.assertFalse(caps["result"]["enabled"])
        self.assertIn("git", caps["result"]["tools"])
        self.assertEqual(blocked["error"]["code"], "NODE_DISABLED")
