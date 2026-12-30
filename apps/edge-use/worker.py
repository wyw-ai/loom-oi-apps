"""edge-use OI worker and local CLI. Configuration is supplied by the operator."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

# Also works with an isolated Python interpreter started by OIC.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway import FIELDS, Gateway, Rejected, encode, require

LIMIT = 1 << 20
HINTS = {
    "ownership_conflict": "当前归属、保护标记或授权不允许此变更。先查 inspect 和 options。",
    "stale_plan": "修订或现场已经变化，重新查询后预览。",
    "stale_revision": "先重新读取当前网关修订。",
    "resource_drift": "现场配置和记录不一致，请由当前管理方复核。",
    "rollback_conflict": "后续变更与回滚范围冲突，核对资源及当前归属。",
    "expired_plan": "预览已过期，请重新核对范围。",
    "operation_pending": "此前的操作尚未完成，请复核原操作。",
    "site_changed": "现场与预期不符，请求管理员核对后再变更。",
    "adapter_rejected": "配置适配器未批准此变更，检查当前网关的支持范围。",
    "switch_preflight_failed": "回源切换预检未通过。核对单成员候选、关联路由归属、两条线路及本机 HTTPS 探针，检查是否有待生效的 Nginx 配置。",
    "confirmation_required": "确认预览内容后才可提交。",
}


def failure(code):
    return dict(state="blocked", code=code,
                hint=HINTS.get(code, "核对动作参数、权限和网关状态。"))


def run(config, action, args, context=None):
    try:
        if context is None:
            grant = config.get("local")
        else:
            identity = context.get("access_identity")
            ref = context.get("instance_ref")
            require(isinstance(identity, str) and identity and isinstance(ref, str) and ref,
                    "access_denied")
            grants = [g for g in config.get("allowed_callers", [])
                      if identity == g.get("identity") and ref == g.get("instance_ref")]
            require(len(grants) == 1, "access_denied")
            grant = grants[0]
        require(isinstance(grant, dict) and isinstance(grant.get("actions"), list)
                and action in grant["actions"], "access_denied")
        return Gateway(config).invoke(grant, action, args)
    except Rejected as exc:
        return failure(str(exc))
    except sqlite3.OperationalError:
        return failure("state_unavailable")
    except (ValueError, KeyError, TypeError, RecursionError):
        return failure("invalid_input")
    except Exception:
        return failure("adapter_unavailable")


def emit(frame):
    raw = encode(frame).encode() + b"\n"
    if len(raw) > LIMIT:
        raw = encode(dict(type="error", call_id=frame["call_id"], error=dict(
            code="RESULT_TOO_LARGE", message="请缩小资源范围。"))).encode() + b"\n"
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def worker():
    stream = sys.stdin.buffer
    packet = json.loads(stream.readline(LIMIT))
    if packet.get("type") != "start" or packet.get("protocol") != 1:
        return 2
    config = packet["config"]
    emit(dict(type="ready", protocol=1, handlers=list(FIELDS), result_formats=["json"]))
    while line := stream.readline(LIMIT + 1):
        if len(line) > LIMIT:
            return 2
        frame = json.loads(line)
        if frame.get("type") == "cancel":
            continue
        cid = frame.get("call_id")
        if frame.get("type") != "invoke" or not cid:
            return 2
        context = frame.get("context")
        if not isinstance(context, dict):
            result = failure("access_denied")
        else:
            result = run(config, frame.get("handler"), frame.get("input"), context)
        if result.get("code") in {"access_denied", "state_unavailable", "adapter_unavailable"}:
            code = result["code"]
            emit(dict(type="error", call_id=cid, error=dict(code=code.upper(), message=code)))
        else:
            emit(dict(type="result", call_id=cid, result=result))
    return 0


def cli():
    parser = argparse.ArgumentParser(description="Manage one local gateway. Supply JSON on stdin.")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("action", choices=FIELDS)
    opt = parser.parse_args()
    config = json.loads(opt.config.read_text(encoding="utf-8-sig"))
    body = b"{}" if sys.stdin.isatty() else sys.stdin.buffer.read(LIMIT + 1).strip() or b"{}"
    if len(body) > LIMIT:
        return 2
    result = run(config, opt.action, json.loads(body))
    emit(result)
    return int(result.get("state") == "blocked" or result.get("status") == "failed")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(cli() if len(sys.argv) > 1 else worker())
    except Exception:
        sys.stderr.write("edge-use: invalid configuration or packet\n")
        sys.exit(2)
