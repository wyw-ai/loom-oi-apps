"""Local gateway ownership, fenced configuration plans and revision history."""

from contextlib import closing
import copy
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time

KINDS = set("listener route upstream endpoint link certificate policy".split())
INTENTS = {"adopt", "release", "upsert", "delete"}
FIELDS = {
    "inspect": ("", "kind id"),
    "options": ("", "kind id intent"),
    "preview": ("intent resources", "revision"),
    "apply": ("plan_ref confirm", ""),
    "get_operation": ("operation_id", ""),
    "rollback": ("revision", ""),
    "traffic": ("", "limit"),
    "diagnose": ("", ""),
}
EXTERNAL = "external"
PLAN_SECONDS = 300


class Rejected(Exception):
    """Only stable public reason codes, never raw host diagnostics."""


def require(ok, code="invalid_input"):
    if not ok:
        raise Rejected(code)


def encode(data):
    return json.dumps(data, allow_nan=False, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(data):
    return hashlib.sha256(encode(data).encode()).hexdigest()


def fields(value, required, optional=""):
    require(isinstance(value, dict) and set(required.split()) <= value.keys()
            <= set((required + " " + optional).split()), "invalid_fields")


def label(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_@*:./-]{1,200}", value)
            and ".." not in value and not value.startswith("/"), "invalid_id")
    return value


def key(row):
    require(isinstance(row, dict) and row.get("kind") in KINDS, "invalid_kind")
    return row["kind"] + "/" + label(row.get("id"))


def public(value):
    # Adapters must project onto public fields before returning any data.
    if isinstance(value, dict):
        for k, v in value.items():
            require(isinstance(k, str) and not re.search(
                r"(?:private[_-]?key|passw(?:or)?d|secret|authorization|token|cookie|"
                r"credential|command|shell|(?:^|_)argv$|config_file)", k, re.I),
                "private_field")
            public(v)
    elif isinstance(value, list):
        for item in value:
            public(item)
    elif isinstance(value, str):
        require(not re.search(r"-----BEGIN .*PRIVATE KEY|://[^/\s]*@|\bBearer\s+\S+", value, re.I),
                "private_field")
    else:
        require(value is None or type(value) in (int, float, bool))
    return value


def rows(snapshot):
    return {key(r): r for r in snapshot["resources"]}


def visible(grant, name):
    return (name.split("/", 1)[0] in grant.get("kinds", KINDS)
            and ("keys" not in grant or name in grant["keys"]))


def can_adopt(grant, name):
    allowed = grant.get("adopt", [])
    return isinstance(allowed, list) and (name in allowed or "*" in allowed)


def allowed(grant, name, old, intent):
    if not visible(grant, name) or (old and old["protected"]):
        return False
    if intent == "adopt":
        return old and old["owner"] == EXTERNAL and can_adopt(grant, name)
    if old:
        return old["owner"] == grant["owner"]
    return intent == "upsert"


def switch_scope(grant, item, inventory):
    """A shared origin cannot be switched through a grant for only one route."""
    if not item or item["kind"] != "upstream" or "allowed_members" not in item["spec"]:
        return True
    routes = ["route/" + host for host in item["spec"].get("routes", [])]
    return bool(routes) and all(visible(grant, k) and inventory.get(k, {}).get("owner") == grant["owner"]
                                for k in routes)


def change(grant, intent, snapshot, requested):
    require(intent in INTENTS)
    require(isinstance(requested, list) and 0 < len(requested) <= 256)
    current = rows(snapshot)
    seen = set()
    for item in requested:
        fields(item, "kind id spec" if intent == "upsert" else "kind id")
        name = key(item)
        require(name not in seen, "duplicate_resource")
        seen.add(name)
        before = current.get(name)
        require(allowed(grant, name, before, intent), "ownership_conflict")
        if intent == "delete":
            del current[name]
        elif intent == "upsert":
            require(isinstance(item["spec"], dict))
            current[name] = dict(public(item), owner=grant["owner"], protected=False)
        else:
            owner = grant["owner"] if intent == "adopt" else EXTERNAL
            current[name] = dict(before, owner=owner)
    return current


def differences(old, new):
    return {k: [old.get(k), new.get(k)] for k in sorted(old.keys() | new.keys())
            if old.get(k) != new.get(k)}


def config_changed(delta):
    return any(not a or not b or a["spec"] != b["spec"] or a["protected"] != b["protected"]
               for a, b in delta.values())


def physically_equal(a, b):
    return not config_changed(differences(rows(a), rows(b)))


