"""OI v1 stdio worker. Only metadata queries are exposed to agents."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import threading

from github_read import Failure, QUERIES, Reader, read_key, require, validate


ACTIONS = json.loads(Path(__file__).with_name("app.yaml").read_bytes())["actions"]
ERRORS = {"AUTH_REQUIRED", "ACCESS_DENIED", "NOT_FOUND", "RATE_LIMITED", "BAD_REQUEST", "TOO_LARGE"}


def execute(config, frame):
    context = frame["context"]
    instance = context["instance_ref"]
    identity = context["access_identity"]
    require(all(isinstance(x, str) and x.strip() for x in (instance, identity)), "ACCESS_DENIED")
    action, data = frame["handler"], frame.get("input", {})
    require(action in QUERIES and action in ACTIONS, "ACCESS_DENIED")
    validate(action, data)
    if config == {}:
        return Reader().read(action, data)

    grants = [g for g in config["grants"] if g["instance_ref"] == instance and g["identity"] == identity]
    require(len(grants) == 1 and action in grants[0]["actions"], "ACCESS_DENIED")
    port = config.get("port", 8765)
    require(type(port) is int and 0 < port <= 65535, "ACCESS_DENIED")
    key = read_key(grants[0]["reader_key_file"])
    conn = HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request("POST", "/v1/" + action, json.dumps(data).encode(),
                     {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        with conn.getresponse() as response:
            raw = response.read(512 << 10)
            require(len(raw) < 512 << 10, "TOO_LARGE")
            result = json.loads(raw)
            require(isinstance(result, dict), "UNAVAILABLE")
            if response.status != 200:
                code = result.get("code")
                raise Failure(code if code in ERRORS else "UNAVAILABLE")
            return result
    finally:
        conn.close()


def emit(frame):
    data = json.dumps(frame, separators=(",", ":")).encode() + b"\n"
    require(len(data) <= 1 << 20, "TOO_LARGE")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def error(call_id, code):
    emit(dict(type="error", call_id=call_id, error=dict(code=code, message="GitHub read unavailable")))


def main():
    start = json.loads(sys.stdin.buffer.readline(1 << 20))
    require(start["type"] == "start" and start["protocol"] == 1)
    emit(dict(type="ready", protocol=1, handlers=list(ACTIONS)))
    pending = {}
    lock = threading.RLock()

    def finish(cid, task):
        with lock:
            cancelled = pending.pop(cid)[1]
            if cancelled:
                error(cid, "CANCELLED")
                return
            try:
                emit(dict(type="result", call_id=cid, result=task.result()))
            except Failure as problem:
                error(cid, problem.code)
            except Exception:
                error(cid, "UNAVAILABLE")

    with ThreadPoolExecutor(max_workers=8) as pool:
        for line in sys.stdin.buffer:
            frame = json.loads(line)
            cid = frame["call_id"]
            with lock:
                if frame["type"] == "cancel":
                    if cid in pending:
                        pending[cid][1] = True
                        pending[cid][0].cancel()
                    continue
                if frame["type"] != "invoke" or cid in pending:
                    error(cid, "BAD_REQUEST")
                    continue
                if len(pending) >= 32:
                    error(cid, "CAPACITY_EXCEEDED")
                    continue
                task = pool.submit(execute, start.get("config") or {}, frame)
                pending[cid] = [task, False]
                task.add_done_callback(lambda future, key=cid: finish(key, future))


if __name__ == "__main__":
    main()
