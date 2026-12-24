"""Isolated OIS -> OIC -> Python worker -> offline media integration."""

import base64
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from store import Vault, owner
from test_media import inputs
from worker import ACTIONS as MANIFEST

ROOT = Path(__file__).resolve().parents[2]


def play(call, vault, scope):
    """Route the room's rendered samples, not event labels, through the local analyzer."""
    entry = call("enter_world", world="music-room", operation_id="entry")
    ball = next(v["target"] for v in entry["visible"] if v["shape"] == "sphere")
    who = entry["presence"]
    call(
        "act",
        presence=who,
        observation=entry["observation"],
        operation_id="walk",
        action={"kind": "walk_to", "target": ball},
    )
    sight = call("perceive", presence=who, since=entry["cursor"], want=["events", "image"])

    def grant(data):
        return vault.ingest(
            scope, base64.b64decode(data.split(",", 1)[1], validate=True), 60, ["analyze"]
        )

    image = grant(sight["image"])
    observation = call("inspect_image", request_id="image", images=[image], question="size")
    assert observation["result"]["observations"][0]["size"] == [400, 264]
    call(
        "act",
        presence=who,
        observation=sight["observation"],
        operation_id="tap",
        action=dict(kind="push", target=ball, direction=[1, 0, 0], frame="view", impulse_ns=1.65),
    )
    time.sleep(1.6)
    audio = call("perceive", presence=who, since=sight["cursor"], want=["audio", "events"])["audio"]
    call("leave_world", presence=who, operation_id="bye")
    measured = []
    for index, tone in enumerate(audio):
        item = grant(tone["ref"])
        report = call("detect_sound", request_id=f"note-{index}", audio=item, question="hz")
        measured.append(round(report["result"]["observations"][0]["periodic_hz"][0]["hz"]))
    assert measured == [660, 330], measured
    print("PASS synthetic scene -> local grant -> media-use: 400x264 frame, measured", measured)


