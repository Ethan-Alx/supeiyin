from __future__ import annotations

import asyncio
import shutil
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.domain.models import (
    InvalidTransition,
    Job,
    JobDesiredState,
    JobStatus,
    SubtitleStatus,
    TtsMode,
)
from supeiyin.engine.artifact_recovery import ArtifactRecoveryMixin
from supeiyin.engine.coordinator import CoordinatedRepository, JobCoordinator
from supeiyin.engine.scheduler import JobCancelled, JobControl
from supeiyin.engine.subtitle_workflow import (
    SubtitleWorkflowMixin,
    _PreparedSubtitleRebuild,
)
from supeiyin.media.audio import validate_audio
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.executor import DatabaseExecutor, shared_database_executor
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.service import SubtitleService

_RECOVERY_IO = DatabaseExecutor(max_workers=2, max_queue=8)

__all__ = [
    "JobManager",
    "JobRunner",
    "_PreparedSubtitleRebuild",
    "validate_audio",
]


class JobRunner(Protocol):
    async def run(self, job_id: str, control: JobControl) -> Job: ...


class JobManager(ArtifactRecoveryMixin, SubtitleWorkflowMixin):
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
            pause_task = self._pause_tasks.pop(job_id, None)
            if pause_task is not None and not pause_task.done():
                pause_task.cancel()
            if job.status == JobStatus.PAUSED:
                job.transition(JobStatus.RUNNING)
            else:
                job.status = JobStatus.RUNNING
                job.desired_state = JobDesiredState.RUN
            self.repository.save_job(job)
            control.resume()
        else:
            pause_task = self._pause_tasks.pop(job_id, None)
            if pause_task is not None and not pause_task.done():
                pause_task.cancel()
            if job.status == JobStatus.PAUSING:
                job.transition(JobStatus.PAUSED)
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
        reset_batch_remote = job.error_code in {
            "BATCH_JOB_EXPIRED",
            "INCOMPLETE_BATCH_RESULTS",
            "BATCH_AUDIO_MISSING",
            "BATCH_REMOTE_FAILED",
            "BATCH_REMOTE_CONFLICT",
        }
        self.repository.reset_failed_chunks(job_id)
        job = self.repository.get_job(job_id)
        if reset_batch_remote:
            job.batch_synthesis_id = None
            job.batch_submitted = False
            job.batch_result_url = None
            job.batch_generation_seconds = None
            job.batch_download_seconds = None
            job.batch_download_method = None
            (self.jobs_root / job.id / "batch-input-map.json").unlink(missing_ok=True)
        job.transition(JobStatus.QUEUED)
        job.error_code = None
        job.error_message = None
        self.repository.save_job(job)
        self._controls[job_id] = JobControl()
        self.submit(job_id)
        return job

    async def delete_async(self, job_id: str) -> None:
        self._delete_record(job_id)
        await asyncio.to_thread(shutil.rmtree, self.jobs_root / job_id, ignore_errors=True)

    def delete(self, job_id: str) -> None:
        self._delete_record(job_id)
        shutil.rmtree(self.jobs_root / job_id, ignore_errors=True)

    def _delete_record(self, job_id: str) -> None:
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
            if failed.status == JobStatus.CANCELLING or control.is_cancelled:
                if failed.status != JobStatus.CANCELLED:
                    if failed.status != JobStatus.CANCELLING:
                        with suppress(InvalidTransition):
                            failed.transition(JobStatus.CANCELLING)
                    try:
                        failed.transition(JobStatus.CANCELLED)
                    except InvalidTransition:
                        failed.status = JobStatus.CANCELLED
                    await self.database_executor.run(
                        self.repository.save_job,
                        failed,
                        command_state={
                            "queue_reason": "cancelled",
                            "waiting_gate": "",
                            "position_hint": 0,
                            "current_stage": failed.status.value,
                            "local_stage": failed.status.value,
                            "remote_stage": "cancelled",
                            "artifact_stage": "pending",
                        },
                    )
                return failed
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
