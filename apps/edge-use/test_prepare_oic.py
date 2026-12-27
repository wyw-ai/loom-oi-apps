"""Check the isolated OIC profile, grant binding and denied scopes offline."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from prepare_oic import FILES, InstallError, authorization, stage
from worker import run


class EdgeDeployment(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "examples/caddy.json").read_bytes())
        self.ref = "inst-" + "a" * 30
        self.grant = "grant_" + "b" * 32
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)

    def test_clean_stage_does_not_reuse_profile_or_embed_projection(self):
        dest = self.path / "new"
        info = stage(self.cfg, "dedicated-host", "first", dest)
        self.assertEqual(set(info["sha256"]), set(FILES))
        self.assertEqual({f.name for f in (dest / "package").iterdir()}, set(FILES))
        self.assertEqual(json.loads((dest / "oic.yaml").read_bytes())["app_config"], {})
        self.assertEqual(json.loads((dest / "startup.json").read_bytes()), {
            "gateway": "first", "adapter": {"socket": "/run/public-edge-adapter.sock"},
            "state_dir": "/var/lib/edge-use/state"})
        unit = (dest / "edge-use.service").read_text()
        self.assertIn("User=edge-use\n", unit)
        self.assertIn("ProtectSystem=strict\n", unit)
        with self.assertRaises(FileExistsError):
            stage(self.cfg, "dedicated-host", "first", dest)
        with self.assertRaises(InstallError):
            stage(self.cfg, "host\nBad=1", "first", self.path / "bad")

    def test_only_paired_identity_and_named_route(self):
        acl = authorization(self.cfg, self.ref, self.grant, "demo", ["https-1"])
        config = dict(**acl["edge-use"], gateway="first", state_dir=str(self.path),
                      seed=[dict(kind="route", id=key, spec={}) for key in ("https-1", "other")])
        caller = dict(access_identity=f"paired:{self.grant}:{self.ref}", instance_ref=self.ref)
        choices = run(config, "options", {"intent": "adopt"}, caller)
        self.assertEqual([r["id"] for r in choices["items"]], ["https-1"])
        for mismatch in [{"access_identity": "someone-else"}, {"instance_ref": "other"}]:
            denied = run(config, "inspect", {}, dict(caller, **mismatch))
            self.assertEqual(denied["code"], "access_denied")
        with self.assertRaises(InstallError):
            authorization(self.cfg, self.ref, self.grant, "demo", ["*"])

    def test_observer_and_nginx_subset(self):
        profile = json.loads((ROOT / "examples/nginx.json").read_bytes())
        observer = authorization(profile, self.ref, self.grant, "demo", [])
        policy = observer["edge-use"]["allowed_callers"][0]
        self.assertNotIn("apply", policy["actions"])
        self.assertEqual(policy["adopt"], [])
        config = dict(**observer["edge-use"], gateway="example", state_dir=str(self.path),
                      seed=[dict(kind="route", id=k, spec={}) for k in ["app.example.org", "other"]])
        caller = dict(access_identity=policy["identity"], instance_ref=self.ref)
        self.assertEqual([r["id"] for r in run(config, "inspect", {}, caller)["resources"]],
                         ["app.example.org"])
        self.assertEqual(run(config, "options", {"intent": "adopt"}, caller)["items"], [])
        owner = authorization(profile, self.ref, self.grant, "demo", ["app.example.org"])
        policy = owner["edge-use"]["allowed_callers"][0]
        self.assertEqual(policy["keys"], ["route/app.example.org"])
        self.assertEqual(policy["adopt"], policy["keys"])
