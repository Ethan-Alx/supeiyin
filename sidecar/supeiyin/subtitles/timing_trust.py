from __future__ import annotations

import math
import unicodedata
from dataclasses import asdict, dataclass

from supeiyin.subtitles.pipeline import RawTiming


def _canonical_length(text: str) -> int:
    normalized = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return sum(
        1
        for character in normalized
        if unicodedata.category(character)[:1] in {"L", "N"}
    )


@dataclass(frozen=True, slots=True)
class TimingTrustReport:
    provider: str
    level: str
    anchor_count: int
    audio_duration_ms: int
    source_canonical_chars: int
    anchors_per_minute: float
    source_chars_per_anchor: float
    max_anchor_chars: int
    max_anchor_duration_ms: int
    span_ratio: float
    duplicate_timestamp_ratio: float
    monotonic_violation_count: int
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    oversized_anchor_examples: tuple[dict[str, object], ...] = ()
    chunks: tuple[dict[str, object], ...] = ()

    @property
    def trusted(self) -> bool:
        return self.level == "trusted"

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def evaluate_timing_trust(
    *,
    provider: str,
    source_text: str,
    timings: list[RawTiming],
    audio_duration_ms: int,
) -> TimingTrustReport:
    anchor_count = len(timings)
    source_chars = _canonical_length(source_text)
    audio_minutes = max(audio_duration_ms / 60_000, 1 / 60)
    anchors_per_minute = anchor_count / audio_minutes
    source_chars_per_anchor = source_chars / max(anchor_count, 1)
    anchor_char_counts = [_canonical_length(timing.text) for timing in timings]
    anchor_durations = [
        max(0, int(timing.end_ms) - int(timing.start_ms)) for timing in timings
    ]
    max_anchor_chars = max(anchor_char_counts, default=0)
    max_anchor_duration_ms = max(anchor_durations, default=0)
    oversized_anchor_examples = tuple(
        {
            "anchor_index": index + 1,
            "canonical_chars": anchor_char_counts[index],
            "start_ms": int(timing.start_ms),
            "end_ms": int(timing.end_ms),
            "duration_ms": anchor_durations[index],
            "text_preview": str(timing.text)[:160],
        }
        for index, timing in enumerate(timings)
        if anchor_char_counts[index] > 120
    )[:5]
    monotonic_violations = 0
    previous_start = -1
    timestamp_pairs: list[tuple[int, int]] = []
    for timing in timings:
        start_ms = int(timing.start_ms)
        end_ms = int(timing.end_ms)
        timestamp_pairs.append((start_ms, end_ms))
        if start_ms < previous_start or end_ms < start_ms:
            monotonic_violations += 1
        previous_start = start_ms
    duplicate_count = len(timestamp_pairs) - len(set(timestamp_pairs))
    duplicate_ratio = duplicate_count / max(anchor_count, 1)
    timing_start = min((timing.start_ms for timing in timings), default=0)
    timing_end = max((timing.end_ms for timing in timings), default=0)
    span_ratio = max(0, timing_end - timing_start) / max(audio_duration_ms, 1)

    reasons: list[str] = []
    warnings: list[str] = []
    if audio_duration_ms <= 0:
        reasons.append("audio duration is not positive")
    if anchor_count == 0:
        reasons.append("timing source returned no anchors")
    if monotonic_violations:
        reasons.append(f"{monotonic_violations} timing anchors are not monotonic")
    if timings and (
        timing_start < 0
        or timing_start > audio_duration_ms
        or timing_end > round(audio_duration_ms * 1.2)
    ):
        reasons.append("timing anchors fall outside the audio duration")
    if audio_duration_ms >= 5_000 and span_ratio < 0.25:
        reasons.append(f"timing span covers only {span_ratio:.1%} of the audio")

    if audio_duration_ms >= 60_000 and source_chars >= 120:
        minimum_anchors = max(4, math.ceil(audio_minutes * 2))
        if anchor_count < minimum_anchors:
            reasons.append(
                f"only {anchor_count} anchors for {audio_minutes:.1f} minutes "
                f"(minimum {minimum_anchors})"
            )
        if anchors_per_minute < 8:
            warnings.append(
                f"timing anchor density is low ({anchors_per_minute:.2f}/minute)"
            )
    if source_chars >= 120 and max_anchor_chars > 120:
        reasons.append(f"one timing anchor contains {max_anchor_chars} canonical characters")
    if source_chars >= 120 and source_chars_per_anchor > 80:
        reasons.append(
            f"timing anchors average {source_chars_per_anchor:.1f} source characters"
        )
    if audio_duration_ms >= 60_000 and max_anchor_duration_ms > 30_000:
        reasons.append(
            f"one timing anchor lasts {max_anchor_duration_ms / 1_000:.1f} seconds"
        )
    if anchor_count >= 8 and duplicate_ratio > 0.25:
        reasons.append(f"{duplicate_ratio:.1%} of timing timestamps are duplicates")

    return TimingTrustReport(
        provider=provider,
        level="untrusted" if reasons else "trusted",
        anchor_count=anchor_count,
        audio_duration_ms=max(0, int(audio_duration_ms)),
        source_canonical_chars=source_chars,
        anchors_per_minute=round(anchors_per_minute, 3),
        source_chars_per_anchor=round(source_chars_per_anchor, 3),
        max_anchor_chars=max_anchor_chars,
        max_anchor_duration_ms=max_anchor_duration_ms,
        span_ratio=round(span_ratio, 6),
        duplicate_timestamp_ratio=round(duplicate_ratio, 6),
        monotonic_violation_count=monotonic_violations,
        reasons=tuple(dict.fromkeys(reasons)),
        warnings=tuple(dict.fromkeys(warnings)),
        oversized_anchor_examples=oversized_anchor_examples,
    )


