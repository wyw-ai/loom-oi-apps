"""Anonymous turns and optional within-request, consent-scoped voice comparison."""

import hashlib
import math
import threading
import time
from collections import OrderedDict
from pathlib import Path

from signals import Problem, require

CAMPPLUS = "e6af4d4c444f3dab01d991bb9b7d5af98eb979e329f6c8880a19d5553561ed25"
SEGMENTATION = "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079"
MIN_VOICE_MS = 1000
MIN_COSINE = 0.6
MIN_MARGIN = 0.1


def model_file(config, key, sha):
    path = Path(config.get(key) or "")
    require(
        path.is_absolute() and path.is_file() and path.stat().st_size <= 32_000_000
        and hashlib.sha256(path.read_bytes()).hexdigest() == sha,
        f"请配置已校验的本机 {key} 文件", "UNAVAILABLE",
    )
    return str(path)


class Models:
    def __init__(self, config):
        speaker = model_file(config, "speaker_model", CAMPPLUS)
        segmentation = model_file(config, "segmentation_model", SEGMENTATION)
        import numpy
        import sherpa_onnx as so

        self.np = numpy
        emb = so.SpeakerEmbeddingExtractorConfig(model=speaker, num_threads=1, provider="cpu")
        dia = so.OfflineSpeakerDiarizationConfig(
            segmentation=so.OfflineSpeakerSegmentationModelConfig(
                pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=segmentation, window_shift_ratio=0.3
                ),
                num_threads=1, provider="cpu",
            ),
            embedding=emb,
            clustering=so.FastClusteringConfig(num_clusters=-1, threshold=0.5),
            min_duration_on=0.12, min_duration_off=0.25,
        )
        require(emb.validate() and dia.validate(), "无法加载声纹模型", "UNAVAILABLE")
        self.encoder = so.SpeakerEmbeddingExtractor(emb)
        self.diarizer = so.OfflineSpeakerDiarization(dia)

    def samples(self, audio):
        return self.np.asarray(audio.pcm, dtype=self.np.float32) / 32768.0

    def turns(self, audio):
        if audio.duration < 250:
            return []
        result = self.diarizer.process(self.samples(audio))
        return [(max(0, round(t.start * 1000)), min(audio.duration, round(t.end * 1000)), t.speaker)
                for t in result.sort_by_start_time()]

    def embedding(self, audio):
        stream = self.encoder.create_stream()
        samples = self.samples(audio)
        if (self.np.mean(self.np.abs(samples) >= 0.999) > 0.01
                or self.np.mean(samples**2) < 1e-5):
            return None
        stream.accept_waveform(16000, samples)
        stream.input_finished()
        if not self.encoder.is_ready(stream):
            return None
        vector = self.encoder.compute(stream)
        norm = math.hypot(*vector)
        if len(vector) == 192 and math.isfinite(norm) and norm > 0:
            return tuple(x / norm for x in vector)


def split_turns(turns, offset):
    """Cut at every boundary so overlapping samples can never enter matching."""
    intervals = []
    labels = {}
    edges = sorted({p for a, b, _ in turns if a < b for p in (a, b)})
    for start, end in zip(edges, edges[1:]):
        speakers = sorted({s for a, b, s in turns if a <= start < b})
        if speakers:
            names = [labels.setdefault(s, f"speaker_{len(labels) + 1}") for s in speakers]
            intervals.append(dict(from_ms=offset + start, to_ms=offset + end, speakers=names,
                                  overlap=len(names) > 1, candidate=None))
    return intervals


def match(segment, vector, samples):
    if vector is None:
        segment["status"] = "low_quality"
        return
    scores = sorted(
        ((sum(x * y for x, y in zip(vector, known, strict=True)), ref)
         for ref, known in samples.items()), reverse=True,
    )
    segment["candidates"] = [dict(ref=ref, cosine=round(score, 4)) for score, ref in scores]
    if not scores or scores[0][0] < MIN_COSINE:
        segment["status"] = "unknown"
    elif len(scores) > 1 and scores[0][0] - scores[1][0] < MIN_MARGIN:
        segment["status"] = "ambiguous"
    else:
        segment["candidate"] = scores[0][1]
        segment["status"] = "clue"


def elapsed(start):
    return round((time.perf_counter() - start) * 1000, 3)


