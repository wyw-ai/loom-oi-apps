"""Finite, offline signal analysis. Never open a path supplied by an Action."""

import io
import math
import sys
import wave
from array import array
from dataclasses import dataclass
from statistics import mean, median

from PIL import Image, ImageChops, ImageStat


class Problem(Exception):
    def __init__(self, text, code="INVALID_ARGUMENT"):
        self.code = code
        super().__init__(text)


def require(condition, text="材料或参数不受支持", code="INVALID_ARGUMENT"):
    if not condition:
        raise Problem(text, code)


def integer(v, lo, hi):
    require(type(v) is int and lo <= v <= hi, f"需要 {lo} 至 {hi} 范围内的整数")
    return v


def interval(params, duration):
    start = integer(params.get("from_ms", 0), 0, duration - 1)
    end = integer(params.get("to_ms", duration), start + 1, duration)
    return start, end


def rect(region, size):
    w, h = size
    if region is None:
        return 0, 0, w, h
    require(
        isinstance(region, dict) and set(region) == {"x", "y", "width", "height"},
        "裁片需要 x,y,width,height",
    )
    x, y = integer(region["x"], 0, w - 1), integer(region["y"], 0, h - 1)
    return x, y, x + integer(region["width"], 1, w - x), y + integer(region["height"], 1, h - y)


def region(box):
    x, y, x2, y2 = box
    return dict(x=x, y=y, width=x2 - x, height=y2 - y)


def png(image):
    data = io.BytesIO()
    image.save(data, "PNG")
    return data.getvalue()


def frames(data):
    # Keep a hard bound on decoded memory, even for tiny compressed clips.
    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "GIF", "WEBP"]) as image:
        result = []
        total = 0
        while True:
            require(
                image.width * image.height * (len(result) + 1) <= 20_000_000 and len(result) < 360,
                "请提交更小的图像或片段",
            )
            frame = image.convert("RGB")
            duration = int(image.info.get("duration", 0))
            result.append((total, duration, frame))
            total += duration
            try:
                image.seek(len(result))
            except EOFError:
                break
    if len(result) > 1:
        require(all(dt > 0 for t, dt, _ in result) and total <= 60_000, "片段须有帧时刻，最长 60 秒")
    return result


def still(data):
    seq = frames(data)
    require(len(seq) == 1, "请先从视频抽帧")
    return seq[0][2]


def describe(image):
    stat = ImageStat.Stat(image)
    return {
        "size": image.size,
        "mean_rgb": [round(v, 1) for v in stat.mean],
        "luma_8bit": round(ImageStat.Stat(image.convert("L")).mean[0], 1),
    }


def changes(before, now):
    require(before.size == now.size, "前后帧尺寸应相同")
    channels = ImageChops.difference(now, before).split()
    peak = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
    mask = peak.point([0] * 30 + [255] * 226)
    box = mask.getbbox()
    return {
        "mean_max_channel_delta": round(ImageStat.Stat(peak).mean[0], 2),
        "changed_fraction": round(ImageStat.Stat(mask).mean[0] / 255, 6),
        "bounds": region(box) if box else None,
        "luma_delta": round(
            ImageStat.Stat(now.convert("L")).mean[0] - ImageStat.Stat(before.convert("L")).mean[0], 2
        ),
    }


def missing(gaps, start, end):
    return any(a < end and b > start for a, b in gaps)


def locate(seq, start, end, gaps):
    evidence = []
    scanned = []
    previous = None
    checked = []
    skipped = []
    for t, duration, im in seq:
        if t >= end or t + duration <= start:
            continue
        covered = [max(start, t), min(end, t + duration)]
        if missing(gaps, t, t + duration):
            previous = None
            skipped.append(covered)
            continue
        checked.append(covered)
        scanned.append(t)
        if previous is not None:
            change = changes(previous, im)
            if change["bounds"]:
                evidence.append({"from_ms": t, "to_ms": min(t + duration, end), **change})
        previous = im
    return dict(
        observations=evidence,
        frame_times_ms=scanned,
        checked=checked,
        gaps=skipped,
        method="max-channel-delta>=30",
        interpretations=[],
        limits=["帧间变化不证明游戏状态或具体动作"],
    )