def aggregate_timing_trust(
    *,
    provider: str,
    reports: list[tuple[int, TimingTrustReport]],
) -> TimingTrustReport:
    if not reports:
        return evaluate_timing_trust(
            provider=provider,
            source_text="",
            timings=[],
            audio_duration_ms=0,
        )
    anchor_count = sum(report.anchor_count for _, report in reports)
    audio_duration_ms = sum(report.audio_duration_ms for _, report in reports)
    source_chars = sum(report.source_canonical_chars for _, report in reports)
    audio_minutes = max(audio_duration_ms / 60_000, 1 / 60)
    reasons = [
        f"chunk {sequence}: {reason}"
        for sequence, report in reports
        for reason in report.reasons
    ]
    warnings = [
        f"chunk {sequence}: {warning}"
        for sequence, report in reports
        for warning in report.warnings
    ]
    chunks = tuple(
        {
            "sequence": sequence,
            **report.as_dict(),
        }
        for sequence, report in reports
    )
    return TimingTrustReport(
        provider=provider,
        level="untrusted" if reasons else "trusted",
        anchor_count=anchor_count,
        audio_duration_ms=audio_duration_ms,
        source_canonical_chars=source_chars,
        anchors_per_minute=round(anchor_count / audio_minutes, 3),
        source_chars_per_anchor=round(source_chars / max(anchor_count, 1), 3),
        max_anchor_chars=max(report.max_anchor_chars for _, report in reports),
        max_anchor_duration_ms=max(
            report.max_anchor_duration_ms for _, report in reports
        ),
        span_ratio=round(
            sum(
                report.span_ratio * report.audio_duration_ms
                for _, report in reports
            )
            / max(audio_duration_ms, 1),
            6,
        ),
        duplicate_timestamp_ratio=round(
            sum(
                report.duplicate_timestamp_ratio * report.anchor_count
                for _, report in reports
            )
            / max(anchor_count, 1),
            6,
        ),
        monotonic_violation_count=sum(
            report.monotonic_violation_count for _, report in reports
        ),
        reasons=tuple(dict.fromkeys(reasons)),
        warnings=tuple(dict.fromkeys(warnings)),
        oversized_anchor_examples=tuple(
            {
                "chunk_sequence": sequence,
                **example,
            }
            for sequence, report in reports
            for example in report.oversized_anchor_examples
        )[:5],
        chunks=chunks,
    )
