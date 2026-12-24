"""All media here is computer-generated. No live audio or desktop capture."""

import io
import math
import shutil
import tempfile
import threading
import unittest
from array import array
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from signals import Audio, Problem, png
from store import Operation, owner
from worker import Worker

CONTEXT = {"instance_ref": "studio", "access_identity": "consumer:studio:LAB_CONSUMER"}
SCOPE = owner("studio", CONTEXT["access_identity"])


def audio(rate=16000):
    pcm = array("h")
    for hz, ms, amp in [(440, 400, 16384), (0, 820, 0), (330, 400, 8192), (0, 100, 0), (880, 30, 12000)]:
        pcm.extend(int(math.sin(2 * math.pi * n * hz / rate) * amp) for n in range(rate * ms // 1000))
    return Audio(rate, pcm).wav()


def video():
    im = Image.new("RGB", (180, 90), "#202020")
    flash = im.copy()
    ImageDraw.Draw(flash).rectangle((50, 14, 90, 44), fill="white")
    data = io.BytesIO()
    im.save(data, "GIF", save_all=True, append_images=[flash, im], duration=[310, 40, 480])
    return data.getvalue()


def inputs(vault, scope=SCOPE):
    return [
        vault.ingest(scope, raw, 120, {"analyze", "derive", "playback"}) for raw in (audio(), video())
    ]


class TestMedia(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = dict(store=str(Path(self.tmp.name) / "tmp.sqlite"))
        self.worker = Worker(self.cfg)
        self.vault = self.worker.vault
        self.audio, self.video = inputs(self.vault)
        self.cancel = threading.Event()

    def invoke(self, name, num, ctx=CONTEXT, **kwargs):
        return self.worker.invoke(name, dict(request_id=str(num), **kwargs), ctx, self.cancel)

    def test_isolation_by_instance_and_identity(self):
        self.invoke("detect_sound", 1, audio=self.audio, question="pitch")
        for ctx in ({"access_identity": CONTEXT["access_identity"], "vmcp_id": "studio"},
                    dict(CONTEXT, instance_ref="other"), dict(CONTEXT, access_identity="stranger")):
            with self.assertRaises(Problem):
                self.invoke("get_operation", 1, ctx)
            with self.assertRaises(Problem):
                self.invoke("detect_sound", 2, ctx, audio=self.audio, question="pitch")

    def test_signals(self):
        result = self.invoke("detect_sound", 1, audio=self.audio, question="语气如何")["result"]
        first, pause, second, _, last = result["observations"]
        self.assertEqual(pause["duration_ms"], 820)
        self.assertFalse(pause["active"])
        self.assertAlmostEqual(first["periodic_hz"][1]["hz"], 440, delta=0.1)
        self.assertAlmostEqual(second["periodic_hz"][1]["hz"], 330, delta=0.1)
        self.assertAlmostEqual(first["rms_dbfs"] - second["rms_dbfs"], 6.02, delta=0.1)
        self.assertEqual(last["duration_ms"], 30)
        self.assertEqual(last["periodic_hz"], [])
        self.assertEqual(result["interpretations"], [])
        blank = Audio(16000, array("h", [0]) * 3200).wav()
        silent = self.vault.ingest(SCOPE, blank, 90, ["analyze"])
        self.assertFalse(
            self.invoke("detect_sound", 2, audio=silent, question="停顿")["result"]["observations"][0][
                "active"
            ]
        )

    def test_frames_crop_grid(self):
        view = self.invoke("locate_video", 1, video=self.video, question="亮度")["result"]
        self.assertEqual(view["frame_times_ms"], [0, 310, 350])
        blink = view["observations"][0]
        self.assertEqual(blink["to_ms"] - blink["from_ms"], 40)
        box = dict(x=50, y=14, width=41, height=31)
        self.assertEqual(blink["bounds"], box)
        frames = self.invoke("sample_frames", 2, video=self.video, from_ms=300, to_ms=380, step_ms=20)[
            "result"
        ]["frames"]
        self.assertEqual([f["actual_ms"] for f in frames], [0, 310, 310, 350])
        crops = [
            self.invoke("crop_image", 3 + i, image=f["image"], region=box)["result"]["image"]
            for i, f in enumerate(frames)
        ]
        compared = self.invoke("inspect_image", 8, images=crops, question="变暗")["result"][
            "observations"
        ]
        self.assertEqual(compared[1]["delta"]["changed_fraction"], 1)
        self.assertEqual(compared[2]["delta"]["changed_fraction"], 0)
        grid = self.invoke("make_image_grid", 9, images=crops, columns=2)["result"]
        self.assertEqual(grid["cells"][-1]["x"], 41)
        self.assertEqual(grid["cells"][-1]["y"], 31)
        self.assertGreaterEqual(self.vault.clean(self.video), 9)
        for request in range(1, 10):
            with self.assertRaises(Problem):
                self.invoke("get_operation", request)
        with self.assertRaises(Problem):
            self.invoke("inspect_image", 10, images=[grid["image"]], question="查看")
        with self.vault.open() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM material").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(response) FROM receipt").fetchone()[0], 0)

    def test_dropouts_and_transients_during_sustained_background(self):
        pcm = array("h", (round(3000 * math.sin(2 * math.pi * n * 220 / 16000)) for n in range(16000)))
        for ms in [107, 206, 305]:
            pcm[16 * ms] += 16000
        raw = Audio(16000, pcm).wav()
        clip = self.vault.ingest(SCOPE, raw, 60, ["analyze"])
        tracked = self.invoke("detect_sound", 1, audio=clip, question="短促变化")["result"]
        self.assertEqual([i["from_ms"] for i in tracked["transients"]], [100, 200, 300])
        self.assertEqual(tracked["checked"], [[0, 1000]])
        self.assertEqual(len(tracked["observations"]), 1)
        ended, = [x for x in tracked["changes"] if x["kind"] == "no_further_transients"]
        self.assertEqual((ended["from_ms"], ended["to_ms"], ended["background_active"]),
                         (310, 1000, True))
        with_gap = self.vault.ingest(SCOPE, raw, 60, ["analyze", "playback"], [[300, 1000]])
        tracked = self.invoke("detect_sound", 2, audio=with_gap, question="后面安静了吗")["result"]
        self.assertEqual(tracked["checked"], [[0, 300]])
        self.assertEqual(tracked["gaps"], [[300, 1000]])
        self.assertFalse(any(x["kind"] == "no_further_transients" for x in tracked["changes"]))
        self.assertEqual([i["from_ms"] for i in tracked["transients"]], [100, 200])
        self.assertAlmostEqual(tracked["observations"][0]["periodic_hz"][0]["hz"], 220, delta=0.1)
        with self.assertRaisesRegex(Problem, "完整轨道"):
            self.invoke("prepare_playback", 3, media=with_gap)
        entirely_missing = self.vault.ingest(SCOPE, raw, 60, ["analyze"], [[0, 1000]])
        missing = self.invoke("detect_sound", 4, audio=entirely_missing, question="电平")["result"]
        self.assertIsNone(missing["peak_dbfs"])
        self.assertEqual(missing["observations"], [])
        movie = self.vault.ingest(SCOPE, video(), 60, ["analyze", "derive"], [[320, 335]])
        scan = self.invoke("locate_video", 5, video=movie, question="闪光")["result"]
        self.assertEqual(scan["observations"], [])
        self.assertEqual(scan["gaps"], [[310, 350]])
        frames = self.invoke("sample_frames", 6, video=movie, from_ms=310, to_ms=355, step_ms=10)[
            "result"
        ]
        self.assertEqual(frames["gaps"], [[310, 350]])
        self.assertEqual([f["actual_ms"] for f in frames["frames"]], [350])

    def test_attack_keeps_higher_frequencies(self):
        # A short quiet lead-in disrupts the first crossing interval, as in
        # the decoded Opus recording of a collision in the scene client.
        for rate in (8000, 16000, 44100, 48000):
            for hz in (330, 523.25, 660, 880, 1200):
                with self.subTest(rate=rate, hz=hz):
                    pcm = array("h")
                    for i in range(rate * 60 // 1000):
                        t = i / rate - .004
                        if t < 0:
                            value = 5 * math.sin(i * .37)
                        else:
                            envelope = min(1, t / .007) * math.exp(-24 * t)
                            value = 7500 * envelope * math.sin(t * hz * math.tau)
                        pcm.append(round(value))
                    ref = self.vault.ingest(SCOPE, Audio(rate, pcm).wav(), 60, ["analyze"])
                    result = self.invoke(
                        "detect_sound", f"tone-{rate}-{hz}", audio=ref, question="起音频率"
                    )["result"]
                    periods = result["observations"][0]["periodic_hz"]
                    self.assertAlmostEqual(periods[0]["hz"], hz, delta=hz * .005)

    def test_regular_out_of_band_tone_does_not_become_a_lower_tone(self):
        for rate in (8000, 44100):
            pcm = array("h", (
                round(3000 * math.sin(i * math.tau * 2400 / rate))
                for i in range(rate * 60 // 1000)
            ))
            ref = self.vault.ingest(SCOPE, Audio(rate, pcm).wav(), 60, ["analyze"])
            result = self.invoke("detect_sound", rate, audio=ref, question="音高")["result"]
            self.assertIsNone(result["observations"][0]["periodic_hz"][0]["hz"])

    def test_voice_like_harmonics_and_trend(self):
        pcm = array("h")
        for f in (210, 165):
            for i in range(16000 * 3 // 10):
                t = 2 * math.pi * i * f / 16000
                pcm.append(round(4000 * math.sin(t) + 7000 * math.sin(2*t) + 1500 * math.sin(3*t)))
        ref = self.vault.ingest(SCOPE, Audio(16000, pcm).wav(), 60, ["analyze"])
        result = self.invoke("detect_sound", 1, audio=ref, question="音高")["result"]
        change, = [c for c in result["changes"] if c["kind"] == "periodic_change"]
        self.assertAlmostEqual(change["delta_hz"], -45, delta=1)
        self.assertEqual(result["interpretations"], [])

    def test_changed_grants_deny_receipt_and_inflight_replay(self):
        self.invoke("detect_sound", 1, audio=self.audio, question="声音")
        op = Operation(self.vault, SCOPE)
        op.read(self.audio, {"analyze"})
        with self.vault.open() as db:
            db.execute("UPDATE material SET permissions='[]' WHERE id=?", (self.audio,))
        with self.assertRaisesRegex(Problem, "变更"):
            op.finish("other", "digest", {}, "detect_sound", self.cancel)
        with self.assertRaisesRegex(Problem, "变更"):
            self.invoke("get_operation", 1)
        with self.assertRaisesRegex(Problem, "变更"):
            self.invoke("detect_sound", 1, audio=self.audio, question="声音")

    def test_scopes_deadline_and_race(self):
        receipt = self.invoke("detect_sound", 1, audio=self.audio, question="声音")
        self.worker = Worker(self.cfg)
        self.assertEqual(receipt, self.invoke("get_operation", 1))
        with self.assertRaisesRegex(Problem, "请求号"):
            self.invoke("detect_sound", 1, audio=self.audio, question="不同")
        other = {**CONTEXT, "access_identity": "consumer:studio:unrelated"}
        with self.assertRaises(Problem):
            self.invoke("get_operation", 1, other)
        with self.assertRaises(Problem):
            self.invoke("detect_sound", 2, other, audio=self.audio, question="声音")
        with self.assertRaises(Problem):
            self.invoke("detect_sound", 2, audio="C:/private/audio.wav", question="声音")
        op = Operation(self.vault, SCOPE)
        op.read(self.audio, {"analyze"})
        self.vault.clean(self.audio)
        with self.assertRaisesRegex(Problem, "处理期间"):
            op.finish("other", "digest", {}, "detect_sound", self.cancel)
        self.invoke("locate_video", 3, video=self.video, question="变化")
        with patch("store.time.time", return_value=9999999999):
            with self.assertRaises(Problem):
                self.invoke("get_operation", 3)
        self.cancel.set()
        with self.assertRaisesRegex(Problem, "取消"):
            self.invoke("get_operation", 3)

    def test_render_playback(self):
        result = self.invoke(
            "render_media",
            1,
            format={"container": "wav", "codec": "pcm_s16le"},
            tracks=[dict(source=self.audio, range=dict(from_ms=0, to_ms=100), kind="audio", at_ms=100)],
        )["result"]
        analyzed = self.invoke("detect_sound", 2, audio=result["media"], question="开头")["result"]
        self.assertEqual(analyzed["observations"][0]["duration_ms"], 100)
        playback = self.invoke("prepare_playback", 3, media=result["media"])["result"]
        self.assertFalse(playback["playing"])
        with self.assertRaises(Problem):
            self.invoke("detect_sound", 4, audio=playback["playback_ref"], question="开头")
        self.vault.clean(self.audio)
        with self.assertRaises(Problem):
            self.invoke("get_operation", 3)

    @unittest.skipUnless(shutil.which("tesseract"), "Tesseract unavailable")
    def test_ocr(self):
        im = Image.new("RGB", (420, 140), "white")
        ImageDraw.Draw(im).text((50, 26), "CLOCK 24", font=ImageFont.load_default(size=60), fill="black")
        ref = self.vault.ingest(SCOPE, png(im), 90, ["analyze"])
        result = self.invoke("read_ocr", 1, image=ref, region=dict(x=35, y=15, width=380, height=110))[
            "result"
        ]
        self.assertEqual(" ".join(item["text"] for item in result["blocks"]), "CLOCK 24")
        self.assertGreaterEqual(result["blocks"][0]["x"], 50)
        with self.assertRaises(Problem):
            self.invoke("crop_image", 2, image=ref, region={})

    def test_fail_closed(self):
        with self.assertRaisesRegex(Problem, "用途"):
            self.invoke("identify_speaker", 1, audio=self.audio, from_ms=0, to_ms=500)
        allowed = self.vault.ingest(SCOPE, audio(), 90, ["analyze", "voice"])
        with self.assertRaisesRegex(Problem, "离线模型"):
            self.invoke("identify_speaker", 1, audio=allowed, from_ms=0, to_ms=500)
        with self.assertRaisesRegex(Problem, "离线模型"):
            self.invoke("transcribe_audio", 2, audio=self.audio)
        with self.assertRaises(Problem):
            self.invoke("sample_frames", 3, video=self.video, from_ms=1, to_ms=400, step_ms=0)


if __name__ == "__main__":
    unittest.main()
