from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import Chunk, ChunkStatus, Job, JobStatus, SubtitleStatus
from supeiyin.domain.voice_capabilities import voice_capabilities
from supeiyin.engine.coordinator import CoordinatedRepository, JobCoordinator
from supeiyin.engine.errors import TtsError
from supeiyin.engine.gates import SchedulerGates
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.engine.preparer import JobPreparer
from supeiyin.engine.rest import RestSynthesizer
from supeiyin.engine.rest_recovery import split_for_rest_recovery
from supeiyin.engine.scheduler import JobControl, run_pending_chunks
from supeiyin.media.atomic import atomic_replace
from supeiyin.media.audio import AudioPart, merge_audio, validate_audio
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.executor import DatabaseExecutor, shared_database_executor
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.concurrency import subtitle_worker_slot
from supeiyin.subtitles.failure import (
    apply_subtitle_failure_diagnostics,
    diagnostics_for_subtitle_error,
)
from supeiyin.subtitles.pipeline import SubtitlePipeline
from supeiyin.subtitles.service import SubtitleService
from supeiyin.text.ssml import build_ssml

RestFactory = Callable[[str, str], RestSynthesizer]

REST_RECOVERY_ATTEMPTS = max(1, int(os.getenv("SUPEIYIN_REST_RECOVERY_ATTEMPTS", "3")))


def rest_concurrency_for_voice(short_name: str) -> tuple[int, int | None]:
    lowered = short_name.lower()
    if lowered.startswith(("zh-", "ja-", "ko-")):
        return 2, 1
    capabilities = voice_capabilities(short_name)
    if capabilities.voice_family.startswith("DragonHD"):
        return 2, 2
    if capabilities.voice_family.startswith("MAI-Voice"):
        return 3, 2
    return 5, 2


