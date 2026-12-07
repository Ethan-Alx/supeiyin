from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from supeiyin.domain.models import Chunk
from supeiyin.subtitles.models import RawTiming
from supeiyin.subtitles.timing_trust import TimingTrustReport

# These exact workers differ only in optional-accelerator diagnostic recording.
# Never extend this set for inference changes without reviewing their outputs.
_DIAGNOSTIC_ONLY_WORKERS = frozenset(
    {
        "1c91624a1efa088d043009003be0a751732a9fa179ebc7c94cf4ccf35d1952e7",
        "cb8344b810e59112c4401041846bbad8d2dc6e490091ae60f89f361c9e3c92b2",
    }
)


def _compatible_alignment_identity(saved, current):
    if saved == current:
        return True
    if not isinstance(saved, dict) or not isinstance(current, dict):
        return False
    if saved.get("schema") != 4 or current.get("schema") != 4:
        return False
    if not {"model", "model_weights", "dependency_lock_sha256"} <= saved.keys():
        return False
    return (
        saved.get("worker_sha256") in _DIAGNOSTIC_ONLY_WORKERS
        and current.get("worker_sha256") in _DIAGNOSTIC_ONLY_WORKERS
        and {k: v for k, v in saved.items() if k != "worker_sha256"}
        == {k: v for k, v in current.items() if k != "worker_sha256"}
    )


def _failure_diagnostics(
    *,
    timing_candidates: list[TimingTrustReport],
    timing_fallback_reason: str,
    timing_provider_attempts: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    diagnostics: dict[str, object] = {
        "quality_level": "needs_repair",
        "subtitle_renderer": "fast_reliable",
        "timing_candidates": [candidate.as_dict() for candidate in timing_candidates],
        "timing_fallback_reason": timing_fallback_reason,
        "timing_trust": {
            "provider": "none",
            "level": "unknown",
            "reasons": ["no timing source passed every reliability gate"],
        },
        "warnings": [],
    }
    if timing_provider_attempts:
        diagnostics["timing_provider_attempts"] = list(timing_provider_attempts)
    return diagnostics


def _entry_value(entry: dict[str, Any], *names: str, default: Any = None) -> Any:
    lowered = {str(key).lower(): value for key, value in entry.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return default


def _extract_entries(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        entries: list[dict[str, Any]] = []
        for item in value:
            entries.extend(_extract_entries(item))
        return entries
    if not isinstance(value, dict):
        return []
    keys = {str(key).lower() for key in value}
    if ("text" in keys or "word" in keys) and keys.intersection({"audiooffset", "offset", "start"}):
        return [value]
    entries = []
    for item in value.values():
        entries.extend(_extract_entries(item))
    return entries


def _time_divisor(entries: list[dict[str, Any]]) -> float:
    for entry in entries[:50]:
        unit = str(_entry_value(entry, "TimeUnit", "Unit", default="")).lower()
        if unit in {"tick", "ticks", "100ns", "hundred_nanoseconds"}:
            return 10_000_000.0
        if unit in {"ms", "millisecond", "milliseconds"}:
            return 1_000.0
        if unit in {"s", "sec", "second", "seconds"}:
            return 1.0
    values = []
    durations = []
    for entry in entries:
        offset = abs(float(_entry_value(entry, "AudioOffset", "Offset", "start", default=0) or 0))
        duration = abs(float(_entry_value(entry, "Duration", default=0) or 0))
        values.extend((offset, duration))
        durations.append(duration)
    sample = max(values, default=0)
    max_duration = max(durations, default=0)
    if sample > 1_000_000 and max_duration > 100_000:
        return 10_000_000.0
    if sample > 10_000 or max_duration > 20:
        return 1_000.0
    return 1.0


def parse_azure_timings(path: Path, *, offset_ms: int = 0) -> list[RawTiming]:
    from supeiyin.subtitles.word_boundaries import group_instant_words

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = _extract_entries(data)
    divisor = _time_divisor(entries)
    result: list[RawTiming] = []
    for entry in entries:
        boundary_type = str(_entry_value(entry, "BoundaryType", "Type", default="")).lower()
        if "sentence" in boundary_type or "punct" in boundary_type:
            continue
        text = str(_entry_value(entry, "Text", "Word", default="") or "").strip()
        if not text:
            continue
        raw_offset = float(_entry_value(entry, "AudioOffset", "Offset", "start", default=0) or 0)
        raw_duration = float(_entry_value(entry, "Duration", default=0) or 0)
        start_ms = offset_ms + max(0, round(raw_offset / divisor * 1_000))
        end_ms = offset_ms + round((raw_offset + raw_duration) / divisor * 1_000)
        result.append(RawTiming(text, start_ms, end_ms))
    return group_instant_words(result)


def _timing_span_is_plausible(
    timings: list[RawTiming],
    *,
    audio_duration_ms: int,
) -> bool:
    if not timings or audio_duration_ms <= 0:
        return False
    timing_start = min(timing.start_ms for timing in timings)
    timing_end = max(timing.end_ms for timing in timings)
    if timing_start > audio_duration_ms or timing_end > round(audio_duration_ms * 1.2):
        return False
    span_ms = max(0, timing_end - timing_start)
    if audio_duration_ms < 5_000:
        return True
    return span_ms >= max(1_000, round(audio_duration_ms * 0.25))


def _append_reason(existing: str, reason: str) -> str:
    clean = str(reason or "").strip()
    if not clean:
        return existing
    return f"{existing}; {clean}" if existing else clean


def _split_alignment_timings_by_chunk(
    timings: list[RawTiming],
    chunks: list[Chunk],
) -> dict[int, list[RawTiming]]:
    result: dict[int, list[RawTiming]] = {chunk.sequence: [] for chunk in chunks}
    chunk_start_ms = 0
    ordered = sorted(chunks, key=lambda chunk: chunk.sequence)
    for index, chunk in enumerate(ordered):
        duration_ms = max(0, int(chunk.duration_ms or 0))
        chunk_end_ms = chunk_start_ms + duration_ms
        for timing in timings:
            belongs = chunk_start_ms <= timing.start_ms < chunk_end_ms or (
                index == len(ordered) - 1 and timing.start_ms >= chunk_start_ms
            )
            if not belongs:
                continue
            result[chunk.sequence].append(
                RawTiming(
                    timing.text,
                    max(0, timing.start_ms - chunk_start_ms),
                    max(1, timing.end_ms - chunk_start_ms),
                )
            )
        chunk_start_ms = chunk_end_ms
    return result