def check_adapter(result):
    require(result is None or isinstance(result, dict), "invalid_adapter_result")
    require(not result or (result.get("ok") is not False and result.get("status") not in
                           {"error", "failed", "blocked"}), "adapter_rejected")
    return public(result or {})


def checkpoint(saved, after, delta):
    # Do not clear an independent resource's drift by successfully changing a
    # neighbour. Its last accepted bytes and ownership remain the comparison base.
    accepted = rows(saved)
    for name, (_, row) in delta.items():
        if row is None:
            accepted.pop(name, None)
        else:
            accepted[name] = row
    return dict(after, resources=[accepted[k] for k in sorted(accepted)])


def create_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS binding (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), gateway TEXT, backend TEXT);
        CREATE TABLE IF NOT EXISTS plans (
            ref TEXT PRIMARY KEY, actor TEXT, expires INTEGER, body TEXT);
        CREATE TABLE IF NOT EXISTS operations (
            id TEXT PRIMARY KEY, plan TEXT UNIQUE, actor TEXT, state TEXT, body TEXT,
            receipt TEXT);
        CREATE TABLE IF NOT EXISTS revisions (
            n INTEGER PRIMARY KEY, owner TEXT, event TEXT, delta TEXT, snapshot TEXT);
    """)


def save_revision(db, snapshot, revision, actor, intent, op_id, delta):
    event = dict(revision=revision, owner=actor, intent=intent, changed=list(delta),
                 operation_id=op_id, timestamp=int(time.time()))
    db.execute("INSERT INTO revisions VALUES (?,?,?,?,?)",
               (revision, actor, encode(event), encode(delta), encode(snapshot)))


def read_revision(db):
    row = db.execute("SELECT n,snapshot FROM revisions ORDER BY n DESC LIMIT 1").fetchone()
    return (row[0], json.loads(row[1])) if row else (0, None)


def history(db, grant):
    events = []
    for (raw,) in db.execute("SELECT event FROM revisions ORDER BY n DESC LIMIT 20"):
        event = json.loads(raw)
        event["changed"] = [k for k in event["changed"] if visible(grant, k)]
        if event["changed"] or event["revision"] == 0:
            events.append(event)
    return events


def reverse(db, grant, current, target):
    restored = current.copy()
    for (raw,) in db.execute("SELECT delta FROM revisions WHERE owner=? AND n>? ORDER BY n DESC",
                             (grant["owner"], target)):
        for name, (before, after) in json.loads(raw).items():
            existing = restored.get(name)
            require(visible(grant, name) and existing == after
                    and not (existing and existing["protected"]), "rollback_conflict")
            if before is None:
                del restored[name]
            else:
                restored[name] = before
    return restored


def check_delta(grant, delta):
    owner = grant["owner"]
    for name, (a, b) in delta.items():
        require(visible(grant, name) and not any(r and r["protected"] for r in (a, b)),
                "ownership_conflict")
        if a and a["owner"] != owner:
            require(a["owner"] == EXTERNAL and can_adopt(grant, name) and b
                    and b["owner"] == owner, "ownership_conflict")
        if b and b["owner"] != owner:
            require(b["owner"] == EXTERNAL and a and a["owner"] == owner,
                    "ownership_conflict")


class Gateway:
    """One OIC instance, one private directory, one immutable adapter binding."""

    def __init__(self, config, adapter=None):
        self.name = label(config["gateway"])
        path = Path(config["state_dir"])
        require(path.is_absolute() and not path.is_symlink(), "invalid_state_dir")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path / "gateway.sqlite3"
        require(not self.path.is_symlink(), "invalid_state_dir")
        self.adapter = adapter
        if adapter is None and config.get("adapter"):
            from adapters import Adapter
            self.adapter = Adapter(config["adapter"])
        self.backend = "adapter" if self.adapter else "ledger"
        self.seed = config.get("seed", [])

    def _snapshot(self, saved):
        if self.adapter:
            view = self.adapter.inspect()
        elif saved:
            return saved
        else:
            view = dict(fingerprint=digest(self.seed), resources=self.seed)
        require(isinstance(view, dict) and isinstance(view.get("resources"), list)
                and isinstance(view.get("fingerprint"), str) and view["fingerprint"],
                "invalid_inventory")
        owned = rows(saved) if saved else {}
        inventory = {}
        for row in view["resources"]:
            name = key(row)
            require(name not in inventory and isinstance(row.get("spec"), dict)
                    and type(row.get("protected", False)) is bool, "invalid_inventory")
            owner = owned.get(name, {}).get("owner", EXTERNAL)
            inventory[name] = dict(kind=row["kind"], id=row["id"], spec=public(row["spec"]),
                                   protected=row.get("protected", False), owner=owner)
        return dict(fingerprint=public(view["fingerprint"]),
                    resources=[inventory[k] for k in sorted(inventory)])

    def invoke(self, grant, action, args):
        require(isinstance(grant, dict) and isinstance(grant.get("actions"), list)
                and action in grant["actions"] and action in FIELDS, "access_denied")
        require(label(grant.get("owner")) != EXTERNAL, "invalid_owner")
        for field in ("kinds", "keys", "adopt"):
            if field in grant:
                require(isinstance(grant[field], list) and
                        all(isinstance(x, str) for x in grant[field]), "invalid_grant")
        fields(args, *FIELDS[action])
        if "revision" in args:
            require(type(args["revision"]) is int and args["revision"] >= 0)
        if "kind" in args:
            require(args["kind"] in KINDS)
        if "id" in args:
            label(args["id"])
        if "limit" in args:
            require(type(args["limit"]) is int and 1 <= args["limit"] <= 100)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            create_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR IGNORE INTO binding VALUES (1,?,?)", (self.name, self.backend))
                require(db.execute("SELECT gateway,backend FROM binding").fetchone() ==
                        (self.name, self.backend), "gateway_binding_changed")
                return self._handle(db, grant, action, args)

    def _handle(self, db, grant, action, args):
        actor = digest(grant)
        if action == "get_operation":
            row = db.execute("SELECT receipt FROM operations WHERE id=? AND actor=?",
                             (label(args["operation_id"]), actor)).fetchone()
            require(row, "operation_not_found")
            return json.loads(row[0])
        if action == "apply":
            require(args["confirm"] is True, "confirmation_required")
            return self._apply(db, actor, grant, label(args["plan_ref"]))
        revision, saved = read_revision(db)
        live = self._snapshot(saved)
        if saved is None:
            save_revision(db, live, 0, EXTERNAL, "discover", "", {})
            saved = live
        now = rows(live)
        drift = differences(rows(saved), now)
        common = dict(gateway=self.name, revision=revision, owner=grant["owner"],
                      backend=self.backend, fingerprint=live["fingerprint"],
                      drift=[name for name in drift if visible(grant, name)])
        if action in {"inspect", "options"}:
            intent = args.get("intent", "adopt")
            require(intent in INTENTS)
            scoped = [r for k, r in now.items() if visible(grant, k) and
                      all(r[f] == args[f] for f in ("kind", "id") if f in args)]
            if action == "inspect":
                pending = db.execute("SELECT id FROM operations WHERE state='pending' AND actor=?",
                                     (actor,)).fetchone()
                return dict(common, resources=scoped, history=history(db, grant),
                            pending=pending[0] if pending else None)
            items = [r for r in scoped if allowed(grant, key(r), r, intent)
                     and (intent != "upsert" or switch_scope(grant, r, now))]
            return dict(common, intent=intent, items=items)
        if action in {"traffic", "diagnose"}:
            if not self.adapter:
                return dict(common, status="unavailable", code="no_live_adapter")
            result = (self.adapter.traffic(args.get("limit", 40)) if action == "traffic"
                      else self.adapter.diagnose())
            require(isinstance(result, dict), "invalid_adapter_result")
            return {**public(result), **common}
        if action == "rollback":
            require(args["revision"] < revision, "invalid_revision")
            intent = "rollback"
            after = reverse(db, grant, now, args["revision"])
        else:
            require(args.get("revision", revision) == revision, "stale_revision")
            intent = args["intent"]
            after = change(grant, intent, live, args["resources"])
        delta = differences(now, after)
        require(delta, "no_change")
        check_delta(grant, delta)
        if intent not in {"adopt", "release"}:
            require(not drift.keys() & delta.keys(), "resource_drift")
            for old, new in delta.values():
                if old and new and old["spec"] != new["spec"]:
                    require(switch_scope(grant, old, now), "ownership_conflict")
                    if old["kind"] == "upstream" and "allowed_members" in old["spec"]:
                        require(not any("route/" + host in drift for host in old["spec"]["routes"]),
                                "resource_drift")
        target = dict(live, resources=[after[k] for k in sorted(after)])
        try:
            validation = self._validate(live, target)
        except (ValueError, OSError) as exc:
            if any(a and a["kind"] == "upstream" and "allowed_members" in a["spec"]
                   for a, _ in delta.values()):
                raise Rejected("switch_preflight_failed") from exc
            raise
        expires = int(time.time()) + PLAN_SECONDS
        ref = "plan-" + secrets.token_hex(16)
        plan = dict(revision=revision, intent=intent, before=live, after=target)
        db.execute("DELETE FROM plans WHERE expires<?", (int(time.time()),))
        db.execute("INSERT INTO plans VALUES (?,?,?,?)", (ref, actor, expires, encode(plan)))
        return dict(common, state="ready", intent=intent, plan_ref=ref, expires_at=expires,
                    changes=[dict(resource=k, before=a, after=b) for k, (a, b) in delta.items()],
                    configuration_changed=config_changed(delta), validation=validation)

    def _validate(self, before, after):
        if not self.adapter:
            return dict(status="ledger_only")
        return check_adapter(self.adapter.validate(copy.deepcopy(before), copy.deepcopy(after)))

    def _apply(self, db, actor, grant, ref):
        # Persist the operation before the first external write. Reopening the same
        # plan resolves an interrupted write by inspecting both stable states.
        existing = db.execute("SELECT receipt,state,body FROM operations WHERE plan=? AND actor=?",
                              (ref, actor)).fetchone()
        if existing and existing[1] != "pending":
            return json.loads(existing[0])
        if not existing:
            row = db.execute("SELECT expires,body FROM plans WHERE ref=? AND actor=?",
                             (ref, actor)).fetchone()
            require(row, "unknown_plan")
            require(row[0] > int(time.time()), "expired_plan")
            plan = json.loads(row[1])
            revision, saved = read_revision(db)
            require(revision == plan["revision"] and self._snapshot(saved) == plan["before"],
                    "stale_plan")
            require(not db.execute("SELECT 1 FROM operations WHERE state='pending'").fetchone(),
                    "operation_pending")
            receipt = dict(gateway=self.name, operation_id="op-" + secrets.token_hex(16),
                           status="pending", intent=plan["intent"], plan_ref=ref)
            db.execute("INSERT INTO operations VALUES (?,?,?,?,?,?)",
                       (receipt["operation_id"], ref, actor, "pending", row[1], encode(receipt)))
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT receipt,state,body FROM operations WHERE plan=? AND actor=?",
                                  (ref, actor)).fetchone()
        receipt, plan = json.loads(existing[0]), json.loads(existing[2])
        if existing[1] != "pending":
            return receipt
        before, after = plan["before"], plan["after"]
        delta = differences(rows(before), rows(after))
        check_delta(grant, delta)
        revision, saved = read_revision(db)
        require(revision == plan["revision"], "operation_conflict")
        requires_write = config_changed(delta)
        observed = self._snapshot(saved)
        if observed == before:
            if self.adapter:
                try:
                    self._validate(before, after)
                    if requires_write:
                        check_adapter(self.adapter.apply(copy.deepcopy(before), copy.deepcopy(after)))
                except Exception:
                    observed = self._snapshot(saved)
                    if not requires_write or observed == before:
                        return self._fail(db, receipt, "adapter_rejected")
                    return self._fail(db, receipt, "site_changed")
                observed = self._snapshot(saved)
            else:
                observed = dict(after, fingerprint=digest(after["resources"])) if requires_write else before
        elif self.adapter and requires_write and physically_equal(observed, after) and any(
                a and a["kind"] == "upstream" and "allowed_members" in a["spec"]
                for a, _ in delta.values()):
            # A pending operation may have been interrupted after replacing the
            # file. Bytes alone do not verify that Nginx loaded the new origin.
            try:
                check_adapter(self.adapter.verify_switch(observed))
            except Exception:
                return self._fail(db, receipt, "site_changed")
        if self.adapter and (not physically_equal(observed, after)
                             or not requires_write and observed != before):
            return self._fail(db, receipt, "site_changed")
        after["fingerprint"] = observed["fingerprint"]
        revision += 1
        save_revision(db, checkpoint(saved, after, delta), revision, grant["owner"], plan["intent"],
                      receipt["operation_id"], delta)
        receipt.update(status="succeeded", revision=revision, changed=list(delta),
                       configuration_changed=requires_write, backend=self.backend)
        return self._finish(db, receipt)

    def _fail(self, db, receipt, code):
        receipt.update(status="failed", code=code)
        return self._finish(db, receipt)

    @staticmethod
    def _finish(db, receipt):
        db.execute("UPDATE operations SET state=?,receipt=? WHERE id=?",
                   (receipt["status"], encode(receipt), receipt["operation_id"]))
        return receipt
