"""Exercise the same interface through Python, OIC stdio and the local CLI."""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import gateway
import worker

ROUTE = dict(kind="route", id="web")
RESERVED = dict(kind="listener", id="ssh")
OTHER = dict(kind="route", id="personal")
ACTIONS = list(gateway.FIELDS)


class Site:
    def __init__(self):
        self.live = dict(fingerprint="rev1", resources=[
            dict(ROUTE, spec=dict(host="app.example", upstream="env")),
            dict(RESERVED, spec=dict(port=65533), protected=True),
            dict(OTHER, spec=dict(host="private.example"))])
        self.writes = 0
        self.reject = False
        self.crash = False

    def inspect(self):
        return copy.deepcopy(self.live)

    def validate(self, before, after):
        return {"ok": not self.reject}

    def apply(self, before, after):
        assert self.live["fingerprint"] == before["fingerprint"]
        self.writes += 1
        self.live = dict(after, fingerprint="new" + str(self.writes))
        if self.crash:
            raise SystemExit()

    def traffic(self, limit):
        return {"limit": limit, "rows": []}

    def diagnose(self):
        return {"driver": "test"}


class Ownership(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.site = Site()
        self.operator = dict(owner="site", actions=ACTIONS, adopt=["route/web"])
        self.user = dict(owner="user", actions=ACTIONS, adopt=["route/personal"])
        self.config = dict(gateway="gw", state_dir=self.directory.name)
        self.worker = gateway.Gateway(self.config, self.site)

    def ask(self, action, grant=None, **args):
        return self.worker.invoke(grant or self.operator, action, args)

    def plan(self, intent="adopt", row=ROUTE, grant=None):
        return self.ask("preview", grant, intent=intent, resources=[row])

    def commit(self, plan, grant=None):
        return self.ask("apply", grant, plan_ref=plan["plan_ref"], confirm=True)

    def test_in_place_ownership_and_release_do_not_reload(self):
        original = self.site.inspect()
        self.assertEqual([r["id"] for r in self.ask("options")["items"]], ["web"])
        plan = self.plan()
        self.assertEqual(plan["changes"][0]["before"]["owner"], "external")
        self.assertFalse(plan["configuration_changed"])
        self.assertEqual(self.ask("inspect")["revision"], 0)
        receipt = self.commit(plan)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(self.ask("options")["items"], [])
        self.assertEqual(self.ask("get_operation", operation_id=receipt["operation_id"]), receipt)
        self.worker = gateway.Gateway(self.config, self.site)
        self.assertEqual(self.commit(plan), receipt)
        self.assertEqual(self.ask("inspect", kind="route", id="web")["resources"][0]["owner"], "site")
        self.commit(self.plan("release"))
        view = self.ask("inspect")
        self.assertEqual(view["revision"], 2)
        self.assertEqual([h["intent"] for h in view["history"]], ["release", "adopt", "discover"])
        self.assertTrue(all(x["owner"] == "external" for x in view["resources"]))
        self.assertEqual(self.site.inspect(), original)
        self.assertEqual(self.site.writes, 0)

    def test_protected_and_unowned_are_never_overwritten(self):
        for grant, extra in [(dict(self.operator, adopt=["*"]), RESERVED),
                             (self.operator, OTHER)]:
            with self.assertRaisesRegex(gateway.Rejected, "ownership_conflict"):
                self.ask("preview", grant, intent="adopt", resources=[ROUTE, extra])
        with self.assertRaisesRegex(gateway.Rejected, "ownership_conflict"):
            self.plan("upsert", dict(ROUTE, spec={}))
        self.commit(self.plan())
        for intent in ["adopt", "delete", "release", "upsert"]:
            with self.assertRaisesRegex(gateway.Rejected, "ownership_conflict"):
                self.plan(intent, dict(ROUTE, spec={}) if intent == "upsert" else ROUTE,
                          dict(self.user, adopt=["*"]))
        self.assertEqual(self.ask("inspect")["revision"], 1)
        self.assertEqual(self.site.writes, 0)

    def test_permissions_persisted_plans_and_confirmation(self):
        plan = self.plan()
        with self.assertRaisesRegex(gateway.Rejected, "confirmation_required"):
            self.ask("apply", plan_ref=plan["plan_ref"], confirm=1)
        for grant in (self.user, dict(self.operator, adopt=[])):
            with self.assertRaisesRegex(gateway.Rejected, "unknown_plan"):
                self.commit(plan, grant)
        with patch.object(gateway.time, "time", return_value=plan["expires_at"]):
            with self.assertRaisesRegex(gateway.Rejected, "expired_plan"):
                self.commit(plan)
        self.site.live["fingerprint"] = "reload"
        with self.assertRaisesRegex(gateway.Rejected, "stale_plan"):
            self.commit(plan)
        with self.assertRaisesRegex(gateway.Rejected, "stale_revision"):
            self.ask("preview", intent="adopt", resources=[ROUTE], revision=1)
        self.site.reject = True
        with self.assertRaisesRegex(gateway.Rejected, "adapter_rejected"):
            self.plan()

    def test_rollback_is_local_to_one_owner(self):
        self.commit(self.plan())
        self.commit(self.plan("upsert", dict(ROUTE, spec=dict(upstream="env2"))))
        self.commit(self.plan("adopt", OTHER, self.user), self.user)
        back = self.ask("rollback", revision=1)
        self.assertEqual([c["resource"] for c in back["changes"]], ["route/web"])
        receipt = self.commit(back)
        self.assertEqual(receipt["revision"], 4)
        resources = gateway.rows(self.ask("inspect"))
        self.assertEqual(resources["route/personal"]["owner"], "user")
        self.assertEqual(resources["route/web"]["spec"]["upstream"], "env")
        self.assertEqual(self.site.writes, 2)

    def test_rollback_refuses_new_ownership(self):
        self.commit(self.plan())
        self.commit(self.plan("release"))
        other = dict(self.user, adopt=["route/web"])
        self.commit(self.plan(grant=other), other)
        with self.assertRaisesRegex(gateway.Rejected, "rollback_conflict"):
            self.ask("rollback", revision=1)

    def test_apply_concurrent_retries_and_stale_peers(self):
        self.commit(self.plan())
        plan = self.plan("upsert", dict(ROUTE, spec=dict(path="/")))
        sibling = self.plan("release")
        with ThreadPoolExecutor(max_workers=5) as pool:
            receipts = list(pool.map(self.commit, [plan] * 10))
        self.assertEqual(self.site.writes, 1)
        self.assertEqual(len({r["operation_id"] for r in receipts}), 1)
        with self.assertRaisesRegex(gateway.Rejected, "stale_plan"):
            self.commit(sibling)

    def test_interrupt_after_activation_recovers_by_readback(self):
        self.commit(self.plan())
        self.site.crash = True
        plan = self.plan("upsert", dict(ROUTE, spec=dict(upstream="env2")))
        with self.assertRaises(SystemExit):
            self.commit(plan)
        pending = self.ask("inspect")["pending"]
        self.assertTrue(pending)
        self.worker = gateway.Gateway(self.config, self.site)
        self.assertEqual(self.commit(plan)["operation_id"], pending)
        self.assertEqual(self.commit(plan)["status"], "succeeded")
        self.assertEqual(self.site.writes, 1)

    def test_drift_cannot_be_cleared_by_a_neighbour(self):
        self.commit(self.plan())
        self.site.live["resources"][0]["spec"]["upstream"] = "other"
        self.site.live["fingerprint"] = "drift"
        self.commit(self.plan("adopt", OTHER, self.user), self.user)
        view = self.ask("inspect", id="web")
        self.assertEqual(view["drift"], ["route/web"])
        self.assertEqual(view["resources"][0]["owner"], "site")
        with self.assertRaisesRegex(gateway.Rejected, "resource_drift"):
            self.plan("upsert", dict(ROUTE, spec={}))
        self.commit(self.plan("release"))
        self.assertEqual(self.ask("inspect")["drift"], [])

    def test_read_scope_and_bad_data(self):
        narrow = dict(self.operator, keys=["route/web"])
        self.assertEqual(len(self.ask("inspect", narrow)["resources"]), 1)
        self.assertEqual(self.ask("traffic", limit=7)["limit"], 7)
        self.assertEqual(self.ask("diagnose")["driver"], "test")
        with self.assertRaises(gateway.Rejected):
            self.ask("inspect", owner="user")
        self.site.live["resources"][0]["spec"]["api_token"] = "private"
        with self.assertRaisesRegex(gateway.Rejected, "private_field"):
            self.ask("inspect")

    def test_ledger_works_without_a_host_adapter_and_rejects_binding_change(self):
        self.worker = gateway.Gateway(self.config)
        self.assertEqual(self.ask("traffic")["status"], "unavailable")
        self.commit(self.plan("upsert", dict(ROUTE, spec={"host": "example.com"})))
        self.commit(self.plan("delete"))
        self.assertEqual(self.ask("inspect")["resources"], [])
        self.commit(self.ask("rollback", revision=1))
        self.assertEqual(self.ask("inspect")["resources"][0]["owner"], "site")
        self.worker = gateway.Gateway(dict(self.config, gateway="another"))
        with self.assertRaisesRegex(gateway.Rejected, "gateway_binding_changed"):
            self.ask("inspect")

    def test_worker_protocol_and_local_cli_are_separate(self):
        ctx = dict(instance_ref="inst-123", access_identity="paired:grant_123:inst-123")
        granted = dict(self.operator, identity=ctx["access_identity"],
                       instance_ref=ctx["instance_ref"], actions=["inspect"])
        cfg = dict(self.config, allowed_callers=[granted], local=self.operator)
        path = Path(self.directory.name) / "local.json"
        path.write_text(json.dumps(cfg), "utf8")
        packet = dict(type="start", protocol=1, config=cfg)
        frames = [packet]
        for i, (identity, action) in enumerate([(ctx, "inspect"), (ctx, "apply"),
                                               (None, "inspect"), ({}, "inspect"),
                                               (dict(ctx, instance_ref="inst-42"), "inspect")]):
            frames.append(dict(type="invoke", call_id=str(i), handler=action,
                               input={}, context=identity))
        cmd = [sys.executable, "-B", "-I", str(ROOT / "worker.py")]
        run = subprocess.run(cmd, input="".join(json.dumps(f) + "\n" for f in frames),
                             capture_output=True, text=True, encoding="utf8", timeout=10, check=True)
        ready, valid, *errors = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual(ready["type"], "ready")
        self.assertEqual(set(ready["handlers"]), set(json.loads(
            (ROOT / "app.yaml").read_bytes())["actions"]))
        self.assertEqual(valid["result"]["gateway"], "gw")
        self.assertEqual([e["error"]["code"] for e in errors], ["ACCESS_DENIED"] * 4)
        self.assertNotIn("paired:", run.stdout + run.stderr)
        local = subprocess.run(cmd + ["--config", str(path), "inspect"], input=b"{}",
                               capture_output=True, timeout=10, check=True)
        self.assertEqual(json.loads(local.stdout), valid["result"])

    def test_state_and_config_do_not_echo_errors(self):
        self.assertEqual(worker.run(self.config, "inspect", {})["code"], "access_denied")
        cfg = dict(self.config, local=self.operator)
        with patch.object(gateway.Gateway, "_snapshot", side_effect=OSError("do-not-leak")):
            result = worker.run(cfg, "inspect", {})
        self.assertEqual(result["code"], "adapter_unavailable")
        self.assertNotIn("do-not-leak", str(result))


if __name__ == "__main__":
    unittest.main()
