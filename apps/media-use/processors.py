"""Bounded offline media processing. A stored reference grants no permission on its own."""

import csv
import io
import json
import math
import os
import re
import shutil
import subprocess
from array import array
from pathlib import Path

from PIL import Image

from signals import (
    Audio,
    Problem,
    changes,
    describe,
    frames,
    integer,
    interval,
    locate,
    missing,
    png,
    rect,
    region,
    require,
    sounds,
    still,
)


def ocr(image, box, languages):
    require(
        isinstance(languages, list)
        and 1 <= len(languages) <= 3
        and all(isinstance(v, str) and re.fullmatch(r"[a-z_]{3,16}", v) for v in languages),
        "请使用 Tesseract 语言代码",
    )
    exe = shutil.which("tesseract")
    require(exe, "此设备未安装 Tesseract", "UNAVAILABLE")
    try:
        task = subprocess.run(
            [exe, "stdin", "stdout", "-l", "+".join(languages), "--psm", "6", "tsv"],
            input=png(image.crop(box)),
            capture_output=True,
            timeout=8,
            check=True,
        )
    except (subprocess.SubprocessError, OSError):
        raise Problem("OCR 未完成，请核对语言包和时限", "UNAVAILABLE")
    blocks = []
    for row in csv.DictReader(io.StringIO(task.stdout.decode()), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row["level"] == "5" and row["text"].strip():
            blocks.append(
                dict(
                    text=row["text"],
                    score=float(row["conf"]),
                    x=box[0] + int(row["left"]),
                    y=box[1] + int(row["top"]),
                    width=int(row["width"]),
                    height=int(row["height"]),
                )
            )
    return dict(
        blocks=blocks,
        checked=region(box),
        unreadable=[] if blocks else [region(box)],
        method="tesseract-tsv",
    )


class Speech:
    """Operator-selected offline backends, never acquire models at runtime."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.model = None
        self.spk = None
        self.index = None
        if cfg.get("speaker_backend") == "campplus":
            from speakers import SpeakerIndex

            self.index = SpeakerIndex(cfg)

    def sapi(self, audio):
        path = Path(self.cfg.get("sapi_script") or "")
        require(
            os.name == "nt" and path.is_absolute() and not str(path).startswith("\\")
            and path.name == "speech.ps1" and path.is_file(),
            "请配置本机离线中文听写脚本", "UNAVAILABLE",
        )
        require(250 <= audio.duration <= 15000, "每段中文听写限 0.25 到 15 秒")
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        try:
            task = subprocess.run(
                [str(shell), "-NoProfile", "-NonInteractive", "-File", str(path),
                 "-Mode", "transcribe"],
                input=audio.wav(), capture_output=True, timeout=25,
            )
            require(task.returncode in (0, 2), "本机中文听写失败", "UNAVAILABLE")
            text = task.stdout.decode("utf8").strip() if task.returncode == 0 else ""
        except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
            raise Problem("本机中文听写不可用", "UNAVAILABLE") from exc
        return dict(
            method="sapi-ms-2052-80-desk", checked=[0, audio.duration],
            words=[dict(text=text, from_ms=0, to_ms=audio.duration)] if text else [],
            gaps=[] if text else [[0, audio.duration]],
            limits=["时刻仅指整段输入范围，无逐字时间戳。没有听写结果不代表没有说话。"],
        )

    def run(self, op, p, compare):
        permissions = {"analyze", "voice"} if compare else {"analyze"}
        audio = Audio.decode(op.read(p["audio"], permissions))
        start, end = interval(p, audio.duration)
        candidates = p.get("candidates", [])
        require(len(candidates) <= 5 and len(set(candidates)) == len(candidates)
                and p["audio"] not in candidates, "请提供至多五个独立的候选引用")
        samples = [Audio.decode(op.read(ref, permissions)) for ref in candidates]
        require(all(op.refs[ref][0] != op.refs[p["audio"]][0] for ref in candidates),
                "不能把原片段本身作为声纹候选")
        require(all(a.rate == 16000 for a in [audio, *samples]), "离线语音模型需要 16 kHz PCM16 单声道")
        asr = self.cfg.get("asr_backend", "vosk")
        language = "zh-CN" if asr == "sapi" else self.cfg.get("language")
        if p.get("language"):
            require(p["language"] == language, "未配置该语种的模型", "UNAVAILABLE")
        if not compare and asr == "sapi":
            return self.sapi(audio)
        if compare and self.index:
            try:
                return self.index.identify(op, p, audio, samples, start, end)
            except (ImportError, RuntimeError, OSError, ValueError) as exc:
                raise Problem("无法执行本机离线声纹和分段模型", "UNAVAILABLE") from exc
        require((compare and self.cfg.get("speaker_backend", "vosk") == "vosk")
                or (not compare and asr == "vosk"), "未配置该离线模型", "UNAVAILABLE")
        model = self.cfg.get("asr_model")
        speaker = self.cfg.get("speaker_model")
        require(
            model and Path(model).is_dir() and (not compare or (speaker and Path(speaker).is_dir())),
            "需要配置本机离线模型",
            "UNAVAILABLE",
        )
        try:
            import vosk

            if self.model is None:
                self.model = vosk.Model(str(model))
            if compare and self.spk is None:
                self.spk = vosk.SpkModel(str(speaker))

            def recognize(track):
                rec = vosk.KaldiRecognizer(self.model, track.rate)
                if compare:
                    rec.SetSpkModel(self.spk)
                rec.SetWords(True)
                rec.AcceptWaveform(track.raw())
                return json.loads(rec.FinalResult())

            result = recognize(audio.cut(start, end))
            if not compare:
                words = [
                    dict(
                        text=w["word"],
                        from_ms=round(1000 * w["start"]),
                        to_ms=round(1000 * w["end"]),
                        score=w["conf"],
                    )
                    for w in result.get("result", [])
                ]
                return dict(
                    words=words,
                    checked=[start, end],
                    gaps=[] if words else [[start, end]],
                    method="vosk-local",
                )

            def similarity(a, b):
                if not a or not b or len(a) != len(b):
                    return None
                length = math.hypot(*a) * math.hypot(*b)
                if length > 0:
                    return round(sum(x * y for x, y in zip(a, b)) / length, 4)

            clues = []
            if result.get("spk_frames", 0) >= 100:
                for ref, sample in zip(candidates, samples):
                    known = recognize(sample)
                    if known.get("spk_frames", 0) >= 100:
                        cosine = similarity(result.get("spk"), known.get("spk"))
                        if cosine is not None:
                            clues.append(dict(ref=ref, cosine=cosine))
            return dict(
                identity=None,
                candidates=clues,
                checked=[start, end],
                method="vosk-local",
                limits=["仅适用已知独立单人轨，未区分混音或重叠发言。相似度不能确认身份。"],
            )
        except (ImportError, RuntimeError, OSError, ValueError) as exc:
            raise Problem("无法执行本机离线语音模型", "UNAVAILABLE") from exc


def render(op, p):
    tracks = p["tracks"]
    require(
        1 <= len(tracks) <= 8 and p["format"] == {"container": "wav", "codec": "pcm_s16le"},
        "需要一到八条同采样率音轨，格式为 WAV pcm_s16le",
    )
    mixed = array("i")
    rate = None
    timeline = []
    for track in tracks:
        require(
            isinstance(track, dict)
            and track["kind"] == "audio"
            and set(track) <= {"kind", "source", "at_ms", "range"}
        )
        src = Audio.decode(op.read(track["source"], {"derive"}))
        require(rate is None or rate == src.rate, "请统一采样率")
        rate = src.rate
        start, end = interval(track.get("range", {}), src.duration)
        at = integer(track["at_ms"], 0, 60_000 - (end - start))
        cut = src.cut(start, end)
        first = at * rate // 1000
        mixed.extend(array("i", [0]) * max(0, first + len(cut.pcm) - len(mixed)))
        for n, s in enumerate(cut.pcm, first):
            mixed[n] += s
        timeline.append(dict(source=track["source"], at_ms=at, from_ms=start, to_ms=end))
    pcm = array("h", (max(-32768, min(32767, x)) for x in mixed))
    audio = Audio(rate, pcm)
    require(audio.duration >= 10, "合成音频至少 10 ms")
    ref = op.write(audio.wav(), kind="audio", rate=rate, duration_ms=audio.duration, timeline=timeline)
    return dict(media=ref, tracks=timeline, clipped_samples=sum(n > 32767 or n < -32768 for n in mixed))


def process(handler, op, p, speech):
    if handler == "render_media":
        return render(op, p)
    if handler in ("crop_image", "read_ocr"):
        im = still(op.read(p["image"], {"derive" if handler == "crop_image" else "analyze"}))
        box = rect(p.get("region"), im.size)
        if handler == "read_ocr":
            return ocr(im, box, p.get("languages", ["eng"]))
        out = op.write(png(im.crop(box)), kind="image", source=p["image"], region=region(box))
        return dict(image=out, source=p["image"], region=region(box))
    if handler == "detect_sound":
        wave_data = Audio.decode(op.read(p["audio"], {"analyze"}, allow_gaps=True))
        return sounds(wave_data, op.gaps(p["audio"]))
    if handler in ("identify_speaker", "transcribe_audio"):
        return speech.run(op, p, handler == "identify_speaker")
    if handler in ("sample_frames", "locate_video"):
        seq = frames(
            op.read(p["video"], {"derive" if handler == "sample_frames" else "analyze"}, allow_gaps=True)
        )
        gaps = op.gaps(p["video"])
        require(len(seq) > 1, "需要带帧时刻的动态 GIF、WebP 或 APNG")
        duration = sum(dt for _, dt, _ in seq)
        a, b = interval(p, duration)
        if handler == "locate_video":
            return locate(seq, a, b, gaps)
        step = integer(p["step_ms"], 1, 60_000)
        require(len(range(a, b, step)) <= 48, "最多抽取 48 帧")
        items = []
        skipped = []
        extracted = {}
        for requested in range(a, b, step):
            t, dt, frame = next(f for f in seq if f[0] <= requested < f[0] + f[1])
            if missing(gaps, t, t + dt):
                if not skipped or skipped[-1][0] != t:
                    skipped.append([t, t + dt])
                continue
            if t not in extracted:
                extracted[t] = op.write(
                    png(frame), kind="image", source=p["video"], from_ms=t, to_ms=t + dt
                )
            items.append(dict(image=extracted[t], requested_ms=requested, actual_ms=t))
        return dict(frames=items, gaps=skipped, checked=list(extracted))
    if handler in ("make_image_grid", "inspect_image"):
        require(not p.get("context_refs"), "当前本机算法不解读外部上下文", "UNAVAILABLE")
        require(1 <= len(p["images"]) <= 24, "每次最多 24 张图片")
        images = []
        pixels = 0
        for ref in p["images"]:
            im = still(op.read(ref, {"derive" if handler == "make_image_grid" else "analyze"}))
            pixels += im.width * im.height
            require(pixels <= 20_000_000, "请拆分图片组")
            images.append(im)
        if handler == "inspect_image":
            records = []
            for i, (image, ref) in enumerate(zip(images, p["images"])):
                info = dict(ref=ref, index=i + 1, **describe(image))
                if i and image.size == images[i - 1].size:
                    info.update(delta=changes(images[i - 1], image))
                records.append(info)
            return dict(
                observations=records,
                interpretations=[],
                limits=["仅测量色彩与相邻同尺寸图片变化，未执行语义识别"],
            )
        cols = integer(p["columns"], 1, len(images))
        width = max(im.width for im in images)
        height = max(im.height for im in images)
        size = width * cols, height * math.ceil(len(images) / cols)
        require(math.prod(size) <= 16_000_000, "请减小拼图")
        grid = Image.new("RGB", size)
        cells = []
        for i, (image, ref) in enumerate(zip(images, p["images"])):
            x, y = i % cols * width, i // cols * height
            grid.paste(image, (x, y))
            cells.append(dict(cell=i + 1, image=ref, x=x, y=y, width=image.width, height=image.height))
        return dict(image=op.write(png(grid), kind="image", cells=cells), cells=cells)
    if handler == "prepare_playback":
        raw = op.read(p["media"], {"playback"})
        audio = Audio.decode(raw)
        start, end = interval(p.get("range", {}), audio.duration)
        require(end - start >= 10)
        ref = op.write(
            audio.cut(start, end).wav(), kind="playback", source=p["media"], from_ms=start, to_ms=end
        )
        return dict(
            playback_ref=ref, format="pcm_s16le", rate=audio.rate, range=[start, end], playing=False
        )
    raise Problem("未提供此成员", "NOT_FOUND")
