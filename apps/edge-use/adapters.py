"""Narrow local gateway providers. Site paths and allowed targets never come from actions."""
import contextlib
import hashlib
import ipaddress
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


def _nginx_directives(text):
    """Parse only the block structure. Quoted arguments and comments cannot add directives."""
    token = re.compile(r'''\s+|#[^\n]*|[{};]|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|(?:\${\w+}|\\.|[^\s;{}"'#\\])+''')
    root, stack, args = [], [], []
    block, pos = root, 0
    while pos < len(text):
        match = token.match(text, pos)
        check(match is not None)
        pos = match.end()
        value = match[0]
        if value.isspace() or value.startswith("#"):
            continue
        if value == "}":
            check(stack and not args)
            block = stack.pop()
        elif value in (";", "{"):
            check(args)
            child = [] if value == "{" else None
            block.append((args, child))
            args = []
            if child is not None:
                check(len(stack) < 32)
                stack.append(block)
                block = child
        else:
            args.append(value[1:-1] if value[0] in "\"'" else value)
    check(not args and not stack)
    return root


def _nginx_endpoint(value):
    parts = re.fullmatch(r"([a-zA-Z0-9_.-]+|\[[a-fA-F0-9:]+\]):([0-9]{1,5})", value)
    check(parts and 1 <= int(parts[2]) <= 65535 and int(parts[2]) not in (22, 65533))
    if parts[1].startswith("[") or re.fullmatch(r"[0-9.]+", parts[1]):
        ipaddress.ip_address(parts[1].strip("[]"))
    return value


def _name_match(host, name, masks=True):
    """Rank literal names before the longest explicit leading wildcard. Never infer a default."""
    name = name.lower()
    if host == name or (masks and name == "." + host):
        return len(host) + 1
    if masks and name.startswith(("*.", ".")):
        suffix = name.lstrip("*")
        if host.endswith(suffix):
            return len(suffix)
    return 0


def _map_target(host, table):
    # Restrict mapping to literal server endpoints in a local map of $host.
    # No includes, expression evaluation, or regex-based routing.
    masks = any(d == ["hostnames"] for d, _ in table)
    matches = []
    for row, body in table:
        if row == ["hostnames"]:
            continue
        check(body is None and len(row) == 2 and row[0] != "include" and not row[0].startswith("~"))
        rank = _name_match(host, row[0], masks)
        if rank or row[0] == "default":
            matches.append((rank, row[1]))
    check(matches)
    rank, value = max(matches)
    check(sum(i == rank for i, _ in matches) == 1 and "$" not in value)
    return value


def _nginx_proxy(host, value, pools, maps):
    value = re.sub(r"\$(?:request_uri|\{request_uri\})$", "", value)

    def resolve(m):
        name = m[1] or m[2]
        check(name in maps)
        return _map_target(host, maps[name])

    value = re.sub(r"\$(?:(\w+)|\{(\w+)\})", resolve, value)
    match = re.fullmatch(r"https?://([^/?#]+)/?", value)
    check(match)
    target = match[1]
    if target in pools:
        check(re.fullmatch(r"[a-zA-Z0-9_.-]{1,200}", target) and ".." not in target)
        members = []
        for row, body in pools[target]:
            check(row[0] != "include")
            if row[0] == "server":
                check(body is None and len(row) >= 2)
                members.append(_nginx_endpoint(row[1]))
        check(members)
    else:
        members = [_nginx_endpoint(target)]
    if target.startswith("["):
        target = "ipv6-" + digest(target.encode())[:24]
    return target, members


def _nginx_bind(row):
    check(len(row) >= 2)
    match = re.fullmatch(r"(?:(\*|[0-9.]+|\[[0-9a-fA-F:]+\]):)?([0-9]{1,5})", row[1])
    check(match and 1 <= int(match[2]) <= 65535)
    if match[1] and match[1] != "*":
        ipaddress.ip_address(match[1].strip("[]"))
    return int(match[2]), "https" if "ssl" in row[2:] else "http"


def nginx_origin(config):
    """One explicitly named source, with a local allowlist of possible members."""
    if "origin" not in config:
        return None
    origin = config["origin"]
    check(config.get("public_proxy") is True and isinstance(origin, dict)
          and set(origin) == {"name", "members"})
    name, members = origin["name"], origin["members"]
    check(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}", name)
          and ".." not in name)
    check(isinstance(members, list) and members)
    for endpoint in members:
        check(isinstance(endpoint, str) and len(endpoint) <= 260)
        _nginx_endpoint(endpoint)
        host, port = endpoint.rsplit(":", 1)
        check(port == str(int(port)))
        if not host.startswith("["):
            check(all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                      for label in host.split(".")))
    check(len(set(members)) == len(members))
    return name, frozenset(members)