class RestJobRunner:
    def __init__(
        self,
        *,
        repository: Repository,
        credentials: CredentialStore,
        jobs_root: Path,
        gates: SchedulerGates,
        synthesizer_factory: RestFactory | None = None,
        subtitle_service: SubtitleService | None = None,
        defer_subtitles: bool = False,
        ffmpeg_path: Path | None = None,
        ffmpeg_resolver: Callable[[], Path] | None = None,
        coordinator: JobCoordinator | None = None,
        feature_flags: FeatureFlagRegistry | None = None,
        batch_capability_cache: BatchCapabilityCache | None = None,
        database_executor: DatabaseExecutor | None = None,
    ) -> None:
        self.coordinator = coordinator or JobCoordinator(repository)
        self.repository = CoordinatedRepository(repository, self.coordinator)
        self.database_executor = database_executor or shared_database_executor()
        self.credentials = credentials
        self.jobs_root = Path(jobs_root)
        self.gates = gates
        self.synthesizer_factory = synthesizer_factory or RestSynthesizer
        self.subtitle_service = subtitle_service or SubtitleService(
            alignment_runner=LocalAlignmentRunner(),
            internal_root=self.jobs_root,
            artifact_publisher=ArtifactPublisher(repository),
        )
        self.defer_subtitles = defer_subtitles
        self.ffmpeg_path = ffmpeg_path
        self.ffmpeg_resolver = ffmpeg_resolver
        self.feature_flags = feature_flags or FeatureFlagRegistry()
        self.artifact_publisher = ArtifactPublisher(self.repository)
        self.preparer = JobPreparer(
            self.repository,
            jobs_root,
            coordinator=self.coordinator,
            feature_flags=self.feature_flags,
            batch_capability_cache=batch_capability_cache,
        )

    async def _offload(self, callback, /, *args, **kwargs):
        owner = getattr(callback, "__self__", None)
        database_owners = (self.repository, self.preparer, self.coordinator)
        if any(owner is candidate for candidate in database_owners):
            return await self.database_executor.run(callback, *args, **kwargs)
        return await asyncio.to_thread(callback, *args, **kwargs)

    async def run(self, job_id: str, control: JobControl) -> Job:
        current = await self._offload(self.repository.get_job, job_id)
        if current.status == JobStatus.COMPLETED:
            return current
        account_snapshot = await self._offload(
            self.repository.get_account_snapshot_for_job,
            job_id,
        )
        api_key = await self._offload(
            self.credentials.get,
            account_snapshot.credential_id,
        )
        if not api_key:
            raise RuntimeError("Azure account credential is missing")

        async def observe_job_gate(gate: str | None, position: int) -> None:
            await self._offload(
                self.repository.update_job_command_state,
                job_id,
                queue_reason="waiting_scheduler" if gate else "running",
                waiting_gate=gate or "",
                position_hint=position,
                current_stage="awaiting_scheduler" if gate else "preparing",
                local_stage="queued" if gate else "preparing",
                remote_stage="not_started",
                artifact_stage="pending",
            )

        async with self.gates.job_slot(
            account_snapshot.credential_id,
            observer=observe_job_gate,
        ):
            job = await self._offload(self.preparer.prepare, job_id)
            if output_extension(job.voice.output_format) == ".mp3":
                self._ensure_ffmpeg_path()
            await self._offload(self._mark_running, job)
            synthesizer = self.synthesizer_factory(api_key, account_snapshot.region)
            chunks_dir = self.jobs_root / job.id / "chunks"
            chunks_dir.mkdir(parents=True, exist_ok=True)
            extension = output_extension(job.voice.output_format)

            async def synthesize_chunk(chunk: Chunk) -> None:
                output_path = chunks_dir / f"{chunk.sequence:04d}{extension}"
                ssml = build_ssml(chunk.text, language=job.language, settings=job.voice)
                chunk.ssml_sha256 = hashlib.sha256(ssml.encode("utf-8")).hexdigest()
                chunk.request_started_at = datetime.now(UTC)
                chunk.first_byte_at = None
                chunk.last_byte_at = None
                chunk.received_bytes = 0
                await self._offload(self.repository.save_chunk, chunk)
                last_progress_persist = 0.0
                progress_persist_task: asyncio.Task[None] | None = None

                def update_progress(received: int) -> None:
                    nonlocal last_progress_persist, progress_persist_task
                    chunk.received_bytes = received
                    now = datetime.now(UTC)
                    if chunk.first_byte_at is None and received > 0:
                        chunk.first_byte_at = now
                    chunk.last_byte_at = now
                    monotonic_now = time.monotonic()
                    if (
                        monotonic_now - last_progress_persist >= 0.5
                        and (progress_persist_task is None or progress_persist_task.done())
                    ):
                        last_progress_persist = monotonic_now
                        progress_persist_task = asyncio.create_task(
                            self._offload(self.repository.save_chunk, chunk),
                            name=f"persist-rest-progress-{chunk.sequence}",
                        )

                try:
                    result = await synthesizer.synthesize(
                        ssml=ssml,
                        output_path=output_path,
                        output_format=job.voice.output_format,
                        progress_callback=update_progress,
                    )
                finally:
                    if progress_persist_task is not None:
                        await progress_persist_task
                info = validate_audio(result.output_path)
                chunk.output_path = result.output_path
                chunk.byte_size = info.byte_size
                chunk.duration_ms = round(info.duration_seconds * 1_000)
                chunk.request_id = result.request_id
                await self._offload(
                    self.repository.record_usage_event,
                    account_id=job.account_id,
                    job_id=job.id,
                    scope=f"rest-chunk-{chunk.sequence:04d}",
                    text=chunk.text,
                    mode=job.mode,
                    region=job.region,
                    voice_name=job.voice.short_name,
                    request_id=result.request_id,
                )

            max_concurrency, downgrade_after = rest_concurrency_for_voice(
                job.voice.short_name
            )
            await run_pending_chunks(
                job.id,
                repository=self.repository,
                gates=self.gates,
                key_id=account_snapshot.credential_id,
                worker=synthesize_chunk,
                control=control,
                max_concurrency=max_concurrency,
                network_error_downgrade_after=downgrade_after,
                endpoint_health=self.gates.endpoint_health,
                endpoint_key=(
                    f"{account_snapshot.credential_id}:"
                    f"{account_snapshot.region}:"
                    f"{job.voice.short_name}"
                ),
                database_executor=self.database_executor,
            )
            await self._recover_failed_chunks(
                job=job,
                key_id=account_snapshot.credential_id,
                synthesizer=synthesizer,
                chunks_dir=chunks_dir,
                extension=extension,
                control=control,
            )
            job = await self._offload(self.repository.get_job, job.id)
            if job.failed_chunks:
                job.transition(JobStatus.RECOVERABLE_FAILED)
                job.error_code = "INCOMPLETE_CHUNKS"
                job.error_message = f"{job.completed_chunks}/{job.total_chunks} chunks completed"
                await self._offload(self.repository.save_job, job)
                return job
            job.transition(JobStatus.VALIDATING)
            await self._offload(self.repository.save_job, job)
            chunks = await self._offload(self.repository.list_chunks, job.id)
            audio_parts = [
                AudioPart(chunk.sequence, chunk.output_path)
                for chunk in chunks
                if chunk.status == ChunkStatus.COMPLETED and chunk.output_path is not None
            ]
            job.transition(JobStatus.MERGING)
            await self._offload(self.repository.save_job, job)
            safe_name = safe_output_name(job.display_name)
            merged_path = job.output_dir / f"{safe_name}_full{extension}"
            ffmpeg_path = self._ffmpeg_path_for_merge(extension)
            prepared_merged_path = self.artifact_publisher.staging_path(merged_path)
            await self._offload(
                merge_audio,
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
                validator=validate_audio,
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
                async with subtitle_worker_slot(on_alignment_progress):
                    subtitle = await self.subtitle_service.generate(
                        job=job,
                        chunks=chunks,
                        merged_path=merged_path,
                        srt_path=srt_path,
                        azure_word_paths=None,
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

    async def _recover_failed_chunks(
        self,
        *,
        job: Job,
        key_id: str,
        synthesizer: RestSynthesizer,
        chunks_dir: Path,
        extension: str,
        control: JobControl,
    ) -> None:
        recoverable_codes = {"NETWORK_READ", "NETWORK_CONNECT", "RATE_LIMITED", "AZURE_SERVICE"}
        failed_chunks = [
            chunk
            for chunk in await self._offload(self.repository.list_chunks, job.id)
            if chunk.status == ChunkStatus.FAILED_RETRYABLE
            and (chunk.error_code in recoverable_codes)
        ]
        if not failed_chunks:
            return

        for chunk in failed_chunks:
            await control.before_next_chunk()
            parts = split_for_rest_recovery(chunk.text)
            output_path = chunks_dir / f"{chunk.sequence:04d}{extension}"
            part_paths: list[AudioPart] = []
            request_ids: list[str] = []
            try:
                for index, part_text in enumerate(parts, start=1):
                    await control.before_next_chunk()
                    part_path = chunks_dir / (
                        f"{chunk.sequence:04d}.recovery-{index:02d}{extension}"
                    )
                    ssml = build_ssml(
                        part_text,
                        language=job.language,
                        settings=job.voice,
                    )

                    def update_progress(
                        received: int,
                        target_chunk: Chunk = chunk,
                    ) -> None:
                        target_chunk.received_bytes = received
                        now = datetime.now(UTC)
                        if target_chunk.first_byte_at is None and received > 0:
                            target_chunk.first_byte_at = now
                        target_chunk.last_byte_at = now
                        self.repository.save_chunk(target_chunk)

                    for attempt in range(1, REST_RECOVERY_ATTEMPTS + 1):
                        chunk.status = ChunkStatus.RUNNING
                        chunk.error_code = None
                        chunk.error_message = None
                        chunk.request_id = (
                            f"rest_recovery_part:{index}/{len(parts)}:"
                            f"attempt:{attempt}/{REST_RECOVERY_ATTEMPTS}"
                        )
                        chunk.request_started_at = datetime.now(UTC)
                        chunk.first_byte_at = None
                        chunk.last_byte_at = None
                        chunk.received_bytes = 0
                        await self._offload(self.repository.save_chunk, chunk)
                        try:
                            async with control.active_chunk(), self.gates.request_slot(key_id):
                                result = await synthesizer.synthesize(
                                    ssml=ssml,
                                    output_path=part_path,
                                    output_format=job.voice.output_format,
                                    progress_callback=update_progress,
                                )
                            break
                        except TtsError as error:
                            part_path.unlink(missing_ok=True)
                            await self._offload(
                                self.repository.record_stage_attempt,
                                job_id=job.id,
                                stage="rest_recovery_part",
                                status=(
                                    "failed_retryable"
                                    if error.retryable
                                    else "failed_terminal"
                                ),
                                attempt=attempt,
                                provider="azure-rest-recovery",
                                safe_details={
                                    "parent_chunk_sequence": chunk.sequence,
                                    "recovery_part": index,
                                    "recovery_part_count": len(parts),
                                    "source_text_sha256": hashlib.sha256(
                                        part_text.encode("utf-8")
                                    ).hexdigest(),
                                    "source_characters": len(part_text),
                                    "received_bytes": chunk.received_bytes,
                                    "request_id": getattr(error, "request_id", None),
                                },
                                error_code=error.code,
                                error_message=str(error),
                                attempt_id=(
                                    f"{job.id}:rest_recovery:{chunk.sequence:04d}:"
                                    f"{index:02d}:{attempt:02d}"
                                ),
                            )
                            if not error.retryable or attempt >= REST_RECOVERY_ATTEMPTS:
                                raise
                            await asyncio.sleep(1.5 * (2 ** (attempt - 1)))
                    await self._offload(
                        self.repository.record_stage_attempt,
                        job_id=job.id,
                        stage="rest_recovery_part",
                        status="completed",
                        attempt=attempt,
                        provider="azure-rest-recovery",
                        safe_details={
                            "parent_chunk_sequence": chunk.sequence,
                            "recovery_part": index,
                            "recovery_part_count": len(parts),
                            "source_text_sha256": hashlib.sha256(
                                part_text.encode("utf-8")
                            ).hexdigest(),
                            "source_characters": len(part_text),
                            "received_bytes": chunk.received_bytes,
                            "request_id": result.request_id,
                        },
                        attempt_id=(
                            f"{job.id}:rest_recovery:{chunk.sequence:04d}:"
                            f"{index:02d}:{attempt:02d}"
                        ),
                    )
                    validate_audio(result.output_path)
                    part_paths.append(AudioPart(index, result.output_path))
                    if result.request_id:
                        request_ids.append(result.request_id)
                    await self._offload(
                        self.repository.record_usage_event,
                        account_id=job.account_id,
                        job_id=job.id,
                        scope=f"rest-recovery-{chunk.sequence:04d}-{index:02d}",
                        text=part_text,
                        mode="recovery",
                        region=job.region,
                        voice_name=job.voice.short_name,
                        request_id=result.request_id,
                    )

                if len(part_paths) == 1:
                    atomic_replace(part_paths[0].path, output_path)
                else:
                    merge_audio(
                        part_paths,
                        output_path,
                        ffmpeg_path=self._ffmpeg_path_for_merge(extension),
                    )
                info = validate_audio(output_path)
            except TtsError as error:
                chunk.error_code = error.code
                chunk.error_message = str(error)
                chunk.status = (
                    ChunkStatus.FAILED_RETRYABLE
                    if error.retryable
                    else ChunkStatus.FAILED_TERMINAL
                )
                await self._offload(self.repository.save_chunk, chunk)
                await self._offload(self.repository.refresh_job_counts, job.id)
                continue
            except Exception as exc:
                chunk.error_code = "REST_RECOVERY_FAILED"
                chunk.error_message = f"{type(exc).__name__}: {exc}"[:500]
                chunk.status = ChunkStatus.FAILED_TERMINAL
                await self._offload(self.repository.save_chunk, chunk)
                await self._offload(self.repository.refresh_job_counts, job.id)
                continue

            chunk.output_path = output_path
            chunk.byte_size = info.byte_size
            chunk.duration_ms = round(info.duration_seconds * 1_000)
            chunk.request_id = "rest_recovery_split:" + ",".join(request_ids)
            chunk.error_code = None
            chunk.error_message = None
            chunk.status = ChunkStatus.COMPLETED
            await self._offload(self.repository.save_chunk, chunk)
            await self._offload(self.repository.refresh_job_counts, job.id)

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
                command_state={
                    "queue_reason": "running",
                    "waiting_gate": "",
                    "position_hint": 0,
                    "current_stage": "rest_synthesis",
                    "local_stage": "running",
                    "remote_stage": "streaming",
                    "artifact_stage": "pending",
                },
            )
