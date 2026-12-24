"""Offline, in-memory SAPI voices. Never open a microphone, file sample or speaker."""

import argparse
import base64
import json
import os
import statistics
import subprocess
import tempfile
import threading
import time
from array import array
from pathlib import Path

from signals import Audio, Problem
from store import owner
from worker import Worker

HUI = "TTS_MS_ZH-CN_HUIHUI_11.0"
DAVID = "TTS_MS_EN-US_DAVID_11.0"
ZIRA = "TTS_MS_EN-US_ZIRA_11.0"


def synth(voice, text):
    script = r"""
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Speech
    $engine=[System.Speech.Synthesis.SpeechSynthesizer]::new()
    $voice=$engine.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Id -eq 'VOICE' }
    if (!$voice) {throw 'missing voice'}
    $audio=[System.IO.MemoryStream]::new()
    $format=[System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(16000,16,1)
    $engine.SetOutputToAudioStream($audio,$format)
    $engine.SelectVoice($voice.VoiceInfo.Name)
    $engine.Speak([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('TEXT')))
    $engine.SetOutputToNull()
    $engine.Dispose()
    $audio.WriteTo([Console]::OpenStandardOutput())
    """
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    transcript = base64.b64encode(text.encode()).decode()
    task = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command",
         script.replace("VOICE", voice).replace("TEXT", transcript)],
        check=True, capture_output=True, timeout=15,
    )
    return array("h", task.stdout)


def run(config):
    worker = Worker(config)
    ctx = {"instance_ref": "lab", "access_identity": "tester"}
    scope = owner(*ctx.values())
    cancel = threading.Event()
    number = 0

    def insert(pcm):
        return worker.vault.ingest(scope, Audio(16000, pcm).wav(), 120, ["analyze", "voice"])

    def identify(audio, candidates=(), start=0, end=None):
        nonlocal number
        number += 1
        params = dict(request_id=str(number), audio=audio[0], candidates=list(candidates),
                      from_ms=start, to_ms=end or len(audio[1]) // 16)
        t = time.perf_counter()
        reply = worker.invoke("identify_speaker", params, ctx, cancel)["result"]
        reply["timing_ms"]["return"] = round((time.perf_counter() - t) * 1000, 3)
        assert reply["identity"] is None
        return reply

    first = synth(HUI, "今天天气很好，我们一起出去走走吧。")
    second = synth(HUI, "请帮忙把这个新做的音乐发给大家。")
    english = "What a wonderful evening to go out for a walk."
    third, unknown = synth(DAVID, english), synth(ZIRA, english)
    enroll = [insert(second), insert(synth(DAVID, "Can you help me send this song to everyone?"))]
    a = insert(first), first
    cold = identify(a, enroll)
    warm = [identify(a, enroll) for _ in range(10)]
    for item in [cold, *warm]:
        assert item["segments"][0]["candidate"] == enroll[0]
    assert cold["cache_hits"] == 0 and all(it["cache_hits"] == 2 for it in warm)
    pad = array("h", [0]) * 6400
    fourth = synth(HUI, "明天我想看着星星，听着音乐。")
    ordered = first + pad + third + pad + fourth
    query = insert(ordered), ordered
    parts = identify(query, enroll)["segments"]
    turns = [s for s in parts if s["status"] == "clue"]
    assert all(s["candidate"] is None for s in parts if s["status"] == "too_short")
    assert [s["candidate"] for s in turns] == [enroll[0], enroll[1], enroll[0]], turns
    for seg, at in zip(turns, (0, len(first + pad), len(first + pad + third + pad))):
        assert abs(seg["from_ms"] - at // 16) <= 250
    anon = identify(query)["segments"]
    assert anon[0]["speakers"] == anon[2]["speakers"] != anon[1]["speakers"]
    assert all(s["status"] in ("anonymous", "too_short") and not s["candidate"] for s in anon)
    shifted = identify(query, enroll, start=len(first + pad) // 16,
                       end=len(first + pad + third) // 16)["segments"]
    assert shifted[0]["candidate"] == enroll[1] and shifted[0]["from_ms"] >= len(first + pad) // 16
    stranger = identify((insert(unknown), unknown), enroll)["segments"]
    assert stranger and all(s["status"] == "unknown" and s["candidate"] is None for s in stranger)
    mixed = array("h", ((x + y) // 2 for x, y in zip(first, third)))
    mixed_parts = identify((insert(mixed), mixed), enroll)["segments"]
    assert any(s["overlap"] and s["to_ms"] - s["from_ms"] >= 1000 for s in mixed_parts)
    assert all(s["candidate"] is None for s in mixed_parts)
    short = identify(a, enroll, end=570)["segments"]
    assert short and all(s["candidate"] is None and s["status"] == "too_short" for s in short)
    assert not identify((insert(pad), pad), enroll)["segments"]
    conflict = identify(a, [enroll[0], insert(second)])["segments"]
    assert conflict[0]["status"] == "ambiguous" and not conflict[0]["candidate"]
    worker.vault.clean(enroll[0])
    for action in ["get_operation", "identify_speaker"]:
        try:
            if action == "identify_speaker":
                identify(a, enroll)
            else:
                worker.invoke(action, dict(request_id="1"), ctx, cancel)
        except Problem as exc:
            assert exc.code == "ACCESS_DENIED"
        else:
            raise AssertionError("revoked voice sample still usable")
    assert not any(key[1] == enroll[0] for key in worker.speech.index.cache)
    output = dict(
        enrollment_count=2, synthesized_voices=3, sample_duration_ms=len(first) // 16,
        cold_ms=cold["timing_ms"],
        warm_median_ms={k: round(statistics.median(w["timing_ms"][k] for w in warm), 3)
                        for k in cold["timing_ms"]},
        voices=[[s["from_ms"], s["to_ms"], s["speakers"], s["candidates"][0]["cosine"]]
                for s in turns],
        stranger_max_cosine=stranger[0]["candidates"][0]["cosine"],
        overlap=[[s["from_ms"], s["to_ms"]] for s in mixed_parts if s["overlap"]],
        short=short,
    )
    if config.get("sapi_script"):
        text = "今天天气很好"
        ref = insert(synth(HUI, text))
        words = worker.invoke("transcribe_audio", dict(audio=ref, language="zh-CN", request_id="sapi"),
                              ctx, cancel)["result"]["words"]
        assert words[0]["text"] == text, words
        output["transcript"] = words[0]["text"]
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--models", required=True, type=Path)
    cli.add_argument("--sapi-script", type=Path)
    args = cli.parse_args()
    folder = args.models.resolve()
    with tempfile.TemporaryDirectory() as tmp:
        run(dict(store=str(Path(tmp) / "voices.db"), speaker_backend="campplus",
                 speaker_model=str(folder / "campplus.onnx"),
                 segmentation_model=str(folder / "segmentation.onnx"),
                 asr_backend="sapi", sapi_script=str(args.sapi_script.resolve()) if args.sapi_script else None))