def _nginx_public(text, hosts, origin=None):
    """Read allowlisted vhosts, keeping credentials, redirects and unrelated targets out."""
    check(isinstance(hosts, list) and hosts and all(
        isinstance(h, str) and len(h) <= 200 and "." in h and all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in h.split(".")) for h in hosts))
    root = _nginx_directives(text)
    blocks = root + [d for args, body in root if args == ["http"] and body for d in body]
    pools, maps, selected = {}, {}, {}
    for args, body in blocks:
        if args[0] == "upstream" and body is not None:
            check(len(args) == 2 and args[1] not in pools)
            pools[args[1]] = body
        if args[:2] == ["map", "$host"] and body is not None:
            check(len(args) == 3 and re.fullmatch(r"\$\w+", args[2]) and args[2][1:] not in maps)
            maps[args[2][1:]] = body
        if args != ["server"] or not body:
            continue
        names = [h for row, _ in body if row[0] == "server_name" for h in row[1:]]
        for host in set(hosts):
            rank = max((_name_match(host, name) for name in names), default=0)
            if not rank:
                continue
            binds = {_nginx_bind(row) for row, _ in body if row[0] == "listen"}
            check(len(binds) == 1)
            entry = (host, *next(iter(binds)))
            selected.setdefault(entry, []).append((rank, body))

    routes, targets, listeners = {}, {}, set()
    for (host, port, scheme), candidates in sorted(selected.items()):
        best = max(rank for rank, _ in candidates)
        choices = [body for rank, body in candidates if rank == best]
        check(len(choices) == 1)
        paths, backends = set(), set()
        for location, children in choices[0]:
            if location[0] != "location" or not children:
                continue
            for row, _ in children:
                if row[0] != "proxy_pass":
                    continue
                check(len(location) == 2 or (len(location) == 3 and location[1] in ("=", "^~")))
                check(re.fullmatch(r"/[a-zA-Z0-9._/-]*", location[-1]) and len(row) == 2)
                target, members = _nginx_proxy(host, row[1], pools, maps)
                if origin:
                    # Keep route ownership stable across line changes. A single
                    # origin must resolve identically on every selected path.
                    target, allowed = origin
                    check(allowed.issuperset(members))
                check(targets.setdefault(target, members) == members)
                backends.add(target)
                paths.add(location[-1])
        if not paths:
            continue  # standalone HTTP redirects and certificate challenges
        check(host not in routes)
        listeners.add((port, scheme))
        routes[host] = dict(host=host, protocol=scheme, port=port, path=", ".join(sorted(paths)),
                            upstream=", ".join(sorted(backends)))
    check(routes)
    rows = [resource("route", name, spec, False) for name, spec in sorted(routes.items())]
    rows.extend(resource("upstream", name, dict(members=v)) for name, v in sorted(targets.items()))
    rows.extend(resource("listener", f"{s}-{p}", dict(port=p, protocol=s)) for p, s in sorted(listeners))
    return rows, {}


def nginx(text, config):
    """Native generated Nginx by default. Existing public sites must opt in."""
    check(type(config.get("public_proxy", False)) is bool)
    origin = nginx_origin(config)
    if config.get("public_proxy"):
        return _nginx_public(text, config["hosts"], origin)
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
        directives = re.findall(r"(?m)^        listen (.*);$", body)
        check(len(directives) == 1)
        match = re.fullmatch(r"(?:(\d+(?:\.\d+){3}|\[[0-9a-fA-F:]+\]):)?(\d{1,5})( ssl)?", directives[0])
        check(match is not None)
        address, port, tls = match.groups()
        if address:
            ipaddress.ip_address(address.strip("[]"))
        check(1 <= int(port) <= 65535)
        scheme = "https" if tls else "http"
        listeners.add((port, scheme))
        names = sorted(set(re.findall(r"proxy_pass https?://(pool_\w+)", body)))
        paths = re.findall(r"(?m)^        location (?:= |\^~ )?(/[a-zA-Z0-9._/-]*) \{$", body)
        if not names or not paths:
            continue
        for name in names:
            check(name in pools)
            if not any(r["id"] == name for r in rows):
                rows.append(resource("upstream", name, dict(members=pools[name])))
        rows.append(resource("route", host, dict(host=host, protocol=scheme, port=int(port),
                            path=", ".join(sorted(set(paths))), upstream=", ".join(names)), False))
    for port, scheme in sorted(listeners):
        rows.append(resource("listener", scheme+"-"+port, dict(port=int(port), protocol=scheme)))
    check(rows)
    return rows, {}


def caddy(text, config):
    """Pinned, named host handlers only. Never expose arbitrary directives or headers."""
    check("origin" not in config)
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
        fingerprint = digest(data)
        if "switch" in self.cfg:
            # The host-side writer must be installed separately. Neither the
            # OIApp package nor the projection installer grants this ability.
            from nginx_switch import Switch
            fingerprint = Switch(self.cfg).project(rows, data)
        return dict(fingerprint=fingerprint, resources=rows), data, spans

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
        if self.cfg["driver"] == "nginx" and "switch" in self.cfg:
            from nginx_switch import Switch
            return Switch(self.cfg).change(before, after, data, changed, write)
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

    def verify_switch(self, observed):
        if "socket" in self.cfg:
            return self._rpc("verify_switch", observed=observed)
        check("switch" in self.cfg)
        from nginx_switch import Switch
        view = self.inspect()
        check(view["fingerprint"] == observed["fingerprint"])
        return Switch(self.cfg).verify(view)

    def diagnose(self):
        if "socket" in self.cfg:
            return self._rpc("diagnose")
        snapshot = self.inspect()
        if "switch" in self.cfg:
            check_result = self.verify_switch(snapshot)
            return dict(driver="nginx", readable=True, fingerprint=snapshot["fingerprint"],
                        traffic_verified=False, local_probe="passed", checked_hosts=check_result["checked_hosts"])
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
        check(op in ("inspect","validate","apply","diagnose","verify_switch"))
        if op == "verify_switch":
            result = engine.verify_switch(req["observed"])
        else:
            result = getattr(engine,op)(*([req["before"],req["after"]] if op in ("validate","apply") else []))
        print(json.dumps(dict(ok=True,data=result)), flush=True)
    except Exception:
        print('{"ok":false}', flush=True)


if __name__=="__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    serve(json.loads(Path(sys.argv[1]).read_bytes()))