class SpeakerIndex:
    """Only candidate embeddings, never live queries. Worker-local, max 32, ≤60 s."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.models = None
        self.cache = OrderedDict()
        self.lock = threading.Lock()

    def prepare(self):
        if self.models is None:
            self.models = Models(self.cfg)

    def purge(self, vault):
        with self.lock:
            keys = list(self.cache)
        if not keys:
            return
        with vault.open() as db:
            keys = [key for key in keys if not db.execute(
                "SELECT 1 FROM material WHERE scope=? AND id=? AND sha=? AND expires>? "
                "AND permissions=?",
                (*key[:3], int(time.time()), key[3]),
            ).fetchone()]
        with self.lock:
            for key in keys:
                self.cache.pop(key, None)
            for key, (until, _) in list(self.cache.items()):
                if until <= time.monotonic():
                    del self.cache[key]

    def candidate(self, op, ref, audio):
        from store import pack

        sha, expiry, permissions, _ = op.refs[ref]
        key = (op.scope, ref, sha, pack(sorted(permissions)))
        with self.lock:
            if key in self.cache:
                until, vector = self.cache[key]
                if until > time.monotonic():
                    self.cache.move_to_end(key)
                    return vector, True
                del self.cache[key]
        segments = split_turns(self.models.turns(audio), 0)
        # Enrollment must be an independently authorized single voice. Never
        # concatenate uncertain or overlapping turns to meet the time limit.
        if len({s for t in segments for s in t["speakers"]}) != 1:
            return None, False
        best = max(segments, key=lambda t: t["to_ms"] - t["from_ms"])
        if best["to_ms"] - best["from_ms"] < MIN_VOICE_MS:
            return None, False
        vector = self.models.embedding(audio.cut(best["from_ms"], best["to_ms"]))
        if vector is not None:
            op.check_sources()
            with self.lock:
                if len(self.cache) >= 32:
                    self.cache.popitem(last=False)
                self.cache[key] = (time.monotonic() + min(expiry - time.time(), 60), vector)
        return vector, False

    def identify(self, op, p, audio, samples, start, end):
        clock = time.perf_counter()
        require(all(a.duration <= 15_000 for a in samples), "候选样本最长 15 秒")
        self.prepare()
        load = elapsed(clock)
        op.check_sources()
        stamp = time.perf_counter()
        segments = split_turns(self.models.turns(audio.cut(start, end)), start)
        segmentation = elapsed(stamp)
        require(len(segments) <= 128, "说话段过多，请缩短音轨")
        refs = p.get("candidates", [])
        ready = []
        for seg in segments:
            if seg["overlap"]:
                seg["status"] = "overlap"
            elif seg["to_ms"] - seg["from_ms"] < MIN_VOICE_MS:
                seg["status"] = "too_short"
            else:
                ready.append(seg)
                seg["status"] = "anonymous"
        index, excluded = {}, []
        hits = 0
        stamp = time.perf_counter()
        if ready:
            for ref, sample in zip(refs, samples, strict=True):
                op.check_sources()
                vector, hit = self.candidate(op, ref, sample)
                hits += int(hit)
                if vector is not None:
                    index[ref] = vector
                else:
                    excluded.append(ref)
        preparation = elapsed(stamp)
        extraction = search = 0
        for seg in ready if refs else []:
            op.check_sources()
            stamp = time.perf_counter()
            vector = self.models.embedding(audio.cut(seg["from_ms"], seg["to_ms"]))
            extraction += elapsed(stamp)
            stamp = time.perf_counter()
            match(seg, vector, index)
            search += elapsed(stamp)
        return dict(
            identity=None, segments=segments, checked=[start, end], gaps=[],
            method="pyannote-segmentation-3.0+campplus-zh-16k", excluded_candidates=excluded,
            thresholds=dict(min_voice_ms=MIN_VOICE_MS, min_cosine=MIN_COSINE, min_margin=MIN_MARGIN),
            cache_hits=hits, timing_ms=dict(
                load=load, segmentation=segmentation, prepare_candidates=preparation,
                extract=round(extraction, 3), search=round(search, 3),
                first_eligible_audio=ready[0]["from_ms"] + MIN_VOICE_MS - start if ready else None,
                compute=elapsed(clock),
            ),
            limits=[
                "片段内匿名编号仅为估计，重叠和换人可能漏检。静音、短片段或检测失败时可无结果。",
                "候选匹配仅为相似度线索，不能确认身份、方位或活体。音轨为空缺时不做比对。",
            ],
        )
