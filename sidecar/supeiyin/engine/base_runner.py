from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import Chunk, Job, JobStatus, SubtitleStatus
from supeiyin.engine.coordinator import CoordinatedRepository, JobCoordinator
from supeiyin.engine.gates import SchedulerGates
from supeiyin.engine.job_output import safe_output_name
from supeiyin.engine.preparer import JobPreparer
from supeiyin.subtitles.failure import (
    apply_subtitle_failure_diagnostics,
    diagnostics_for_subtitle_error,
)
from supeiyin.media.audio import AudioPart, merge_audio, validate_audio
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.executor import DatabaseExecutor, shared_database_executor
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.pipeline import SubtitlePipeline
from supeiyin.subtitles.service import SubtitleService


class BaseSynthesisRunner:
    """Shared infrastructure for REST and Batch synthesis job runners."""

    _running_command_state: dict[str, object] = {
        "queue_reason": "running",
        "waiting_gate": "",
        "position_hint": 0,
        "current_stage": "synthesis",
        "local_stage": "running",
        "remote_stage": "running",
        "artifact_stage": "pending",
    }

    def __init__(
        self,
        *,
        repository: Repository,
        credentials: CredentialStore,
        jobs_root: Path,
        gates: SchedulerGates,
        subtitle_service: SubtitleService | None = None,
        defer_subtitles: bool = False,
        ffmpeg_path: Path | None = None,
        ffmpeg_resolver: Callable[[], Path] | None = None,
        coordinator: JobCoordinator | None = None,
        feature_flags: FeatureFlagRegistry | None = None,
        batch_capability_cache: BatchCapabilityCache | None = None,
        pass_batch_cache_to_preparer: bool = False,
        database_executor: DatabaseExecutor | None = None,
    ) -> None:
        self.coordinator = coordinator or JobCoordinator(repository)
        self.repository = CoordinatedRepository(repository, self.coordinator)
        self.database_executor = database_executor or shared_database_executor()
        self.credentials = credentials
        self.jobs_root = Path(jobs_root)
        self.gates = gates
        self.subtitle_service = subtitle_service or SubtitleService(
            alignment_runner=LocalAlignmentRunner(),
            internal_root=self.jobs_root,
            artifact_publisher=ArtifactPublisher(repository),
        )
        self.defer_subtitles = defer_subtitles
        self.ffmpeg_path = ffmpeg_path
        self.ffmpeg_resolver = ffmpeg_resolver
        self.batch_capability_cache = batch_capability_cache
        self.feature_flags = feature_flags or FeatureFlagRegistry()
        self.artifact_publisher = ArtifactPublisher(self.repository)
        preparer_kwargs: dict[str, object] = {
            "coordinator": self.coordinator,
            "feature_flags": self.feature_flags,
        }
        if pass_batch_cache_to_preparer:
            preparer_kwargs["batch_capability_cache"] = batch_capability_cache
        self.preparer = JobPreparer(
            self.repository,
            jobs_root,
            **preparer_kwargs,
        )

    async def _offload(self, callback, /, *args, **kwargs):
        owner = getattr(callback, "__self__", None)
        database_owners = (
            self.repository,
            self.preparer,
            self.coordinator,
            self.artifact_publisher,
        )
        if any(owner is candidate for candidate in database_owners):
            return await self.database_executor.run(callback, *args, **kwargs)
        # Also route DB-mutating methods bound directly on the runner itself.
        if owner is self and getattr(callback, "__name__", "") in {"_mark_running"}:
            return await self.database_executor.run(callback, *args, **kwargs)
        return await asyncio.to_thread(callback, *args, **kwargs)

    def _ensure_ffmpeg_path(self) -> Path | None:
        if self.ffmpeg_path is not None and Path(self.ffmpeg_path).is_file():
            return self.ffmpeg_path
        if self.ffmpeg_resolver is None:
            return self.ffmpeg_path
        self.ffmpeg_path = self.ffmpeg_resolver()
        return self.ffmpeg_path

    def _ffmpeg_path_for_merge(self, extension: str) -> Path | None:
        if extension.lower() != ".mp3":
            return None
        return self._ensure_ffmpeg_path()

    def _mark_running(self, job: Job) -> None:
        if job.status == JobStatus.QUEUED:
            job.transition(JobStatus.PREPARING)
        if job.status == JobStatus.PREPARING:
            job.transition(JobStatus.RUNNING)
            self.repository.save_job(
                job,
                command_state=dict(self._running_command_state),
            )

    async def _finalize_audio_and_subtitles(
        self,
        *,
        job: Job,
        chunks: list[Chunk],
        audio_parts: list[AudioPart],
        extension: str,
        azure_word_paths: dict[int, Path] | None = None,
        merge_fn: Callable = merge_audio,
        validate_fn: Callable = validate_audio,
    ) -> Job:
        job.transition(JobStatus.MERGING)
        await self._offload(self.repository.save_job, job)
        safe_name = safe_output_name(job.display_name)
        merged_path = job.output_dir / f"{safe_name}_full{extension}"
        ffmpeg_path = await asyncio.to_thread(self._ffmpeg_path_for_merge, extension)
        prepared_merged_path = self.artifact_publisher.staging_path(merged_path)
        await self._offload(
            merge_fn,
            audio_parts,
            prepared_merged_path,
            ffmpeg_path=ffmpeg_path,
        )
        merged_path = await self._offload(
            self.artifact_publisher.publish,
            job_id=job.id,
            artifact_kind="audio",
            prepared_path=prepared_merged_path,
            destination_path=merged_path,
            validator=validate_fn,
        )
        job.merged_path = merged_path
        if job.subtitle_requested and self.defer_subtitles:
            job.srt_path = None
            job.subtitle_source = None
            job.subtitle_status = SubtitleStatus.PENDING
            job.subtitle_pipeline_version = SubtitlePipeline.version
            job.subtitle_timing_source = None
            job.subtitle_quality = None
            job.error_code = None
            job.error_message = None
            job.zip_path = None
            job.transition(JobStatus.PACKAGING)
            job.transition(JobStatus.COMPLETED)
            await self._offload(self.repository.save_job, job)
            return job
        if not job.subtitle_requested:
            job.srt_path = None
            job.subtitle_source = None
            job.subtitle_status = SubtitleStatus.SKIPPED
            job.subtitle_pipeline_version = None
            job.subtitle_timing_source = None
            job.subtitle_quality = None
            job.error_code = None
            job.error_message = None
            job.zip_path = None
            job.transition(JobStatus.PACKAGING)
            job.transition(JobStatus.COMPLETED)
            await self._offload(self.repository.save_job, job)
            return job
        job.transition(JobStatus.SUBTITLING)
        job.subtitle_status = SubtitleStatus.GENERATING
        job.subtitle_pipeline_version = SubtitlePipeline.version
        job.subtitle_quality = {
            "subtitle_renderer": "fast_reliable",
            "quality_level": "pending",
            "alignment_progress": {
                "stage": "queued",
                "event": "queued",
                "message": "subtitle alignment queued",
                "updated_at": datetime.now(UTC).isoformat(),
            },
        }
        await self._offload(self.repository.save_job, job)
        srt_path = job.output_dir / f"{safe_name}.srt"

        def on_alignment_progress(event: dict[str, object]) -> None:
            current = self.repository.get_job(job.id)
            quality = dict(current.subtitle_quality or {})
            quality["subtitle_renderer"] = "fast_reliable"
            quality["quality_level"] = quality.get("quality_level") or "pending"
            quality["alignment_progress"] = {
                **event,
                "updated_at": datetime.now(UTC).isoformat(),
            }
            current.subtitle_quality = quality
            current.subtitle_status = SubtitleStatus.GENERATING
            current.status = JobStatus.SUBTITLING
            self.repository.save_job(current)

        try:
            subtitle = await self.subtitle_service.generate(
                job=job,
                chunks=chunks,
                merged_path=merged_path,
                srt_path=srt_path,
                azure_word_paths=azure_word_paths,
                progress_callback=on_alignment_progress,
            )
        except Exception as exc:  # keep completed audio recoverable
            job = await self._offload(self.repository.get_job, job.id)
            job.srt_path = None
            job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
            apply_subtitle_failure_diagnostics(
                job,
                diagnostics_for_subtitle_error(self.subtitle_service, exc),
            )
            job.error_code = "SUBTITLE_ALIGN_FAILED"
            job.error_message = f"{type(exc).__name__}: {exc}"[:500]
        else:
            job = await self._offload(self.repository.get_job, job.id)
            job.srt_path = subtitle.srt_path
            job.subtitle_source = subtitle.source
            job.subtitle_status = SubtitleStatus.COMPLETED
            job.subtitle_timing_source = subtitle.source
            job.subtitle_quality = subtitle.quality
            job.error_code = None
            job.error_message = None
        job.zip_path = None
        job.transition(JobStatus.COMPLETED)
        await self._offload(self.repository.save_job, job)
        return job
