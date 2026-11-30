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
from typing import Protocol

from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.domain.models import (
    Chunk,
    ChunkStatus,
    InvalidTransition,
    Job,
    JobDesiredState,
    JobStatus,
    SubtitleStatus,
    TtsMode,
)
from supeiyin.engine.coordinator import CoordinatedRepository, JobCoordinator
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.engine.preparer import write_source_document_snapshot
from supeiyin.engine.scheduler import JobCancelled, JobControl
from supeiyin.media.atomic import atomic_replace
from supeiyin.media.audio import AudioValidationError, validate_audio
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.executor import DatabaseExecutor, shared_database_executor
from supeiyin.persistence.repository import Repository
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
from supeiyin.subtitles.service import SubtitleService
from supeiyin.subtitles.timing_store import TimingCandidateStore
from supeiyin.text.ingest import SnapshotResult, read_document, snapshot_document
from supeiyin.text.language_service import default_language_service
from supeiyin.text.source_document import SourceDocument

_RECOVERY_IO = DatabaseExecutor(max_workers=2, max_queue=8)


@dataclass(frozen=True)
class _PreparedSubtitleRebuild:
    revision: int
    plan: SubtitleRecoveryPlan
    existing_srt_sha256: str | None


class JobRunner(Protocol):
    async def run(self, job_id: str, control: JobControl) -> Job: ...


