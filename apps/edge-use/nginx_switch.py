"""Optional Linux host adapter for one existing, dedicated HTTP upstream.

Only the local profile, never an OI action, supplies paths, probes and members.
The Nginx dump, site text and process details never leave the host.
"""
from contextlib import contextmanager
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import time

from adapters import _nginx_directives, check, digest, nginx_origin


def _files(raw):
    headers = list(re.finditer(rb"(?m)^# configuration file (/[^:\r\n]+):\n", raw))
    check(headers and headers[0].start() == 0)
    files = {}
    for index, header in enumerate(headers):
        path = Path(header[1].decode())
        check(path not in files and ".." not in path.parts)
        end = headers[index+1].start() if index+1 < len(headers) else len(raw)
        disk = path.read_bytes()
        check(raw[header.end():end] in (disk, disk + b"\n"))
        files[path] = disk
    return files


def _walk(rows):
    for args, body in rows:
        yield args
        if body:
            yield from _walk(body)


def _http(tree):
    """Follow only includes actually expanded by nginx -T, in the one HTTP block."""
    main = next(iter(tree))
    blocks = [body for args, body in tree[main] if args == ["http"]]
    check(len(blocks) == 1 and blocks[0])
    visited = {main}

    def expand(path, rows):
        for args, body in rows:
            if args[0] == "include":
                match = main.parent / args[1]
                for child in tree:
                    if child.parent == match.parent and child.match(match.name):
                        check(child not in visited)
                        visited.add(child)
                        yield from expand(child, tree[child])
            else:
                yield path, args, body
    yield from expand(main, blocks[0])


def _exclusive(files, site, pool, hosts, old):
    """Reject shared pools, implicit defaults, nested or variable consumers."""
    tree = {path: _nginx_directives(data.decode()) for path, data in files.items()}
    declarations, refs = 0, 0
    covered, bindings, defaults = set(), set(), set()
    for path, args, body in _http(tree):
        if args == ["upstream", pool]:
            check(path == site and body)
            check([r for r, _ in body if r[0] == "server"] == [["server", old]])
            check(all(r[0] in {"server", "keepalive", "keepalive_requests", "keepalive_timeout",
                               "keepalive_time"} and b is None for r, b in body))
            declarations += 1
        if args != ["server"] or not body:
            continue
        names = [h.lower() for r, _ in body if r[0] == "server_name" for h in r[1:]]
        listeners = [r[1:] for r, _ in body if r[0] == "listen"]
        uses = [r for location, children in body if location == ["location", "/"] and children
                for r, _ in children if r[0] == "proxy_pass" and len(r) == 2
                and r[1] in ("http://" + pool, "http://" + pool + "/", "http://" + pool + "$request_uri")]
        for listen in listeners:
            if "ssl" not in listen or "quic" in listen:
                continue
            tag = {"443": "v4", "*:443": "v4", "0.0.0.0:443": "v4", "[::]:443": "v6"}.get(listen[0])
            default = bool({"default", "default_server"} & set(listen))
            if uses:
                check(tag and not default and "ipv6only=off" not in listen)
                bindings.add(tag)
            elif default and tag:
                check(not hosts.intersection(names))
                defaults.add(tag)
            elif tag:
                check(not hosts.intersection(names))
        if not uses:
            continue
        check(path == site and len(uses) == 1 and names and set(names) <= hosts
              and not covered.intersection(names) and listeners
              and all("ssl" in row and "quic" not in row for row in listeners))
        # SSL option includes are common. Never accept routing via nested snippets.
        for row in _walk(body):
            if row[0] == "include":
                snippet = next(iter(tree)).parent / row[1]
                check(snippet in tree and all(r[0].startswith("ssl_") and b is None
                                              for r, b in tree[snippet]))
        covered.update(names)
        refs += 1
    check(declarations == 1 and hosts == covered and bindings and bindings <= defaults and "v4" in bindings)
    # An unrecognised reference anywhere (including a different protocol or a
    # commented-out directive) makes automated ownership ambiguous.
    check(sum(raw.lower().count(pool.lower().encode()) for raw in files.values()) == refs + 1)
    for rows in tree.values():
        for row in _walk(rows):
            if row[0].endswith("_pass") and len(row) > 1:
                value = row[1].removeprefix("http://").removeprefix("https://").split("/")[0]
                check("$" not in value.removesuffix("$request_uri") and value != "$request_uri")
            if row[0] == "worker_shutdown_timeout":
                check(row[1:] in (["0"], ["0s"], ["0ms"]))
    return tree


def _replace(data, pool, old, new):
    rows = _nginx_directives(data.decode())
    matches = [body for args, body in rows if args == ["upstream", pool]]
    check(len(matches) == 1 and matches[0])
    members = [r for r, _ in matches[0] if r[0] == "server"]
    check(members == [["server", old]])
    members[0][1] = new
    # Compare the parsed trees in addition to checking the one exact byte edit.
    candidate, count = re.subn(rb"(?<!\w)(server\s+)" + re.escape(old.encode()) + rb"(?=\s*;)",
                                lambda m: m[1] + new.encode(), data)
    check(count == 1 and _nginx_directives(candidate.decode()) == rows)
    return candidate


