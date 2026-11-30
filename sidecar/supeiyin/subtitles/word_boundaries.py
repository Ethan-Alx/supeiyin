"""Preserve instantaneous provider words as part of a timed phrase.

Phrase endpoints are observed boundaries, never invented minimum word lengths.
Consumers still validate source mapping, phrase span and subtitle quality.
"""
from __future__ import annotations

import unicodedata

from supeiyin.subtitles.canonical import canonicalize_timing_text
from supeiyin.subtitles.pipeline import RawTiming, source_atoms


def imported_timing_repair_windows(
    source_text: str, language: str, timings: list[RawTiming], audio_duration_ms: int,
    *, dense_only: bool = False,
    zero_duration_word_runs=(),
) -> tuple[dict[str, int], ...]:
    """Locate malformed word events without inventing replacement times.

    Some bundles accumulate a paragraph into the following word's tiny event.
    Exact ordered text pairing permits bounded acoustic correction between
    observed neighbors; the aligner must supply the new timing inside them.
    """
    pieces = [canonicalize_timing_text(item.text) for item in timings]
    collapsed = set()
    for run in zero_duration_word_runs:
        keys = ("start_ms", "end_ms", "zero_word_count", "zero_canonical_characters",
                "canonical_characters")
        if not isinstance(run, dict) or not all(type(run.get(k)) is int for k in keys):
            continue
        if (run["zero_word_count"] >= 8 and run["zero_canonical_characters"] >= 16
                and run["zero_canonical_characters"] <= run["canonical_characters"]
                and 0 < run["end_ms"] - run["start_ms"] < run["canonical_characters"] * 50):
            collapsed.add((run["start_ms"], run["end_ms"], run["canonical_characters"]))
    outliers = [i for i, (piece, item) in enumerate(zip(pieces, timings, strict=True))
                if (not dense_only and len(piece) > 120) or (
                    len(piece) > 40 and item.end_ms - item.start_ms < len(piece) * 25
                ) or (item.start_ms, item.end_ms, len(piece)) in collapsed]
    if not outliers:
        return ()
    atoms = source_atoms(source_text, language)
    source_pieces = [canonicalize_timing_text(atom.text) for atom in atoms]
    if "".join(source_pieces) != "".join(pieces):
        return ()
    owners = [i for i, piece in enumerate(source_pieces) for _ in piece]
    offsets = [0]
    for piece in pieces:
        offsets.append(offsets[-1] + len(piece))
    windows: list[dict[str, int]] = []
    for index in outliers:
        left, right = max(0, index - 2), min(len(timings) - 1, index + 2)
        # A window must own whole anchors in both coordinate systems. Small
        # provider overlaps must not pull an unlisted neighboring word into it.
        audio_start = timings[left].start_ms
        audio_end = max(t.end_ms for t in timings[left:right + 1])
        for neighbor in range(left - 1, -1, -1):
            if timings[neighbor].end_ms > audio_start:
                left = neighbor
                audio_start = min(audio_start, timings[neighbor].start_ms)
                audio_end = max(audio_end, timings[neighbor].end_ms)
        for neighbor in range(right + 1, len(timings)):
            if timings[neighbor].start_ms >= audio_end:
                break
            right = neighbor
            audio_end = max(audio_end, timings[neighbor].end_ms)
        start, end = offsets[left], offsets[right + 1]
        if end <= start:
            continue
        source_start = atoms[owners[start]].source_start if left else 0
        source_end = (atoms[owners[end - 1]].source_end
                      if right + 1 < len(timings) else len(source_text))
        window = {
            "sequence": 1, "source_start": source_start, "source_end": source_end,
            "audio_start_ms": audio_start if left else 0,
            "audio_end_ms": min(audio_duration_ms, audio_end)
            if right + 1 < len(timings) else audio_duration_ms,
        }
        if window["audio_end_ms"] <= window["audio_start_ms"]:
            return ()
        if windows and window["audio_start_ms"] <= windows[-1]["audio_end_ms"]:
            windows[-1]["audio_end_ms"] = max(windows[-1]["audio_end_ms"], window["audio_end_ms"])
            windows[-1]["source_end"] = max(windows[-1]["source_end"], window["source_end"])
        else:
            windows.append(window)
    return tuple(windows)


def group_instant_words(timings: list[RawTiming], *, anomalies: list[dict] | None = None) -> list[RawTiming]:
    result: list[RawTiming] = []
    pending: list[RawTiming] = []
    def finish_pending():
        phrase = _phrase(pending)
        if anomalies is not None:
            zero = [t for t in pending if t.start_ms == t.end_ms]
            anomalies.append({"start_ms":phrase.start_ms, "end_ms":phrase.end_ms,
                "zero_word_count":len(zero),
                "zero_canonical_characters":sum(len(canonicalize_timing_text(t.text)) for t in zero),
                "canonical_characters":len(canonicalize_timing_text(phrase.text))})
        return phrase
    for timing in timings:
        if timing.end_ms < timing.start_ms:
            raise ValueError("word timing ends before its start")
        if timing.end_ms == timing.start_ms:
            if any(unicodedata.category(c)[0] in {"L", "N"} for c in timing.text):
                if not pending and result:
                    pending.append(result.pop())
                pending.append(timing)
            continue
        if pending:
            pending.append(timing)
            result.append(finish_pending())
            pending = []
        else:
            result.append(timing)
    if pending:
        phrase = finish_pending()
        if phrase.end_ms <= phrase.start_ms:
            raise ValueError("词时间全部缺少有效范围，需要音频对齐")
        result.append(phrase)
    return result


def _phrase(items: list[RawTiming]) -> RawTiming:
    if not any(item.end_ms > item.start_ms for item in items):
        raise ValueError("词时间全部缺少有效范围，需要音频对齐")
    return RawTiming(
        " ".join(item.text for item in items),
        min(item.start_ms for item in items),
        max(item.end_ms for item in items),
    )
