"""OI protocol 1. Every material is pinned to context.access_identity and context.instance_ref."""

import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from processors import Speech, process
from signals import Problem, require
from store import Operation, Vault, digest, owner, pack

ACTIONS = json.loads(Path(__file__).with_name("app.yaml").read_text(encoding="utf8"))["actions"]


class Worker:
    def __init__(self, cfg):
        self.vault = Vault(cfg["store"])
        self.vault.clean()
        self.speech = Speech(cfg)
        self.stop = threading.Event()

    def purge(self):
        while not self.stop.wait(3):
            try:
                self.vault.clean()
                if self.speech.index:
                    self.speech.index.purge(self.vault)
            except sqlite3.OperationalError:
                continue

    def invoke(self, handler, p, context, cancel):
        require(not cancel.is_set(), "请求已取消", "CANCELLED")
        scope = owner(context.get("instance_ref"), context.get("access_identity"))
        schema = ACTIONS[handler]["input_schema"]
        require(
            isinstance(p, dict) and set(schema["required"]) <= p.keys() <= schema["properties"].keys(),
            "请核对必填参数",
        )
        for name, value in p.items():
            prop = schema["properties"][name]
            typ = {"integer": int, "array": list, "string": str, "object": dict}[prop["type"]]
            require(
                type(value) is typ and (typ != str or (0 < len(value) <= 8192)), "参数类型或长度有误"
            )
            if typ == list:
                cls = str if prop["items"]["type"] == "string" else dict
                require(all(isinstance(v, cls) for v in value))
        request = p["request_id"]
        require(len(request) <= 128, "请求号过长")
        signature = None if handler == "get_operation" else digest(pack([handler, p]).encode())
        if self.speech.index:
            self.speech.index.purge(self.vault)
        receipt = self.vault.get(scope, request, signature)
        if receipt:
            require(receipt["method"] in ACTIONS, "原处理能力已停用", "ACCESS_DENIED")
            if receipt["method"] == "identify_speaker":
                require(bool(self.speech.index) == str(receipt["result"]["method"]).startswith("pyannote-"),
                        "声纹方法已变更", "ACCESS_DENIED")
            return receipt
        require(signature, "找不到原处理回执", "NOT_FOUND")
        operation = Operation(self.vault, scope, cancel)
        result = process(handler, operation, p, self.speech)
        return operation.finish(request, signature, result, handler, cancel)


def main():
    hello = json.loads(sys.stdin.buffer.readline())
    require(hello.get("type") == "start" and hello.get("protocol") == 1)
    worker = Worker(hello.get("config") or {})
    # On Windows, loading NumPy's native extension from a worker after the
    # main thread blocks in the stdin pipe can deadlock the CRT's stdio locks.
    # Initialize the authorized CPU models before ready and before reading calls.
    if worker.speech.index:
        worker.speech.index.prepare()
    lock = threading.Lock()
    pending = {}

    def send(**frame):
        sys.stdout.buffer.write((pack(frame) + "\n").encode())
        sys.stdout.buffer.flush()

    def handle(frame, cancel):
        call = frame["call_id"]
        try:
            result = worker.invoke(
                frame.get("handler"), frame.get("input"), frame.get("context") or {}, cancel
            )
            reply = dict(type="result", call_id=call, result=result)
        except Problem as ex:
            reply = dict(type="error", call_id=call, error=dict(code=ex.code, message=str(ex)))
        except Exception:
            reply = dict(
                type="error",
                call_id=call,
                error=dict(code="EXECUTION_ERROR", message="无法完成本次本地处理，请检查参数与材料"),
            )
        with lock:
            pending.pop(call, None)
            if not cancel.is_set():
                send(**reply)
            else:
                send(
                    type="error",
                    call_id=call,
                    error=dict(code="CANCELLED", message="已取消等待，可核对原请求号"),
                )

    cleaner = threading.Thread(target=worker.purge, daemon=True)
    cleaner.start()
    send(type="ready", protocol=1, handlers=list(ACTIONS))
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            for line in sys.stdin.buffer:
                frame = json.loads(line)
                call = frame.get("call_id")
                with lock:
                    if frame["type"] == "cancel":
                        if call in pending:
                            pending[call].set()
                    elif frame["type"] == "invoke":
                        if len(pending) >= 16 or call in pending:
                            send(
                                type="error",
                                call_id=call,
                                error=dict(code="RESOURCE_EXHAUSTED", message="本机媒体处理队列已满"),
                            )
                            continue
                        pending[call] = threading.Event()
                        pool.submit(handle, frame, pending[call])
    finally:
        worker.stop.set()
        cleaner.join()
        worker.vault.clean()


if __name__ == "__main__":
    main()
