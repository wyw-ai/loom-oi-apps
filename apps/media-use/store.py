"""One local material store per deployment. Only the operator can ingest and revoke."""

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from signals import Problem, decode, integer, require


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def owner(instance_ref, identity):
    require(
        isinstance(instance_ref, str) and instance_ref.strip()
        and isinstance(identity, str) and identity.strip() and not identity.startswith("anonymous:"),
        "缺少受信调用身份",
        "ACCESS_DENIED",
    )
    return digest(pack([instance_ref, identity]).encode())


class Vault:
    def __init__(self, location):
        self.path = Path(location)
        require(self.path.is_absolute(), "请配置本机素材库的绝对路径")
        with self.open() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS material(
                id TEXT PRIMARY KEY, scope TEXT NOT NULL, expires INTEGER NOT NULL, raw BLOB NOT NULL,
                sha TEXT NOT NULL, permissions TEXT NOT NULL, info TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS material_expiry ON material(expires);
            CREATE TABLE IF NOT EXISTS link(child TEXT, parent TEXT, PRIMARY KEY(parent,child));
            CREATE TABLE IF NOT EXISTS receipt(scope TEXT, request TEXT, signature TEXT NOT NULL,
                response TEXT, PRIMARY KEY(scope,request));
            CREATE TABLE IF NOT EXISTS depends(scope TEXT, request TEXT, ref TEXT,
                PRIMARY KEY(ref,scope,request));
            """)

    @contextmanager
    def open(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA secure_delete=ON")
            with db:
                yield db
        finally:
            db.close()

    def ingest(self, scope, raw, ttl, permissions, gaps=()):
        meta = decode(raw)
        if gaps:
            require(meta["duration_ms"] and len(gaps) <= 64, "只接受带时间轴材料的至多 64 个缺口")
            last = 0
            for start, end in gaps:
                integer(start, last, meta["duration_ms"] - 1)
                last = integer(end, start + 1, meta["duration_ms"])
            meta["gaps"] = gaps
        require(set(permissions) <= {"derive", "analyze", "playback", "voice", "vision", "audio"} and permissions)
        if "vision" in permissions:
            require("analyze" in permissions and meta["kind"] in ("image", "video"),
                    "本机视觉推理须对图片或视频同时授权 analyze 和 vision")
        if {"voice", "audio"}.intersection(permissions):
            require("analyze" in permissions and meta["kind"] == "audio",
                    "声纹和本机原声推理须在分析许可外分别授权音轨")
        with self.open() as db:
            return self.insert(
                db, scope, raw, permissions, int(time.time()) + integer(ttl, 1, 86400), meta
            )

    @staticmethod
    def insert(db, scope, raw, permissions, expires, meta, ref=None):
        ref = ref or "clip_" + secrets.token_urlsafe(20)
        require(len(raw) <= 16 * 1024 * 1024, "单项结果过大")
        require(
            db.execute("SELECT coalesce(sum(length(raw)),0) FROM material").fetchone()[0] + len(raw)
            <= 512 * 1024 * 1024,
            "本机素材库空间不足",
            "RESOURCE_EXHAUSTED",
        )
        db.execute(
            "INSERT INTO material VALUES(?,?,?,?,?,?,?)",
            (ref, scope, expires, raw, digest(raw), pack(sorted(permissions)), pack(meta)),
        )
        return ref

    def clean(self, revoke=None):
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """CREATE TEMP TABLE expired AS WITH RECURSIVE expired(id) AS (
                SELECT id FROM material WHERE expires<=? OR id=?
                UNION SELECT child FROM link JOIN expired ON parent=id)
                SELECT id FROM expired""",
                (int(time.time()), revoke),
            )
            db.execute("""UPDATE receipt SET response=NULL WHERE (scope,request) IN (
                SELECT scope,request FROM depends WHERE ref IN expired)""")
            db.execute(
                "DELETE FROM depends WHERE (scope,request) IN (SELECT scope,request FROM receipt WHERE response IS NULL)"
            )
            db.execute("DELETE FROM link WHERE child IN expired")
            return db.execute("DELETE FROM material WHERE id IN expired").rowcount

    @staticmethod
    def lookup(db, scope, request, signature=None):
        row = db.execute(
            "SELECT signature,response FROM receipt WHERE scope=? AND request=?", (scope, request)
        ).fetchone()
        if row:
            require(row[1] is not None, "材料或处理授权已到期或撤销", "ACCESS_DENIED")
            require(
                not signature or signature == row[0], "请求号已用于不同材料或参数", "REQUEST_CONFLICT"
            )
            result = json.loads(row[1])
            require(result["expires_at"] > int(time.time()), "原回执已到期", "ACCESS_DENIED")
            for source in result["inputs"]:
                material = db.execute(
                    "SELECT sha,expires,permissions,info,raw FROM material WHERE id=? AND scope=?",
                    (source["ref"], scope),
                ).fetchone()
                require(
                    material and material[1] > time.time()
                    and source["sha256"] == material[0] == digest(material[4])
                    and source.get("revision") == digest(pack(material[:4]).encode()),
                    "原材料或用途已变更", "ACCESS_DENIED",
                )
            return result

    def get(self, scope, request, signature):
        self.clean()
        with self.open() as db:
            db.execute("BEGIN")
            return self.lookup(db, scope, request, signature)


class Operation:
    def __init__(self, vault, scope, cancel=None):
        self.vault = vault
        self.scope = scope
        self.cancel = cancel
        self.refs = {}
        self.outputs = {}
        self.total_bytes = 0

    def read(self, ref, permissions, *, allow_gaps=False):
        require(isinstance(ref, str) and len(ref) <= 128, "需要本地材料引用")
        with self.vault.open() as db:
            row = db.execute(
                "SELECT sha,expires,permissions,raw,info FROM material WHERE id=? AND scope=? AND expires>?",
                (ref, self.scope, int(time.time())),
            ).fetchone()
        require(
            row and set(permissions) <= set(json.loads(row[2])),
            "材料未知、已过期或用途未获准",
            "ACCESS_DENIED",
        )
        self.total_bytes += len(row[3])
        require(self.total_bytes <= 32 * 1024 * 1024, "输入过大，请拆分处理")
        require(row[0] == digest(row[3]), "材料完整性检查失败", "CONFLICT")
        self.refs[ref] = (row[0], row[1], set(json.loads(row[2])), json.loads(row[4]))
        require(allow_gaps or not self.gaps(ref), "该方法需要完整轨道，请提供无断流片段", "INCOMPLETE")
        return row[3]

    def gaps(self, ref):
        return self.refs[ref][3].get("gaps", [])

    def check_sources(self, db=None):
        require(not self.cancel or not self.cancel.is_set(), "处理已取消", "CANCELLED")
        if db is None:
            with self.vault.open() as session:
                session.execute("BEGIN")
                return self._check(session, False)
        return self._check(db, True)

    def _check(self, db, verify_content):
        sources = []
        raw = "raw" if verify_content else "NULL"
        for ref, (sha, expires, granted, meta) in self.refs.items():
            current = db.execute(
                f"SELECT sha,expires,permissions,info,{raw} FROM material WHERE id=? AND scope=?",
                (ref, self.scope),
            ).fetchone()
            require(
                current and expires > time.time()
                and current[:4] == (sha, expires, pack(sorted(granted)), pack(meta))
                and (not verify_content or digest(current[4]) == sha),
                "处理期间材料已撤销或变更", "ACCESS_DENIED",
            )
            sources.append(dict(ref=ref, sha256=sha, revision=digest(pack(current[:4]).encode())))
        return sources

    def write(self, raw, **meta):
        label = "clip_" + secrets.token_urlsafe(20)
        self.outputs[label] = (raw, meta)
        return label

    def finish(self, request, signature, result, method, cancel):
        with self.vault.open() as db:
            db.execute("BEGIN IMMEDIATE")
            require(not cancel.is_set(), "处理已取消", "CANCELLED")
            original = self.vault.lookup(db, self.scope, request, signature)
            if original:
                return original
            now = int(time.time())
            require(self.refs)
            expiry = min(v[1] for v in self.refs.values())
            permissions = set.intersection(*(v[2] for v in self.refs.values()))
            sources = self.check_sources(db)
            if method == "prepare_playback":
                expiry = min(expiry, now + 60)
                permissions = {"playback-only"}
            outputs = {}
            for key, (raw, meta) in self.outputs.items():
                child = self.vault.insert(
                    db, self.scope, raw, permissions - {"voice", "audio"}, expiry, meta, key
                )
                db.executemany("INSERT INTO link VALUES (?,?)", [(child, p) for p in self.refs])
                outputs[key] = dict(ref=child, **meta)
            response = dict(
                request_id=request,
                state="succeeded",
                method=method,
                revision=1,
                result=result,
                expires_at=expiry,
                outputs=outputs,
                inputs=sources,
                usage={"local_input_bytes": self.total_bytes},
                child_calls=[],
            )
            data = pack(response)
            require(len(data.encode()) <= 400_000, "结果过大，请缩短片段")
            require(
                expiry > int(time.time()) and not cancel.is_set(),
                "材料期限已过或处理取消",
                "ACCESS_DENIED",
            )
            db.execute("INSERT INTO receipt VALUES (?,?,?,?)", (self.scope, request, signature, data))
            db.executemany(
                "INSERT INTO depends VALUES(?,?,?)",
                [(self.scope, request, r) for r in [*self.refs, *[o["ref"] for o in outputs.values()]]],
            )
            return response


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description="Register a bounded local copy for a trusted OI consumer")
    cli.add_argument("--db", required=True)
    actions = cli.add_subparsers(dest="cmd", required=True)
    add = actions.add_parser("add")
    add.add_argument("file", type=Path)
    add.add_argument("--instance-ref", required=True)
    add.add_argument("--identity", required=True)
    add.add_argument("--ttl", type=int, default=900)
    add.add_argument("--allow", nargs="+", default=["analyze"])
    add.add_argument(
        "--gap", action="append", type=int, nargs=2, default=[], metavar=("FROM_MS", "TO_MS")
    )
    actions.add_parser("revoke").add_argument("ref")
    actions.add_parser("prune")
    args = cli.parse_args()
    try:
        vault = Vault(Path(args.db).resolve())
        if args.cmd == "add":
            vault.clean()
            require(args.file.is_file() and args.file.stat().st_size <= 16 * 1024 * 1024)
            print(
                vault.ingest(
                    owner(args.instance_ref, args.identity),
                    args.file.read_bytes(),
                    args.ttl,
                    args.allow,
                    args.gap,
                )
            )
        else:
            print(pack(dict(removed=vault.clean(getattr(args, "ref", None)))))
    except Problem as err:
        cli.error(str(err))