def _start(proc):
    return int((proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()[19])


def _identity(binary, main, pidfile):
    pid = int(pidfile.read_text())
    check(pid > 1)
    proc = Path("/proc") / str(pid)
    check(os.path.samefile(proc / "exe", binary))
    check(all(os.path.samefile(proc / "ns" / ns, Path("/proc/self/ns") / ns)
              for ns in ("net", "pid")))
    title = (proc / "cmdline").read_bytes().rstrip(b"\0").decode()
    match = re.fullmatch(r"nginx: master process (?:/[^ ]*/)?nginx(?: -c ([^ ]+))?(?: -e stderr)?"
                         r"(?: -g daemon on; master_process on;)?", title)
    check(match and (match[1] or "/etc/nginx/nginx.conf") == str(main))
    workers = []
    for child in (proc / "task" / str(pid) / "children").read_text().split():
        path = proc.parent / str(int(child))
        try:
            if (path / "cmdline").read_bytes().rstrip(b"\0") == b"nginx: worker process":
                workers.append((int(child), _start(path)))
        except FileNotFoundError:
            continue
    check(workers)
    return (pid, _start(proc)), tuple(sorted(workers))


def _check_fresh(tree, changed, workers):
    """Refuse staged edits, certificate renewals and removed include files."""
    base = next(iter(tree)).parent
    watched = set(tree)
    for rows in tree.values():
        for row in _walk(rows):
            if row[0] in {"ssl_certificate", "ssl_certificate_key", "ssl_client_certificate",
                          "ssl_trusted_certificate", "ssl_dhparam", "ssl_crl", "ssl_stapling_file"}:
                check(len(row) == 2 and "$" not in row[1] and ":" not in row[1])
                watched.add(base / row[1])
            if row[0] == "include" and re.search(r"[*?\[]", row[1]):
                directory = (base / row[1]).parent
                check(not re.search(r"[*?\[]", str(directory)))
                watched.add(directory)
    boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    cutoff = boot + min(start for _, start in workers) / os.sysconf("SC_CLK_TCK")
    stamps = []
    for path in sorted(watched):
        for item in (path.lstat(), path.stat()):
            if path not in changed:
                check(max(item.st_mtime, item.st_ctime) < cutoff)
            stamps.append((str(path), item.st_ino, item.st_ctime_ns, item.st_mtime_ns))
    return stamps


def _probe(host, path, endpoint):
    if endpoint:
        address, port = endpoint.rsplit(":", 1)
        client = http.client.HTTPConnection(address.strip("[]"), int(port), timeout=2)
    else:
        # Force a new connection to this listener. TLS must verify the real SNI.
        client = http.client.HTTPSConnection(host, 443, timeout=2)
        conn = socket.create_connection(("127.0.0.1", 443), timeout=2)
        try:
            client.sock = ssl.create_default_context().wrap_socket(conn, server_hostname=host)
        except Exception:
            conn.close()
            raise
    try:
        client.request("GET", path, headers={"Host": host, "X-Forwarded-Proto": "https", "Connection": "close"})
        reply = client.getresponse()
        check(reply.status == 200 and reply.read(1))
    finally:
        client.close()


@contextmanager
def _lock(path):
    import fcntl
    # Keep the lock across replacement of the site inode.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _atomic(path, expected, content):
    st = path.lstat()
    check(not path.is_symlink() and st.st_nlink == 1)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".edge-use-", delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(content)
            tmp.flush()
            os.fchown(tmp.fileno(), st.st_uid, st.st_gid)
            shutil.copystat(path, name)
            os.fsync(tmp.fileno())
            check(path.lstat().st_ctime_ns == st.st_ctime_ns and path.read_bytes() == expected)
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Switch:
    def __init__(self, config):
        check(config["driver"] == "nginx" and config.get("public_proxy") is True)
        policy = config["switch"]
        check(isinstance(policy, dict) and set(policy) == {"owner", "binary", "main", "pid", "probes"})
        self.pool, self.allowed = nginx_origin(config)
        check(len(self.allowed) >= 2)
        for endpoint in self.allowed:
            ipaddress.ip_address(endpoint.rsplit(":", 1)[0].strip("[]"))
        self.owner = policy["owner"]
        check(re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", self.owner) and self.owner != "external")
        self.probes = policy["probes"]
        check(isinstance(self.probes, dict) and self.probes and set(self.probes) == set(config["hosts"]))
        check(all(re.fullmatch(r"/[a-zA-Z0-9._/-]*", path) and ".." not in path
                  for path in self.probes.values()))
        self.path = Path(config["file"])
        self.binary, self.main, self.pid = (Path(policy[k]) for k in ("binary", "main", "pid"))
        check(all(p.is_absolute() and ".." not in p.parts for p in (self.path, self.binary, self.main, self.pid)))
        check(self.binary.name == "nginx")
        self.policy_stamp = digest(json.dumps(config, sort_keys=True).encode())

    def _dump(self):
        # Nginx opens its compiled-in error log even before parsing -c. Never
        # write that log during validation, particularly on shared hosts.
        run = subprocess.run([self.binary, "-T", "-c", self.main, "-e", "stderr"], capture_output=True,
                             stdin=subprocess.DEVNULL, check=True, timeout=6)
        check(not re.search(rb"\[(?:alert|emerg|warn|crit|error)\]", run.stderr))
        files = _files(run.stdout)
        check(next(iter(files)) == self.main)
        return files

    def _identity(self):
        return _identity(self.binary, self.main, self.pid)

    def _snapshot(self, data, member):
        files = self._dump()
        sites = [k for k in files if k.resolve() == self.path]
        check(len(sites) == 1 and files[sites[0]] == data)
        site = sites[0]
        tree = _exclusive(files, site, self.pool, set(self.probes), member)
        pidfiles = [Path(r[1]) for r, _ in tree[self.main] if r[0] == "pid"]
        check((pidfiles or [Path("/run/nginx.pid")]) == [self.pid])
        master, workers = self._identity()
        stamps = _check_fresh(tree, set(), workers)
        binding = [self.policy_stamp, master, workers, stamps, [(str(k), digest(v)) for k, v in files.items()]]
        return digest(json.dumps(binding).encode()), master, workers, files, site

    def project(self, rows, data):
        upstream, = [r for r in rows if r["kind"] == "upstream"]
        check(upstream["id"] == self.pool)
        member, = upstream["spec"]["members"]
        check(member in self.allowed)
        # Only this existing upstream can ever be selected. No listener, route,
        # config path, shell command or additional member is a tool parameter.
        upstream.update(protected=False)
        upstream["spec"].update(allowed_members=sorted(self.allowed), routes=sorted(self.probes))
        return self._snapshot(data, member)[0]

    def _probe(self, endpoint=None):
        for host, path in self.probes.items():
            _probe(host, path, endpoint)

    def verify(self, view):
        upstream, = [r for r in view["resources"] if r["kind"] == "upstream"]
        member, = upstream["spec"]["members"]
        check(member in self.allowed)
        self._probe(member)
        self._probe()
        check(self._snapshot(self.path.read_bytes(), member)[0] == view["fingerprint"])
        return dict(ok=True, checked_hosts=len(self.probes))

    def _reload(self, master, files, site, expected_workers=None):
        # nginx -T also performs the full syntax test. Never send a signal if
        # an unrelated file changed between validation and activation.
        check(list(self._dump().items()) == list(files.items()))
        fd = os.pidfd_open(master[0])
        try:
            identity, workers = self._identity()
            check(identity == master and (expected_workers is None or expected_workers == workers))
            tree = {k: _nginx_directives(data.decode()) for k, data in files.items()}
            _check_fresh(tree, {site, self.path.parent}, workers)
            # Separate the candidate's ctime from the next worker start tick.
            time.sleep(.05)
            signal.pidfd_send_signal(fd, signal.SIGHUP)
        finally:
            os.close(fd)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            time.sleep(.1)
            identity, active = self._identity()
            check(identity == master)
            if active and not set(active).intersection(workers):
                time.sleep(.2)
                check(self._identity() == (identity, active))
                return
        raise ValueError("nginx workers did not change")

    def change(self, before, after, data, changed, write):
        check(changed == [("upstream", self.pool)])
        original, target = [{(r["kind"], r["id"]): r for r in snap["resources"]}
                            for snap in (before, after)]
        old, new = original[changed[0]], target[changed[0]]
        for rows in (original, target):
            check(rows[changed[0]]["owner"] == self.owner
                  and all(rows["route", host]["owner"] == self.owner for host in self.probes))
        source, = old["spec"]["members"]
        dest, = new["spec"]["members"]
        check(dest in self.allowed and source in self.allowed and source != dest)
        check(new == dict(old, spec=dict(old["spec"], members=[dest])))
        candidate = _replace(data, self.pool, source, dest)
        self._probe(source)
        self._probe(dest)
        self._probe()
        with _lock(self.path):
            guard, master, workers, files, site = self._snapshot(data, source)
            check(guard == before["fingerprint"])
            self._preflight(master)
            expected = {**files, site: candidate}
            _exclusive(expected, site, self.pool, set(self.probes), dest)
            if not write:
                return dict(ok=True, traffic_changed=False, switch_ready=True, checked_hosts=len(self.probes))
            try:
                _atomic(self.path, data, candidate)
                self._reload(master, expected, site, workers)
                self._probe()
                check(self._snapshot(candidate, dest)[1] == master)
            except Exception:
                if self.path.read_bytes() == candidate and self._identity()[0] == master:
                    _atomic(self.path, candidate, data)
                    self._reload(master, files, site)
                    self._probe()
                raise
        return dict(ok=True, traffic_changed=True, checked_hosts=len(self.probes))

    def _preflight(self, master):
        check(self.path.is_file() and self.path.stat().st_nlink == 1 and os.access(self.path.parent, os.W_OK))
        fd = os.pidfd_open(master[0])
        try:
            check(self._identity()[0] == master)
            signal.pidfd_send_signal(fd, 0)
        finally:
            os.close(fd)
