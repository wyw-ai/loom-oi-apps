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

    def test_nginx_explicit_bind(self):
        from adapters import nginx
        raw = """# Managed by loom-devops-use
    upstream pool_server {
        server internal:80 weight=1;
    }
    server {
        listen ADDRESS;
        server_name internal.example;
        location / {
            proxy_pass http://pool_server;
        }
    }
"""
        def project(bind):
            return nginx(raw.replace("ADDRESS", bind), {"hosts": ["internal.example"]})[0]
        for bind, protocol in (("192.0.2.15:8123", "http"), ("[::1]:8123 ssl", "https")):
            route, = [r for r in project(bind) if r["kind"] == "route"]
            self.assertEqual(route["spec"]["port"], 8123)
            self.assertEqual(route["spec"]["protocol"], protocol)
        for invalid in ("999.0.2.15:8080", "example:8080", "0", "65536",
                        "8080;\n        listen 192.0.2.15:8081"):
            with self.assertRaises(ValueError):
                project(invalid)

    def test_public_nginx_sslvhosts_projection(self):
        raw = """# deliberately no native generator marker
map $http_upgrade $connection_upgrade { default upgrade; '' close; }
server {
    listen 80; listen [::]:80;
    server_name first.example.org second.example.org;
    return 301 https://$host$request_uri;
}
server {
    listen 0.0.0.0:443 ssl http2; listen [::]:443 ssl default_server;
    server_name first.example.org legacy.example.org
                second.example.org;
    ssl_certificate_key /srv/private/key.pem;
    location / {
        # proxy_pass http://other.internal:8070;
        proxy_set_header X-Private "proxy_pass http://other.internal:8070; }";
        proxy_pass http://127.0.0.1:21001;
    }
}
server { listen 443 ssl; server_name other.example.org; location / { proxy_pass http://ignored:8000; } }
"""
        policy = dict(driver="nginx", public_proxy=True, hosts=[
            "second.example.org", "first.example.org", "missing.example.org"])
        gw = self.current(raw, **policy)
        view = gw.invoke(self.grant, "inspect", {})
        for secret in ("key.pem", "ignored", "legacy", "missing", "other.internal", "other.example.org"):
            self.assertNotIn(secret, str(view))
        rows = {(r["kind"], r["id"]): r for r in view["resources"]}
        self.assertEqual(set(rows), {("listener", "https-443"), ("upstream", "127.0.0.1:21001"),
                                     ("route", "first.example.org"), ("route", "second.example.org")})
        self.assertTrue(all(r["protected"] == (r["kind"] != "route") for r in rows.values()))
        self.assertEqual(rows["route", "first.example.org"]["spec"], dict(
            host="first.example.org", path="/", protocol="https", port=443, upstream="127.0.0.1:21001"))
        self.grant["adopt"] = ["route/first.example.org"]
        self.adopt(gw, "first.example.org")
        self.assertEqual(self.path.read_bytes(), raw.encode())
        self.path.write_bytes(raw.replace("127.0.0.1:21001", "10.0.2.17:8000").encode())
        updated = gw.invoke(self.grant, "inspect", dict(kind="route", id="first.example.org"))
        route, = updated["resources"]
        self.assertEqual(route["owner"], "site")
        self.assertEqual(route["spec"]["upstream"], "10.0.2.17:8000")
        self.assertIn("route/first.example.org", updated["drift"])

    def test_public_nginx_host_map_named_pool_and_exact_precedence(self):
        from adapters import nginx
        raw = """http {
    map $host $destination {
        hostnames;
        default catchall:12345;
        one.example.org my_pool;
        *.example.org internal:8080;
    }
    upstream my_pool { server 10.1.0.1:2345 weight=1; server 10.1.0.2:2345 backup; }
    upstream legacy { server legacy:10001; }
    server { listen 443 ssl; server_name *.example.org;
        location ^~ / { proxy_pass http://${destination}$request_uri; } }
    server { listen 443 ssl; server_name two.example.org;
        location / { proxy_pass http://localhost:8088/; } }
}"""
        hosts = ["one.example.org", "two.example.org", "three.example.org", "example.org", "elsewhere.org"]
        rows, spans = nginx(raw, dict(public_proxy=True, hosts=hosts))
        self.assertEqual(spans, {})
        self.assertNotIn("legacy", str(rows))
        self.assertNotIn("catchall", str(rows))
        self.assertEqual({r["id"]: r["spec"]["upstream"] for r in rows if r["kind"] == "route"}, {
            "one.example.org": "my_pool", "two.example.org": "localhost:8088",
            "three.example.org": "internal:8080"})
        self.assertEqual(next(r["spec"] for r in rows if r["id"] == "my_pool"),
                         {"members": ["10.1.0.1:2345", "10.1.0.2:2345"]})

    def test_public_origin_keeps_route_ownership_when_switching_and_reverting(self):
        host = "one.example.org"
        frp, vpn = "127.0.0.1:21001", "10.1.0.2:18080"
        policy = dict(driver="nginx", public_proxy=True, hosts=[host],
                      origin=dict(name="site-origin", members=[frp, vpn]))
        before = ("server { listen 443 ssl; server_name one.example.org;"
                  " location / { proxy_pass http://" + frp + "; } }")
        # Other hosts continue to use their own targets outside the projection.
        after = ("map $host $backend { default other:12345; one.example.org " + vpn + "; }\n"
                 + before.replace(host, "*.example.org").replace(frp, "$backend"))
        self.grant.update(kinds=["route"], keys=["route/" + host])
        gw = self.current(before, **policy)
        self.adopt(gw, host)
        original = gw.invoke(self.grant, "inspect", {})
        release = gw.invoke(self.grant, "preview", dict(
            intent="release", resources=[dict(kind="route", id=host)]))
        self.path.write_bytes(after.encode())
        with self.assertRaisesRegex(Rejected, "stale_plan"):
            gw.invoke(self.grant, "apply", dict(plan_ref=release["plan_ref"], confirm=True))
        for text, actual, changed in [(after, vpn, True), (before, frp, False)]:
            self.path.write_bytes(text.encode())
            view = Gateway(self.config).invoke(self.grant, "inspect", {})
            self.assertEqual(view["drift"], [])
            self.assertEqual(view["resources"], original["resources"])
            self.assertEqual(view["revision"], original["revision"])
            self.assertEqual(view["fingerprint"] != original["fingerprint"], changed)
            route, = view["resources"]
            self.assertEqual(route["owner"], "site")
            self.assertEqual(route["spec"]["upstream"], "site-origin")
            self.assertNotIn(actual, str(view))
            full = gw.invoke(dict(owner="admin", actions=["inspect"]), "inspect", {})
            upstream, = [r for r in full["resources"] if r["kind"] == "upstream"]
            self.assertTrue(upstream["protected"])
            self.assertEqual(upstream["id"], "site-origin")
            self.assertEqual(upstream["spec"]["members"], [actual])
            self.assertEqual(full["drift"], ["upstream/site-origin"] if changed else [])

    def test_public_origin_validates_all_projected_members_and_paths(self):
        from adapters import nginx
        raw = """upstream primary { server 127.0.0.1:8000; server 10.0.0.1:9000 backup; }
server { listen 443 ssl; server_name one.example.org;
    location / { proxy_pass http://primary; } }"""
        origin = dict(name="origin", members=["127.0.0.1:8000", "10.0.0.1:9000"])
        cfg = dict(hosts=["one.example.org"], public_proxy=True, origin=origin)
        rows, _ = nginx(raw, cfg)
        self.assertEqual(next(r["spec"]["members"] for r in rows if r["kind"] == "upstream"),
                         origin["members"])
        for bad in (raw.replace("10.0.0.1", "10.0.0.2"),
                    raw.replace("primary;", "other:8080;"),
                    raw[:-1] + "location /ts { proxy_pass http://other:8443; } }",
                    raw[:-1] + "location /alt { proxy_pass http://127.0.0.1:8000; } }"):
            with self.subTest(config=bad), self.assertRaises(ValueError):
                nginx(bad, cfg)
        for invalid in (dict(cfg, public_proxy=False), dict(cfg, origin=None),
                        dict(cfg, origin=dict(origin, members=["127.0.0.1:8000"]))):
            with self.assertRaises(ValueError):
                nginx(raw, invalid)

    def test_public_nginx_requires_explicit_unambiguous_target(self):
        from adapters import nginx
        raw = """server { listen 443 ssl; server_name one.example.org;
    location / { proxy_pass http://127.0.0.1:8000; } }"""
        config = dict(hosts=["one.example.org"], public_proxy=True)
        for opts in (dict(hosts=config["hosts"]), dict(config, public_proxy="true"),
                     dict(config, hosts=["one"]), dict(config, hosts=["*.example.org"])):
            with self.assertRaises(ValueError):
                nginx(raw, opts)
        for candidate in [raw + raw, raw[:-1], raw.replace("one.example.org", "_"),
                          raw.replace("one.example.org", "one.example.org.legacy"),
                          raw.replace("one.example.org", "~.*"),
                          raw.replace("127.0.0.1:8000", "$unresolved"),
                          raw.replace("127.0.0.1:8000", "127.0.0.1:65533"),
                          raw.replace("127.0.0.1:8000", "username:password@host.example:8000"),
                          raw.replace("443 ssl", "999.0.0.1:443 ssl"),
                          'map $host $dest { include /etc/other; }' + raw.replace("127.0.0.1:8000", "$dest")]:
            with self.assertRaises(ValueError):
                nginx(candidate, config)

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
