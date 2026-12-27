"""Narrow local gateway providers. Site paths and allowed targets never come from actions."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile


def check(ok):
    if not ok:
        raise ValueError("unsupported or stale gateway configuration")


def resource(kind, key, spec, protected=True):
    return dict(kind=kind, id=key, spec=spec, protected=protected)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def nginx(text, config):
    """Only project leaf virtual hosts from the native generated Nginx format."""
    check(text.startswith("# Managed by loom-devops-use\n"))
    pools = {}
    rows = []
    listeners = set()
    for name, body in re.findall(r"(?ms)^    upstream (pool_\w+) \{\n(.*?)^    \}$", text):
        check(name not in pools)
        members = re.findall(r"(?m)^        server ([a-zA-Z0-9_.-]+:\d+) ", body)
        check(members)
        pools[name] = members
    for body in re.findall(r"(?ms)^    server \{\n(.*?)^    \}$", text):
        hosts = re.findall(r"(?m)^        server_name ([a-z0-9.-]+);$", body)
        if len(hosts) != 1 or hosts[0].endswith(".invalid"):
            continue
        host = hosts[0]
        if host not in config.get("hosts", ()):
            continue
        port = re.findall(r"(?m)^        listen (\d+)(?: ssl)?;$", body)
        check(len(port) == 1)
        tls = " ssl;" in body
        scheme = "https" if tls else "http"
        listeners.add((port[0], scheme))
        names = sorted(set(re.findall(r"proxy_pass https?://(pool_\w+)", body)))
        paths = re.findall(r"(?m)^        location (?:= |\^~ )?(/[a-zA-Z0-9._/-]*) \{$", body)
        if not names or not paths:
            continue
        for name in names:
            check(name in pools)
            if not any(r["id"] == name for r in rows):
                rows.append(resource("upstream", name, dict(members=pools[name])))
        rows.append(resource("route", host, dict(host=host, protocol=scheme, port=int(port[0]),
                            path=", ".join(sorted(set(paths))), upstream=", ".join(names)), False))
    for port, scheme in sorted(listeners):
        rows.append(resource("listener", scheme+"-"+port, dict(port=int(port), protocol=scheme)))
    check(rows)
    return rows, {}


def caddy(text, config):
    """Pinned, named host handlers only. Never expose arbitrary directives or headers."""
    rows, spans = [], {}
    for index, entry in enumerate(config["handlers"], 1):
        matcher = entry["matcher"]
        check(re.fullmatch(r"[A-Za-z0-9_-]+", matcher))
        hosts = re.findall(r"(?m)^[ \t]*@"+matcher+r" host ([*a-zA-Z0-9.-]+)[ \t]*$", text)
        check(len(hosts) == 1 and hosts[0] == entry["host"])
        pattern = (r"(?m)^[ \t]*handle @"+matcher+r" \{\n[ \t]*reverse_proxy "
                   r"([a-zA-Z0-9.-]+:\d+)[ \t]*\n[ \t]*\}$")
        matches = list(re.finditer(pattern, text))
        check(len(matches) == 1)
        match = matches[0]
        upstream = match[1]
        check(upstream in entry["upstreams"] and 0 < int(upstream.rsplit(":",1)[1]) <= 65535)
        # Require the announced HTTPS listener to actually wrap the named handler.
        block = list(re.finditer(r"(?ms)^https:// \{\n.*?^\}$", text))
        check(any(b.start() <= match.start() < b.end() and "@"+matcher+" host " in b[0] for b in block))
        key = "https-"+str(index)
        spec = dict(host=hosts[0], protocol="https", port=443, path="/", upstream=upstream)
        if config.get("reload_unit") and len(entry["upstreams"]) > 1:
            spec["allowed_upstreams"] = entry["upstreams"]
        rows.append(resource("route", key, spec, False))
        spans[key] = (match.span(1), entry["upstreams"])
    check(rows)
    rows.append(resource("listener", "https-443", dict(port=443, protocol="https")))
    if re.search(r"(?m)^\s*on_demand_tls \{", text):
        rows.append(resource("certificate", "on-demand", dict(mode="on_demand_tls")))
    return rows, spans


class Adapter:
    def __init__(self, config):
        self.cfg = config

    def _rpc(self, action, **args):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(15)
            conn.connect(self.cfg["socket"])
            conn.sendall(json.dumps(dict(action=action, **args)).encode()+b"\n")
            conn.shutdown(socket.SHUT_WR)
            with conn.makefile("rb") as source:
                result = json.loads(source.readline(2**20))
        check(result.get("ok"))
        return result["data"]

    def _load(self):
        path = Path(self.cfg["file"])
        check(path.is_absolute() and not path.is_symlink() and path.is_file())
        data = path.read_bytes()
        check(len(data) <= 8 << 20)
        rows, spans = {"caddy": caddy, "nginx": nginx}[self.cfg["driver"]](data.decode(), self.cfg)
        check(len({(r["kind"],r["id"]) for r in rows}) == len(rows))
        return dict(fingerprint=digest(data), resources=rows), data, spans

    def inspect(self):
        if "socket" in self.cfg:
            return self._rpc("inspect")
        return self._load()[0]

    def _change(self, before, after, write):
        if "socket" in self.cfg:
            return self._rpc("apply" if write else "validate", before=before, after=after)
        current, data, spans = self._load()
        check(current["fingerprint"] == before["fingerprint"])
        def resources(obj):
            items = obj["resources"]
            result = {(r["kind"],r["id"]): (r["spec"], r.get("protected",False)) for r in items}
            check(len(result) == len(items))
            return result
        original, new = resources(current), resources(after)
        check(original == resources(before) and original.keys() == new.keys())
        changed = [k for k in original if original[k] != new[k]]
        if not changed:
            return dict(ok=True, traffic_changed=False)
        # Only explicitly delegated Caddy upstream selections may alter live bytes.
        # Nginx-generated pools stay with the native release writer.
        check(self.cfg["driver"] == "caddy" and len(changed) == 1)
        kind, key = changed[0]
        check(kind == "route" and key in spans)
        (start, end), targets = spans[key]
        dest = new[(kind,key)][0]["upstream"]
        check(isinstance(dest,str) and dest in targets and re.fullmatch(r"[a-zA-Z0-9.-]+:\d+", dest))
        check(int(dest.split(":")[-1]) not in (0,22,65533))
        unit = self.cfg["reload_unit"]
        check(re.fullmatch(r"[A-Za-z0-9_.-]+\.service", unit))
        text = data.decode()
        candidate = text[:start] + dest + text[end:]
        check(resources(dict(resources=caddy(candidate,self.cfg)[0])) == new)
        self._activate(candidate.encode(), data, unit, write)
        return dict(ok=True, traffic_changed=True)

    def _activate(self, candidate, data, unit, write):
        import fcntl
        path = Path(self.cfg["file"])
        binary = self.cfg["binary"]
        check(Path(binary).is_absolute())
        def run(*argv):
            subprocess.run(argv, timeout=10, check=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(path.parent/".edge-use.lock", "a") as lock, contextlib.ExitStack() as stack:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            check(path.read_bytes() == data)
            stat = path.stat()
            def prepare(raw):
                with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as tmp:
                    stack.callback(Path(tmp.name).unlink,missing_ok=True)
                    tmp.write(raw)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.fchown(tmp.fileno(),stat.st_uid,stat.st_gid)
                    os.fchmod(tmp.fileno(),stat.st_mode & 0o777)
                return tmp.name
            name = prepare(candidate)
            run(binary,"validate","--adapter","caddyfile","--config",name)
            if write:
                backup = prepare(data)
                check(path.read_bytes() == data)
                os.replace(name,path)
                def reload():
                    run("systemctl","kill","--kill-who=main","--signal=USR1",unit)
                    check(self.cfg.get("probe"))
                    run("curl","--fail","--max-time","4","--retry","2","--noproxy","*",
                        "--silent","--show-error","--proto","=https","--",self.cfg["probe"])
                try:
                    reload()
                except Exception:
                    if path.read_bytes()==candidate:
                        os.replace(backup,path)
                        reload()
                    raise

    def apply(self,before,after):
        return self._change(before, after, True)

    def validate(self,before,after):
        return self._change(before, after, False)

    def diagnose(self):
        if "socket" in self.cfg:
            return self._rpc("diagnose")
        snapshot = self.inspect()
        return dict(driver=self.cfg["driver"], readable=True, fingerprint=snapshot["fingerprint"],
                    traffic_verified=False)

    def traffic(self,limit):
        return dict(available=False, reason="traffic_source_not_configured")


def serve(config):
    """One request per systemd Accept=yes socket. Local config, never caller-supplied paths."""
    try:
        req = json.loads(sys.stdin.buffer.readline(2**20))
        engine = Adapter(config)
        op = req["action"]
        check(op in ("inspect","validate","apply","diagnose"))
        result = getattr(engine,op)(*([req["before"],req["after"]] if op in ("validate","apply") else []))
        print(json.dumps(dict(ok=True,data=result)), flush=True)
    except Exception:
        print('{"ok":false}', flush=True)


if __name__=="__main__":
    serve(json.loads(Path(sys.argv[1]).read_bytes()))
