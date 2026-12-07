from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.domain.models import Chunk, Job
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.subtitles.azure_timings import (
    _DIAGNOSTIC_ONLY_WORKERS,
    _append_reason,
    _compatible_alignment_identity,
    _entry_value,
    _extract_entries,
    _failure_diagnostics,
    _split_alignment_timings_by_chunk,
    _time_divisor,
    _timing_span_is_plausible,
    parse_azure_timings,
)
from supeiyin.subtitles.concurrency import _run_layout, subtitle_worker_slot
from supeiyin.subtitles.generation_session import SubtitleGenerationSession
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
from supeiyin.subtitles.publisher import SubtitlePublisher
from supeiyin.subtitles.recovery_runner import run_subtitle_with_recovery
from supeiyin.subtitles.timing_broker import TimingBroker, TimingCandidateOption
from supeiyin.subtitles.timing_trust import TimingTrustReport, evaluate_timing_trust
from supeiyin.text.source_document import read_saved_subtitle_source

__all__ = [
    "SubtitleGenerationError",
    "SubtitleResult",
    "SubtitleService",
    "TimingAlignmentRunner",
    "_DIAGNOSTIC_ONLY_WORKERS",
    "_append_reason",
    "_compatible_alignment_identity",
    "_entry_value",
    "_extract_entries",
    "_failure_diagnostics",
    "_split_alignment_timings_by_chunk",
    "_time_divisor",
    "_timing_span_is_plausible",
    "parse_azure_timings",
]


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
        """Return failure diagnostics with the provider trail attached."""

        raw = getattr(error, "diagnostics", None)
        diagnostics = dict(raw) if isinstance(raw, dict) else {}
        attempts: list[dict[str, object]] = []
        checkpoint = diagnostics.get("timing_checkpoint_path")
        if isinstance(checkpoint, str) and Path(checkpoint).is_file():
            try:
                payload = json.loads(Path(checkpoint).read_text(encoding="utf-8"))
                attempts = [item for item in payload.get("attempts", []) if isinstance(item, dict)]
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
        return (
            broker.offer(
                TimingCandidateOption(
                    provider=provider,
                    timings=tuple(timings),
                    trust=report,
                    priority=priority,
                    blocking_reasons=blocking_reasons,
                    scope=scope,
                )
            ),
            report,
        )

    async def generate(self, *, job: Job, **options) -> SubtitleResult:
        started = time.monotonic()
        callback = options.get("progress_callback")
        overall = 0.0
        repairing = False
        totals = {"alignment_seconds": 0.0, "model_load_seconds": 0.0}
        observed = set()

        def metrics():
            return {
                **{key: round(value, 3) if value else None for key, value in totals.items()},
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }

        def progress(event):
            nonlocal overall, repairing
            stage = event.get("stage")
            if stage == "local_repair":
                repairing = True
            raw = event.get("progress_percent")
            fraction = max(0.0, min(100.0, float(raw))) / 100 if isinstance(raw, int | float) else 0.0
            proposed = 80.0 + 15.0 * fraction if repairing else 80.0 * fraction
            overall = max(overall, proposed)
            if event.get("event") != "heartbeat":
                identity = (stage, event.get("updated_at"))
                if identity[1] is None or identity not in observed:
                    if stage in {"strategy_completed", "strategy_failed"}:
                        totals["alignment_seconds"] += float(
                            (event.get("strategy_attempt") or {}).get("alignment_seconds") or 0
                        )
                    elif stage == "model_loaded":
                        totals["model_load_seconds"] += float(
                            event.get("model_load_seconds") or 0
                        )
                    observed.add(identity)
            if callback:
                callback(
                    {
                        **event,
                        "stage_progress_percent": raw,
                        "progress_percent": round(overall, 2),
                        "subtitle_execution": metrics(),
                        "execution_elapsed_seconds": round(time.monotonic() - started, 3),
                    }
                )

        options["progress_callback"] = progress
        options["candidate_assessment_cache"] = {}
        reservation = AsyncExitStack()
        model_slot_acquired = False

        async def reserve_alignment_slot():
            nonlocal model_slot_acquired
            if not model_slot_acquired:
                await reservation.enter_async_context(subtitle_worker_slot(progress))
                model_slot_acquired = True

        options["reserve_alignment_slot"] = reserve_alignment_slot

        try:
            session = getattr(self.alignment_runner, "task_session", None)
            async with reservation:
                async with session() if callable(session) else nullcontext():
                    result = await self._generate_with_recovery(job=job, **options)
        except SubtitleGenerationError as error:
            error.diagnostics["subtitle_execution"] = metrics()
            raise
        result.quality["subtitle_execution"] = metrics()
        try:
            self.publisher._write_quality_report(
                job=job,
                source=result.source,
                quality=result.quality,
                timing_fallback_reason=str(result.quality.get("timing_fallback_reason", "")),
            )
        except OSError as error:
            result.quality["diagnostic_report_error"] = str(error)
        return result

    async def _generate_with_recovery(self, *, job: Job, **options) -> SubtitleResult:
        return await run_subtitle_with_recovery(self, job=job, **options)

    async def _generate_once(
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
        scoped_checkpoint_name: str = "scoped-repair.json",
        candidate_assessment_cache: dict | None = None,
        reserve_alignment_slot: Callable | None = None,
        progress_callback: Callable[[dict[str, object]], None] | None = None,
    ) -> SubtitleResult:
        session = SubtitleGenerationSession(
            self,
            job=job,
            chunks=chunks,
            merged_path=merged_path,
            srt_path=srt_path,
            azure_word_paths=azure_word_paths,
            force_local=force_local,
            clear_cache=clear_cache,
            low_confidence_only=low_confidence_only,
            retry_sequences=retry_sequences,
            repair_windows=repair_windows,
            relayout_only=relayout_only,
            scoped_checkpoint_name=scoped_checkpoint_name,
            candidate_assessment_cache=candidate_assessment_cache,
            reserve_alignment_slot=reserve_alignment_slot,
            progress_callback=progress_callback,
        )
        return await session.execute()

    async def _build_document(self, *, provider: str, **options):
        if provider in {"local_forced_alignment", "hybrid_azure_local_alignment"}:
            options.update(
                minimum_mapping_confidence=0.95,
                maximum_unmatched_run=256,
                warning_unmatched_run=64,
            )
        return await _run_layout(self.pipeline.build, **options)

    @staticmethod
    def _source_text_for_job(job: Job, chunks: list[Chunk]) -> str:
        text = read_saved_subtitle_source(job.input_snapshot_path, job.subtitle_source_path)
        return text if text is not None else "".join(chunk.text for chunk in chunks)
