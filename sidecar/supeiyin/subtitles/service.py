from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.domain.models import Chunk, Job
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.subtitles.pipeline import (
    RawTiming,
    SubtitlePipeline,
    TimingMappingError,
)
from supeiyin.subtitles.publisher import SubtitlePublisher
from supeiyin.subtitles.timing_broker import TimingBroker, TimingCandidateOption
from supeiyin.subtitles.timing_trust import (
    TimingTrustReport,
    aggregate_timing_trust,
    evaluate_timing_trust,
)
from supeiyin.text.ingest import read_document


class TimingAlignmentRunner(Protocol):
    async def align_job(
        self,
        *,
        job: Job,
        chunks: list[Chunk],
        merged_path: Path,
        clear_cache: bool = False,
        low_confidence_only: bool = False,
        retry_sequences: set[int] | None = None,
        repair_windows: Sequence[Mapping[str, int]] = (),
        baseline_timings: Sequence[RawTiming] | None = None,
        whole_document: bool = False,
        progress_callback: Callable[[dict[str, object]], None] | None = None,
    ): ...


@dataclass(frozen=True, slots=True)
class SubtitleResult:
    srt_path: Path
    source: str
    quality: dict[str, object]
    message: str


class SubtitleGenerationError(RuntimeError):
    def __init__(self, message: str, *, diagnostics: dict[str, object]) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics


