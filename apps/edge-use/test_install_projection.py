"""Test offline without requiring a privileged host or socket unit."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import install_projection as install


def example(label):
    return json.loads((ROOT / "examples" / (label + ".json")).read_bytes())


class ProjectionInstaller(unittest.TestCase):
    def test_both_profiles_render_private_unprivileged_listeners(self):
        for label in ("caddy", "nginx"):
            profile = example(label)
            first = install.render(profile)
            self.assertEqual(first, install.render(profile))
            service = next(x.decode() for f, (x, _) in first.items() if f.name.endswith("@.service"))
            listener = next(x.decode() for f, (x, _) in first.items() if f.suffix == ".socket")
            for option in ["DynamicUser=yes", "NoNewPrivileges=yes", "PrivateNetwork=yes",
                           "ProtectSystem=strict", "StandardInput=socket", "StandardOutput=socket",
                           "RestrictAddressFamilies=AF_UNIX", "CapabilityBoundingSet=\n",
                           "LoadCredential=gateway:" + profile["adapter"]["file"]]:
                self.assertIn(option, service)
            for option in ["Accept=yes", "SocketMode=0600", "SocketUser=edge-use",
                           "ListenStream=/run/" + profile["name"] + ".sock"]:
                self.assertIn(option, listener)

    def test_public_nginx_projection_is_a_separate_read_only_mode(self):
        profile = example("nginx")
        adapter = profile["adapter"]
        adapter["public_proxy"] = True
        files = install.render(profile)
        policy = next(json.loads(x) for f, (x, _) in files.items() if f.name == "projection.json")
        self.assertEqual(policy, dict(driver="nginx", public_proxy=True, hosts=adapter["hosts"]))
        for override in ({"public_proxy": 1}, {"public_proxy": "yes"}, {"reload_unit": "nginx.service"}):
            with self.assertRaises(install.InstallError):
                install.render(dict(profile, adapter={**adapter, **override}))

    def test_origin_policy_is_for_public_nginx_only(self):
        profile = example("nginx")
        adapter = profile["adapter"]
        origin = dict(name="site-origin", members=["127.0.0.1:21001", "10.0.0.5:18080"])
        adapter["origin"] = origin
        with self.assertRaises(install.InstallError):
            install.validate(profile)
        adapter["public_proxy"] = True
        files = install.render(profile)
        policy = next(json.loads(x) for f, (x, _) in files.items() if f.name == "projection.json")
        self.assertEqual(policy["origin"], origin)
        for bad in (None, {}, dict(origin, file="/tmp/a"), dict(origin, name="../origin"),
                    dict(origin, name=""), dict(origin, members=[]), dict(origin, members="host:80"),
                    dict(origin, members=[False]), dict(origin, members=["host:80", "host:80"]),
                    dict(origin, members=["http://service:80"]), dict(origin, members=["../host:80"]),
                    dict(origin, members=["localhost:65533"]), dict(origin, members=["10.1.2.3:22"]),
                    dict(origin, members=["10.0.0.257:80"]), dict(origin, members=["10.1.2.3:99999"])):
            adapter["origin"] = bad
            with self.subTest(origin=bad), self.assertRaises(install.InstallError):
                install.validate(profile)
        caddy = example("caddy")
        caddy["adapter"]["origin"] = origin
        with self.assertRaises(install.InstallError):
            install.validate(caddy)

    def test_cannot_inject_other_units_or_enable_writes(self):
        profile = example("caddy")
        for field, value in [("user", "root"), ("name", "sshd"), ("name", "../tmp"),
                             ("user", "agent\nExecStart=/tmp/another")]:
            with self.assertRaises(install.InstallError):
                install.render({**profile, field: value})
        for overrides in [{"file": "/etc/caddy/file\nUser=root"}, {"file": "/etc/../other"},
                          {"reload_unit": "caddy.service"}, {"socket": "/run/x"}]:
            with self.assertRaises(install.InstallError):
                install.render(dict(profile, adapter={**profile["adapter"], **overrides}))
        profile["adapter"]["handlers"][0]["upstreams"] = ["10.0.0.2:65533"]
        with self.assertRaises(install.InstallError):
            install.render(profile)

    def test_credential_reader_has_no_absolute_host_configuration(self):
        profile = example("caddy")
        files = install.render(profile)
        data = {path.name: pair[0] for path, pair in files.items()}
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            for name in ("entry.py", "adapters.py"):
                (home / name).write_bytes(data[name])
            (home / "projection").write_bytes(data["projection.json"])
            self.assertNotIn(b"Caddyfile", data["projection.json"])
            (home / "gateway").write_bytes(
                b"https:// {\n    @approved host *.example.org\n    handle @approved {\n"
                b"        reverse_proxy 10.0.0.2:8080\n    }\n}\n")
            cmd = [sys.executable, "-IB", str(home / "entry.py")]
            env = dict(os.environ, CREDENTIALS_DIRECTORY=tmp)
            def call(req):
                result = subprocess.run(cmd, input=json.dumps(req).encode(), capture_output=True,
                                        timeout=10, check=True, env=env)
                return json.loads(result.stdout)
            result = call({"action": "inspect"})
            self.assertTrue(result["ok"])
            self.assertEqual(result["data"]["resources"][0]["spec"]["host"], "*.example.org")
            self.assertEqual(call({"action": "unknown"}), {"ok": False})

    def test_existing_installation_does_not_tolerate_replacement(self):
        with TemporaryDirectory() as tmp, patch.object(install, "trusted"):
            root = Path(tmp) / "adapter"
            root.mkdir()
            file = root / "entry.py"
            file.write_bytes(b"app")
            files = {file: (b"app", file.stat().st_mode & 0o777)}
            self.assertTrue(install.existing(root, files))
            file.write_bytes(b"changed")
            with self.assertRaisesRegex(install.InstallError, "conflict"):
                install.existing(root, files)


if __name__ == "__main__":
    unittest.main()
