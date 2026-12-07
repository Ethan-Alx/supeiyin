from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from supeiyin.domain.models import (
    Chunk,
    ChunkStatus,
    InvalidTransition,
    Job,
    JobDesiredState,
    JobStatus,
    SubtitleStatus,
)
from supeiyin.engine.job_output import safe_output_name
from supeiyin.engine.subtitle_import import SubtitleImportMixin
from supeiyin.engine.preparer import write_source_document_snapshot
from supeiyin.engine.scheduler import JobCancelled, JobControl
from supeiyin.media.atomic import atomic_replace
from supeiyin.media.audio import AudioValidationError
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.subtitles.bundle_import import load_materialized_timings, materialize_bundle_entry
from supeiyin.subtitles.failure import (
    apply_subtitle_failure_diagnostics,
    diagnostics_for_subtitle_error,
)
from supeiyin.subtitles.pipeline import SubtitlePipeline
from supeiyin.subtitles.recovery import (
    SubtitleRecoveryPlan,
    assert_plan_is_new,
    build_recovery_plan,
    classify_subtitle_failure,
    derive_repair_windows,
)
from supeiyin.subtitles.timing_store import TimingCandidateStore
from supeiyin.text.ingest import SnapshotResult, read_document, snapshot_document
from supeiyin.text.language_service import default_language_service
from supeiyin.text.source_document import SourceDocument


def _jm_module():
    from supeiyin.engine import job_manager

    return job_manager


@dataclass(frozen=True)
class _PreparedSubtitleRebuild:
    revision: int
    plan: SubtitleRecoveryPlan
    existing_srt_sha256: str | None