class JobManager:
    def __init__(
        self,
        repository: Repository,
        *,
        rest_runner: JobRunner,
        batch_runner: JobRunner,
        subtitle_service: SubtitleService | None = None,
        jobs_root: Path | None = None,
        coordinator: JobCoordinator | None = None,
        database_executor: DatabaseExecutor | None = None,
    ) -> None:
        self.coordinator = coordinator or JobCoordinator(repository)
        self.repository = CoordinatedRepository(repository, self.coordinator)
        self.database_executor = database_executor or shared_database_executor()
        self.rest_runner = rest_runner
        self.batch_runner = batch_runner
        self.jobs_root = (
            Path(jobs_root) if jobs_root is not None else repository.database_path.parent / "jobs"
        )
        self.subtitle_service = subtitle_service or SubtitleService(
            alignment_runner=LocalAlignmentRunner(),
            internal_root=self.jobs_root,
            artifact_publisher=ArtifactPublisher(repository),
        )
        self._tasks: dict[str, asyncio.Task[Job]] = {}
        self._subtitle_tasks: dict[str, asyncio.Task[Job]] = {}
        self._controls: dict[str, JobControl] = {}
        self._pause_tasks: dict[str, asyncio.Task[None]] = {}
        self._recovery_task: asyncio.Task[None] | None = None
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._lifecycle = "starting"
        self._accepting = True
        self._recovery_total = 0
        self._recovery_processed = 0
        self._recovery_error: str | None = None

    def start(self) -> None:
        self._owner_loop = asyncio.get_running_loop()
        self._accepting = True
        if self._recovery_task is not None and not self._recovery_task.done():
            return
        self._lifecycle = "recovering"
        self._recovery_error = None
        self._recovery_task = asyncio.create_task(
            self._recover_in_background(),
            name="supeiyin-job-recovery",
        )

    async def _recover_in_background(self) -> None:
        try:
            publication_report = await self.database_executor.run(
                ArtifactPublisher(self.repository).recover_pending
            )
            completed_publication_jobs = publication_report.get(
                "completed_job_ids",
                [],
            )
            if isinstance(completed_publication_jobs, list):
                for job_id in completed_publication_jobs:
                    await self.database_executor.run(
                        self._complete_recovered_publications,
                        str(job_id),
                    )
            await self.database_executor.run(self.repository.recover_after_process_start)
            self._recovery_processed = 0
            cursor: tuple[str, str] | None = None
            first_page = True
            queued_job_ids: list[str] = []
            subtitle_job_ids: list[tuple[str, bool]] = []
            while True:
                page = await self.database_executor.run(
                    self.repository.list_recovery_jobs_page,
                    page_size=100,
                    cursor=cursor,
                )
                if first_page:
                    self._recovery_total = int(page["total"])
                    first_page = False
                jobs = page["items"]
                if not jobs:
                    break
                for job in jobs:
                    if job.status == JobStatus.QUEUED:
                        queued_job_ids.append(job.id)
                    elif (
                        job.status == JobStatus.COMPLETED
                        and job.merged_path is not None
                        and job.subtitle_requested
                        and job.subtitle_status
                        in {
                            SubtitleStatus.PENDING,
                            SubtitleStatus.GENERATING,
                        }
                    ):
                        subtitle_job_ids.append((job.id, job.account_id == "local-subtitle"))
                    self._recovery_processed += 1
                    if self._recovery_processed % 25 == 0:
                        await asyncio.sleep(0)
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            # Do not let newly started jobs saturate the database executor while
            # recovery is still keyset-paging.  Register every resumable task
            # first so callers can reliably wait for it, then let the event loop
            # run the queued work.
            for job_id in queued_job_ids:
                self.submit(job_id)
            for job_id, is_subtitle_import in subtitle_job_ids:
                if is_subtitle_import:
                    self.prepare_subtitle_import(job_id)
                else:
                    await self._schedule_subtitles(job_id)
            self._lifecycle = "ready"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._recovery_error = f"{type(exc).__name__}: {exc}"[:300]
            self._lifecycle = "degraded"

    def lifecycle_snapshot(self) -> dict[str, object]:
        return {
            "state": self._lifecycle,
            "recovery_total": self._recovery_total,
            "recovery_processed": self._recovery_processed,
            "recovery_error": self._recovery_error,
            "database_executor": self.database_executor.snapshot(),
        }

    def activity_snapshot(self) -> dict[str, int]:
        """Return bounded, non-sensitive scheduler state for health diagnostics."""
        return {
            "active_jobs": sum(not task.done() for task in self._tasks.values()),
            "active_subtitles": sum(not task.done() for task in self._subtitle_tasks.values()),
            "active_pauses": sum(not task.done() for task in self._pause_tasks.values()),
            "retained_job_tasks": len(self._tasks),
            "retained_subtitle_tasks": len(self._subtitle_tasks),
            "retained_pause_tasks": len(self._pause_tasks),
            "retained_controls": len(self._controls),
        }

    def submit(self, job_id: str) -> None:
        if not self._accepting:
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if self._owner_loop is not None and current_loop is not self._owner_loop:
            self._owner_loop.call_soon_threadsafe(self.submit, job_id)
            return
        existing = self._tasks.get(job_id)
        if existing is not None and not existing.done():
            return
        control = self._controls.setdefault(job_id, JobControl())
        task = asyncio.create_task(
            self._run(job_id, control),
            name=f"supeiyin-job-{job_id}",
        )
        self._tasks[job_id] = task
        task.add_done_callback(
            lambda completed, current_job_id=job_id: self._release_job_task(
                current_job_id,
                completed,
            )
        )

    def prepare_subtitle_import(self, job_id: str) -> None:
        """Prepare an imported audio/source pair after durable API acceptance.

        The work is deliberately scheduled after the job and command have been
        committed.  The preparation routine is idempotent so startup recovery
        can safely resume a task that stopped between any two persistence steps.
        """
        if not self._accepting:
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if self._owner_loop is not None and current_loop is not self._owner_loop:
            # Named-pipe fallback requests execute the ASGI endpoint on a
            # short-lived event loop.  Never attach durable subtitle work to
            # that loop: asyncio.run() would cancel it as soon as the response
            # is returned.  Schedule it on the manager's lifecycle loop just
            # like normal synthesis submissions.
            self._owner_loop.call_soon_threadsafe(self.prepare_subtitle_import, job_id)
            return
        existing = self._subtitle_tasks.get(job_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._prepare_subtitle_import_and_run(job_id),
            name=f"supeiyin-subtitle-import-{job_id}",
        )
        self._subtitle_tasks[job_id] = task
        task.add_done_callback(
            lambda completed, current_job_id=job_id: self._release_subtitle_task(
                current_job_id,
                completed,
            )
        )

    async def _prepare_subtitle_import_and_run(self, job_id: str) -> Job:
        try:
            await asyncio.to_thread(self._prepare_subtitle_import, job_id)
            job = await self.database_executor.run(self.repository.get_job, job_id)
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
            return await self._run_subtitles(job_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed = await self.database_executor.run(self.repository.get_job, job_id)
            failed.status = JobStatus.COMPLETED if failed.merged_path else JobStatus.FAILED
            failed.subtitle_status = SubtitleStatus.NEEDS_REPAIR
            failed.subtitle_pipeline_version = SubtitlePipeline.version
            failed.error_code = "SUBTITLE_IMPORT_PREFLIGHT_FAILED"
            failed.error_message = f"{type(exc).__name__}: {exc}"[:500]
            quality = dict(failed.subtitle_quality or {})
            quality.update(
                {
                    "quality_level": "needs_repair",
                    "message": (
                        "subtitle import validation or preparation failed; "
                        "imported audio is preserved"
                    ),
                }
            )
            failed.subtitle_quality = quality
            await self.database_executor.run(
                self.repository.save_job,
                failed,
                command_state={
                    "queue_reason": "failed",
                    "current_stage": "subtitle_import_preflight_failed",
                },
            )
            return failed

    def _prepare_subtitle_import(self, job_id: str) -> Job:
        job = self.repository.get_job(job_id)
        if job.account_id != "local-subtitle":
            raise ValueError("job is not a local subtitle import")
        if job.merged_path is None:
            raise ValueError("imported audio path is missing")
        audio_path = Path(job.merged_path)
        job_dir = self.jobs_root / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        imported_timings = None
        import_request = (job.subtitle_quality or {}).get("timing_bundle")
        if isinstance(import_request, dict):
            manifest_path = job_dir / "imported-timings.json"
            fingerprint = str(import_request["fingerprint"])
            if manifest_path.is_file():
                imported_timings = load_materialized_timings(manifest_path, fingerprint)
            else:
                imported_timings = materialize_bundle_entry(
                    bundle_path=Path(import_request["bundle_path"]),
                    entry_id=str(import_request["entry_id"]), fingerprint=fingerprint,
                    audio_path=audio_path, manifest_path=manifest_path,
                    input_text=read_document(job.input_path)
                    if import_request.get("source_origin") == "user_source" else None,
                )
        audio_info = validate_audio(audio_path)
        job.output_dir.mkdir(parents=True, exist_ok=True)
        # The API's initial input_snapshot_path may still point to the external
        # input (including DOCX). Only our own published text file is a prepared
        # checkpoint. First import must go through the document reader.
        snapshot_path = job_dir / "input.txt"
        try:
            source_metadata = self.repository.get_source_document_metadata(job.id)
        except KeyError:
            source_metadata = {}
        expected_hashes = {
            value for value in (job.input_sha256, source_metadata.get("raw_sha256")) if value
        }
        if (
            expected_hashes
            and not snapshot_path.exists()
            and job.input_snapshot_path
            and job.input_snapshot_path != snapshot_path
        ):
            legacy_bytes = job.input_snapshot_path.read_bytes()
            if expected_hashes != {hashlib.sha256(legacy_bytes).hexdigest()}:
                raise ValueError("subtitle import source snapshot identity mismatch")
            temporary = snapshot_path.with_suffix(f".{uuid.uuid4().hex}.part")
            try:
                temporary.write_bytes(legacy_bytes)
                atomic_replace(temporary, snapshot_path)
            finally:
                temporary.unlink(missing_ok=True)
        # A published input snapshot is the preparation checkpoint. Never read
        # the mutable external manuscript again after that atomic publication.
        if snapshot_path.exists() or expected_hashes:
            snapshot_bytes = snapshot_path.read_bytes()
            snapshot_hash = hashlib.sha256(snapshot_bytes).hexdigest()
            if expected_hashes and expected_hashes != {snapshot_hash}:
                raise ValueError("subtitle import source snapshot identity mismatch")
            snapshot = SnapshotResult(
                path=snapshot_path,
                sha256=snapshot_hash,
                character_count=len(snapshot_bytes.decode("utf-8")),
            )
        else:
            snapshot = snapshot_document(job.input_path, snapshot_path)
        text = snapshot.path.read_text(encoding="utf-8")
        document = SourceDocument.from_text(
            text,
            language=job.language,
            document_id=f"source_{job.id}",
        )
        chunks = self.repository.list_chunks(job.id)
        if len(chunks) > 1:
            raise ValueError("subtitle import unexpectedly contains multiple chunks")
        audio_sha256 = self._path_sha256(audio_path)
        if imported_timings is not None and (
            imported_timings.get("source_sha256") != snapshot.sha256
            or imported_timings.get("audio_sha256") != audio_sha256
        ):
            raise ValueError("imported timing source/audio identity mismatch")
        if chunks:
            if chunks[0].text != document.speech_text:
                raise ValueError("subtitle import chunk/source identity mismatch")
            if chunks[0].audio_sha256 and chunks[0].audio_sha256 != audio_sha256:
                raise ValueError("subtitle import audio identity mismatch")
        boundary_graph = default_language_service.analyze(
            document.speech_text,
            job.language,
        )
        self.repository.save_source_document(
            job_id=job.id,
            document=document,
            raw_path=snapshot.path,
            metadata_extra={
                "language_profile": boundary_graph.profile.code,
                "language_unit_count": len(boundary_graph.units),
                "legal_boundary_count": len(boundary_graph.boundaries),
                "source_document_path": str(job_dir / "source-document.json"),
                "imported_audio": True,
            },
        )
        write_source_document_snapshot(job_dir / "source-document.json", document)

        if chunks:
            chunk = chunks[0]
        else:
            chunk = Chunk.from_text(
                job.id,
                1,
                document.speech_text,
                "local-subtitle-import-v1",
            )
            self.repository.add_chunks(job.id, [chunk])
        chunk.status = ChunkStatus.COMPLETED
        chunk.attempt = max(1, chunk.attempt)
        chunk.output_path = audio_path
        chunk.byte_size = audio_info.byte_size
        chunk.duration_ms = round(audio_info.duration_seconds * 1000)
        chunk.audio_sha256 = audio_sha256
        chunk.request_id = chunk.request_id or "local-subtitle-import"
        chunk.received_bytes = audio_info.byte_size
        chunk.error_code = None
        chunk.error_message = None
        self.repository.save_chunk(chunk)

        if imported_timings is not None:
            TimingCandidateStore(job_dir / "timing-candidates", {
                "source_sha256": document.subtitle_sha256,
                "audio_sha256": audio_sha256, "language": job.language,
                "audio_duration_ms": chunk.duration_ms,
            }).save({
                "provider": "imported_azure_word_boundary", "scope": "job",
                "timings": imported_timings["timings"], "details": [],
                "runtime": {"inference_executed": False}, "alignment_identity": None,
                "provenance": {"source_origin": imported_timings["source_origin"],
                               "zero_duration_word_runs": imported_timings.get("zero_duration_word_runs", []),
                               "bundle_fingerprint": imported_timings["fingerprint"],
                               "acoustic_match_verified": False},
            })

        # Preparation runs in a thread and may finish after its awaiter was
        # cancelled. Preserve the latest user intent and terminal diagnostics.
        job = self.repository.get_job(job.id)
        job.input_snapshot_path = snapshot.path
        job.subtitle_source_path = snapshot.path
        job.input_sha256 = snapshot.sha256
        job.input_characters = snapshot.character_count
        job.total_chunks = 1
        job.completed_chunks = 1
        job.failed_chunks = 0
        job.merged_path = audio_path
        if job.desired_state != JobDesiredState.CANCEL_AFTER_CURRENT:
            job.subtitle_status = SubtitleStatus.PENDING
            job.error_code = None
            job.error_message = None
        self.repository.save_job(job)
        return job

    async def wait(self, job_id: str) -> Job:
        task = self._tasks.get(job_id)
        if task is None and self._recovery_task is not None and not self._recovery_task.done():
            # A caller may ask for a queued job while background recovery is
            # still discovering later keyset pages.  Waiting for discovery
            # prevents a false "finished" result before the execution task has
            # even been registered.
            await self._recovery_task
            task = self._tasks.get(job_id)
        if task is not None:
            await task
        subtitle_task = self._subtitle_tasks.get(job_id)
        if subtitle_task is not None:
            await subtitle_task
        return self.repository.get_job(job_id)

    def pause(self, job_id: str) -> Job:
        job = self.repository.get_job(job_id)
        if job.mode == TtsMode.BATCH and job.status != JobStatus.QUEUED:
            raise InvalidTransition(
                "Azure Batch 正在提交或已提交，无法暂停；删除任务记录也不会停止 Azure 处理或计费"
            )
        control = self._controls.setdefault(job_id, JobControl())
        control.pause()
        if job.status == JobStatus.QUEUED:
            job.transition(JobStatus.PAUSED)
        elif job.status in {JobStatus.RUNNING, JobStatus.DOWNLOADING}:
            job.transition(JobStatus.PAUSING)
            pause_task = self._pause_tasks.get(job_id)
            if pause_task is None or pause_task.done():
                pause_task = asyncio.create_task(
                    self._mark_paused_when_idle(job_id, control),
                    name=f"supeiyin-pause-{job_id}",
                )
                self._pause_tasks[job_id] = pause_task
                pause_task.add_done_callback(
                    lambda completed, current_job_id=job_id: self._release_pause_task(
                        current_job_id,
                        completed,
                    )
                )
        else:
            raise InvalidTransition(f"cannot pause job from {job.status}")
        self.repository.save_job(job)
        return job

    def resume(self, job_id: str) -> Job:
        job = self.repository.get_job(job_id)
        if job.status not in {JobStatus.PAUSED, JobStatus.PAUSING}:
            raise InvalidTransition(f"cannot resume job from {job.status}")
        task = self._tasks.get(job_id)
        control = self._controls.setdefault(job_id, JobControl())
        if task is not None and not task.done():
            if job.status == JobStatus.PAUSED:
                job.transition(JobStatus.RUNNING)
            else:
                job.status = JobStatus.RUNNING
            self.repository.save_job(job)
            control.resume()
        else:
            job.transition(JobStatus.QUEUED)
            self.repository.save_job(job)
            control.resume()
            self.submit(job_id)
        return job

    def cancel(self, job_id: str) -> Job:
        job = self.repository.get_job(job_id)
        subtitle_task = self._subtitle_tasks.get(job_id)
        if subtitle_task is not None and not subtitle_task.done():
            job.desired_state = JobDesiredState.CANCEL_AFTER_CURRENT
            job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
            job.error_code = "SUBTITLE_CANCELLED"
            job.error_message = "Subtitle generation was cancelled by the user."
            job.status = JobStatus.COMPLETED if job.merged_path else JobStatus.CANCELLED
            quality = dict(job.subtitle_quality or {})
            quality.update(quality_level="cancelled", message=job.error_message)
            quality["alignment_progress"] = {
                **(quality.get("alignment_progress") or {}), "stage": "cancelled",
                "event": "cancelled", "message": job.error_message,
            }
            job.subtitle_quality = quality
            self.repository.save_job(job)
            subtitle_task.cancel()
            return job
        if job.status in {JobStatus.COMPLETED, JobStatus.CANCELLED}:
            return job
        if job.mode == TtsMode.BATCH and job.status not in {
            JobStatus.QUEUED,
            JobStatus.PAUSED,
        }:
            raise InvalidTransition(
                "Azure Batch 正在提交或已提交，无法取消；删除任务记录也不会停止 Azure 处理或计费"
            )
        control = self._controls.setdefault(job_id, JobControl())
        control.cancel()
        previous_status = job.status
        job.transition(JobStatus.CANCELLING)
        task = self._tasks.get(job_id)
        if previous_status == JobStatus.SUBTITLING and task is not None and not task.done():
            task.cancel()
        if task is None or task.done():
            job.transition(JobStatus.CANCELLED)
        self.repository.save_job(job)
        return job

    def retry(self, job_id: str) -> Job:
        job = self.repository.get_job(job_id)
        if job.status not in {
            JobStatus.RECOVERABLE_FAILED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }:
            raise InvalidTransition(f"cannot retry job from {job.status}")
        if job.error_code == "ARTIFACT_DESTINATION_LOCKED":
            return self._retry_artifact_publication(job)
        if job.error_code in {
            "BATCH_JOB_EXPIRED",
            "INCOMPLETE_BATCH_RESULTS",
            "BATCH_AUDIO_MISSING",
            "BATCH_REMOTE_FAILED",
        }:
            job.batch_synthesis_id = None
            job.batch_submitted = False
            job.batch_result_url = None
            job.batch_generation_seconds = None
            job.batch_download_seconds = None
            job.batch_download_method = None
            (self.jobs_root / job.id / "batch-input-map.json").unlink(missing_ok=True)
        self.repository.reset_failed_chunks(job_id)
        job = self.repository.get_job(job_id)
        job.transition(JobStatus.QUEUED)
        job.error_code = None
        job.error_message = None
        self.repository.save_job(job)
        self._controls[job_id] = JobControl()
        self.submit(job_id)
        return job

    def _retry_artifact_publication(self, job: Job) -> Job:
        publisher = ArtifactPublisher(self.repository)
        recovery = publisher.recover_pending(job_id=job.id)
        if int(recovery["completed"]) > 0:
            return self._complete_recovered_audio_publication(job.id)
        if int(recovery["destination_locked"]) > 0:
            refreshed = self.repository.get_job(job.id)
            refreshed.error_message = (
                "artifact destination is still locked; close the occupying program "
                "and retry publication"
            )
            self.repository.save_job(refreshed)
            return refreshed

        # Compatibility path for 2.9-era jobs that predate the publication ledger.
        extension = output_extension(job.voice.output_format)
        destination = job.output_dir / (f"{safe_output_name(job.display_name)}_full{extension}")
        candidates = (
            destination.with_suffix(f"{destination.suffix}.part"),
            destination.with_name(f".{destination.stem}.part{destination.suffix}"),
        )
        prepared = next((path for path in candidates if path.is_file()), None)
        if prepared is None:
            raise InvalidTransition(
                "verified temporary audio is missing; cannot perform publish-only retry"
            )
        try:
            publisher.publish(
                job_id=job.id,
                artifact_kind="audio",
                prepared_path=prepared,
                destination_path=destination,
                validator=validate_audio,
            )
        except PermissionError as exc:
            job.error_message = str(exc)[:500]
            self.repository.save_job(job)
            return job
        return self._complete_audio_publication(job, destination)

    def save_locked_artifact_as(self, job_id: str, destination_path: Path) -> Job:
        job = self.repository.get_job(job_id)
        publications = self.repository.list_artifact_publications(job_id)
        locked = next(
            (item for item in reversed(publications) if item.get("state") == "destination_locked"),
            None,
        )
        if locked is None:
            raise InvalidTransition("job has no locked verified artifact to save")
        ArtifactPublisher(self.repository).recover_to(
            str(locked["id"]),
            Path(destination_path),
        )
        if locked.get("artifact_kind") == "audio":
            return self._complete_recovered_audio_publication(job.id)
        return self._complete_recovered_publications(job.id)

    def _complete_recovered_audio_publication(self, job_id: str) -> Job:
        publications = self.repository.list_artifact_publications(job_id)
        completed_audio = next(
            (
                publication
                for publication in reversed(publications)
                if publication["artifact_kind"] == "audio" and publication["state"] == "completed"
            ),
            None,
        )
        if completed_audio is None:
            raise InvalidTransition("completed audio publication ledger entry is missing")
        destination = Path(str(completed_audio["destination_path"]))
        validate_audio(destination)
        job = self.repository.get_job(job_id)
        return self._complete_audio_publication(job, destination)

    def _complete_recovered_publications(self, job_id: str) -> Job:
        publications = self.repository.list_artifact_publications(job_id)
        job = self.repository.get_job(job_id)
        completed_audio = next(
            (
                item
                for item in reversed(publications)
                if item["artifact_kind"] == "audio" and item["state"] == "completed"
            ),
            None,
        )
        completed_subtitle = next(
            (
                item
                for item in reversed(publications)
                if item["artifact_kind"] == "subtitle" and item["state"] == "completed"
            ),
            None,
        )
        if completed_audio is not None:
            audio_path = Path(str(completed_audio["destination_path"]))
            validate_audio(audio_path)
            job.merged_path = audio_path
        if completed_subtitle is not None:
            subtitle_path = Path(str(completed_subtitle["destination_path"]))
            if not subtitle_path.read_text(encoding="utf-8").strip():
                raise InvalidTransition("recovered subtitle publication is empty")
            job.srt_path = subtitle_path
            job.subtitle_status = SubtitleStatus.COMPLETED
            quality = dict(job.subtitle_quality or {})
            quality["publication_recovered"] = True
            quality["quality_level"] = quality.get("quality_level") or "review"
            job.subtitle_quality = quality
        if completed_audio is None and completed_subtitle is None:
            return job
        job.status = JobStatus.COMPLETED
        job.error_code = None
        job.error_message = None
        self.repository.save_job(
            job,
            command_state={
                "queue_reason": "completed",
                "current_stage": "artifact_published",
            },
        )
        return job

    def _complete_audio_publication(self, job: Job, destination: Path) -> Job:
        job.merged_path = destination
        job.status = JobStatus.COMPLETED
        job.error_code = None
        job.error_message = None
        if job.subtitle_requested and job.subtitle_status != SubtitleStatus.COMPLETED:
            job.subtitle_status = SubtitleStatus.PENDING
        self.repository.save_job(
            job,
            command_state={
                "queue_reason": "completed",
                "current_stage": "artifact_published",
            },
        )
        if job.subtitle_requested and job.subtitle_status == SubtitleStatus.PENDING:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                loop.create_task(self._schedule_subtitles(job.id))
        return job

    def recover_missing(self, job_id: str) -> Job:
        job = self.repository.get_job(job_id)
        if job.status not in {
            JobStatus.RECOVERABLE_FAILED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }:
            raise InvalidTransition(f"cannot recover missing chunks from {job.status}")
        reset_count = 0
        for chunk in self.repository.list_chunks(job_id):
            needs_recovery = chunk.status != ChunkStatus.COMPLETED
            if not needs_recovery:
                try:
                    if chunk.output_path is None:
                        raise AudioValidationError("chunk has no output path")
                    validate_audio(chunk.output_path)
                except AudioValidationError:
                    needs_recovery = True
            if not needs_recovery:
                continue
            chunk.status = ChunkStatus.PENDING
            chunk.attempt = 0
            chunk.output_path = None
            chunk.byte_size = None
            chunk.duration_ms = None
            chunk.audio_sha256 = None
            chunk.request_id = None
            chunk.error_code = None
            chunk.error_message = None
            self.repository.save_chunk(chunk)
            reset_count += 1
        if reset_count == 0:
            raise InvalidTransition("no failed, missing, or invalid chunks to recover")
        self.repository.refresh_job_counts(job_id)
        job = self.repository.get_job(job_id)
        if job.mode == TtsMode.BATCH:
            # A replacement Batch request must contain only the missing inputs;
            # never poll or resubmit the remote operation that already returned
            # an incomplete result.
            job.batch_synthesis_id = None
            job.batch_submitted = False
            job.batch_result_url = None
            job.batch_generation_seconds = None
            job.batch_download_seconds = None
            job.batch_download_method = None
            (self.jobs_root / job.id / "batch-input-map.json").unlink(missing_ok=True)
        job.status = JobStatus.QUEUED
        job.merged_path = None
        job.srt_path = None
        job.zip_path = None
        job.subtitle_source = None
        job.subtitle_status = (
            SubtitleStatus.PENDING if job.subtitle_requested else SubtitleStatus.SKIPPED
        )
        job.subtitle_pipeline_version = None
        job.subtitle_timing_source = None
        job.subtitle_quality = None
        job.error_code = None
        job.error_message = None
        self.repository.save_job(job)
        self._controls[job_id] = JobControl()
        self.submit(job_id)
        return job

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
        prepared = await _RECOVERY_IO.run(self._prepare_subtitle_rebuild, job_id, **options)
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
        task = asyncio.create_task(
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
        return await _RECOVERY_IO.run(self.preview_subtitle_recovery, job_id, **options)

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

    def delete(self, job_id: str) -> None:
        job = self.repository.get_job(job_id)
        task = self._tasks.get(job_id)
        subtitle_task = self._subtitle_tasks.get(job_id)
        terminal_states = {
            JobStatus.COMPLETED,
            JobStatus.RECOVERABLE_FAILED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }
        if (
            job.status not in terminal_states
            or (task is not None and not task.done())
            or (subtitle_task is not None and not subtitle_task.done())
        ):
            raise InvalidTransition(f"cannot delete active job from {job.status}")
        self._tasks.pop(job_id, None)
        self._subtitle_tasks.pop(job_id, None)
        self._controls.pop(job_id, None)
        self.repository.delete_job(job_id)
        shutil.rmtree(self.jobs_root / job_id, ignore_errors=True)

    def begin_shutdown(self) -> dict[str, object]:
        self._accepting = False
        self._lifecycle = "stopping"
        return self.activity_snapshot()

    async def stop(self, *, grace_period_seconds: float = 20.0) -> None:
        self.begin_shutdown()
        if self._recovery_task is not None and not self._recovery_task.done():
            self._recovery_task.cancel()
            await asyncio.gather(self._recovery_task, return_exceptions=True)
        self._recovery_task = None
        deadline = time.monotonic() + max(0.0, float(grace_period_seconds))
        controls = list(self._controls.values())
        for control in controls:
            # Stop scheduling new chunks, but allow every in-flight request to
            # finish its audio validation and durable chunk commit first.
            control.pause()
        if controls:
            idle_wait = asyncio.gather(
                *(control.wait_until_idle() for control in controls),
                return_exceptions=True,
            )
            try:
                await asyncio.wait_for(
                    idle_wait,
                    timeout=max(0.0, deadline - time.monotonic()),
                )
            except TimeoutError:
                idle_wait.cancel()
                await asyncio.gather(idle_wait, return_exceptions=True)
        synthesis_tasks = [task for task in self._tasks.values() if not task.done()]
        synthesis_tasks.extend(task for task in self._pause_tasks.values() if not task.done())
        for task in synthesis_tasks:
            task.cancel()
        if synthesis_tasks:
            await asyncio.gather(*synthesis_tasks, return_exceptions=True)
        subtitle_tasks = [task for task in self._subtitle_tasks.values() if not task.done()]
        if subtitle_tasks:
            done, pending = await asyncio.wait(
                subtitle_tasks,
                timeout=max(0.0, deadline - time.monotonic()),
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*done, *pending, return_exceptions=True)
        await self.database_executor.run(self.repository.mark_active_jobs_interrupted)
        await self.database_executor.run(self.repository.checkpoint_wal, mode="PASSIVE")
        self._tasks.clear()
        self._subtitle_tasks.clear()
        self._pause_tasks.clear()
        self._controls.clear()
        self._lifecycle = "stopped"

    async def _mark_paused_when_idle(self, job_id: str, control: JobControl) -> None:
        await control.wait_until_idle()
        job = await self.database_executor.run(self.repository.get_job, job_id)
        if job.status == JobStatus.PAUSING:
            job.transition(JobStatus.PAUSED)
            await self.database_executor.run(self.repository.save_job, job)

    async def _run(self, job_id: str, control: JobControl) -> Job:
        # Do not perform a synchronous SQLite read on the event loop at submit
        # time.  A long merge/download or another writer may hold the DB lock;
        # moving the first probe to the executor keeps the local acceptance
        # response and refresh endpoint responsive.
        job = await self.database_executor.run(self.repository.get_job, job_id)
        if job.status == JobStatus.COMPLETED:
            return job
        runner = self.batch_runner if job.mode == TtsMode.BATCH else self.rest_runner
        await self.database_executor.run(
            self.repository.update_job_command_state,
            job_id,
            queue_reason="waiting_scheduler",
            waiting_gate="scheduler_job_slot",
            current_stage="awaiting_scheduler",
            local_stage="queued",
            remote_stage="not_started",
            artifact_stage="pending",
        )
        try:
            result = await runner.run(job_id, control)
            if (
                result.status == JobStatus.COMPLETED
                and result.merged_path is not None
                and result.subtitle_requested
                and result.subtitle_status
                in {
                    SubtitleStatus.PENDING,
                    SubtitleStatus.GENERATING,
                }
            ):
                await self._schedule_subtitles(result.id)
            await self.database_executor.run(
                self.repository.update_job_command_state,
                job_id,
                queue_reason=(
                    "completed" if result.status == JobStatus.COMPLETED else result.status.value
                ),
                waiting_gate="",
                position_hint=0,
                current_stage=result.status.value,
                local_stage=result.status.value,
                remote_stage=(
                    "completed" if result.status == JobStatus.COMPLETED else result.status.value
                ),
                artifact_stage=("published" if result.status == JobStatus.COMPLETED else "pending"),
            )
            return result
        except JobCancelled:
            cancelled = await self.database_executor.run(self.repository.get_job, job_id)
            if cancelled.status != JobStatus.CANCELLING:
                cancelled.transition(JobStatus.CANCELLING)
            cancelled.transition(JobStatus.CANCELLED)
            await self.database_executor.run(
                self.repository.save_job,
                cancelled,
                command_state={
                    "queue_reason": "cancelled",
                    "waiting_gate": "",
                    "position_hint": 0,
                    "current_stage": cancelled.status.value,
                    "local_stage": cancelled.status.value,
                    "remote_stage": "cancelled",
                    "artifact_stage": "pending",
                },
            )
            self._finish_subtitle_recovery_report(
                cancelled,
                outcome="cancelled",
                validation=cancelled.subtitle_quality or {},
            )
            return cancelled
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed = await self.database_executor.run(self.repository.get_job, job_id)
            if failed.status not in {JobStatus.COMPLETED, JobStatus.CANCELLED}:
                artifact_locked = isinstance(exc, PermissionError) and (
                    "artifact publish blocked" in str(exc).lower()
                )
                try:
                    failed.transition(
                        JobStatus.RECOVERABLE_FAILED if artifact_locked else JobStatus.FAILED
                    )
                except InvalidTransition:
                    failed.status = (
                        JobStatus.RECOVERABLE_FAILED if artifact_locked else JobStatus.FAILED
                    )
                failed.error_code = (
                    "ARTIFACT_DESTINATION_LOCKED" if artifact_locked else "WORKER_CRASH"
                )
                failed.error_message = (
                    f"{type(exc).__name__}: {exc}. 已保留已验证临时文件，"
                    "关闭占用程序后可仅重试发布。"
                    if artifact_locked
                    else f"{type(exc).__name__}: {exc}"
                )[:500]
                await self.database_executor.run(
                    self.repository.save_job,
                    failed,
                    command_state={
                        "queue_reason": "failed",
                        "waiting_gate": "",
                        "position_hint": 0,
                        "current_stage": failed.status.value,
                        "local_stage": failed.status.value,
                        "remote_stage": "failed",
                        "artifact_stage": (
                            "recoverable"
                            if failed.status == JobStatus.RECOVERABLE_FAILED
                            else "pending"
                        ),
                    },
                )
            else:
                await self.database_executor.run(
                    self.repository.update_job_command_state,
                    job_id,
                    queue_reason="failed",
                    waiting_gate="",
                    position_hint=0,
                    current_stage=failed.status.value,
                    local_stage=failed.status.value,
                    remote_stage="failed",
                    artifact_stage=(
                        "recoverable"
                        if failed.status == JobStatus.RECOVERABLE_FAILED
                        else "pending"
                    ),
                )
            return failed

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
        task = asyncio.create_task(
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

    def _release_job_task(
        self,
        job_id: str,
        completed: asyncio.Task[Job],
    ) -> None:
        if self._tasks.get(job_id) is completed:
            self._tasks.pop(job_id, None)
        self._release_control_when_idle(job_id)

    def _release_subtitle_task(
        self,
        job_id: str,
        completed: asyncio.Task[Job],
    ) -> None:
        if self._subtitle_tasks.get(job_id) is completed:
            self._subtitle_tasks.pop(job_id, None)
        self._release_control_when_idle(job_id)

    def _release_pause_task(
        self,
        job_id: str,
        completed: asyncio.Task[None],
    ) -> None:
        if self._pause_tasks.get(job_id) is completed:
            self._pause_tasks.pop(job_id, None)
        self._release_control_when_idle(job_id)

    def _release_control_when_idle(self, job_id: str) -> None:
        tracked_tasks = (
            self._tasks.get(job_id),
            self._subtitle_tasks.get(job_id),
            self._pause_tasks.get(job_id),
        )
        if not any(task is not None and not task.done() for task in tracked_tasks):
            self._controls.pop(job_id, None)

    async def _run_subtitles(
        self,
        job_id: str,
        *,
        force_local: bool | None = None,
        clear_cache: bool | None = None,
        low_confidence_only: bool | None = None,
        relayout_only: bool | None = None,
    ) -> Job:
        job = await self.database_executor.run(self.repository.get_job, job_id)
        operation_started = time.monotonic()
        subtitle_attempt_id: str | None = None
        try:
            assert job.merged_path is not None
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

    def _begin_subtitle_recovery_report(
        self,
        job: Job,
        previous_quality: dict[str, object],
        *,
        plan: SubtitleRecoveryPlan | None = None,
        prepared: _PreparedSubtitleRebuild | None = None,
    ) -> None:
        job_dir = self.jobs_root / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        existing_srt = Path(job.srt_path) if job.srt_path else None
        payload: dict[str, object] = {
            "schema_version": 1,
            "job_id": job.id,
            "started_at": datetime.now(UTC).isoformat(),
            "existing_audio_reused": True,
            "audio_path": str(job.merged_path),
            "tts_invoked": False,
            "old_failure": {
                "subtitle_status": job.subtitle_status.value,
                "subtitle_source": job.subtitle_source,
                "timing_source": job.subtitle_timing_source,
                "pipeline_version": job.subtitle_pipeline_version,
                "error_code": job.error_code,
                "error_message": job.error_message,
                "quality_level": previous_quality.get("quality_level"),
                "failure_stage": previous_quality.get("failure_stage"),
                "diagnostic_path": previous_quality.get("diagnostic_path"),
                "srt_path": str(existing_srt) if existing_srt else None,
                "srt_sha256": (
                    prepared.existing_srt_sha256
                    if prepared is not None
                    else self._path_sha256(existing_srt)
                    if existing_srt is not None and existing_srt.is_file()
                    else None
                ),
            },
            "usage_before": self._subtitle_usage_snapshot(job),
        }
        if plan is not None:
            payload["plan_fingerprint"] = plan.fingerprint
            payload["recovery_plan"] = plan.as_dict()
        self._write_internal_json(job_dir / "subtitle_recovery_pending.json", payload)

    def _finish_subtitle_recovery_report(
        self,
        job: Job,
        *,
        outcome: str,
        validation: dict[str, object],
    ) -> None:
        job_dir = self.jobs_root / job.id
        pending_path = job_dir / "subtitle_recovery_pending.json"
        if not pending_path.is_file():
            return
        try:
            raw = json.loads(pending_path.read_text(encoding="utf-8"))
            payload = raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            payload = {}
        usage_before = payload.get("usage_before")
        if not isinstance(usage_before, dict):
            usage_before = {"event_count": 0, "azure_billable_characters": 0}
        usage_after = self._subtitle_usage_snapshot(job)
        payload.update(
            {
                "schema_version": 1,
                "job_id": job.id,
                "finished_at": datetime.now(UTC).isoformat(),
                "outcome": outcome,
                "existing_audio_reused": True,
                "tts_invoked": False,
                "new_validation": {
                    "subtitle_status": job.subtitle_status.value,
                    "subtitle_source": job.subtitle_source,
                    "timing_source": job.subtitle_timing_source,
                    "pipeline_version": job.subtitle_pipeline_version,
                    "source_coverage": validation.get("source_coverage"),
                    "quality_level": validation.get("quality_level"),
                    "word_split_count": validation.get("word_split_count"),
                    "hard_issue_count": validation.get("hard_issue_count"),
                    "srt_path": str(job.srt_path) if job.srt_path else None,
                    "srt_sha256": (
                        self._path_sha256(Path(job.srt_path))
                        if job.srt_path and Path(job.srt_path).is_file()
                        else None
                    ),
                },
                "usage_after": usage_after,
                "usage_delta": {
                    "event_count": int(usage_after["event_count"])
                    - int(usage_before.get("event_count") or 0),
                    "azure_billable_characters": int(usage_after["azure_billable_characters"])
                    - int(usage_before.get("azure_billable_characters") or 0),
                },
            }
        )
        self._write_internal_json(job_dir / "subtitle_recovery.json", payload)
        pending_path.unlink(missing_ok=True)

    def _subtitle_usage_snapshot(self, job: Job) -> dict[str, int]:
        try:
            events = self.repository.list_account_usage_events(
                job.account_id,
                job_id=job.id,
                limit=10_000,
            )
        except KeyError:
            events = []
        return {
            "event_count": len(events),
            "azure_billable_characters": sum(int(event.azure_billable_chars) for event in events),
        }

    @staticmethod
    def _path_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def _write_internal_json(path: Path, payload: dict[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        part_path = path.with_suffix(path.suffix + ".part")
        part_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        atomic_replace(part_path, path)

    def _record_timing_candidates(
        self,
        job: Job,
        quality: dict[str, object] | None,
    ) -> None:
        if not isinstance(quality, dict):
            return
        candidates = quality.get("timing_candidates")
        if not isinstance(candidates, list | tuple):
            return
        for index, candidate in enumerate(candidates):
            if not isinstance(candidate, dict):
                continue
            provider = str(candidate.get("provider") or "").strip()
            if not provider:
                continue
            reasons = [
                str(reason) for reason in candidate.get("reasons", ()) if str(reason).strip()
            ]
            rejected_reason = "; ".join(reasons) if reasons else None
            scope = str(candidate.get("scope") or "job")
            stable_payload = json.dumps(
                {
                    "provider": provider,
                    "scope": scope,
                    "anchor_count": candidate.get("anchor_count"),
                    "reasons": reasons,
                    "index": index,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            stable_hash = hashlib.sha256(stable_payload.encode("utf-8")).hexdigest()[:16]
            self.repository.record_timing_candidate(
                job_id=job.id,
                provider=provider,
                language=job.language,
                scope=scope,
                anchor_count=int(candidate.get("anchor_count") or 0),
                max_anchor_chars=int(candidate.get("max_anchor_chars") or 0),
                max_anchor_seconds=(float(candidate.get("max_anchor_duration_ms") or 0) / 1_000.0),
                rejected_reason=rejected_reason,
                quality=dict(candidate),
                candidate_id=f"timing_candidate_{job.id}_{stable_hash}",
            )