def run(room=False):
    oi = Path(os.environ.get("LOOM_OI_DIR", ROOT.parent / "loom-oi"))
    with tempfile.TemporaryDirectory(prefix="media-oi-") as tmp, ExitStack() as stack:
        root = Path(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        listen = f"127.0.0.1:{port}"
        origin = "http://" + listen
        cfg = {key: secrets.token_hex(32) for key in ("LAB_ADMIN", "LAB_CHANNEL", "LAB_CONSUMER")}
        vault = Vault(root / "media.sqlite")
        server = {
            "version": 1,
            "state_dir": ".ois",
            "server": dict(listen=listen, public_url=origin, data_file="state.json"),
            "admin": {"token_env": "LAB_ADMIN"},
            "channels": {"lab": {"expected_host_id": "lab", "credential_env": "LAB_CHANNEL"}},
            "instance_grants": [
                dict(channel="lab", app="media-use", actions=list(MANIFEST),
                     access={"credential_env": "LAB_CONSUMER"})
            ],
        }
        (root / "channel.key").write_text(cfg["LAB_CHANNEL"])
        client = {
            "version": 1,
            "state_dir": ".oic",
            "host": dict(id="lab", name="lab"),
            "channel": {"id": "lab"},
            "ois": {"url": origin, "credential_file": "channel.key"},
            "app_config": {"media-use": {"store": str(vault.path)}},
        }
        if room:
            scene = ROOT.parent / "3d-scene-use"
            sys.path.insert(0, str(scene))
            from server import serve

            app_key = secrets.token_hex(32)
            studio = serve(
                ("127.0.0.1", 0), ":memory:", secrets.token_hex(32), app_token=app_key, music_room=True
            )
            studio.service_actions = studio.engine.advance
            threading.Thread(target=studio.serve_forever, args=(0.05,), daemon=True).start()
            stack.callback(studio.engine.db.close)
            stack.callback(studio.server_close)
            stack.callback(studio.shutdown)
            client["app_config"]["scene-use"] = {
                "url": f"http://127.0.0.1:{studio.server_port}",
                "token": app_key,
            }
            server["instance_grants"].append(
                dict(channel="lab", app="scene-use", actions=["enter_world", "perceive", "act", "leave_world"],
                     access={"credential_env": "LAB_CONSUMER"})
            )
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "SYSTEMROOT",
                "PATH",
                "TEMP",
                "TMP",
                "TMPDIR",
                "WINDIR",
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
            }
        }
        for service, config in [("ois", server), ("oic", client)]:
            binary = root / (service + (".exe" if os.name == "nt" else ""))
            subprocess.run(["go", "build", "-o", binary, "./cmd/" + service], check=True, cwd=oi)
            settings = root / (service + ".yaml")
            settings.write_text(json.dumps(config), encoding="utf8")
            cmd = [binary, "--config", settings]
            run_env = {**env, **(cfg if service == "ois" else {})}

            def command(*args, cmd=cmd, run_env=run_env, check=True):
                return subprocess.run(
                    [*cmd, *args], cwd=root, env=run_env, timeout=25, check=check, capture_output=True
                )

            result = command("start", check=False)
            if result.returncode:
                raise RuntimeError(result.stderr.decode(errors="replace")[:400])
            stack.callback(command, "stop", check=False)
        if room:
            command("load", scene / "oiapp/app.yaml")
        result = command("load", ROOT / "apps/media-use/app.yaml", check=False)
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace")[:400])
        opener = build_opener(ProxyHandler({}))

        headers = {"Authorization": "Bearer " + cfg["LAB_CONSUMER"]}
        catalog = Request(origin + "/api/v1/consumer/instances", headers=headers)
        expected = {grant["app"]: set(grant["actions"]) for grant in server["instance_grants"]}
        for _ in range(80):
            try:
                with opener.open(catalog, timeout=5) as reply:
                    rows = [r for r in json.load(reply)["instances"] if r["ready"] and r["channel"] == "lab"]
                if len(rows) == len(expected) and {row["app"] for row in rows} == expected.keys():
                    break
            except HTTPError as error:
                error.close()
            time.sleep(.1)
        else:
            raise RuntimeError("instances did not register")

        routes = {}
        for row in rows:
            app = row["app"]
            assert {item["name"] for item in row["actions"]} == expected[app]
            for item in row["actions"]:
                name = item["name"]
                assert item["source"] == dict(channel="lab", app=app, action=name) and name not in routes
                routes[name] = dict(instance_ref=row["id"], expected_source=item["source"])
                if row.get("revision"):
                    routes[name]["expected_revision"] = row["revision"]
        ref = routes["detect_sound"]["instance_ref"]
        scope = owner(ref, f"consumer:{ref}:LAB_CONSUMER")
        audio, video = inputs(vault, scope)

        def call(name, **kwargs):
            payload = json.dumps(dict(**routes[name], action=name, arguments=kwargs)).encode()
            request = Request(
                origin + "/api/v1/exec",
                payload,
                headers={**headers, "Content-Type": "application/json"},
            )
            with opener.open(request, timeout=12) as res:
                return json.load(res)["result"]

        report = call("detect_sound", request_id="one", audio=audio, question="pitch")
        assert report["result"]["observations"][1]["duration_ms"] == 820
        assert call("get_operation", request_id="one") == report
        clip = call("locate_video", request_id="two", video=video, question="flash")
        assert clip["result"]["observations"][0]["from_ms"] == 310
        grid = call("sample_frames", request_id="three", video=video, from_ms=0, to_ms=500, step_ms=160)
        refs = [f["image"] for f in grid["result"]["frames"]]
        call("make_image_grid", request_id="four", images=refs, columns=2)
        vault.clean(video)
        try:
            call("get_operation", request_id="four")
            raise AssertionError("revocation ignored")
        except HTTPError as exc:
            with exc:
                assert "ACCESS_DENIED" in exc.read().decode()
        print("PASS local OIS -> OIC -> media-use: 820 ms quiet, 40 ms flash, grid, receipt, revoke")
        if room:
            play(call, vault, scope)


if __name__ == "__main__":
    run("--music-room" in sys.argv)
