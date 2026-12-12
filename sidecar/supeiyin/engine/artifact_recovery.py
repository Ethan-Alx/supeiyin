from __future__ import annotations

import asyncio
from pathlib import Path

from supeiyin.domain.models import (
    ChunkStatus,
    InvalidTransition,
    Job,
    JobStatus,
    SubtitleStatus,
    TtsMode,
)
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.engine.scheduler import JobControl
from supeiyin.media.audio import AudioValidationError, validate_audio
from supeiyin.media.publisher import ArtifactPublisher, same_file


def _jm_module():
    from supeiyin.engine import job_manager

    return job_manager


class ArtifactRecoveryMixin:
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
        other = job.merged_path if locked["artifact_kind"] == "subtitle" else job.srt_path
        for source in (job.input_path, job.input_snapshot_path, job.subtitle_source_path, other):
            if source and same_file(Path(destination_path), source):
                raise InvalidTransition("不能覆盖输入文件或其他成品，请使用新文件名")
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
        _jm_module().validate_audio(destination)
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
            _jm_module().validate_audio(audio_path)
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
                owner_loop = self._owner_loop
                if owner_loop is not None and owner_loop.is_running():
                    owner_loop.call_soon_threadsafe(
                        lambda current_job_id=job.id: owner_loop.create_task(
                            self._schedule_subtitles(current_job_id)
                        )
                    )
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
                    _jm_module().validate_audio(chunk.output_path)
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
