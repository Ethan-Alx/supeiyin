from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from supeiyin.alignment.runner import AlignmentResult
from supeiyin.domain.models import Chunk, Job
from supeiyin.subtitles.azure_timings import (
    _append_reason,
    _compatible_alignment_identity,
    _failure_diagnostics,
    _split_alignment_timings_by_chunk,
    _timing_span_is_plausible,
    parse_azure_timings,
)
from supeiyin.subtitles.canonical import canonicalize_timing_text
from supeiyin.subtitles.pipeline import (
    RawTiming,
    SubtitleLayoutError,
    TimingMappingError,
    _windowed_monotonic_matching_pairs,
)
from supeiyin.subtitles.scoped_repair import ScopedRepair, ScopedRepairError
from supeiyin.subtitles.timing_broker import TimingBroker, TimingCandidateOption
from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256
from supeiyin.subtitles.timing_trust import (
    TimingTrustReport,
    aggregate_timing_trust,
    evaluate_timing_trust,
)
from supeiyin.subtitles.word_boundaries import imported_timing_repair_windows

if TYPE_CHECKING:
    from supeiyin.subtitles.service import SubtitleResult, SubtitleService


class SubtitleGenerationSession:
    """Single-run coordinator for timing acquisition, repair, layout, and publication."""

    def __init__(
        self,
        service: SubtitleService,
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
    ) -> None:
        self.service = service
        self.job = job
        self.chunks = chunks
        self.merged_path = Path(merged_path)
        self.srt_path = Path(srt_path)
        self.word_paths = azure_word_paths or {}
        self.force_local = force_local
        self.clear_cache = clear_cache
        self.low_confidence_only = low_confidence_only
        self.retry_sequences = retry_sequences
        self.repair_windows = repair_windows
        self.relayout_only = relayout_only
        self.scoped_checkpoint_name = scoped_checkpoint_name
        self.assessment_cache = (
            candidate_assessment_cache if candidate_assessment_cache is not None else {}
        )
        self.reserve_alignment_slot = reserve_alignment_slot
        self.progress_callback = progress_callback

        checkpoint_path = service.internal_root / job.id / "timing-provider-attempts.json"
        self.broker = service._timing_broker_type(checkpoint_path=checkpoint_path)
        self.broker.reset()
        self.timing_checkpoint_path = str(checkpoint_path)
        self.feature_snapshot = service.feature_flags.snapshot(job.id, account_id=job.account_id)

        self.source_text = service._source_text_for_job(job, chunks)
        self.canonical_source = canonicalize_timing_text(self.source_text)
        self.audio_duration_ms = sum(max(0, int(chunk.duration_ms or 0)) for chunk in chunks)
        self.audio_hash: str | None = None
        self.candidate_store: TimingCandidateStore | None = None
        self._identity_provider = getattr(service.alignment_runner, "candidate_identity", None)
        self._alignment_identity = None
        self._identity_loaded = False

        self.mapping_failure_evidence: dict[str, object] | None = None
        self.repair_evidence: dict[str, object] = {}
        self.candidate_selection: list[dict[str, object]] = []
        self.timings: list[RawTiming] = []
        self.baseline_timings: list[RawTiming] = []
        self.source = ""
        self.message = ""
        self.alignment_details: tuple[dict[str, object], ...] = ()
        self.alignment_runtime: dict[str, object] | None = None
        self.timing_candidates: list[TimingTrustReport] = []
        self.final_timing_trust: TimingTrustReport | None = None
        self.timing_fallback_reason = ""
        self.prefer_whole_document_fallback = False
        self.boundary_file_errors: list[dict[str, object]] = []

    def _failure_diagnostics(
        self,
        reason: str,
        error: BaseException | None = None,
    ) -> dict[str, object]:
        raw_mapping = (
            getattr(error, "diagnostics", None)
            if error and not isinstance(error, SubtitleLayoutError)
            else None
        )
        mapping = (
            dict(raw_mapping) if isinstance(raw_mapping, dict) else self.mapping_failure_evidence
        )
        diagnostics: dict[str, object] = {
            **_failure_diagnostics(
                timing_candidates=self.timing_candidates,
                timing_fallback_reason=reason,
                timing_provider_attempts=tuple(
                    attempt.as_dict() for attempt in self.broker.attempts
                ),
            ),
            "timing_checkpoint_path": self.timing_checkpoint_path,
            "feature_flags": self.feature_snapshot,
            "diagnostic_schema_version": 1,
            "publication_passed": False,
            "alignment_details": list(self.alignment_details),
            "alignment_runtime": self.alignment_runtime,
            "boundary_file_errors": list(self.boundary_file_errors),
            "candidate_selection": list(self.candidate_selection),
            **({"scoped_repair": self.repair_evidence} if self.repair_evidence else {}),
        }
        if self.source:
            diagnostics["subtitle_source"] = self.source
            diagnostics["timing_source"] = self.source
        if self.final_timing_trust is not None:
            diagnostics["timing_trust"] = self.final_timing_trust.as_dict()
        if isinstance(error, SubtitleLayoutError):
            diagnostics["failure_stage"] = "subtitle_layout"
            diagnostics["failure_class"] = "layout_boundary"
            diagnostics["first_failure"] = dict(error.diagnostics)
            diagnostics["hard_issue_count"] = 1
            diagnostics["hard_issues"] = [
                {
                    **error.diagnostics,
                    "code": error.diagnostics["failure_kind"],
                }
            ]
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

    def _candidate_rank(self, provider: str, values: Sequence[RawTiming]):
        key = (provider, TimingBroker.fingerprint(tuple(values)))
        if key not in self.assessment_cache:
            trust = evaluate_timing_trust(
                provider=provider,
                source_text=self.source_text,
                timings=list(values),
                audio_duration_ms=self.audio_duration_ms,
            )
            projection = canonicalize_timing_text("".join(value.text for value in values))
            matched = _windowed_monotonic_matching_pairs(self.canonical_source, projection)
            longest, previous = 0, -1
            for position, _ in matched:
                longest = max(longest, position - previous - 1)
                previous = position
            longest = max(longest, len(self.canonical_source) - previous - 1)
            overlaps = sum(
                current.start_ms < prev.end_ms for prev, current in zip(values, values[1:])
            )
            self.assessment_cache[key] = (trust.trusted, len(matched), -longest, -overlaps)
        return self.assessment_cache[key]

    async def _current_alignment_identity(self, *, refresh: bool = False):
        if refresh or not self._identity_loaded:
            self._alignment_identity = (
                await asyncio.to_thread(self._identity_provider)
                if callable(self._identity_provider)
                else None
            )
            self._identity_loaded = True
        return self._alignment_identity

    async def _ranked_saved_candidates(self):
        store = self.candidate_store
        if store is None:
            return []
        saved = await asyncio.to_thread(lambda: list(store.candidates()))
        current_identity = (
            await self._current_alignment_identity()
            if any("local" in str(item.get("provider")) for item in saved)
            else None
        )

        def rank_saved():
            eligible = []
            for item in saved:
                if "local" in str(item.get("provider")) and not _compatible_alignment_identity(
                    item.get("alignment_identity"),
                    current_identity,
                ):
                    continue
                try:
                    values = [RawTiming(**entry) for entry in item["timings"]]
                    eligible.append((self._candidate_rank(item["provider"], values), item))
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
            eligible.sort(key=lambda pair: pair[0], reverse=True)
            return [item for _, item in eligible]

        return await asyncio.to_thread(rank_saved)

    async def _save_candidate(
        self,
        values: Sequence[RawTiming],
        provider: str,
        details=(),
        runtime=None,
        *,
        scope: str = "job",
        refresh_identity: bool = True,
    ):
        store = self.candidate_store
        if store is None:
            return None
        identity = (
            await self._current_alignment_identity(refresh=refresh_identity)
            if "local" in provider
            else None
        )
        return await asyncio.to_thread(
            store.save,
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
                "mapping_rank": (
                    list(await asyncio.to_thread(self._candidate_rank, provider, values))
                    if scope == "job"
                    else None
                ),
            },
        )

    async def _align(self, **kwargs):
        from supeiyin.subtitles.service import SubtitleGenerationError

        async def execute_alignment(**request):
            if self.reserve_alignment_slot:
                await self.reserve_alignment_slot()
            return await self.service.alignment_runner.align_job(**request)

        try:
            if kwargs.get("repair_windows"):
                if not self.audio_hash:
                    raise ScopedRepairError("fixed audio identity is unavailable", {})
                if self.candidate_store is None:
                    raise RuntimeError("timing candidate store not initialized")

                async def save_repair_candidate(candidate, accepted):
                    self.source = candidate.source
                    self.message = candidate.message
                    self.alignment_details = getattr(candidate, "details", ())
                    self.alignment_runtime = getattr(candidate, "runtime", None)
                    identity = await self._current_alignment_identity(refresh=True)
                    if accepted:
                        repair.confirm_alignment_identity(identity)
                    await self._save_candidate(
                        candidate.timings,
                        candidate.source,
                        getattr(candidate, "details", ()),
                        getattr(candidate, "runtime", None),
                        scope="job" if accepted else "repair_attempt",
                        refresh_identity=False,
                    )
                    if not accepted:
                        repair.confirm_alignment_identity(identity)

                def repair_progress(event):
                    self.repair_evidence = dict(event.get("repair_state") or self.repair_evidence)
                    if kwargs.get("progress_callback"):
                        kwargs["progress_callback"](event)

                repair = await asyncio.to_thread(
                    ScopedRepair,
                    path=self.service.internal_root / self.job.id / self.scoped_checkpoint_name,
                    identity={
                        **self.candidate_store.identity,
                        "alignment_identity": await self._current_alignment_identity(),
                        "recovery_execution_id": (self.job.subtitle_quality or {}).get(
                            "recovery_execution_id", ""
                        ),
                        "alignment_profile": (
                            (self.job.subtitle_quality or {}).get("recovery_plan") or {}
                        ).get("alignment_profile", "fast"),
                        "clear_cache_epoch": (
                            (self.job.subtitle_quality or {}).get(
                                "recovery_execution_id", "explicit"
                            )
                            if kwargs.get("clear_cache")
                            else ""
                        ),
                    },
                    source_text=self.source_text,
                    language=self.job.language,
                    audio_duration_ms=self.audio_duration_ms,
                    windows=kwargs["repair_windows"],
                    baseline=kwargs.get("baseline_timings") or (),
                    pipeline=self.service.pipeline,
                )
                candidate = await repair.run(
                    align=execute_alignment,
                    arguments=kwargs,
                    save_candidate=save_repair_candidate,
                    progress=repair_progress,
                )
                self.repair_evidence = repair.summary()
            else:
                candidate = await execute_alignment(**kwargs)
            if (
                not kwargs.get("repair_windows")
                and kwargs["chunks"] == self.chunks
                and not kwargs.get("clear_cache")
            ):
                saved = await self._ranked_saved_candidates()
                if saved:
                    previous = saved[0]
                    previous_values = tuple(RawTiming(**item) for item in previous["timings"])
                    old_rank = await asyncio.to_thread(
                        self._candidate_rank, previous["provider"], previous_values
                    )
                    new_rank = await asyncio.to_thread(
                        self._candidate_rank, candidate.source, candidate.timings
                    )
                    if old_rank[0] and old_rank > new_rank:
                        await self._save_candidate(
                            candidate.timings,
                            candidate.source,
                            getattr(candidate, "details", ()),
                            getattr(candidate, "runtime", None),
                            scope="rejected_attempt",
                        )
                        self.candidate_selection.append(
                            {
                                "action": "retained_stronger_candidate",
                                "previous_mapping_confidence": old_rank[1]
                                / max(1, len(self.canonical_source)),
                                "rejected_mapping_confidence": new_rank[1]
                                / max(1, len(self.canonical_source)),
                                "rejected_alignment_details": list(
                                    getattr(candidate, "details", ())
                                ),
                            }
                        )
                        runtime = dict(getattr(candidate, "runtime", None) or {})
                        candidate = AlignmentResult(
                            timings=previous_values,
                            source=previous["provider"],
                            details=tuple(previous.get("details") or ()),
                            runtime={
                                **runtime,
                                "selected_candidate_reused": True,
                                "candidate_runtime": previous.get("runtime"),
                            },
                            message="subtitle recovery retained stronger cached timing candidate",
                        )
            await self._save_candidate(
                candidate.timings,
                candidate.source,
                getattr(candidate, "details", ()),
                getattr(candidate, "runtime", None),
                scope="job" if kwargs["chunks"] == self.chunks else "partial",
            )
            return candidate
        except Exception as exc:
            if isinstance(exc, ScopedRepairError):
                self.repair_evidence = exc.summary
            raise SubtitleGenerationError(
                str(exc),
                diagnostics=self._failure_diagnostics(self.timing_fallback_reason),
            ) from exc

    async def _acquire_azure_or_hybrid_timings(self) -> None:
        from supeiyin.subtitles.service import SubtitleGenerationError

        azure_timings_by_sequence: dict[int, list[RawTiming]] = {}
        azure_reports_by_sequence: dict[int, TimingTrustReport] = {}
        has_azure_boundaries = (
            (not self.force_local or bool(self.repair_windows))
            and bool(self.chunks)
            and any(chunk.sequence in self.word_paths for chunk in self.chunks)
        )
        if not has_azure_boundaries:
            if self.force_local:
                self.timing_fallback_reason = "local subtitle rebuild was requested"
            elif self.word_paths:
                self.timing_fallback_reason = "Azure word boundary files are incomplete"
            else:
                self.timing_fallback_reason = "Azure word boundary files are unavailable"
            return

        offset_ms = 0
        azure_reports: list[tuple[int, TimingTrustReport]] = []
        for chunk in self.chunks:
            chunk_duration_ms = max(0, int(chunk.duration_ms or 0))
            boundary_path = self.word_paths.get(chunk.sequence)
            if boundary_path is None:
                chunk_timings = []
                self.boundary_file_errors.append(
                    {"sequence": chunk.sequence, "reason": "missing"}
                )
            else:
                try:
                    chunk_timings = parse_azure_timings(boundary_path)
                except (OSError, ValueError, TypeError, OverflowError) as error:
                    chunk_timings = []
                    self.boundary_file_errors.append(
                        {
                            "sequence": chunk.sequence,
                            "file": Path(boundary_path).name,
                            "reason": type(error).__name__,
                        }
                    )
            chunk_report = evaluate_timing_trust(
                provider="azure_word_boundary",
                source_text=chunk.text,
                timings=chunk_timings,
                audio_duration_ms=chunk_duration_ms,
            )
            azure_timings_by_sequence[chunk.sequence] = chunk_timings
            azure_reports_by_sequence[chunk.sequence] = chunk_report
            azure_reports.append((chunk.sequence, chunk_report))
            self.timings.extend(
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
        self.timing_candidates.append(azure_trust)
        self.baseline_timings = list(self.timings)
        await self._save_candidate(self.timings, "azure_word_boundary")
        span_plausible = _timing_span_is_plausible(
            self.timings,
            audio_duration_ms=self.audio_duration_ms,
        )
        azure_decision = self.broker.offer(
            TimingCandidateOption(
                provider="azure_word_boundary",
                timings=tuple(self.timings),
                trust=azure_trust,
                priority=100,
                blocking_reasons=(
                    ()
                    if span_plausible
                    else ("Azure timing span is not plausible for the merged audio",)
                ),
                scope="azure-word-boundary",
            )
        )
        if azure_decision.selected is not None and not self.force_local:
            self.source = "azure_word_boundary"
            self.message = "Azure word boundary mapped to original source"
            self.final_timing_trust = azure_trust
            return

        self.timing_fallback_reason = azure_decision.fallback_reason
        self.timings = []
        trusted_chunks = [
            chunk for chunk in self.chunks if azure_reports_by_sequence[chunk.sequence].trusted
        ]
        rejected_chunks = [
            chunk for chunk in self.chunks if not azure_reports_by_sequence[chunk.sequence].trusted
        ]
        if not (trusted_chunks and rejected_chunks and not self.relayout_only):
            return

        try:
            hybrid_alignment = await self._align(
                job=self.job,
                chunks=rejected_chunks,
                merged_path=self.merged_path,
                clear_cache=self.clear_cache,
                low_confidence_only=self.low_confidence_only,
                retry_sequences={chunk.sequence for chunk in rejected_chunks},
                progress_callback=self.progress_callback,
            )
        except Exception as exc:
            raise SubtitleGenerationError(
                str(exc),
                diagnostics=self._failure_diagnostics(self.timing_fallback_reason),
            ) from exc
        self.alignment_details = getattr(hybrid_alignment, "details", ())
        self.alignment_runtime = getattr(hybrid_alignment, "runtime", None)
        local_by_sequence = _split_alignment_timings_by_chunk(
            list(hybrid_alignment.timings),
            rejected_chunks,
        )
        local_reports: list[tuple[int, TimingTrustReport]] = []
        selected_reports: list[tuple[int, TimingTrustReport]] = []
        local_candidate_rejected = False
        offset_ms = 0
        for chunk in self.chunks:
            chunk_duration_ms = max(0, int(chunk.duration_ms or 0))
            if chunk in rejected_chunks:
                local_timings = local_by_sequence.get(chunk.sequence, [])
                local_decision, local_report = self.service._offer_timing_candidate(
                    broker=self.broker,
                    provider="local_forced_alignment",
                    scope=f"hybrid-chunk-{chunk.sequence}",
                    source_text=chunk.text,
                    timings=local_timings,
                    audio_duration_ms=chunk_duration_ms,
                    timing_candidates=self.timing_candidates,
                )
                local_reports.append((chunk.sequence, local_report))
                selected_reports.append((chunk.sequence, local_report))
                if local_decision.selected is not None:
                    selected_timings = local_timings
                else:
                    local_candidate_rejected = True
                    selected_timings = []
            else:
                selected_reports.append(
                    (chunk.sequence, azure_reports_by_sequence[chunk.sequence])
                )
                selected_timings = azure_timings_by_sequence[chunk.sequence]
            self.timings.extend(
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
        self.timing_candidates.append(local_trust)
        if not local_trust.trusted or local_candidate_rejected:
            self.timing_fallback_reason = _append_reason(
                self.timing_fallback_reason,
                "hybrid chunk local timing source is untrusted: "
                + "; ".join(local_trust.reasons),
            )
            self.prefer_whole_document_fallback = True
            self.timings = []
        else:
            self.final_timing_trust = aggregate_timing_trust(
                provider="hybrid_azure_local_alignment",
                reports=selected_reports,
            )
            self.source = "hybrid_azure_local_alignment"
            self.message = "Rejected Azure timing chunks were rebuilt with local forced alignment"
            await self._save_candidate(
                self.timings, self.source, self.alignment_details, self.alignment_runtime
            )

    async def _load_saved_candidate_timings(self) -> None:
        from supeiyin.subtitles.service import SubtitleGenerationError

        if self.repair_windows and not self.baseline_timings:
            saved_candidates = await self._ranked_saved_candidates()
            for saved in saved_candidates:
                if "local" in str(saved.get("provider")) and not _compatible_alignment_identity(
                    saved.get("alignment_identity"),
                    await self._current_alignment_identity(),
                ):
                    continue
                try:
                    self.baseline_timings = [RawTiming(**entry) for entry in saved["timings"]]
                except (KeyError, TypeError, ValueError):
                    continue
                if self.baseline_timings:
                    break
        if (
            self.timings
            or self.clear_cache
            or not (self.relayout_only or not self.force_local)
            or self.repair_windows
        ):
            return
        saved_candidates = await self._ranked_saved_candidates()
        for saved in saved_candidates:
            if "local" in str(saved.get("provider")) and not _compatible_alignment_identity(
                saved.get("alignment_identity"),
                await self._current_alignment_identity(),
            ):
                continue
            try:
                reused = [RawTiming(**entry) for entry in saved["timings"]]
                decision, report = self.service._offer_timing_candidate(
                    broker=self.broker,
                    provider=saved["provider"],
                    scope="saved-candidate",
                    source_text=self.source_text,
                    timings=reused,
                    audio_duration_ms=self.audio_duration_ms,
                    timing_candidates=self.timing_candidates,
                )
            except (KeyError, TypeError, ValueError):
                continue
            if saved["provider"] == "imported_azure_word_boundary":
                windows = imported_timing_repair_windows(
                    self.source_text,
                    self.job.language,
                    reused,
                    self.audio_duration_ms,
                    zero_duration_word_runs=(saved.get("provenance") or {}).get(
                        "zero_duration_word_runs", ()
                    ),
                )
                if windows:
                    self.source = saved["provider"]
                    self.final_timing_trust = report
                    diagnostics = self._failure_diagnostics(
                        "imported word timing contains anomalous spans"
                    )
                    diagnostics["imported_timing_repair_windows"] = list(windows)
                    diagnostics["failure_class"] = "mapping_ambiguous"
                    raise SubtitleGenerationError(
                        "imported timing mapping requires bounded audio correction",
                        diagnostics=diagnostics,
                    )
            if decision.selected is not None:
                self.timings = reused
                self.source = saved["provider"]
                self.message = "subtitle layout reused cached timing candidate"
                self.alignment_details = tuple(saved.get("details") or ())
                self.alignment_runtime = {
                    "inference_executed": False,
                    "timing_candidate_reused": True,
                    "candidate_runtime": saved.get("runtime"),
                    "candidate_alignment_identity": saved.get("alignment_identity"),
                }
                self.final_timing_trust = report
                if self.timing_fallback_reason == "Azure word boundary files are unavailable":
                    self.timing_fallback_reason = ""
                break

    async def _run_local_alignment_and_build(self):
        from supeiyin.subtitles.service import SubtitleGenerationError

        used_whole_document_for_local = self.force_local or self.prefer_whole_document_fallback
        try:
            alignment = await self._align(
                job=self.job,
                chunks=self.chunks,
                merged_path=self.merged_path,
                clear_cache=self.clear_cache,
                low_confidence_only=self.low_confidence_only,
                retry_sequences=self.retry_sequences,
                repair_windows=self.repair_windows,
                baseline_timings=self.baseline_timings or None,
                whole_document=used_whole_document_for_local,
                progress_callback=self.progress_callback,
            )
        except Exception as exc:
            raise SubtitleGenerationError(
                str(exc),
                diagnostics=self._failure_diagnostics(self.timing_fallback_reason),
            ) from exc
        self.source = alignment.source
        self.message = alignment.message
        self.alignment_details = getattr(alignment, "details", ())
        self.alignment_runtime = getattr(alignment, "runtime", None)
        final_decision, self.final_timing_trust = self.service._offer_timing_candidate(
            broker=self.broker,
            provider=self.source,
            scope="chunk-local",
            source_text=self.source_text,
            timings=list(alignment.timings),
            audio_duration_ms=self.audio_duration_ms,
            timing_candidates=self.timing_candidates,
        )
        if final_decision.selected is None:
            if used_whole_document_for_local or (
                ((self.job.subtitle_quality or {}).get("recovery_plan") or {}).get(
                    "alignment_profile"
                )
                != "repair"
                and not (self.low_confidence_only or self.retry_sequences)
            ):
                raise SubtitleGenerationError(
                    "local timing source is untrusted: "
                    + "; ".join(self.final_timing_trust.reasons),
                    diagnostics=self._failure_diagnostics(self.timing_fallback_reason),
                )
            if self.low_confidence_only or self.retry_sequences:
                raise SubtitleGenerationError(
                    "scoped local timing source is untrusted; full-document "
                    "alignment was not started automatically: "
                    + "; ".join(self.final_timing_trust.reasons),
                    diagnostics=self._failure_diagnostics(self.timing_fallback_reason),
                )
            self.timing_fallback_reason = _append_reason(
                self.timing_fallback_reason,
                "chunk local timing source is untrusted: "
                + "; ".join(self.final_timing_trust.reasons),
            )
            alignment = await self._align(
                job=self.job,
                chunks=self.chunks,
                merged_path=self.merged_path,
                clear_cache=self.clear_cache,
                low_confidence_only=False,
                retry_sequences=None,
                whole_document=True,
                progress_callback=self.progress_callback,
            )
            used_whole_document_for_local = True
            self.source = alignment.source
            self.message = alignment.message
            self.alignment_details = getattr(alignment, "details", ())
            self.alignment_runtime = getattr(alignment, "runtime", None)
            final_decision, self.final_timing_trust = self.service._offer_timing_candidate(
                broker=self.broker,
                provider=self.source,
                scope="whole-document-local",
                source_text=self.source_text,
                timings=list(alignment.timings),
                audio_duration_ms=self.audio_duration_ms,
                timing_candidates=self.timing_candidates,
            )
            if final_decision.selected is None:
                raise SubtitleGenerationError(
                    "whole-document local timing source is untrusted: "
                    + "; ".join(self.final_timing_trust.reasons),
                    diagnostics=self._failure_diagnostics(self.timing_fallback_reason),
                ) from None
        try:
            return await self.service._build_document(
                provider=self.source,
                source_text=self.source_text,
                language=self.job.language,
                timings=list(alignment.timings),
                audio_duration_ms=self.audio_duration_ms,
            )
        except SubtitleLayoutError as exc:
            raise SubtitleGenerationError(
                str(exc),
                diagnostics=self._failure_diagnostics(self.timing_fallback_reason, exc),
            ) from exc
        except (TimingMappingError, ValueError) as exc:
            raw_mapping = getattr(exc, "diagnostics", None)
            if isinstance(raw_mapping, dict):
                self.mapping_failure_evidence = dict(raw_mapping)
            if used_whole_document_for_local or (
                ((self.job.subtitle_quality or {}).get("recovery_plan") or {}).get(
                    "alignment_profile"
                )
                != "repair"
                and not (self.low_confidence_only or self.retry_sequences)
            ):
                raise SubtitleGenerationError(
                    str(exc),
                    diagnostics=self._failure_diagnostics(self.timing_fallback_reason, exc),
                ) from exc
            if self.low_confidence_only or self.retry_sequences:
                raise SubtitleGenerationError(
                    "scoped subtitle publish gate rejected the recovered timing; "
                    "full-document alignment was not started automatically: "
                    f"{exc}",
                    diagnostics=self._failure_diagnostics(self.timing_fallback_reason),
                ) from exc
            self.timing_fallback_reason = _append_reason(
                self.timing_fallback_reason,
                f"chunk local publish gate rejected: {exc}",
            )
            alignment = await self._align(
                job=self.job,
                chunks=self.chunks,
                merged_path=self.merged_path,
                clear_cache=self.clear_cache,
                low_confidence_only=False,
                retry_sequences=None,
                whole_document=True,
                progress_callback=self.progress_callback,
            )
            self.source = alignment.source
            self.message = alignment.message
            self.alignment_details = getattr(alignment, "details", ())
            self.alignment_runtime = getattr(alignment, "runtime", None)
            final_decision, self.final_timing_trust = self.service._offer_timing_candidate(
                broker=self.broker,
                provider=self.source,
                scope="whole-document-recovery",
                source_text=self.source_text,
                timings=list(alignment.timings),
                audio_duration_ms=self.audio_duration_ms,
                timing_candidates=self.timing_candidates,
            )
            if final_decision.selected is None:
                raise SubtitleGenerationError(
                    "whole-document local timing source is untrusted: "
                    + "; ".join(self.final_timing_trust.reasons),
                    diagnostics=self._failure_diagnostics(self.timing_fallback_reason),
                ) from exc
            try:
                return await self.service._build_document(
                    provider=self.source,
                    source_text=self.source_text,
                    language=self.job.language,
                    timings=list(alignment.timings),
                    audio_duration_ms=self.audio_duration_ms,
                )
            except (TimingMappingError, ValueError) as second_exc:
                raw_mapping = getattr(second_exc, "diagnostics", None)
                if isinstance(raw_mapping, dict):
                    self.mapping_failure_evidence = dict(raw_mapping)
                raise SubtitleGenerationError(
                    str(second_exc),
                    diagnostics=self._failure_diagnostics(
                        self.timing_fallback_reason,
                        second_exc,
                    ),
                ) from second_exc

    async def execute(self) -> SubtitleResult:
        from supeiyin.subtitles.service import SubtitleGenerationError, SubtitleResult

        self.audio_hash = (
            await asyncio.to_thread(file_sha256, self.merged_path)
            if self.merged_path.is_file()
            else None
        )
        self.candidate_store = TimingCandidateStore(
            self.service.internal_root / self.job.id / "timing-candidates",
            {
                "source_sha256": hashlib.sha256(self.source_text.encode("utf-8")).hexdigest(),
                "audio_sha256": self.audio_hash,
                "language": self.job.language,
                "audio_duration_ms": self.audio_duration_ms,
            },
        )
        await self._acquire_azure_or_hybrid_timings()
        await self._load_saved_candidate_timings()

        document = None
        if self.timings:
            try:
                document = await self.service._build_document(
                    provider=self.source,
                    source_text=self.source_text,
                    language=self.job.language,
                    timings=self.timings,
                    audio_duration_ms=self.audio_duration_ms,
                )
            except SubtitleLayoutError as exc:
                raise SubtitleGenerationError(
                    str(exc),
                    diagnostics=self._failure_diagnostics(self.timing_fallback_reason, exc),
                ) from exc
            except (TimingMappingError, ValueError) as exc:
                raw_mapping = getattr(exc, "diagnostics", None)
                if isinstance(raw_mapping, dict):
                    self.mapping_failure_evidence = dict(raw_mapping)
                    if raw_mapping.get("repair_windows"):
                        raise SubtitleGenerationError(
                            str(exc),
                            diagnostics=self._failure_diagnostics(
                                self.timing_fallback_reason, exc
                            ),
                        ) from exc
                self.timing_fallback_reason = _append_reason(
                    self.timing_fallback_reason,
                    f"{self.source or 'primary timing'} publish gate rejected: {exc}",
                )
                document = None
        if document is None and self.relayout_only:
            reason = self.timing_fallback_reason or "no reusable timing source is available"
            raise SubtitleGenerationError(
                "subtitle relayout requires complete trusted timing anchors: " + reason,
                diagnostics=self._failure_diagnostics(reason),
            )
        if document is None:
            document = await self._run_local_alignment_and_build()

        try:
            published = self.service.publisher.publish(
                job=self.job,
                chunks=self.chunks,
                document=document,
                srt_path=self.srt_path,
                source=self.source,
                message=self.message,
                final_timing_trust=self.final_timing_trust,
                timing_candidates=self.timing_candidates,
                timing_fallback_reason=self.timing_fallback_reason,
                alignment_details=self.alignment_details,
                alignment_runtime=self.alignment_runtime,
                timing_provider_attempts=(attempt.as_dict() for attempt in self.broker.attempts),
            )
        except Exception as exc:
            diagnostics = self._failure_diagnostics(self.timing_fallback_reason)
            diagnostics["failure_stage"] = "artifact_publication"
            diagnostics["error_type"] = type(exc).__name__
            raw_diagnostics = getattr(exc, "diagnostics", None)
            if isinstance(raw_diagnostics, dict):
                diagnostics.update(raw_diagnostics)
                diagnostics["alignment_details"] = list(self.alignment_details)
                diagnostics["alignment_runtime"] = self.alignment_runtime
            raise SubtitleGenerationError(str(exc), diagnostics=diagnostics) from exc
        if self.boundary_file_errors:
            published.quality["boundary_file_errors"] = list(self.boundary_file_errors)
        if self.candidate_selection:
            published.quality["candidate_selection"] = list(self.candidate_selection)
        return SubtitleResult(published.srt_path, self.source, published.quality, self.message)
