from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.alignment.runner import AlignmentResult
from supeiyin.domain.models import Chunk, Job
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.subtitles.pipeline import (
    RawTiming,
    SubtitleLayoutError,
    SubtitlePipeline,
    TimingMappingError,
    _windowed_monotonic_matching_pairs,
)
from supeiyin.subtitles.canonical import canonicalize_timing_text
from supeiyin.subtitles.publisher import SubtitlePublisher
from supeiyin.subtitles.scoped_repair import ScopedRepair, ScopedRepairError
from supeiyin.subtitles.concurrency import _run_layout, subtitle_worker_slot
from supeiyin.subtitles.timing_broker import TimingBroker, TimingCandidateOption
from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256, write_atomic_json
from supeiyin.subtitles.timing_trust import (
    TimingTrustReport,
    aggregate_timing_trust,
    evaluate_timing_trust,
)
from supeiyin.subtitles.word_boundaries import imported_timing_repair_windows
from supeiyin.text.source_document import read_saved_subtitle_source


# These exact workers differ only in optional-accelerator diagnostic recording.
# Never extend this set for inference changes without reviewing their outputs.
_DIAGNOSTIC_ONLY_WORKERS = frozenset({
    "1c91624a1efa088d043009003be0a751732a9fa179ebc7c94cf4ccf35d1952e7",
    "cb8344b810e59112c4401041846bbad8d2dc6e490091ae60f89f361c9e3c92b2",
})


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
        and {k:v for k,v in saved.items() if k != "worker_sha256"}
            == {k:v for k,v in current.items() if k != "worker_sha256"}
    )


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
        self, *, job: Job, **options,
    ) -> SubtitleResult:
        started = time.monotonic()
        callback = options.get("progress_callback")
        overall = 0.0
        repairing = False
        totals = {"alignment_seconds": 0.0, "model_load_seconds": 0.0}
        observed = set()

        def progress(event):
            nonlocal overall, repairing
            stage = event.get("stage")
            if stage == "local_repair":
                repairing = True
            raw = event.get("progress_percent")
            fraction = max(0., min(100., float(raw))) / 100 if isinstance(raw, int | float) else 0.
            # Audio traversal is only the first phase. Validation and bounded
            # corrections have unknown work counts; they cannot claim 99%.
            proposed = 80. + 15. * fraction if repairing else 80. * fraction
            overall = max(overall, proposed)
            if event.get("event") != "heartbeat":
                identity = (stage, event.get("updated_at"))
                if identity[1] is None or identity not in observed:
                    if stage in {"strategy_completed", "strategy_failed"}:
                        totals["alignment_seconds"] += float(
                            (event.get("strategy_attempt") or {}).get("alignment_seconds") or 0)
                    elif stage == "model_loaded":
                        totals["model_load_seconds"] += float(event.get("model_load_seconds") or 0)
                    observed.add(identity)
            if callback:
                callback({**event, "stage_progress_percent": raw,
                          "progress_percent": round(overall, 2),
                          "subtitle_execution": metrics(),
                          "execution_elapsed_seconds": round(time.monotonic() - started, 3)})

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

        def metrics():
            return {**{key: round(value, 3) if value else None for key, value in totals.items()},
                    "elapsed_seconds": round(time.monotonic() - started, 3)}

        try:
            session = getattr(self.alignment_runner, "task_session", None)
            async with reservation:
                # Close the model worker before releasing the slot. Waiting
                # jobs must not overlap live GPU sessions during cleanup.
                async with session() if callable(session) else nullcontext():
                    result = await self._generate_with_recovery(job=job, **options)
        except SubtitleGenerationError as error:
            error.diagnostics["subtitle_execution"] = metrics()
            raise
        result.quality["subtitle_execution"] = metrics()
        try:
            self.publisher._write_quality_report(
                job=job, source=result.source, quality=result.quality,
                timing_fallback_reason=str(result.quality.get("timing_fallback_reason", "")),
            )
        except OSError as error:
            result.quality["diagnostic_report_error"] = str(error)
        return result

    async def _generate_with_recovery(self, *, job: Job, **options) -> SubtitleResult:
        from supeiyin.subtitles.recovery import (
            NON_ALIGNMENT_FAILURES,
            classify_subtitle_diagnostics,
            derive_repair_windows,
        )

        profile = ((job.subtitle_quality or {}).get("recovery_plan") or {}).get("alignment_profile")
        automatic = profile not in {"repair", "repair_robust"}
        initial_failure = None

        def failure_evidence(error):
            diagnostics = error.diagnostics
            runtime = diagnostics.get("alignment_runtime") or {}
            return {"error": str(error)[:400],
                "failure_class": classify_subtitle_diagnostics(diagnostics, message=str(error)),
                "first_failure": diagnostics.get("first_failure"),
                "mapping_failure": diagnostics.get("mapping_failure"),
                "scoped_repair": diagnostics.get("scoped_repair"),
                "candidate_selection": diagnostics.get("candidate_selection"),
                "inference_executed": runtime.get("inference_executed"),
                "timing_candidate_reused": runtime.get("timing_candidate_reused")}
        imported = job.account_id == "local-subtitle" and isinstance(
            (job.subtitle_quality or {}).get("timing_bundle"), dict,
        )
        imported_windows = (
            (job.subtitle_quality or {}).get("imported_timing_repair_windows") or ()
        ) if imported and options.get("repair_windows") else ()
        if options.get("relayout_only") and not imported:
            return await self._generate_once(job=job, **options)
        if automatic and options.get("repair_windows"):
            # An explicitly scoped caller owns its selected range. Automatic
            # first-pass recovery below may derive a range, but must not enlarge
            # a caller's already-selected scope after publication rejects it.
            return await self._generate_once(job=job, **options)
        refresh_local_evidence = (
            not automatic and not options.get("repair_windows") and not options.get("clear_cache")
            and ((job.subtitle_quality or {}).get("mapping_failure") or {}).get("failure_kind")
                == "low_mapping_confidence"
        )
        if automatic or (imported and options.get("relayout_only")) or refresh_local_evidence:
            try:
                initial_options = {**options, "force_local":False} if refresh_local_evidence else options
                return await self._generate_once(job=job, **initial_options)
            except SubtitleGenerationError as error:
                if imported:
                    imported_windows = error.diagnostics.get("imported_timing_repair_windows") or ()
                    if not imported_windows:
                        raise
                windows = derive_repair_windows(
                    error.diagnostics,
                    audio_duration_ms=sum(int(c.duration_ms or 0) for c in options["chunks"]),
                    source_length=len(self._source_text_for_job(job, options["chunks"])),
                    error_message=str(error),
                )
                if not windows:
                    raise
                # Keep the first algorithm; the user repair action still owns
                initial_failure = failure_evidence(error)
                # the distinct ASR relocation/full-context recovery strategy.
                options["repair_windows"] = windows
                options["relayout_only"] = False
                callback = options.get("progress_callback")
                if callback:
                    callback({"stage": "local_repair", "message": "正在校正异常片段"})
        source = self._source_text_for_job(job, options["chunks"])
        duration = sum(int(chunk.duration_ms or 0) for chunk in options["chunks"])
        state_path = self.internal_root / job.id / (
            "automatic-repair-execution.json" if automatic else "repair-execution.json")
        identity = {
            "schema": 1, "audio": await asyncio.to_thread(file_sha256, options["merged_path"]),
            "source": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "execution": (job.subtitle_quality or {}).get("recovery_execution_id", "manual"),
        }
        state = {"identity": identity, "rounds": 0, "elapsed_seconds": 0., "failures": [],
                 "failure_evidence": [initial_failure] if initial_failure else [],
                 "windows": list(options.get("repair_windows") or ()), "status": "running",
                 "initial_windows": list(options.get("repair_windows") or ())}
        if state_path.is_file():
            saved = json.loads(await asyncio.to_thread(state_path.read_text, encoding="utf-8"))
            if saved.get("identity") == identity and saved.get("status") != "completed":
                state = saved
        interrupted_at = state.pop("active_since", None)
        if interrupted_at:
            # An interrupted process cannot report its actual compute duration.
            # Charge the remaining budget conservatively instead of restarting it.
            state["elapsed_seconds"] = min(
                3600., state["elapsed_seconds"] + max(0., time.time() - interrupted_at),
            )
        async def persist():
            snapshot = json.loads(json.dumps(state))
            write = asyncio.create_task(asyncio.to_thread(write_atomic_json, state_path, snapshot))
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                while not write.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(write)
                raise

        while state["rounds"] < 64 and state["elapsed_seconds"] < 3600:
            if state.get("relocated"):
                job.subtitle_quality["recovery_plan"]["alignment_profile"] = "repair_robust"
            options["repair_windows"] = tuple(state["windows"])
            options["scoped_checkpoint_name"] = (
                "scoped-repair.json" if state["windows"] == state.get("initial_windows") else
                "scoped-repair-" + hashlib.sha256(json.dumps(
                    state["windows"], sort_keys=True,
                ).encode()).hexdigest()[:16] + ".json"
            )
            if state.get("relocated"):
                options["scoped_checkpoint_name"] = options["scoped_checkpoint_name"].replace(
                    ".json", "-robust.json",
                )
            elif automatic:
                options["scoped_checkpoint_name"] = options["scoped_checkpoint_name"].replace(
                    ".json", "-automatic.json",
                )
            options["low_confidence_only"] = bool(state["windows"])
            options["force_local"] = True
            state["rounds"] += 1
            state["active_since"] = time.time()
            await persist()
            started = time.monotonic()
            try:
                result = await asyncio.wait_for(
                    self._generate_once(job=job, **options), 3600 - state["elapsed_seconds"],
                )
                state["status"] = "completed"
                result.quality["recovery_history"] = list(state.get("failure_evidence", ()))
                if imported_windows:
                    result.quality["imported_timing_repair"] = {
                        "window_count": len(imported_windows),
                        "requested_audio_ms": sum(
                            w["audio_end_ms"] - w["audio_start_ms"] for w in imported_windows
                        ),
                        "provider": "imported_azure_word_boundary",
                    }
                result.quality["repair_execution"] = {
                    "rounds": state["rounds"], "profile": "fast" if automatic else "repair",
                    "elapsed_seconds": round(
                        state["elapsed_seconds"] + time.monotonic() - started, 3,
                    ),
                }
                try:
                    self.publisher._write_quality_report(
                        job=job, source=result.source, quality=result.quality,
                        timing_fallback_reason=str(
                            result.quality.get("timing_fallback_reason", ""),
                        ),
                    )
                except OSError as error:
                    result.quality["diagnostic_report_error"] = str(error)
                return result
            except SubtitleGenerationError as error:
                # repair_robust removes coarse relocation but otherwise repeats
                # the full-context strategies already present in repair. Skip
                # that fallback only with complete successful attempt evidence
                # for this unchanged, single full-audio input. Early stopping,
                # transient failures and partial/window evidence are insufficient.
                if (not automatic and not options.get("repair_windows")
                        and not options.get("retry_sequences")
                        and not state.get("relocated")
                        and len(options["chunks"]) == 1):
                    details = error.diagnostics.get("alignment_details") or []
                    # A better cached baseline may replace the output. Its
                    # historical details do not describe this execution.
                    for selection in error.diagnostics.get("candidate_selection") or []:
                        if selection.get("action") == "retained_stronger_candidate":
                            details = selection.get("rejected_alignment_details") or details
                    if len(details) == 1 and isinstance(details[0], dict):
                        detail = details[0]
                        attempts = detail.get("attempts") or []
                        if (detail.get("duration_ms") == duration
                                and detail.get("sequence") == options["chunks"][0].sequence
                                and not detail.get("window_id")
                                and len(attempts) >= 2
                                and all(isinstance(a, dict)
                                        and a.get("status") == "succeeded"
                                        and a.get("attempt_index") == i
                                        and a.get("strategy_count") == len(attempts)
                                        for i, a in enumerate(attempts, 1))
                                and {"resegmented_full_context", "paragraph_token100_robust"}
                                    <= {a.get("strategy") for a in attempts}):
                            state["full_fallback_already_evaluated"] = True
                state.setdefault("failure_evidence", []).append(failure_evidence(error))
                state["failure_evidence"] = state["failure_evidence"][-64:]
                error.diagnostics["recovery_history"] = list(state["failure_evidence"])
                error.diagnostics["repair_execution"] = {
                    "rounds": state["rounds"], "profile": "fast" if automatic else "repair",
                    "full_fallback_already_evaluated": bool(
                        state.get("full_fallback_already_evaluated")),
                    "elapsed_seconds": round(
                        state["elapsed_seconds"] + time.monotonic() - started, 3),
                }
                if imported_windows:
                    error.diagnostics["imported_timing_repair_windows"] = list(imported_windows)
                windows = derive_repair_windows(error.diagnostics, audio_duration_ms=duration,
                                                source_length=len(source), error_message=str(error))
                key = json.dumps(windows, sort_keys=True)
                unchanged = key == json.dumps(state["windows"], sort_keys=True)
                if not windows or unchanged or key in state["failures"]:
                    failure_class = classify_subtitle_diagnostics(
                        error.diagnostics, message=str(error),
                    )
                    if (not automatic and options.get("repair_windows")
                            and not state.get("relocated")
                            and not state.get("full_fallback_already_evaluated")
                            and failure_class not in NON_ALIGNMENT_FAILURES):
                        state["relocated"] = True
                        state["windows"] = []
                        state["failures"] = []
                        options["retry_sequences"] = None
                        continue
                    else:
                        state["status"] = "failed"
                        raise
                state["failures"].append(key)
                state["windows"] = list(windows)
                callback = options.get("progress_callback")
                if callback:
                    callback({"stage": "local_repair", "event": "next_window",
                              "message": "继续修复新发现的异常片段", "round": state["rounds"]})
            finally:
                state["elapsed_seconds"] += time.monotonic() - started
                state.pop("active_since", None)
                try:
                    await persist()
                except OSError:
                    if state["status"] != "completed":
                        raise
        raise SubtitleGenerationError("强化修复达到本次预算，已保留音频和恢复记录", diagnostics={
            "repair_execution": state, "publication_passed": False,
        })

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
        # A service instance is shared by the job manager. Keep provider
        # checkpoints per subtitle run so concurrent jobs never mix attempts.
        checkpoint_path = self.internal_root / job.id / "timing-provider-attempts.json"
        broker = self._timing_broker_type(checkpoint_path=checkpoint_path)
        broker.reset()
        timing_checkpoint_path = str(checkpoint_path)
        feature_snapshot = self.feature_flags.snapshot(job.id, account_id=job.account_id)

        mapping_failure_evidence: dict[str, object] | None = None
        repair_evidence: dict[str, object] = {}
        candidate_selection: list[dict[str, object]] = []

        def failure_diagnostics(
            reason: str,
            error: BaseException | None = None,
        ) -> dict[str, object]:
            raw_mapping = (
                getattr(error, "diagnostics", None)
                if error and not isinstance(error, SubtitleLayoutError) else None
            )
            mapping = (
                dict(raw_mapping) if isinstance(raw_mapping, dict) else mapping_failure_evidence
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
                "diagnostic_schema_version": 1,
                "publication_passed": False,
                "alignment_details": list(alignment_details),
                "alignment_runtime": alignment_runtime,
                "boundary_file_errors": list(boundary_file_errors),
                "candidate_selection": list(candidate_selection),
                **({"scoped_repair": repair_evidence} if repair_evidence else {}),
            }
            if source:
                diagnostics["subtitle_source"] = source
                diagnostics["timing_source"] = source
            if final_timing_trust is not None:
                diagnostics["timing_trust"] = final_timing_trust.as_dict()
            if isinstance(error, SubtitleLayoutError):
                diagnostics["failure_stage"] = "subtitle_layout"
                diagnostics["failure_class"] = "layout_boundary"
                diagnostics["first_failure"] = dict(error.diagnostics)
                diagnostics["hard_issue_count"] = 1
                diagnostics["hard_issues"] = [{
                    **error.diagnostics, "code": error.diagnostics["failure_kind"],
                }]
                return diagnostics
            if mapping:
                diagnostics["mapping_failure"] = dict(mapping)
                diagnostics["failure_class"] = "mapping_ambiguous"
                diagnostics["first_failure"] = {
                    "failure_kind": mapping.get("failure_kind"),
                    "source_canonical_offset": mapping.get("first_unmatched_canonical_offset"),
                    "unmatched_canonical_characters": mapping.get("longest_unmatched_run"),
                }
            return diagnostics

        source_text = self._source_text_for_job(job, chunks)
        audio_duration_ms = sum(max(0, int(chunk.duration_ms or 0)) for chunk in chunks)
        audio_hash = (
            await asyncio.to_thread(file_sha256, Path(merged_path))
            if Path(merged_path).is_file()
            else None
        )
        candidate_store = TimingCandidateStore(
            self.internal_root / job.id / "timing-candidates",
            {
                "source_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
                "audio_sha256": audio_hash,
                "language": job.language,
                "audio_duration_ms": audio_duration_ms,
            },
        )
        identity_provider = getattr(self.alignment_runner, "candidate_identity", None)
        alignment_identity = None
        identity_loaded = False
        assessment_cache = candidate_assessment_cache if candidate_assessment_cache is not None else {}
        canonical_source = canonicalize_timing_text(source_text)

        def candidate_rank(provider, values):
            key = (provider, TimingBroker.fingerprint(tuple(values)))
            if key not in assessment_cache:
                trust = evaluate_timing_trust(provider=provider, source_text=source_text,
                    timings=list(values), audio_duration_ms=audio_duration_ms)
                projection = canonicalize_timing_text("".join(value.text for value in values))
                matched = _windowed_monotonic_matching_pairs(canonical_source, projection)
                longest, previous = 0, -1
                for position, _ in matched:
                    longest = max(longest, position - previous - 1)
                    previous = position
                longest = max(longest, len(canonical_source) - previous - 1)
                overlaps = sum(current.start_ms < previous.end_ms
                    for previous, current in zip(values, values[1:]))
                assessment_cache[key] = (trust.trusted, len(matched), -longest, -overlaps)
            return assessment_cache[key]

        async def ranked_saved_candidates():
            saved = await asyncio.to_thread(lambda: list(candidate_store.candidates()))
            current_identity = (await current_alignment_identity()
                                if any("local" in str(item.get("provider")) for item in saved)
                                else None)

            def rank_saved():
                eligible = []
                for item in saved:
                    if "local" in str(item.get("provider")) and not _compatible_alignment_identity(
                        item.get("alignment_identity"), current_identity,
                    ):
                        continue
                    try:
                        values = [RawTiming(**entry) for entry in item["timings"]]
                        eligible.append((candidate_rank(item["provider"], values), item))
                    except (KeyError, TypeError, ValueError, OverflowError):
                        continue
                # Python's stable sort preserves recency only when actual
                # mapping/temporal evidence is equivalent.
                eligible.sort(key=lambda pair: pair[0], reverse=True)
                return [item for _, item in eligible]

            return await asyncio.to_thread(rank_saved)

        async def current_alignment_identity(*, refresh=False):
            nonlocal alignment_identity, identity_loaded
            if refresh or not identity_loaded:
                alignment_identity = (
                    await asyncio.to_thread(identity_provider)
                    if callable(identity_provider) else None
                )
                identity_loaded = True
            return alignment_identity

        async def save_candidate(
            values, provider, details=(), runtime=None, *, scope="job", refresh_identity=True,
        ):
            identity = (
                await current_alignment_identity(refresh=refresh_identity)
                if "local" in provider else None
            )
            return await asyncio.to_thread(
                candidate_store.save,
                {
                    "provider": provider,
                    "scope": scope,
                    "timings": [
                        {"text": item.text, "start_ms": item.start_ms, "end_ms": item.end_ms}
                        for item in values
                    ],
                    "details": list(details),
                    "runtime": runtime,
                    "alignment_identity": identity,
                    "mapping_rank": list(await asyncio.to_thread(candidate_rank, provider, values))
                                    if scope == "job" else None,
                },
            )

        async def align(**kwargs):
            nonlocal repair_evidence

            async def execute_alignment(**request):
                if reserve_alignment_slot:
                    await reserve_alignment_slot()
                return await self.alignment_runner.align_job(**request)

            try:
                if kwargs.get("repair_windows"):
                    if not audio_hash:
                        raise ScopedRepairError("fixed audio identity is unavailable", {})

                    async def save_repair_candidate(candidate, accepted):
                        nonlocal source, message, alignment_details, alignment_runtime
                        source = candidate.source
                        message = candidate.message
                        alignment_details = getattr(candidate, "details", ())
                        alignment_runtime = getattr(candidate, "runtime", None)
                        identity = await current_alignment_identity(refresh=True)
                        if accepted:
                            repair.confirm_alignment_identity(identity)
                        await save_candidate(
                            candidate.timings, candidate.source,
                            getattr(candidate, "details", ()), getattr(candidate, "runtime", None),
                            scope="job" if accepted else "repair_attempt",
                            refresh_identity=False,
                        )
                        if not accepted:
                            repair.confirm_alignment_identity(identity)

                    def repair_progress(event):
                        nonlocal repair_evidence
                        repair_evidence = dict(event.get("repair_state") or repair_evidence)
                        if kwargs.get("progress_callback"):
                            kwargs["progress_callback"](event)

                    repair = await asyncio.to_thread(
                        ScopedRepair,
                        path=self.internal_root / job.id / scoped_checkpoint_name,
                        identity={
                            **candidate_store.identity,
                            "alignment_identity": await current_alignment_identity(),
                            "recovery_execution_id": (job.subtitle_quality or {}).get(
                                "recovery_execution_id", ""),
                            "alignment_profile": ((job.subtitle_quality or {}).get(
                                "recovery_plan") or {}).get("alignment_profile", "fast"),
                            "clear_cache_epoch": (
                                (job.subtitle_quality or {}).get(
                                    "recovery_execution_id", "explicit",
                                )
                                if kwargs.get("clear_cache") else ""
                            ),
                        },
                        source_text=source_text, language=job.language,
                        audio_duration_ms=audio_duration_ms,
                        windows=kwargs["repair_windows"],
                        baseline=kwargs.get("baseline_timings") or (), pipeline=self.pipeline,
                    )
                    candidate = await repair.run(
                        align=execute_alignment, arguments=kwargs,
                        save_candidate=save_repair_candidate, progress=repair_progress,
                    )
                    repair_evidence = repair.summary()
                else:
                    candidate = await execute_alignment(**kwargs)
                if (not kwargs.get("repair_windows") and kwargs["chunks"] == chunks
                        and not kwargs.get("clear_cache")):
                    saved = await ranked_saved_candidates()
                    if saved:
                        previous = saved[0]
                        previous_values = tuple(RawTiming(**item) for item in previous["timings"])
                        old_rank = await asyncio.to_thread(candidate_rank, previous["provider"], previous_values)
                        new_rank = await asyncio.to_thread(candidate_rank, candidate.source, candidate.timings)
                        if old_rank[0] and old_rank > new_rank:
                            # Keep rejected output as evidence, not the active
                            # baseline for the next scoped repair round.
                            await save_candidate(candidate.timings, candidate.source,
                                getattr(candidate, "details", ()), getattr(candidate, "runtime", None),
                                scope="rejected_attempt")
                            candidate_selection.append({"action": "retained_stronger_candidate",
                                "previous_mapping_confidence": old_rank[1] / max(1, len(canonical_source)),
                                "rejected_mapping_confidence": new_rank[1] / max(1, len(canonical_source)),
                                "rejected_alignment_details": list(getattr(candidate, "details", ()))})
                            runtime = dict(getattr(candidate, "runtime", None) or {})
                            candidate = AlignmentResult(timings=previous_values,
                                source=previous["provider"], details=tuple(previous.get("details") or ()),
                                runtime={**runtime, "selected_candidate_reused": True,
                                         "candidate_runtime": previous.get("runtime")},
                                message="subtitle recovery retained stronger cached timing candidate")
                await save_candidate(
                    candidate.timings,
                    candidate.source,
                    getattr(candidate, "details", ()),
                    getattr(candidate, "runtime", None),
                    scope="job" if kwargs["chunks"] == chunks else "partial",
                )
                return candidate
            except Exception as exc:
                if isinstance(exc, ScopedRepairError):
                    repair_evidence = exc.summary
                raise SubtitleGenerationError(
                    str(exc),
                    diagnostics=failure_diagnostics(timing_fallback_reason),
                ) from exc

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
        boundary_file_errors: list[dict[str, object]] = []
        azure_timings_by_sequence: dict[int, list[RawTiming]] = {}
        azure_reports_by_sequence: dict[int, TimingTrustReport] = {}
        has_azure_boundaries = (
            (not force_local or bool(repair_windows))
            and bool(chunks)
            and any(chunk.sequence in word_paths for chunk in chunks)
        )
        if has_azure_boundaries:
            offset_ms = 0
            azure_reports: list[tuple[int, TimingTrustReport]] = []
            for chunk in chunks:
                chunk_duration_ms = max(0, int(chunk.duration_ms or 0))
                boundary_path = word_paths.get(chunk.sequence)
                if boundary_path is None:
                    chunk_timings = []
                    boundary_file_errors.append({"sequence": chunk.sequence, "reason": "missing"})
                else:
                    try:
                        chunk_timings = parse_azure_timings(boundary_path)
                    except (OSError, ValueError, TypeError, OverflowError) as error:
                        # An unusable file is a rejected candidate for its own
                        # chunk, not a reason to discard other Azure boundaries.
                        chunk_timings = []
                        boundary_file_errors.append({"sequence": chunk.sequence,
                            "file": Path(boundary_path).name, "reason": type(error).__name__})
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
            await save_candidate(timings, "azure_word_boundary")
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
                    chunk for chunk in chunks if azure_reports_by_sequence[chunk.sequence].trusted
                ]
                rejected_chunks = [
                    chunk
                    for chunk in chunks
                    if not azure_reports_by_sequence[chunk.sequence].trusted
                ]
                if trusted_chunks and rejected_chunks and not relayout_only:
                    try:
                        hybrid_alignment = await align(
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
                            "Rejected Azure timing chunks were rebuilt with local forced alignment"
                        )
        elif force_local:
            timing_fallback_reason = "local subtitle rebuild was requested"
        elif word_paths:
            timing_fallback_reason = "Azure word boundary files are incomplete"
        else:
            timing_fallback_reason = "Azure word boundary files are unavailable"
        if timings and source == "hybrid_azure_local_alignment":
            await save_candidate(timings, source, alignment_details, alignment_runtime)
        if repair_windows and not baseline_timings:
            saved_candidates = await ranked_saved_candidates()
            for saved in saved_candidates:
                if (
                    "local" in str(saved.get("provider"))
                    and not _compatible_alignment_identity(
                        saved.get("alignment_identity"), await current_alignment_identity())
                ):
                    continue
                try:
                    baseline_timings = [RawTiming(**entry) for entry in saved["timings"]]
                except (KeyError, TypeError, ValueError):
                    continue
                if baseline_timings:
                    break
        if (
            not timings
            and not clear_cache
            and (relayout_only or not force_local)
            and not repair_windows
        ):
            saved_candidates = await ranked_saved_candidates()
            for saved in saved_candidates:
                if (
                    "local" in str(saved.get("provider"))
                    and not _compatible_alignment_identity(
                        saved.get("alignment_identity"), await current_alignment_identity())
                ):
                    continue
                try:
                    reused = [RawTiming(**entry) for entry in saved["timings"]]
                    decision, report = self._offer_timing_candidate(
                        broker=broker,
                        provider=saved["provider"],
                        scope="saved-candidate",
                        source_text=source_text,
                        timings=reused,
                        audio_duration_ms=audio_duration_ms,
                        timing_candidates=timing_candidates,
                    )
                except (KeyError, TypeError, ValueError):
                    continue
                if saved["provider"] == "imported_azure_word_boundary":
                    windows = imported_timing_repair_windows(
                        source_text, job.language, reused, audio_duration_ms,
                        zero_duration_word_runs=(saved.get("provenance") or {}).get(
                            "zero_duration_word_runs", ()),
                    )
                    if windows:
                        source = saved["provider"]
                        final_timing_trust = report
                        diagnostics = failure_diagnostics(
                            "imported word timing contains anomalous spans",
                        )
                        diagnostics["imported_timing_repair_windows"] = list(windows)
                        diagnostics["failure_class"] = "mapping_ambiguous"
                        raise SubtitleGenerationError(
                            "imported timing mapping requires bounded audio correction",
                            diagnostics=diagnostics,
                        )
                if decision.selected is not None:
                    timings = reused
                    source = saved["provider"]
                    message = "subtitle layout reused cached timing candidate"
                    alignment_details = tuple(saved.get("details") or ())
                    alignment_runtime = {
                        "inference_executed": False,
                        "timing_candidate_reused": True,
                        "candidate_runtime": saved.get("runtime"),
                        "candidate_alignment_identity": saved.get("alignment_identity"),
                    }
                    final_timing_trust = report
                    if timing_fallback_reason == "Azure word boundary files are unavailable":
                        timing_fallback_reason = ""
                    break
        document = None
        if timings:
            try:
                document = await self._build_document(
                    provider=source,
                    source_text=source_text,
                    language=job.language,
                    timings=timings,
                    audio_duration_ms=audio_duration_ms,
                )
            except SubtitleLayoutError as exc:
                # Re-recognizing audio cannot fix a rejected punctuation
                # boundary. Preserve the timing and the actual failing cue.
                raise SubtitleGenerationError(
                    str(exc), diagnostics=failure_diagnostics(timing_fallback_reason, exc),
                ) from exc
            except (TimingMappingError, ValueError) as exc:
                raw_mapping = getattr(exc, "diagnostics", None)
                if isinstance(raw_mapping, dict):
                    mapping_failure_evidence = dict(raw_mapping)
                    if raw_mapping.get("repair_windows"):
                        raise SubtitleGenerationError(
                            str(exc), diagnostics=failure_diagnostics(timing_fallback_reason, exc),
                        ) from exc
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
                alignment = await align(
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
                if used_whole_document_for_local or (
                    ((job.subtitle_quality or {}).get("recovery_plan") or {})
                    .get("alignment_profile") != "repair"
                    and not (low_confidence_only or retry_sequences)
                ):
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
                alignment = await align(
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
                document = await self._build_document(
                    provider=source,
                    source_text=source_text,
                    language=job.language,
                    timings=list(alignment.timings),
                    audio_duration_ms=audio_duration_ms,
                )
            except SubtitleLayoutError as exc:
                raise SubtitleGenerationError(
                    str(exc), diagnostics=failure_diagnostics(timing_fallback_reason, exc),
                ) from exc
            except (TimingMappingError, ValueError) as exc:
                raw_mapping = getattr(exc, "diagnostics", None)
                if isinstance(raw_mapping, dict):
                    mapping_failure_evidence = dict(raw_mapping)
                if used_whole_document_for_local or (
                    ((job.subtitle_quality or {}).get("recovery_plan") or {})
                    .get("alignment_profile") != "repair"
                    and not (low_confidence_only or retry_sequences)
                ):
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
                alignment = await align(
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
                    document = await self._build_document(
                        provider=source,
                        source_text=source_text,
                        language=job.language,
                        timings=list(alignment.timings),
                        audio_duration_ms=audio_duration_ms,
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
        try:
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
                timing_provider_attempts=(attempt.as_dict() for attempt in broker.attempts),
            )
        except Exception as exc:
            diagnostics = failure_diagnostics(timing_fallback_reason)
            diagnostics["failure_stage"] = "artifact_publication"
            diagnostics["error_type"] = type(exc).__name__
            raw_diagnostics = getattr(exc, "diagnostics", None)
            if isinstance(raw_diagnostics, dict):
                # Preserve publisher-specific readback evidence and stage while
                # retaining timing/runtime facts from the preceding computation.
                diagnostics.update(raw_diagnostics)
                diagnostics["alignment_details"] = list(alignment_details)
                diagnostics["alignment_runtime"] = alignment_runtime
            raise SubtitleGenerationError(str(exc), diagnostics=diagnostics) from exc
        if boundary_file_errors:
            published.quality["boundary_file_errors"] = list(boundary_file_errors)
        if candidate_selection:
            published.quality["candidate_selection"] = list(candidate_selection)
        return SubtitleResult(published.srt_path, source, published.quality, message)

    async def _build_document(self, *, provider: str, **options):
        # A local candidate retains its mapping policy after caching or a
        # relayout request. Provider trust and final publication still apply.
        if provider in {"local_forced_alignment", "hybrid_azure_local_alignment"}:
            options.update(minimum_mapping_confidence=0.95,
                           maximum_unmatched_run=256, warning_unmatched_run=64)
        return await _run_layout(self.pipeline.build, **options)

    @staticmethod
    def _source_text_for_job(job: Job, chunks: list[Chunk]) -> str:
        text = read_saved_subtitle_source(job.input_snapshot_path, job.subtitle_source_path)
        return text if text is not None else "".join(chunk.text for chunk in chunks)
