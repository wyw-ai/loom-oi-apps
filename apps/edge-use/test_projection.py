"""Exercise existing routes through real parsers without a network listener."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from gateway import FIELDS, Gateway, Rejected


class InPlace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config"
        self.config = dict(gateway="private", state_dir=temp.name)
        self.grant = dict(owner="site", adopt=["*"], actions=list(FIELDS))

    def current(self, raw, **policy):
        self.path.write_bytes(raw.encode())
        self.config["adapter"] = dict(file=str(self.path), **policy)
        return Gateway(self.config)

    def adopt(self, gw, key):
        resource = dict(kind="route", id=key)
        plan = gw.invoke(self.grant, "preview", dict(intent="adopt", resources=[resource]))
        self.assertFalse(plan["configuration_changed"])
        self.assertFalse(plan["validation"]["traffic_changed"])
        before = self.path.stat().st_mtime_ns
        with patch("subprocess.run", side_effect=AssertionError):
            op = gw.invoke(self.grant, "apply", dict(plan_ref=plan["plan_ref"], confirm=True))
        self.assertEqual(op["status"], "succeeded")
        self.assertEqual(before, self.path.stat().st_mtime_ns)
        self.assertEqual(gw.invoke(self.grant, "options", {})["items"], [])

    def test_caddy_scoped_named_matcher(self):
        raw = """{
    on_demand_tls {
        ask http://127.0.0.1:10000/authorize
    }
}
https:// {
    @apps host *.example.org
    handle @apps {
        reverse_proxy 10.0.0.2:8080
    }
    @legacy host legacy.invalid
    handle @legacy {
        reverse_proxy 10.0.0.2:4000
    }
}
"""
        gw = self.current(raw, driver="caddy", handlers=[
            dict(matcher="apps", host="*.example.org", upstreams=["10.0.0.2:8080"])])
        view = gw.invoke(self.grant, "inspect", {})
        self.assertNotIn("legacy.invalid", str(view))
        self.assertNotIn("authorize", str(view))
        options = gw.invoke(self.grant, "options", {})
        route, = options["items"]
        self.adopt(gw, route["id"])
        self.assertEqual(raw.encode(), self.path.read_bytes())
        with self.assertRaises(ValueError):
            spec = dict(route["spec"], upstream="10.0.0.2:4000")
            gw.invoke(self.grant, "preview",
                      dict(intent="upsert", resources=[dict(kind="route", id=route["id"], spec=spec)]))
        with self.assertRaisesRegex(Rejected, "ownership_conflict"):
            gw.invoke(self.grant, "preview", dict(
                intent="adopt", resources=[dict(kind="listener", id="https-443")]))

    def test_nginx_generator_keeps_ownership_of_pool(self):
        raw = """# Managed by loom-devops-use
http {
    upstream pool_server {
        server internal:80 weight=1;
    }
    server {
        listen 8080;
        server_name internal.example;
        location ^~ / {
            proxy_pass http://pool_server;
        }
    }
    server {
        listen 8080;
        server_name another.example;
        location ^~ / {
            proxy_pass http://pool_server;
        }
    }
}
"""
        gw = self.current(raw, driver="nginx", hosts=["internal.example"])
        self.adopt(gw, "internal.example")
        self.assertEqual(self.path.read_bytes(), raw.encode())
        self.path.write_bytes(raw.replace("internal:80", "internal:81").encode())
        view = Gateway(self.config).invoke(self.grant, "inspect", {})
        self.assertNotIn("another.example", str(view))
        self.assertEqual(view["drift"], ["upstream/pool_server"])
        self.assertEqual([r["owner"] for r in view["resources"] if r["kind"] == "route"], ["site"])
        self.assertEqual([r["owner"] for r in view["resources"] if r["kind"] == "upstream"], ["external"])
        with self.assertRaises(ValueError):
            gw.invoke(self.grant, "preview", dict(
                intent="delete", resources=[dict(kind="route", id="internal.example")]))


if __name__ == "__main__":
    unittest.main()