@dataclass
class Audio:
    rate: int
    pcm: array

    @classmethod
    def decode(cls, raw):
        with wave.open(io.BytesIO(raw), "rb") as w:
            rate = w.getframerate()
            n = w.getnframes()
            require(
                w.getnchannels() == 1
                and w.getsampwidth() == 2
                and 8_000 <= rate <= 48_000
                and rate // 100 <= n <= 60 * rate,
                "仅支持 8–48 kHz 单声道 PCM16 WAV，最长 60 秒",
            )
            pcm = array("h", w.readframes(n))
            require(len(pcm) == n, "音频不完整")
            if sys.byteorder != "little":
                pcm.byteswap()
            return cls(rate, pcm)

    @property
    def duration(self):
        return len(self.pcm) * 1000 // self.rate

    def cut(self, start, end):
        return Audio(self.rate, self.pcm[start * self.rate // 1000 : end * self.rate // 1000])

    def raw(self):
        data = self.pcm
        if sys.byteorder != "little":
            data = array("h", data)
            data.byteswap()
        return data.tobytes()

    def wav(self):
        data = io.BytesIO()
        with wave.open(data, "wb") as out:
            out.setnchannels(1)
            out.setframerate(self.rate)
            out.setsampwidth(2)
            out.writeframes(self.raw())
        return data.getvalue()


def dbfs(v):
    return round(20 * math.log10(max(v, 1) / 32768), 2)


def periodicity(samples, rate):
    # A pitch proxy for stable periodic intervals, rejecting irregular/noisy windows.
    crossings = [
        i - samples[i] / (samples[i] - samples[i - 1])
        for i in range(1, len(samples))
        if samples[i - 1] <= 0 < samples[i]
    ]
    if len(crossings) < 4:
        return None
    periods = [b - a for a, b in zip(crossings, crossings[1:])]
    length = mean(periods)
    if max(abs(v - length) for v in periods) > 0.1 * length:
        return None
    return round(rate / length, 1)


def acoustic_period(samples, rate):
    # Use zero crossings on simple tones. Speech harmonics introduce extra
    # crossings, so also look for a strong repeated waveform in a bounded band.
    tone = periodicity(samples, rate)
    if tone is not None:
        # A regular out-of-band tone is not evidence for a subharmonic.
        if not 65 <= tone <= 2000:
            return None
        # A strong second harmonic can create two equally spaced crossings.
        lag = round(rate / tone)
        repeated = sum(a * b for a, b in zip(samples, samples[lag:]))
        energy = sum(v * v for v in samples[:-lag]) * sum(v * v for v in samples[lag:])
        if energy and repeated >= 0.85 * math.sqrt(energy):
            return tone
    # A quiet lead-in or codec ringing can spoil the first crossing. Keep
    # the same 65–2000 Hz search band in the fallback, with at least four
    # samples per cycle. Otherwise the first visible peak of 660 Hz can
    # correspond to two cycles and be mistaken for 330 Hz.
    step = max(1, rate // 8000)
    effective_rate = rate / step
    points = [sum(samples[k:k + step]) / step for k in range(0, len(samples) - step + 1, step)]
    center = mean(points)
    x = [v - center for v in points]
    squares = [0.0]
    for v in x:
        squares.append(squares[-1] + v * v)
    best = 0
    peaks = []
    last = previous = None
    for lag in range(int(effective_rate / 2000) - 1, int(effective_rate / 65) + 2):
        length = math.sqrt(squares[-1-lag] * (squares[-1] - squares[lag]))
        if not length:
            return None
        score = sum(a * b for a, b in zip(x, x[lag:])) / length
        if previous is not None and previous < last >= score:
            # Compare interpolated peaks so a fractional period need not
            # lose to a later multiple closer to a whole number of samples.
            offset = 0.5 * (previous - score) / (previous - 2 * last + score)
            peak = last + 0.25 * (score - previous) * offset
            hz = effective_rate / (lag - 1 + offset)
            best = max(best, peak)
            peaks.append((peak, hz))
        previous, last = last, score
    for score, hz in peaks:
        if score >= max(0.78, best * 0.92):
            return round(hz, 1) if 65 <= hz <= 2000 else None


def changes_in_sound(runs, impulses, checked):
    events = []
    for start, end in checked:
        # A missing interval terminates a run. Never treat a dropout as a cessation.
        transient = [x for x in impulses if start <= x["from_ms"] < end]
        if len(transient) >= 3 and end - transient[-1]["to_ms"] >= 300:
            a = transient[-1]["to_ms"]
            events.append(dict(kind="no_further_transients", from_ms=a, to_ms=end,
                               prior_count=len(transient), prior_from_ms=transient[0]["from_ms"],
                               background_active=any(
                                   item["active"] and item["from_ms"] <= a and item["to_ms"] >= end
                                   for item in runs)))
    for run in runs:
        periods = [p for p in run.get("periodic_hz", []) if p["hz"] is not None]
        if len(periods) >= 4:
            left = median(p["hz"] for p in periods[:2])
            right = median(p["hz"] for p in periods[-2:])
            events.append(dict(kind="periodic_change", from_ms=periods[0]["at_ms"],
                               to_ms=periods[-1]["at_ms"] + 60, first_hz=round(left, 1),
                               last_hz=round(right, 1), delta_hz=round(right - left, 1),
                               valid_windows=len(periods)))
    return sorted(events, key=lambda x: x["from_ms"])


def sounds(audio, gaps):
    # Threshold and intervals are deliberately observable, not semantic labels.
    runs = []
    impulses, checked = [], []
    peak = 0
    start = 0
    for stop, resume in [*gaps, [audio.duration, audio.duration]]:
        if stop > start:
            checked.append([start, stop])
        start = resume
    for start, stop in checked:
        peak = max(peak, analyze_window(audio, start, stop, runs, impulses))
    require(len(runs) <= 512 and len(impulses) <= 512, "信号变化过多，请先缩短片段")
    for item in runs:
        t, end = item["from_ms"], item["to_ms"]
        item["duration_ms"] = end - t
        item["rms_dbfs"] = dbfs(math.sqrt(item.pop("energy") / len(audio.cut(t, end).pcm)))
        if item["active"]:
            item["periodic_hz"] = [
                dict(at_ms=p, hz=acoustic_period(audio.cut(p, p + 60).pcm, audio.rate))
                for p in range(t, end - 59, 60)
            ]
    return dict(
        observations=runs,
        transients=impulses,
        changes=changes_in_sound(runs, impulses, checked),
        interpretations=[],
        peak_dbfs=dbfs(peak) if checked else None,
        method="10 ms RMS >= -42 dBFS, 60 ms positive zero crossings or autocorrelation >= 0.78, peak derivative > max(0.06 FS, 3 x RMS), floor -90.31 dBFS",
        checked=checked,
        gaps=gaps,
        limits=["低电平不等于说话停顿。周期不确定身份或情绪。短促脉冲可来自多种声源。背景持续仅指可测电平，不能确认音乐或键盘。"],
    )


def analyze_window(audio, start, stop, runs, impulses):
    peak = 0
    last_sample = None
    for t in range(start, stop, 10):
        end = min(t + 10, stop)
        seg = audio.cut(t, end).pcm
        energy = sum(s * s for s in seg)
        peak = max(peak, max(map(abs, seg)))
        rms = math.sqrt(energy / len(seg))
        variation = max(abs(seg[n] - seg[n - 1]) for n in range(1, len(seg)))
        if last_sample is not None:
            variation = max(variation, abs(last_sample - seg[0]))
        last_sample = seg[-1]
        if variation > max(32768 * 0.06, 3 * rms):
            impulses.append(dict(from_ms=t, to_ms=end, max_step=round(variation / 32768, 5)))
        loud = dbfs(rms) >= -42
        if not runs or t == start or runs[-1]["active"] != loud:
            runs.append(dict(active=loud, from_ms=t, to_ms=end, energy=energy))
        else:
            runs[-1]["to_ms"] = end
            runs[-1]["energy"] += energy
    return peak


def decode(raw):
    require(0 < len(raw) <= 16 * 1024 * 1024, "单份材料不超过 16 MiB")
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        audio = Audio.decode(raw)
        return dict(kind="audio", duration_ms=audio.duration, rate=audio.rate)
    seq = frames(raw)
    return dict(
        kind="image" if len(seq) == 1 else "video",
        size=seq[0][2].size,
        frames=len(seq),
        duration_ms=sum(s[1] for s in seq),
    )