def _failure_diagnostics(
    *,
    timing_candidates: list[TimingTrustReport],
    timing_fallback_reason: str,
    timing_provider_attempts: tuple[dict[str, object], ...] = (),
) -> dict[str, object]:
    diagnostics: dict[str, object] = {
        "quality_level": "needs_repair",
        "subtitle_renderer": "fast_reliable",
        "timing_candidates": [
            candidate.as_dict() for candidate in timing_candidates
        ],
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
    if ("text" in keys or "word" in keys) and keys.intersection(
        {"audiooffset", "offset", "start"}
    ):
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
        raw_offset = float(
            _entry_value(entry, "AudioOffset", "Offset", "start", default=0) or 0
        )
        raw_duration = float(_entry_value(entry, "Duration", default=0) or 0)
        start_ms = offset_ms + max(0, round(raw_offset / divisor * 1_000))
        end_ms = offset_ms + (
            round((raw_offset + raw_duration) / divisor * 1_000)
            if raw_duration
            else round(raw_offset / divisor * 1_000) + 40
        )
        result.append(RawTiming(text, start_ms, max(start_ms + 40, end_ms)))
    return result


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
            belongs = (
                chunk_start_ms <= timing.start_ms < chunk_end_ms
                or (
                    index == len(ordered) - 1
                    and timing.start_ms >= chunk_start_ms
                )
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


class SubtitleService:
    def __init__(
        self,
        *,
        alignment_runner: TimingAlignmentRunner,
        internal_root: Path,
        feature_flags: FeatureFlagRegistry | None = None,
        pipeline: SubtitlePipeline | None = None,
        timing_broker: TimingBroker | None = None,
        artifact_publisher: ArtifactPublisher | None = None,
    ) -> None:
        self.alignment_runner = alignment_runner
        self.internal_root = Path(internal_root)
        self.feature_flags = feature_flags or FeatureFlagRegistry()
        self.pipeline = pipeline or SubtitlePipeline()
        # The optional argument is retained for compatibility, but a broker is
        # created per generate() call so concurrent jobs cannot reset one
        # another's provider trail.
        self._timing_broker_type = type(timing_broker) if timing_broker else TimingBroker
        self.publisher = SubtitlePublisher(
            internal_root=self.internal_root,
            pipeline=self.pipeline,
            artifact_publisher=artifact_publisher,
        )

    def diagnostics_for(self, error: BaseException) -> dict[str, object] | None:
        """Return failure diagnostics with the provider trail attached.

        Subtitle generation can fail before the publisher writes a quality
        report. Keeping the broker trail here makes failed jobs explain which
        timing providers were tried, rejected, or never reached.
        """

        raw = getattr(error, "diagnostics", None)
        diagnostics = dict(raw) if isinstance(raw, dict) else {}
        attempts: list[dict[str, object]] = []
        checkpoint = diagnostics.get("timing_checkpoint_path")
        if isinstance(checkpoint, str) and Path(checkpoint).is_file():
            try:
                payload = json.loads(Path(checkpoint).read_text(encoding="utf-8"))
                attempts = [
                    item for item in payload.get("attempts", [])
                    if isinstance(item, dict)
                ]
            except (OSError, json.JSONDecodeError):
                attempts = []
        if attempts and "timing_provider_attempts" not in diagnostics:
            diagnostics["timing_provider_attempts"] = attempts
        if not diagnostics:
            return None
        return diagnostics

    def _offer_timing_candidate(
        self,
        *,
        broker: TimingBroker,
        provider: str,
        scope: str,
        source_text: str,
        timings: list[RawTiming],
        audio_duration_ms: int,
        timing_candidates: list[TimingTrustReport],
        priority: int = 0,
        blocking_reasons: tuple[str, ...] = (),
    ):
        """Put every timing provider through the same broker boundary."""

        report = evaluate_timing_trust(
            provider=provider,
            source_text=source_text,
            timings=timings,
            audio_duration_ms=audio_duration_ms,
        )
        timing_candidates.append(report)
        return broker.offer(
            TimingCandidateOption(
                provider=provider,
                timings=tuple(timings),
                trust=report,
                priority=priority,
                blocking_reasons=blocking_reasons,
                scope=scope,
            )
        ), report

    async def generate(
        self,
        *,
        job: Job,
        chunks: list[Chunk],
        merged_path: Path,
        srt_path: Path,
        azure_word_paths: dict[int, Path] | None = None,
        force_local: bool = False,
        clear_cache: bool = False,
        low_confidence_only: bool = False,
        retry_sequences: set[int] | None = None,
        repair_windows: Sequence[Mapping[str, int]] = (),
        relayout_only: bool = False,
        progress_callback: Callable[[dict[str, object]], None] | None = None,
    ) -> SubtitleResult:
        # A service instance is shared by the job manager. Keep provider
        # checkpoints per subtitle run so concurrent jobs never mix attempts.
        checkpoint_path = (
            self.internal_root / job.id / "timing-provider-attempts.json"
        )
        broker = self._timing_broker_type(checkpoint_path=checkpoint_path)
        broker.reset()
        timing_checkpoint_path = str(checkpoint_path)
        feature_snapshot = self.feature_flags.snapshot(job.id, account_id=job.account_id)

        mapping_failure_evidence: dict[str, object] | None = None

        def failure_diagnostics(
            reason: str,
            error: BaseException | None = None,
        ) -> dict[str, object]:
            raw_mapping = getattr(error, "diagnostics", None) if error else None
            mapping = (
                dict(raw_mapping)
                if isinstance(raw_mapping, dict)
                else mapping_failure_evidence
            )
            diagnostics: dict[str, object] = {
                **_failure_diagnostics(
                    timing_candidates=timing_candidates,
                    timing_fallback_reason=reason,
                    timing_provider_attempts=tuple(
                        attempt.as_dict() for attempt in broker.attempts
                    ),
                ),
                "timing_checkpoint_path": timing_checkpoint_path,
                "feature_flags": feature_snapshot,
            }
            if mapping:
                diagnostics["mapping_failure"] = dict(mapping)
                diagnostics["failure_class"] = "mapping_ambiguous"
                diagnostics["first_failure"] = {
                    "failure_kind": mapping.get("failure_kind"),
                    "source_canonical_offset": mapping.get(
                        "first_unmatched_canonical_offset"
                    ),
                    "unmatched_canonical_characters": mapping.get(
                        "longest_unmatched_run"
                    ),
                }
            return diagnostics
        source_text = self._source_text_for_job(job, chunks)
        audio_duration_ms = sum(max(0, int(chunk.duration_ms or 0)) for chunk in chunks)
        timings: list[RawTiming] = []
        baseline_timings: list[RawTiming] = []
        source = ""
        message = ""
        alignment_details: tuple[dict[str, object], ...] = ()
        alignment_runtime: dict[str, object] | None = None
        timing_candidates: list[TimingTrustReport] = []
        final_timing_trust: TimingTrustReport | None = None
        timing_fallback_reason = ""
        prefer_whole_document_fallback = False
        word_paths = azure_word_paths or {}
        azure_timings_by_sequence: dict[int, list[RawTiming]] = {}
        azure_reports_by_sequence: dict[int, TimingTrustReport] = {}
        has_complete_azure = (
            (not force_local or bool(repair_windows))
            and bool(chunks)
            and all(chunk.sequence in word_paths for chunk in chunks)
        )
        if has_complete_azure:
            offset_ms = 0
            azure_reports: list[tuple[int, TimingTrustReport]] = []
            for chunk in chunks:
                chunk_duration_ms = max(0, int(chunk.duration_ms or 0))
                chunk_timings = parse_azure_timings(word_paths[chunk.sequence])
                chunk_report = evaluate_timing_trust(
                    provider="azure_word_boundary",
                    source_text=chunk.text,
                    timings=chunk_timings,
                    audio_duration_ms=chunk_duration_ms,
                )
                azure_timings_by_sequence[chunk.sequence] = chunk_timings
                azure_reports_by_sequence[chunk.sequence] = chunk_report
                azure_reports.append((chunk.sequence, chunk_report))
                timings.extend(
                    RawTiming(
                        timing.text,
                        timing.start_ms + offset_ms,
                        timing.end_ms + offset_ms,
                    )
                    for timing in chunk_timings
                )
                offset_ms += chunk_duration_ms
            azure_trust = aggregate_timing_trust(
                provider="azure_word_boundary",
                reports=azure_reports,
            )
            timing_candidates.append(azure_trust)
            baseline_timings = list(timings)
            span_plausible = _timing_span_is_plausible(
                timings,
                audio_duration_ms=audio_duration_ms,
            )
            azure_decision = broker.offer(
                TimingCandidateOption(
                    provider="azure_word_boundary",
                    timings=tuple(timings),
                    trust=azure_trust,
                    priority=100,
                    blocking_reasons=()
                    if span_plausible
                    else ("Azure timing span is not plausible for the merged audio",),
                    scope="azure-word-boundary",
                )
            )
            if azure_decision.selected is not None and not force_local:
                source = "azure_word_boundary"
                message = "Azure word boundary mapped to original source"
                final_timing_trust = azure_trust
            else:
                timing_fallback_reason = azure_decision.fallback_reason
                timings = []
                trusted_chunks = [
                    chunk
                    for chunk in chunks
                    if azure_reports_by_sequence[chunk.sequence].trusted
                ]
                rejected_chunks = [
                    chunk
                    for chunk in chunks
                    if not azure_reports_by_sequence[chunk.sequence].trusted
                ]
                if trusted_chunks and rejected_chunks:
                    try:
                        hybrid_alignment = await self.alignment_runner.align_job(
                            job=job,
                            chunks=rejected_chunks,
                            merged_path=Path(merged_path),
                            clear_cache=clear_cache,
                            low_confidence_only=low_confidence_only,
                            retry_sequences={chunk.sequence for chunk in rejected_chunks},
                            progress_callback=progress_callback,
                        )
                    except Exception as exc:
                        raise SubtitleGenerationError(
                            str(exc),
                            diagnostics=failure_diagnostics(timing_fallback_reason),
                        ) from exc
                    alignment_details = getattr(hybrid_alignment, "details", ())
                    alignment_runtime = getattr(hybrid_alignment, "runtime", None)
                    local_by_sequence = _split_alignment_timings_by_chunk(
                        list(hybrid_alignment.timings),
                        rejected_chunks,
                    )
                    local_reports: list[tuple[int, TimingTrustReport]] = []
                    selected_reports: list[tuple[int, TimingTrustReport]] = []
                    local_candidate_rejected = False
                    offset_ms = 0
                    for chunk in chunks:
                        chunk_duration_ms = max(0, int(chunk.duration_ms or 0))
                        if chunk in rejected_chunks:
                            local_timings = local_by_sequence.get(chunk.sequence, [])
                            local_decision, local_report = self._offer_timing_candidate(
                                broker=broker,
                                provider="local_forced_alignment",
                                scope=f"hybrid-chunk-{chunk.sequence}",
                                source_text=chunk.text,
                                timings=local_timings,
                                audio_duration_ms=chunk_duration_ms,
                                timing_candidates=timing_candidates,
                            )
                            local_reports.append((chunk.sequence, local_report))
                            if local_decision.selected is not None:
                                selected_reports.append((chunk.sequence, local_report))
                                selected_timings = local_timings
                            else:
                                local_candidate_rejected = True
                                selected_reports.append((chunk.sequence, local_report))
                                selected_timings = []
                        else:
                            selected_reports.append(
                                (
                                    chunk.sequence,
                                    azure_reports_by_sequence[chunk.sequence],
                                )
                            )
                            selected_timings = azure_timings_by_sequence[chunk.sequence]
                        timings.extend(
                            RawTiming(
                                timing.text,
                                timing.start_ms + offset_ms,
                                timing.end_ms + offset_ms,
                            )
                            for timing in selected_timings
                        )
                        offset_ms += chunk_duration_ms
                    local_trust = aggregate_timing_trust(
                        provider="local_forced_alignment",
                        reports=local_reports,
                    )
                    timing_candidates.append(local_trust)
                    if not local_trust.trusted or local_candidate_rejected:
                        timing_fallback_reason = _append_reason(
                            timing_fallback_reason,
                            "hybrid chunk local timing source is untrusted: "
                            + "; ".join(local_trust.reasons),
                        )
                        prefer_whole_document_fallback = True
                        timings = []
                    else:
                        final_timing_trust = aggregate_timing_trust(
                            provider="hybrid_azure_local_alignment",
                            reports=selected_reports,
                        )
                        source = "hybrid_azure_local_alignment"
                        message = (
                            "Rejected Azure timing chunks were rebuilt with local "
                            "forced alignment"
                        )
        elif force_local:
            timing_fallback_reason = "local subtitle rebuild was requested"
        elif word_paths:
            timing_fallback_reason = "Azure word boundary files are incomplete"
        else:
            timing_fallback_reason = "Azure word boundary files are unavailable"
        document = None
        if timings:
            try:
                document = self.pipeline.build(
                    source_text=source_text,
                    language=job.language,
                    timings=timings,
                    audio_duration_ms=audio_duration_ms,
                )
            except (TimingMappingError, ValueError) as exc:
                raw_mapping = getattr(exc, "diagnostics", None)
                if isinstance(raw_mapping, dict):
                    mapping_failure_evidence = dict(raw_mapping)
                timing_fallback_reason = _append_reason(
                    timing_fallback_reason,
                    f"{source or 'primary timing'} publish gate rejected: {exc}",
                )
                document = None
        if document is None and relayout_only:
            reason = timing_fallback_reason or "no reusable timing source is available"
            raise SubtitleGenerationError(
                "subtitle relayout requires complete trusted timing anchors: " + reason,
                diagnostics=failure_diagnostics(reason),
            )
        if document is None:
            used_whole_document_for_local = force_local or prefer_whole_document_fallback
            try:
                alignment = await self.alignment_runner.align_job(
                    job=job,
                    chunks=chunks,
                    merged_path=Path(merged_path),
                    clear_cache=clear_cache,
                    low_confidence_only=low_confidence_only,
                    retry_sequences=retry_sequences,
                    repair_windows=repair_windows,
                    baseline_timings=baseline_timings or None,
                    whole_document=used_whole_document_for_local,
                    progress_callback=progress_callback,
                )
            except Exception as exc:
                raise SubtitleGenerationError(
                    str(exc),
                    diagnostics=failure_diagnostics(timing_fallback_reason),
                ) from exc
            source = alignment.source
            message = alignment.message
            alignment_details = getattr(alignment, "details", ())
            alignment_runtime = getattr(alignment, "runtime", None)
            final_decision, final_timing_trust = self._offer_timing_candidate(
                broker=broker,
                provider=source,
                scope="chunk-local",
                source_text=source_text,
                timings=list(alignment.timings),
                audio_duration_ms=audio_duration_ms,
                timing_candidates=timing_candidates,
            )
            if final_decision.selected is None:
                if used_whole_document_for_local:
                    raise SubtitleGenerationError(
                        "local timing source is untrusted: "
                        + "; ".join(final_timing_trust.reasons),
                        diagnostics=failure_diagnostics(timing_fallback_reason),
                    )
                if low_confidence_only or retry_sequences:
                    raise SubtitleGenerationError(
                        "scoped local timing source is untrusted; full-document "
                        "alignment was not started automatically: "
                        + "; ".join(final_timing_trust.reasons),
                        diagnostics=failure_diagnostics(timing_fallback_reason),
                    )
                timing_fallback_reason = _append_reason(
                    timing_fallback_reason,
                    "chunk local timing source is untrusted: "
                    + "; ".join(final_timing_trust.reasons),
                )
                alignment = await self.alignment_runner.align_job(
                    job=job,
                    chunks=chunks,
                    merged_path=Path(merged_path),
                    clear_cache=clear_cache,
                    low_confidence_only=False,
                    retry_sequences=None,
                    whole_document=True,
                    progress_callback=progress_callback,
                )
                used_whole_document_for_local = True
                source = alignment.source
                message = alignment.message
                alignment_details = getattr(alignment, "details", ())
                alignment_runtime = getattr(alignment, "runtime", None)
                final_decision, final_timing_trust = self._offer_timing_candidate(
                    broker=broker,
                    provider=source,
                    scope="whole-document-local",
                    source_text=source_text,
                    timings=list(alignment.timings),
                    audio_duration_ms=audio_duration_ms,
                    timing_candidates=timing_candidates,
                )
                if final_decision.selected is None:
                    raise SubtitleGenerationError(
                        "whole-document local timing source is untrusted: "
                        + "; ".join(final_timing_trust.reasons),
                        diagnostics=failure_diagnostics(timing_fallback_reason),
                    ) from None
            try:
                document = self.pipeline.build(
                    source_text=source_text,
                    language=job.language,
                    timings=list(alignment.timings),
                    audio_duration_ms=audio_duration_ms,
                    minimum_mapping_confidence=0.95,
                    maximum_unmatched_run=256,
                    warning_unmatched_run=64,
                )
            except (TimingMappingError, ValueError) as exc:
                raw_mapping = getattr(exc, "diagnostics", None)
                if isinstance(raw_mapping, dict):
                    mapping_failure_evidence = dict(raw_mapping)
                if used_whole_document_for_local:
                    raise SubtitleGenerationError(
                        str(exc),
                        diagnostics=failure_diagnostics(timing_fallback_reason, exc),
                    ) from exc
                if low_confidence_only or retry_sequences:
                    raise SubtitleGenerationError(
                        "scoped subtitle publish gate rejected the recovered timing; "
                        "full-document alignment was not started automatically: "
                        f"{exc}",
                        diagnostics=failure_diagnostics(timing_fallback_reason),
                    ) from exc
                timing_fallback_reason = _append_reason(
                    timing_fallback_reason,
                    f"chunk local publish gate rejected: {exc}",
                )
                alignment = await self.alignment_runner.align_job(
                    job=job,
                    chunks=chunks,
                    merged_path=Path(merged_path),
                    clear_cache=clear_cache,
                    low_confidence_only=False,
                    retry_sequences=None,
                    whole_document=True,
                    progress_callback=progress_callback,
                )
                source = alignment.source
                message = alignment.message
                alignment_details = getattr(alignment, "details", ())
                alignment_runtime = getattr(alignment, "runtime", None)
                final_decision, final_timing_trust = self._offer_timing_candidate(
                    broker=broker,
                    provider=source,
                    scope="whole-document-recovery",
                    source_text=source_text,
                    timings=list(alignment.timings),
                    audio_duration_ms=audio_duration_ms,
                    timing_candidates=timing_candidates,
                )
                if final_decision.selected is None:
                    raise SubtitleGenerationError(
                        "whole-document local timing source is untrusted: "
                        + "; ".join(final_timing_trust.reasons),
                        diagnostics=failure_diagnostics(timing_fallback_reason),
                    ) from exc
                try:
                    document = self.pipeline.build(
                        source_text=source_text,
                        language=job.language,
                        timings=list(alignment.timings),
                        audio_duration_ms=audio_duration_ms,
                        minimum_mapping_confidence=0.95,
                        maximum_unmatched_run=256,
                        warning_unmatched_run=64,
                    )
                except (TimingMappingError, ValueError) as second_exc:
                    raw_mapping = getattr(second_exc, "diagnostics", None)
                    if isinstance(raw_mapping, dict):
                        mapping_failure_evidence = dict(raw_mapping)
                    raise SubtitleGenerationError(
                        str(second_exc),
                        diagnostics=failure_diagnostics(
                            timing_fallback_reason,
                            second_exc,
                        ),
                    ) from second_exc
        published = self.publisher.publish(
            job=job,
            chunks=chunks,
            document=document,
            srt_path=Path(srt_path),
            source=source,
            message=message,
            final_timing_trust=final_timing_trust,
            timing_candidates=timing_candidates,
            timing_fallback_reason=timing_fallback_reason,
            alignment_details=alignment_details,
            alignment_runtime=alignment_runtime,
            timing_provider_attempts=(
                attempt.as_dict() for attempt in broker.attempts
            ),
        )
        return SubtitleResult(published.srt_path, source, published.quality, message)

    @staticmethod
    def _source_text_for_job(job: Job, chunks: list[Chunk]) -> str:
        # SourceDocument is the authoritative subtitle source. The JSON snapshot
        # keeps raw/speech/subtitle/alignment text separate; legacy tasks fall
        # back to the old input snapshot and finally chunk text.
        if job.input_snapshot_path:
            document_path = Path(job.input_snapshot_path).with_name("source-document.json")
            if document_path.is_file():
                try:
                    payload = json.loads(document_path.read_text(encoding="utf-8"))
                    subtitle_text = payload.get("subtitle_text")
                    if isinstance(subtitle_text, str):
                        return subtitle_text
                except (OSError, json.JSONDecodeError):
                    pass
        candidate_paths = (
            job.input_snapshot_path,
            job.subtitle_source_path,
        )
        for candidate in candidate_paths:
            if candidate and Path(candidate).is_file():
                return read_document(Path(candidate))
        return "".join(chunk.text for chunk in chunks)