class SubtitleWorkflowMixin(SubtitleImportMixin):
    async def rebuild_subtitles_async(self, job_id: str, **options: bool) -> Job:
        """Prepare expensive immutable evidence off-loop; accept work on-loop."""
        if not self._accepting:
            raise InvalidTransition("job manager is stopping")
        if self._owner_loop is not None and asyncio.get_running_loop() is not self._owner_loop:
            if self._owner_loop.is_closed():
                raise InvalidTransition("job manager event loop is unavailable")
            accepted = asyncio.run_coroutine_threadsafe(
                self.rebuild_subtitles_async(job_id, **options),
                self._owner_loop,
            )
            return await asyncio.wrap_future(accepted)
        existing = self._subtitle_tasks.get(job_id)
        if existing is not None and not existing.done():
            return self.repository.get_job(job_id)
        prepared = await _jm_module()._RECOVERY_IO.run(self._prepare_subtitle_rebuild, job_id, **options)
        if not self._accepting:
            raise InvalidTransition("job manager is stopping")
        return self.rebuild_subtitles(job_id, _prepared=prepared, **options)

    def _prepare_subtitle_rebuild(self, job_id: str, **options: bool) -> _PreparedSubtitleRebuild:
        job = self.repository.get_job(job_id)
        if job.merged_path is None or not job.merged_path.is_file():
            raise InvalidTransition("cannot rebuild subtitles without merged audio")
        paths = {job.merged_path}
        if job.input_snapshot_path:
            paths.add(job.input_snapshot_path)
        if job.srt_path and job.srt_path.is_file():
            paths.add(job.srt_path)
        paths.update(
            candidate.artifact_path
            for candidate in self.repository.list_timing_candidates(job.id)
            if candidate.artifact_path and candidate.artifact_path.is_file()
        )

        def file_states():
            return {
                path: (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                for path in paths
                for stat in [path.stat()]
            }

        before = file_states()
        repair_windows = (
            self._subtitle_repair_windows(job)
            if (
                options.get("low_confidence_only")
                or classify_subtitle_failure(job) == "mapping_ambiguous"
            )
            else ()
        )
        timing_identity, runtime_identity = self._subtitle_recovery_identities(job)
        plan = build_recovery_plan(
            job,
            force_local=options.get("force_local", False),
            clear_cache=options.get("clear_cache", False),
            low_confidence_only=options.get("low_confidence_only", False) or bool(repair_windows),
            relayout_only=options.get("relayout_only", False),
            repair_windows=repair_windows,
            timing_identity=timing_identity,
            runtime_identity=runtime_identity,
        )
        srt_hash = self._path_sha256(job.srt_path) if job.srt_path in paths else None
        if file_states() != before:
            raise InvalidTransition(
                "recovery input changed during validation; retry with stable files"
            )
        return _PreparedSubtitleRebuild(job.revision, plan, srt_hash)

    def rebuild_subtitles(
        self,
        job_id: str,
        *,
        force_local: bool = False,
        clear_cache: bool = False,
        low_confidence_only: bool = False,
        relayout_only: bool = False,
        _prepared: _PreparedSubtitleRebuild | None = None,
    ) -> Job:
        existing = self._subtitle_tasks.get(job_id)
        if existing is not None and not existing.done():
            return self.repository.get_job(job_id)
        job = self.repository.get_job(job_id)
        if _prepared is not None and job.revision != _prepared.revision:
            raise InvalidTransition(
                "job changed while preparing subtitle recovery; refresh and retry"
            )
        if job.merged_path is None or not job.merged_path.exists():
            raise InvalidTransition("cannot rebuild subtitles without merged audio")
        previous_quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
        automatic_windowed_repair = classify_subtitle_failure(job) == "mapping_ambiguous"
        repair_windows = (
            self._subtitle_repair_windows(job)
            if _prepared is None and (low_confidence_only or automatic_windowed_repair)
            else ()
        )
        effective_low_confidence_only = low_confidence_only or bool(repair_windows)
        timing_identity, runtime_identity = (
            self._subtitle_recovery_identities(job) if _prepared is None else ("", "")
        )
        if job.error_code == "ARTIFACT_DESTINATION_LOCKED" or (
            previous_quality.get("failure_class") == "publication_locked"
        ):
            recovery = ArtifactPublisher(self.repository).recover_pending(job_id=job.id)
            if int(recovery["completed"]) > 0:
                return self._complete_recovered_publications(job.id)
            if int(recovery["destination_locked"]) > 0:
                return self.repository.get_job(job.id)
        plan = (
            _prepared.plan
            if _prepared is not None
            else build_recovery_plan(
                job,
                force_local=force_local,
                clear_cache=clear_cache,
                low_confidence_only=effective_low_confidence_only,
                relayout_only=relayout_only,
                repair_windows=repair_windows,
                timing_identity=timing_identity,
                runtime_identity=runtime_identity,
            )
        )
        if not plan.executable:
            if plan.required_action == "repair_runtime":
                raise InvalidTransition(
                    "字幕运行环境不可用；请先执行应用内运行环境修复或 CPU 回退，"
                    "修复成功后再重新本地对齐。"
                )
            if plan.required_action == "replace_source_or_audio":
                raise InvalidTransition(
                    "检测到文稿与音频不一致；请更正文稿或音频后新建仅匹配字幕任务，"
                    "不会重复执行相同输入的对齐。"
                )
            if plan.required_action == "refresh_timing_evidence":
                raise InvalidTransition(
                    "当前诊断缺少对应的原文和音频范围，无法安全执行局部修复。"
                    "需要新的时间证据；也可以明确选择完整对齐。"
                )
            raise InvalidTransition("当前字幕失败没有可安全执行的自动恢复计划。")
        previous_recovery = self._previous_subtitle_recovery(job.id, plan.fingerprint)
        retry_block = self._subtitle_retry_block(job, plan, previous_recovery)
        if retry_block:
            raise InvalidTransition(retry_block)
        self.repository.record_subtitle_recovery_plan(
            job_id=job.id,
            fingerprint=plan.fingerprint,
            failure_class=plan.failure_class,
            changed_dimensions=plan.changed_dimensions,
            plan=plan.as_dict(),
            status="running",
        )
        self._begin_subtitle_recovery_report(job, previous_quality, plan=plan, prepared=_prepared)
        resuming_unfinished = previous_recovery is not None and previous_recovery.get(
            "outcome"
        ) in {
            "cancelled",
            "interrupted",
            "pending",
            "running",
        }
        recovery_execution_id = (
            previous_quality.get("recovery_execution_id") if resuming_unfinished else None
        ) or uuid.uuid4().hex
        job.subtitle_requested = True
        job.desired_state = JobDesiredState.RUN
        job.subtitle_status = SubtitleStatus.GENERATING
        job.subtitle_pipeline_version = SubtitlePipeline.version
        job.subtitle_quality = {
            **{
                key: previous_quality[key]
                for key in (
                    "large_gap_examples",
                    "mapping_failure",
                    "largest_interpolated_run",
                    "timing_rejected_candidates",
                    "timing_bundle",
                    "imported_timing_repair_windows",
                )
                if key in previous_quality
            },
            "subtitle_renderer": "fast_reliable",
            "quality_level": "pending",
            "recovery_plan": plan.as_dict(),
            "recovery_execution_id": recovery_execution_id,
            "alignment_progress": {
                "stage": "queued",
                "event": "queued",
                "message": "subtitle alignment queued",
                "updated_at": datetime.now(UTC).isoformat(),
            },
        }
        job.error_code = None
        job.error_message = None
        self.repository.save_job(job)
        task = _jm_module().asyncio.create_task(
            self._run_subtitles(
                job_id,
                force_local=plan.force_local,
                clear_cache=clear_cache,
                low_confidence_only=plan.low_confidence_only,
                relayout_only=plan.relayout_only,
            ),
            name=f"supeiyin-subtitles-{job_id}",
        )
        self._subtitle_tasks[job_id] = task
        task.add_done_callback(
            lambda completed, current_job_id=job_id: self._release_subtitle_task(
                current_job_id,
                completed,
            )
        )
        return job

    def _previous_subtitle_recovery(self, job_id: str, fingerprint: str):
        previous = None
        recovery_path = self.jobs_root / job_id / "subtitle_recovery.json"
        try:
            payload = json.loads(recovery_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                previous = payload
        except (OSError, json.JSONDecodeError):
            pass
        persisted = self.repository.get_subtitle_recovery_plan(job_id, fingerprint)
        if persisted is not None:
            previous = {
                "plan_fingerprint": persisted["fingerprint"],
                "outcome": persisted.get("outcome") or persisted.get("status") or "pending",
            }
        return previous

    @staticmethod
    def _subtitle_retry_block(job: Job, plan, previous) -> str | None:
        try:
            assert_plan_is_new(plan, previous)
        except ValueError:
            quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
            scoped = quality.get("scoped_repair")
            action = scoped.get("required_action") if isinstance(scoped, dict) else None
            message = "相同条件的字幕修复已失败，已停止重复执行。"
            if isinstance(action, str) and action.strip():
                return message + action.strip()
            return message + "请查看上次错误并核对对应音频和原稿；仅凭对齐失败不能确定文稿错误。"
        return None

    async def preview_subtitle_recovery_async(
        self, job_id: str, **options: bool
    ) -> dict[str, object]:
        return await _jm_module()._RECOVERY_IO.run(self.preview_subtitle_recovery, job_id, **options)

    def preview_subtitle_recovery(
        self,
        job_id: str,
        *,
        force_local: bool = False,
        clear_cache: bool = False,
        low_confidence_only: bool = False,
        relayout_only: bool = False,
    ) -> dict[str, object]:
        job = self.repository.get_job(job_id)
        if job.merged_path is None or not job.merged_path.exists():
            raise InvalidTransition("cannot rebuild subtitles without merged audio")
        automatic_windowed_repair = classify_subtitle_failure(job) == "mapping_ambiguous"
        repair_windows = (
            self._subtitle_repair_windows(job)
            if low_confidence_only or automatic_windowed_repair
            else ()
        )
        effective_low_confidence_only = low_confidence_only or bool(repair_windows)
        timing_identity, runtime_identity = self._subtitle_recovery_identities(job)
        plan = build_recovery_plan(
            job,
            force_local=force_local,
            clear_cache=clear_cache,
            low_confidence_only=effective_low_confidence_only,
            relayout_only=relayout_only,
            repair_windows=repair_windows,
            timing_identity=timing_identity,
            runtime_identity=runtime_identity,
        )
        quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
        sequences = sorted(
            {
                int(item.get("chunk_sequence", 0) or 0)
                for item in quality.get("large_gap_examples", [])
                if isinstance(item, dict) and int(item.get("chunk_sequence", 0) or 0) > 0
            }
            | {
                int(item.get("sequence", 0) or 0)
                for item in plan.repair_windows
                if int(item.get("sequence", 0) or 0) > 0
            }
        )
        if plan.required_action == "repair_runtime":
            scope = "必须先修复字幕运行环境；不会重复执行相同对齐"
        elif plan.required_action == "replace_source_or_audio":
            scope = "必须更正文稿或音频；不会重复执行相同对齐"
        elif plan.failure_class == "publication_locked":
            scope = "仅重新发布已验证字幕文件，不重新对齐"
        elif plan.relayout_only:
            scope = "复用可信 timing，仅重做断句与排版"
        elif plan.low_confidence_only and sequences:
            scope = "仅重做异常分段：" + "、".join(f"#{value}" for value in sequences)
        elif plan.low_confidence_only:
            scope = "未记录可定位异常窗口；不会自动扩大为全文对齐"
        elif plan.force_local:
            scope = "重新执行本地 timing 对齐"
        else:
            scope = "复用现有可信证据，从首次失败阶段继续"
        retry_block = self._subtitle_retry_block(
            job, plan, self._previous_subtitle_recovery(job.id, plan.fingerprint),
        ) if plan.executable else None
        return {
            **plan.as_dict(),
            "executable": plan.executable and not bool(retry_block),
            "estimated_scope": retry_block or scope,
            "retry_sequences": sequences,
        }

    def _subtitle_repair_windows(self, job: Job) -> tuple[dict[str, int], ...]:
        quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
        chunks = self.repository.list_chunks(job.id)
        audio_duration_ms = sum(max(0, int(chunk.duration_ms or 0)) for chunk in chunks)
        if audio_duration_ms <= 0:
            examples = quality.get("large_gap_examples", [])
            audio_duration_ms = max(
                (
                    int(item.get("context_end_ms") or item.get("end_ms") or 0)
                    for item in examples
                    if isinstance(item, dict)
                ),
                default=0,
            )
        return derive_repair_windows(
            quality,
            audio_duration_ms=audio_duration_ms,
            source_length=max(0, int(job.input_characters or 0)),
        )

    def _subtitle_recovery_identities(self, job: Job) -> tuple[str, str]:
        quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
        persisted_candidates: list[dict[str, object]] = []
        for candidate in self.repository.list_timing_candidates(job.id):
            artifact_sha256 = ""
            if candidate.artifact_path and candidate.artifact_path.is_file():
                try:
                    artifact_sha256 = self._path_sha256(candidate.artifact_path)
                except OSError:
                    artifact_sha256 = "unreadable"
            persisted_candidates.append(
                {
                    "id": candidate.id,
                    "provider": candidate.provider,
                    "scope": candidate.scope,
                    "confidence": candidate.confidence,
                    "anchor_count": candidate.anchor_count,
                    "rejected_reason": candidate.rejected_reason,
                    "artifact_sha256": artifact_sha256,
                }
            )
        timing_payload = {
            "source": job.subtitle_source or "",
            "timing_source": job.subtitle_timing_source or "",
            "trust": quality.get("timing_trust"),
            "candidates": quality.get("timing_candidates"),
            "persisted_candidates": persisted_candidates,
        }
        runtime_payload = quality.get("alignment_runtime") or quality.get("runtime") or {}
        timing_identity = hashlib.sha256(
            json.dumps(timing_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        runtime_identity = hashlib.sha256(
            json.dumps(runtime_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        return timing_identity, runtime_identity

    async def _schedule_subtitles(self, job_id: str) -> None:
        existing = self._subtitle_tasks.get(job_id)
        if existing is not None and not existing.done():
            return
        job = await self.database_executor.run(self.repository.get_job, job_id)
        if job.merged_path is None or not job.merged_path.exists():
            return
        if not job.subtitle_requested or job.subtitle_status == SubtitleStatus.COMPLETED:
            return
        job.subtitle_status = SubtitleStatus.GENERATING
        job.subtitle_pipeline_version = SubtitlePipeline.version
        quality = dict(job.subtitle_quality or {})
        quality.update(
            {
                "subtitle_renderer": "fast_reliable",
                "quality_level": "pending",
                "alignment_progress": {
                    "stage": "queued",
                    "event": "queued",
                    "message": "subtitle alignment queued",
                    "updated_at": datetime.now(UTC).isoformat(),
                },
            }
        )
        job.subtitle_quality = quality
        await self.database_executor.run(self.repository.save_job, job)
        task = _jm_module().asyncio.create_task(
            self._run_subtitles(job_id),
            name=f"supeiyin-subtitles-{job_id}",
        )
        self._subtitle_tasks[job_id] = task
        task.add_done_callback(
            lambda completed, current_job_id=job_id: self._release_subtitle_task(
                current_job_id,
                completed,
            )
        )

    async def _run_subtitles(
        self,
        job_id: str,
        *,
        force_local: bool | None = None,
        clear_cache: bool | None = None,
        low_confidence_only: bool | None = None,
        relayout_only: bool | None = None,
    ) -> Job:
        operation_started = time.monotonic()
        subtitle_attempt_id: str | None = None
        try:
            # The first database wait is cancellable too. Keep it inside the
            # handler so early cancellation persists the same recovery state.
            job = await self.database_executor.run(self.repository.get_job, job_id)
            if job.merged_path is None:
                raise RuntimeError(f"Job {job_id} has no merged audio artifact for subtitles")
            recovery_plan = (
                job.subtitle_quality.get("recovery_plan")
                if isinstance(job.subtitle_quality, dict)
                else None
            )
            if not isinstance(recovery_plan, dict):
                recovery_plan = {}
            imported_bundle = (job.subtitle_quality or {}).get("timing_bundle")
            # None means continuation: replay the persisted intent instead of
            # replacing it with call-site defaults after a process restart.
            if force_local is None:
                force_local = bool(
                    recovery_plan.get(
                        "force_local", job.account_id == "local-subtitle" and not imported_bundle,
                    )
                )
            if clear_cache is None:
                clear_cache = bool(recovery_plan.get("clear_cache", False))
            if low_confidence_only is None:
                low_confidence_only = bool(recovery_plan.get("low_confidence_only", False))
            if relayout_only is None:
                relayout_only = bool(recovery_plan.get("relayout_only", bool(imported_bundle)))
            if clear_cache and not (job.subtitle_quality or {}).get("recovery_execution_id"):
                # Old in-flight plans receive an execution identity before any
                # destructive stage. It survives restart independently of attempt ID.
                job.subtitle_quality = {
                    **(job.subtitle_quality or {}),
                    "recovery_execution_id": uuid.uuid4().hex,
                }
                await self.database_executor.run(self.repository.save_job, job)
            provider = (
                "local_forced_alignment"
                if force_local
                else str(job.subtitle_timing_source or job.subtitle_source or "timing_broker")
            )
            audio_hash = await asyncio.to_thread(self._path_sha256, job.merged_path)
            attempt = await self.database_executor.run(
                self.repository.begin_subtitle_attempt,
                job_id=job.id,
                source_hash=str(job.input_sha256 or ""),
                audio_hash=audio_hash,
                pipeline_version=SubtitlePipeline.version,
                provider=provider,
                timing_hash=str(recovery_plan.get("timing_hash") or "") or None,
                target_scope=("low_confidence_windows" if low_confidence_only else "job"),
                mapping_strategy=str(
                    recovery_plan.get("mapping_strategy")
                    or ("reuse_timing" if relayout_only else "chunk_window_mapping_v2")
                ),
                layout_strategy=str(
                    recovery_plan.get("layout_strategy") or "language_aware_layout_v2"
                ),
                plan_fingerprint=str(recovery_plan.get("fingerprint") or "") or None,
            )
            subtitle_attempt_id = str(attempt["id"])
            safe_name = safe_output_name(job.display_name)
            srt_path = job.output_dir / f"{safe_name}.srt"
            chunks = await self.database_executor.run(self.repository.list_chunks, job_id)
            word_paths = {}
            for chunk in chunks:
                word_path = self.jobs_root / job.id / "chunks" / f"{chunk.sequence:04d}.word.json"
                if word_path.is_file():
                    word_paths[chunk.sequence] = word_path
            retry_sequences: set[int] = set()
            repair_windows = tuple(
                dict(item)
                for item in recovery_plan.get("repair_windows", [])
                if isinstance(item, dict)
            )
            if low_confidence_only and isinstance(job.subtitle_quality, dict):
                for item in job.subtitle_quality.get("large_gap_examples", []):
                    if not isinstance(item, dict):
                        continue
                    sequence = int(item.get("chunk_sequence", 0) or 0)
                    if sequence > 0:
                        retry_sequences.add(sequence)
            last_progress_save = 0.0

            def on_alignment_progress(event: dict[str, object]) -> None:
                nonlocal last_progress_save
                now = time.monotonic()
                if event.get("event") == "heartbeat" and now - last_progress_save < 2.0:
                    return
                last_progress_save = now
                current = self.repository.get_job(job_id)
                if current.desired_state == JobDesiredState.CANCEL_AFTER_CURRENT:
                    return
                quality = dict(current.subtitle_quality or {})
                quality["subtitle_renderer"] = "fast_reliable"
                quality["quality_level"] = quality.get("quality_level") or "pending"
                quality["alignment_progress"] = {
                    **event,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
                current.subtitle_quality = quality
                current.subtitle_status = SubtitleStatus.GENERATING
                self.repository.save_job(current)

            result = await self.subtitle_service.generate(
                job=job,
                chunks=chunks,
                merged_path=job.merged_path,
                srt_path=srt_path,
                azure_word_paths=word_paths,
                force_local=force_local,
                clear_cache=clear_cache,
                low_confidence_only=low_confidence_only,
                retry_sequences=retry_sequences,
                repair_windows=repair_windows,
                relayout_only=relayout_only,
                progress_callback=on_alignment_progress,
            )
            current = self.repository.get_job(job_id)
            self._record_timing_candidates(current, result.quality)
            current.srt_path = result.srt_path
            current.subtitle_source = result.source
            current.subtitle_status = SubtitleStatus.COMPLETED
            current.subtitle_pipeline_version = SubtitlePipeline.version
            current.subtitle_timing_source = result.source
            current.subtitle_quality = {
                **result.quality, **({"timing_bundle": imported_bundle} if imported_bundle else {}),
            }
            current.error_code = None
            current.error_message = None
            current.zip_path = None
            if current.merged_path:
                current.status = JobStatus.COMPLETED
            self.repository.save_job(current)
            await self.database_executor.run(
                self.repository.finish_subtitle_attempt,
                subtitle_attempt_id,
                outcome="completed",
            )
            self._finish_subtitle_recovery_report(
                current,
                outcome="completed",
                validation=result.quality,
            )
            return current
        except asyncio.CancelledError:
            cancelled = self.repository.get_job(job_id)
            user_cancelled = cancelled.desired_state == JobDesiredState.CANCEL_AFTER_CURRENT
            resuming = not user_cancelled and self._lifecycle == "stopping"
            outcome = "cancelled" if user_cancelled else "interrupted"
            cancelled.error_code = (
                "SUBTITLE_CANCELLED" if user_cancelled else "SUBTITLE_INTERRUPTED"
            )
            cancelled.error_message = (
                "Subtitle generation was cancelled by the user." if user_cancelled else
                "本地服务已停止，字幕处理已中断；下次启动将继续。" if resuming else
                "字幕处理意外中断；已保留音频和恢复记录，请点击修复字幕继续。"
            )
            cancelled.subtitle_status = (
                SubtitleStatus.PENDING if resuming else SubtitleStatus.NEEDS_REPAIR
            )
            cancelled.subtitle_pipeline_version = SubtitlePipeline.version
            cancelled.subtitle_timing_source = None
            quality = dict(cancelled.subtitle_quality or {})
            quality["quality_level"] = outcome
            quality["message"] = cancelled.error_message
            progress = dict(quality.get("alignment_progress") or {})
            quality["subtitle_execution"] = {
                **(progress.get("subtitle_execution") or quality.get("subtitle_execution") or {}),
                "elapsed_seconds": round(time.monotonic() - operation_started, 3),
            }
            quality["alignment_progress"] = {
                **progress, "stage": outcome, "event": outcome,
                "message": cancelled.error_message, "updated_at": datetime.now(UTC).isoformat(),
            }
            cancelled.subtitle_quality = quality
            if not cancelled.merged_path:
                if cancelled.status != JobStatus.CANCELLING:
                    try:
                        cancelled.transition(JobStatus.CANCELLING)
                    except InvalidTransition:
                        cancelled.status = JobStatus.CANCELLING
                try:
                    cancelled.transition(JobStatus.CANCELLED)
                except InvalidTransition:
                    cancelled.status = JobStatus.CANCELLED
            self.repository.save_job(cancelled, command_state={
                "queue_reason": "service_stopping" if resuming else outcome,
                "current_stage": outcome,
                "waiting_gate": None,
            })
            if subtitle_attempt_id is not None:
                await self.database_executor.run(
                    self.repository.finish_subtitle_attempt,
                    subtitle_attempt_id,
                    outcome=outcome,
                    failure_class=outcome,
                    error_code=cancelled.error_code,
                    evidence={"message": cancelled.error_message},
                )
            self._finish_subtitle_recovery_report(
                cancelled,
                outcome=outcome,
                validation=quality,
            )
            return cancelled
        except Exception as exc:
            failed = self.repository.get_job(job_id)
            publications = self.repository.list_artifact_publications(job_id)
            publication_locked = any(
                item.get("artifact_kind") == "subtitle"
                and item.get("state") == "destination_locked"
                for item in publications
            )
            failed.error_code = (
                "ARTIFACT_DESTINATION_LOCKED" if publication_locked else "SUBTITLE_ALIGN_FAILED"
            )
            failed.error_message = (
                f"{type(exc).__name__}: {exc}. 已保留验证通过的字幕临时文件；"
                "关闭占用程序后只需重试发布，无需重新对齐。"
                if publication_locked
                else f"{type(exc).__name__}: {exc}"
            )[:500]
            failed.subtitle_status = SubtitleStatus.NEEDS_REPAIR
            failed.subtitle_pipeline_version = SubtitlePipeline.version
            interrupted_intent = dict(failed.subtitle_quality or {})
            apply_subtitle_failure_diagnostics(
                failed,
                diagnostics_for_subtitle_error(self.subtitle_service, exc),
            )
            failed.subtitle_quality = dict(failed.subtitle_quality or {})
            execution = dict(failed.subtitle_quality.get("subtitle_execution") or {})
            execution.setdefault("elapsed_seconds", round(time.monotonic() - operation_started, 3))
            failed.subtitle_quality["subtitle_execution"] = execution
            repair_state = (failed.subtitle_quality or {}).get("scoped_repair")
            storage_interrupted = (
                isinstance(repair_state, dict)
                and repair_state.get("failure_class") == "storage_unavailable"
                and repair_state.get("resumable") is True
            )
            if storage_interrupted:
                failed.error_code = "SUBTITLE_STORAGE_UNAVAILABLE"
                failed.error_message = (
                    "字幕修复存储暂不可用；请检查磁盘空间和目录权限，恢复后重试原计划。"
                    "已完成音频和字幕仍保留。" + str(failed.error_message or "")
                )[:500]
                failed.subtitle_quality = {
                    **{key: interrupted_intent[key] for key in (
                        "large_gap_examples", "recovery_plan", "recovery_execution_id",
                    ) if key in interrupted_intent},
                    **(failed.subtitle_quality or {}),
                    "failure_class": "storage_unavailable",
                    "recovery_action": "retry_after_storage_available",
                }
            if publication_locked:
                quality = dict(failed.subtitle_quality or {})
                quality.update(
                    {
                        "quality_level": "needs_repair",
                        "failure_class": "publication_locked",
                        "failure_stage": "artifact_publication",
                        "recovery_action": "retry_publication",
                    }
                )
                failed.subtitle_quality = quality
            self._record_timing_candidates(failed, failed.subtitle_quality)
            failed.status = JobStatus.COMPLETED if failed.merged_path else JobStatus.FAILED
            self.repository.save_job(failed)
            if subtitle_attempt_id is not None:
                await self.database_executor.run(
                    self.repository.finish_subtitle_attempt,
                    subtitle_attempt_id,
                    outcome="interrupted" if storage_interrupted else "failed",
                    failure_class=classify_subtitle_failure(failed),
                    error_code=failed.error_code,
                    evidence={
                        "message": failed.error_message,
                        "failure_stage": (failed.subtitle_quality or {}).get("failure_stage"),
                        "first_failure": (failed.subtitle_quality or {}).get("first_failure"),
                        "timing_rejected_candidates": (failed.subtitle_quality or {}).get(
                            "timing_rejected_candidates"
                        ),
                    },
                )
            self._finish_subtitle_recovery_report(
                failed,
                outcome="interrupted" if storage_interrupted else "failed",
                validation=failed.subtitle_quality or {},
            )
            return failed
