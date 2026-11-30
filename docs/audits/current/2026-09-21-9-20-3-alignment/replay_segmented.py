"""Read-only diagnostic replay with coarse Chinese normalization.

This is not production code. It tests whether bounded source passages avoid
the zero-duration collapse observed when the same 30-minute file is aligned
as one document.
"""
from __future__ import annotations

import json
import math
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[3]
sys.path.insert(0, str(REPO / "sidecar"))
sys.path.insert(0, str(ROOT / "opencc-temp"))

import stable_whisper
from opencc import OpenCC
from supeiyin.alignment.worker import (
    _canonical_characters,
    _relocation_pairs,
    _result_timings,
    _result_word_evidence,
    _timing_candidate_issues,
    assess_alignment,
)
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline

AUDIO = Path(r"C:\Users\30869\Desktop\0002.mp3")
SOURCE = Path(r"C:\Users\30869\Desktop\3-7488字-背尸四十九天.txt")
MODEL = Path(
    r"C:\Users\30869\AppData\Local\InkForgeSubtitleAligner\runtime\models\base.pt"
)
PATTERN = r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]|[^\W_]+"


def tokens(text: str):
    return [
        (_canonical_characters(match.group()), match.start())
        for match in re.finditer(PATTERN, text)
        if _canonical_characters(match.group())
    ]


def locate(source_text: str, coarse) -> tuple[list[dict[str, object]], float]:
    source_tokens = tokens(source_text)
    spoken: list[str] = []
    segments = []
    for segment in coarse.segments:
        start, end = float(segment.start), float(segment.end)
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
            continue
        first = len(spoken)
        spoken.extend(word for word, _ in tokens(segment.text))
        segments.append((first, len(spoken), start, end))
    pairs = _relocation_pairs([word for word, _ in source_tokens], spoken)
    coverage = len(pairs) / len(source_tokens)
    located = []
    for first, last, start, end in segments:
        matched = [pairs[index] for index in range(first, last) if index in pairs]
        if len(matched) < max(1, (last - first) * 0.5):
            continue
        offset = source_tokens[matched[0]][1]
        if located and (offset <= located[-1][0] or start <= located[-1][1]):
            continue
        located.append((offset, start, end))
    result = []
    for index, (offset, start, end) in enumerate(located):
        source_start = offset if index else 0
        source_end = located[index + 1][0] if index + 1 < len(located) else len(source_text)
        end = located[index + 1][1] if index + 1 < len(located) else end
        if end - start > 60:
            raise ValueError(f"diagnostic location is too wide: {end - start:.3f}s")
        result.append({"start": start, "end": end, "text": source_text[source_start:source_end]})
    return result, coverage


source = SOURCE.read_text(encoding="utf-8-sig")
coarse_payload = json.loads((ROOT / "whole-coarse-asr.json").read_text(encoding="utf-8"))
converter = OpenCC("t2s")
coarse = SimpleNamespace(
    segments=[
        SimpleNamespace(start=item["start"], end=item["end"], text=converter.convert(item["text"]))
        for item in coarse_payload["segments"]
    ]
)
located, coarse_coverage = locate(source, coarse)
model = stable_whisper.load_model("base", device="cuda", download_root=str(MODEL.parent))
started = time.monotonic()
result = model.align_words(
    str(AUDIO), located, "zh", verbose=False, regroup=False, stream=True
)
timings = _result_timings(result)
quality = assess_alignment(source, [item["text"] for item in timings])
document = SubtitlePipeline().build(
    source_text=source,
    language="zh-CN",
    timings=[
        RawTiming(item["text"], int(item["start_ms"]), int(item["end_ms"]))
        for item in timings
    ],
    audio_duration_ms=1_825_584,
    minimum_mapping_confidence=0.95,
    maximum_unmatched_run=256,
)
payload = {
    "elapsed_seconds": round(time.monotonic() - started, 3),
    "coarse_source_coverage": coarse_coverage,
    "located_segments": len(located),
    "timing_count": len(timings),
    "mapping_confidence": quality.confidence,
    "longest_unmatched_run": quality.longest_unmatched_run,
    "max_anchor_chars": quality.max_anchor_chars,
    "word_evidence": _result_word_evidence(result),
    "timing_issues": _timing_candidate_issues(timings, 1825.584),
    "pipeline_build": "passed",
    "pipeline_mapping_confidence": document.quality.mapping_confidence,
    "cue_count": len(document.cues),
}
(ROOT / "segmented-replay-result.json").write_text(
    json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(json.dumps(payload, ensure_ascii=False))
