"""build-use OIApp v1 stdio transport."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from builds import ACTIONS, Builder, Rejected

LIMIT = 1 << 20


def emit(**frame):
    data = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode()
    if len(data) > LIMIT:
        raise ValueError("output too large")
    sys.stdout.buffer.write(data + b"\n")
    sys.stdout.buffer.flush()


def worker():
    stream = sys.stdin.buffer
    start = json.loads(stream.readline(LIMIT))
    if start.get("type") != "start" or start.get("protocol") != 1:
        return 2
    builder = Builder(start["config"])
    try:
        emit(type="ready", protocol=1, handlers=ACTIONS, result_formats=["json"])
        while raw := stream.readline(LIMIT + 1):
            if len(raw) > LIMIT:
                return 2
            frame = json.loads(raw)
            if frame.get("type") == "cancel":
                # An OI call ends at submission. Only the cancel action stops a build.
                continue
            cid = frame.get("call_id")
            if frame.get("type") != "invoke" or not cid:
                return 2
            try:
                result = builder.invoke(frame.get("handler"), frame.get("input"), frame.get("context"))
                emit(type="result", call_id=cid, result=result)
            except Rejected as error:
                emit(type="error", call_id=cid, error=dict(code=str(error), message=str(error)))
            except (OSError, ValueError):
                emit(type="error", call_id=cid, error=dict(code="STATE_UNAVAILABLE", message="STATE_UNAVAILABLE"))
        return 0
    finally:
        builder.close()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(worker())
    except Exception:
        sys.stderr.write("build-use: invalid configuration or packet\n")
        sys.exit(2)
