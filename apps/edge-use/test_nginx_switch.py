"""Exercise a real gateway ledger with only the Linux host boundary simulated."""
import contextlib
import copy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import adapters
from gateway import FIELDS, Gateway, Rejected
import nginx_switch as ng

OLD = "127.0.0.1:21001"
NEW = "10.0.0.5:18080"
HOSTS = ("app.example.org", "api.example.org")
MAIN = b"""events {}
http {
    server {
        listen 443 ssl default_server;
        server_name _;
        return 404;
    }
    include sites/*;
}"""
SITE = b"""# unchanged
upstream public_pool {
  server 127.0.0.1:21001;
  keepalive 8;
}
server {
    listen 443 ssl;
    server_name app.example.org api.example.org;
    location / { proxy_pass http://public_pool; }
}
"""


def settings(root):
    return dict(driver="nginx", public_proxy=True, hosts=list(HOSTS),
                file=str(root / "sites" / "gateway"),
                origin=dict(name="public_pool", members=[OLD, NEW]),
                switch=dict(main=str(root / "nginx.conf"), pid=str(root / "nginx.pid"),
                            binary=str(root / "nginx"), owner="team",
                            probes={h: "/health" for h in HOSTS}))


class Ledger:
    def init_ledger(self, root, cfg):
        self.cfg = cfg
        self.path = Path(cfg["file"])
        self.gw = Gateway(dict(gateway="test", state_dir=str(root / "state"), adapter=self.cfg))
        self.upstream = dict(kind="upstream", id="public_pool")
        self.routes = [dict(kind="route", id=h) for h in HOSTS]
        self.grant = dict(owner="team", actions=list(FIELDS), adopt=["*"])

    def ask(self, action, **args):
        return self.gw.invoke(self.grant, action, args)

    def apply(self, plan):
        return self.ask("apply", plan_ref=plan["plan_ref"], confirm=True)

    def adopt(self, resources=None):
        plan = self.ask("preview", intent="adopt", resources=resources or [self.upstream] + self.routes)
        self.assertFalse(plan["configuration_changed"])
        self.assertEqual(self.apply(plan)["status"], "succeeded")

    def intended(self, endpoint):
        row, = self.ask("inspect", kind="upstream")["resources"]
        return dict(self.upstream, spec=dict(row["spec"], members=[endpoint]))

    def preview(self):
        return self.ask("preview", intent="upsert", resources=[self.intended(NEW)])


class OriginSwitch(Ledger, unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name).resolve()
        self.init_ledger(root, settings(root))
        self.path.parent.mkdir()
        self.path.write_bytes(SITE)
        self.main = root / "nginx.conf"
        self.main.write_bytes(f'pid "{Path(self.cfg["switch"]["pid"]).as_posix()}";\n'.encode() + MAIN)
        self.epoch = 1
        self.calls = []
        self.inputs = []
        self.fail = None

        def dump():
            return {p: p.read_bytes() for p in (self.main, self.path)}

        def probe(host, path, endpoint):
            self.inputs.append((host, endpoint))
            if self.fail and self.fail(self, host, endpoint):
                raise ValueError("unhealthy")

        def atomic(path, before, after):
            self.assertEqual(path.read_bytes(), before)
            path.write_bytes(after)

        def reload(master, files, site, workers=None):
            self.assertEqual(files, dump())
            self.assertEqual(site, self.path)
            self.calls.append(files[site])
            self.epoch += 1

        for target, name, replacement in [
            (ng.Switch, "_dump", staticmethod(dump)),
            (ng.Switch, "_preflight", staticmethod(lambda master: None)),
            (ng.Switch, "_identity", staticmethod(lambda: ((5, 1), ((10, self.epoch),)))),
            (ng.Switch, "_reload", staticmethod(reload)),
            (ng, "_check_fresh", lambda *a: []),
            (ng, "_probe", probe),
            (ng, "_lock", lambda path: contextlib.nullcontext()),
            (ng, "_atomic", atomic),
        ]:
            mocked = patch.object(target, name, replacement)
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_exact_change_and_rollback(self):
        self.adopt()
        ready = self.preview()
        self.assertTrue(ready["validation"]["switch_ready"])
        self.assertFalse(ready["validation"]["traffic_changed"])
        self.assertEqual(self.path.read_bytes(), SITE)
        self.assertEqual(set(self.inputs), {(h, a) for h in HOSTS for a in [NEW, OLD, None]})
        self.assertEqual(self.calls, [])
        result = self.apply(ready)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.apply(ready), result)
        candidate = SITE.replace(OLD.encode(), NEW.encode())
        self.assertEqual(self.calls, [candidate])
        self.assertEqual(self.ask("diagnose")["checked_hosts"], len(HOSTS))
        self.assertEqual(self.ask("inspect")["drift"], [])
        self.assertEqual(self.apply(self.ask("rollback", revision=1))["status"], "succeeded")
        self.assertEqual(self.path.read_bytes(), SITE)
        self.assertEqual(self.calls, [candidate, SITE])

    def test_ownership_of_all_routes_is_required(self):
        self.adopt([self.upstream, self.routes[0]])
        with self.assertRaisesRegex(Rejected, "ownership_conflict"):
            self.preview()
        self.adopt([self.routes[1]])
        self.grant["keys"] = ["upstream/public_pool"]
        self.assertFalse(self.ask("options", intent="upsert")["items"])
        with self.assertRaisesRegex(Rejected, "ownership_conflict"):
            self.preview()
        self.assertEqual(self.calls, [])

    def test_invalid_policy_and_extra_members(self):
        for changed in (dict(probes={HOSTS[0]: "/"}), dict(binary="nginx"),
                        dict(owner="external"), dict(extra="arbitrary")):
            cfg = copy.deepcopy(self.cfg)
            cfg["switch"].update(changed)
            with self.subTest(policy=changed), self.assertRaises(ValueError):
                adapters.Adapter(cfg).inspect()
        self.adopt()
        with self.assertRaisesRegex(Rejected, "switch_preflight_failed"):
            self.ask("preview", intent="upsert", resources=[self.intended("127.0.0.1:8001")])
        extra = self.intended(NEW)
        extra["spec"]["allowed_members"].append("127.0.0.1:8001")
        with self.assertRaisesRegex(Rejected, "switch_preflight_failed"):
            self.ask("preview", intent="upsert", resources=[extra])
        self.assertEqual(self.calls, [])

    def test_stale_after_change_elsewhere_or_worker_restart(self):
        self.adopt()
        for action in ("elsewhere", "restart", "local"):
            plan = self.preview()
            if action == "restart":
                self.epoch += 1
            else:
                path = self.main if action == "elsewhere" else self.path
                path.write_bytes(path.read_bytes() + b"\n")
            with self.assertRaisesRegex(Rejected, "stale_plan"):
                self.apply(plan)
        self.assertEqual(self.calls, [])

    def test_unhealthy_before_and_after_reload(self):
        self.adopt()
        self.fail = lambda obj, host, endpoint: endpoint == NEW
        with self.assertRaisesRegex(Rejected, "switch_preflight_failed"):
            self.preview()
        self.assertEqual(self.calls, [])
        self.fail = lambda obj, host, endpoint: len(obj.calls) == 1 and endpoint is None
        result = self.apply(self.preview())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.path.read_bytes(), SITE)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.ask("inspect")["revision"], 1)

    def test_pending_must_verify_serving_before_success(self):
        self.adopt()
        plan = self.preview()

        def interrupt(obj, host, endpoint):
            if obj.calls and endpoint is None:
                raise KeyboardInterrupt

        self.fail = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.apply(plan)
        self.fail = lambda obj, host, endpoint: endpoint is None
        self.assertEqual(self.apply(plan)["status"], "failed")
        self.assertEqual(len(self.calls), 1)

    def test_never_overwrite_unrelated_edit_during_failed_verification(self):
        self.adopt()
        def drift(obj, host, endpoint):
            if obj.calls:
                obj.path.write_bytes(SITE + b"\n# external")
                return True
        self.fail = drift
        self.assertEqual(self.apply(self.preview())["status"], "failed")
        self.assertEqual(self.path.read_bytes(), SITE + b"\n# external")
        self.assertEqual(len(self.calls), 1)

    def test_reject_shared_or_ambiguous_pools(self):
        for site, main in [
            (SITE.replace(b"app.example.org", b"*.example.org"), MAIN),
            (SITE.replace(b"location /", b"location /api"), MAIN),
            (SITE.replace(b"keepalive 8", b"zone public 64k"), MAIN),
            (SITE, MAIN.replace(b"default_server", b"")),
            (SITE, MAIN + b"\nworker_shutdown_timeout 5s;"),
            (SITE, MAIN.replace(b"return 404;", b"location / { proxy_pass http://public_pool; }")),
            (SITE, MAIN.replace(b"return 404;", b"location / { proxy_pass http://$dynamic; }")),
        ]:
            with self.subTest(site=site, main=main), self.assertRaises(ValueError):
                ng._exclusive({self.main: main, self.path: site}, self.path, "public_pool", set(HOSTS), OLD)
        with self.assertRaises(ValueError):
            ng._replace(SITE + b"\n# server 127.0.0.1:21001;", "public_pool", OLD, NEW)

    def test_dump_must_be_complete_and_current(self):
        files = {Path("/nginx.conf"): MAIN, Path("/sites/host"): SITE}
        raw = (b"# configuration file /nginx.conf:\n" + MAIN + b"\n"
               + b"# configuration file /sites/host:\n" + SITE + b"\n")
        with patch.object(Path, "read_bytes", lambda p: files[p]):
            self.assertEqual(ng._files(raw), files)
            for invalid in (raw + raw, b"truncated\n" + raw, raw.replace(b"keepalive 8", b"keepalive 4")):
                with self.assertRaises(ValueError):
                    ng._files(invalid)
