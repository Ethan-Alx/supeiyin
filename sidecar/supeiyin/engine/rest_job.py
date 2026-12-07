from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import (
    Chunk,
    ChunkStatus,
    Job,
    JobStageAttempt,
    JobStatus,
    SubtitleStatus,
)
from supeiyin.domain.voice_capabilities import voice_capabilities
from supeiyin.engine.base_runner import BaseSynthesisRunner
from supeiyin.engine.coordinator import JobCoordinator
from supeiyin.engine.errors import NetworkReadError, TtsError
from supeiyin.engine.gates import SchedulerGates
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.engine.preparer import JobPreparer
from supeiyin.engine.rest import RestSynthesizer
from supeiyin.engine.rest_recovery import split_for_rest_recovery
from supeiyin.engine.scheduler import JobControl, JobPaused, run_pending_chunks
from supeiyin.media.audio import AudioPart, merge_audio, validate_audio
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.executor import DatabaseExecutor, shared_database_executor
from supeiyin.persistence.repository import Repository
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


class RestJobRunner(BaseSynthesisRunner):
    _running_command_state: dict[str, object] = {
        "queue_reason": "running",
        "waiting_gate": "",
        "position_hint": 0,
        "current_stage": "rest_synthesis",
        "local_stage": "running",
        "remote_stage": "streaming",
        "artifact_stage": "pending",
    }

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
        super().__init__(
            repository=repository,
            credentials=credentials,
            jobs_root=jobs_root,
            gates=gates,
            subtitle_service=subtitle_service,
            defer_subtitles=defer_subtitles,
            ffmpeg_path=ffmpeg_path,
            ffmpeg_resolver=ffmpeg_resolver,
            coordinator=coordinator,
            feature_flags=feature_flags,
            batch_capability_cache=batch_capability_cache,
            pass_batch_cache_to_preparer=True,
            database_executor=database_executor,
        )
        self.synthesizer_factory = synthesizer_factory or RestSynthesizer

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
            control.check_cancelled()
            if control.is_paused:
                return await self._persist_paused_after_slot_release(job_id)
            job = await self._offload(self.preparer.prepare, job_id)
            control.check_cancelled()
            if output_extension(job.voice.output_format) == ".mp3":
                await asyncio.to_thread(self._ensure_ffmpeg_path)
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
                    if monotonic_now - last_progress_persist >= 0.5 and (
                        progress_persist_task is None or progress_persist_task.done()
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

            max_concurrency, downgrade_after = rest_concurrency_for_voice(job.voice.short_name)
            recovery_receipts = await self._offload(
                self._load_recovery_receipts, job, chunks_dir, extension, account_snapshot.region,
            )
            resume_sequences = frozenset(sequence for sequence, _index in recovery_receipts)
            previous_release_flag = control.release_slot_on_pause
            control.release_slot_on_pause = True
            try:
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
                    skip_sequences=resume_sequences,
                )
                await self._recover_failed_chunks(
                    job=job,
                    key_id=account_snapshot.credential_id,
                    synthesizer=synthesizer,
                    chunks_dir=chunks_dir,
                    extension=extension,
                    control=control,
                    effective_region=account_snapshot.region,
                    recovery_receipts=recovery_receipts,
                )
            except JobPaused:
                return await self._persist_paused_after_slot_release(job.id)
            finally:
                control.release_slot_on_pause = previous_release_flag
            control.check_cancelled()
            job = await self._offload(self.repository.get_job, job.id)
            if job.failed_chunks or job.completed_chunks < job.total_chunks:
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
            return await self._finalize_audio_and_subtitles(
                job=job,
                chunks=chunks,
                audio_parts=audio_parts,
                extension=extension,
                azure_word_paths=None,
                merge_fn=merge_audio,
                validate_fn=validate_audio,
            )

    @staticmethod
    def _recovery_details(
        job: Job, chunk: Chunk, index: int, count: int, text: str,
        source_span: dict[str, int], ssml: str, region: str,
    ) -> dict[str, object]:
        details: dict[str, object] = {
            "receipt_schema": 1,
            "parent_chunk_sequence": chunk.sequence,
            "parent_text_sha256": hashlib.sha256(chunk.text.encode("utf-8")).hexdigest(),
            "recovery_part": index,
            "recovery_part_count": count,
            "source_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "source_characters": len(text),
            "source_span": source_span,
            "ssml_sha256": hashlib.sha256(ssml.encode("utf-8")).hexdigest(),
            "language": job.language,
            "output_format": job.voice.output_format.value,
            "region": region,
            "account_snapshot_id": job.account_snapshot_id,
        }
        details["recovery_identity"] = hashlib.sha256(
            json.dumps(details, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        return details

    @staticmethod
    def _audio_receipt(path: Path) -> dict[str, object]:
        if path.is_symlink():
            raise ValueError("recovery audio must be an owned regular file")
        info = validate_audio(path)
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        return {
            "audio_sha256": digest, "audio_byte_size": info.byte_size,
            "audio_duration_ms": round(info.duration_seconds * 1_000),
        }

    @classmethod
    def _receipt_matches_audio(cls, path: Path, receipt: JobStageAttempt) -> bool:
        try:
            actual = cls._audio_receipt(path)
        except (OSError, ValueError):
            return False
        return all(receipt.safe_details.get(key) == value for key, value in actual.items())

    def _load_recovery_receipts(
        self, job: Job, chunks_dir: Path, extension: str, region: str,
    ) -> dict[tuple[int, int], JobStageAttempt]:
        if not self.repository.list_stage_attempts(
            job.id, stage="rest_recovery_part", status="completed", limit=1,
        ):
            return {}
        receipts: dict[tuple[int, int], JobStageAttempt] = {}
        source_cursor = 0
        for chunk in self.repository.list_chunks(job.id):
            start = source_cursor
            source_cursor += len(chunk.text)
            if chunk.status == ChunkStatus.COMPLETED:
                continue
            parts = split_for_rest_recovery(chunk.text)
            for index, text in enumerate(parts, 1):
                span = {"start": start, "end": start + len(text)}
                start += len(text)
                ssml = build_ssml(text, language=job.language, settings=job.voice)
                details = self._recovery_details(
                    job, chunk, index, len(parts), text, span, ssml, region,
                )
                matches = self.repository.list_stage_attempts(
                    job.id, stage="rest_recovery_part", status="completed", limit=1,
                    recovery_identity=str(details["recovery_identity"]),
                )
                path = chunks_dir / f"{chunk.sequence:04d}.recovery-{index:02d}{extension}"
                if (
                    matches
                    and all(matches[0].safe_details.get(key) == value
                            for key, value in details.items())
                    and self._receipt_matches_audio(path, matches[0])
                ):
                    receipts[chunk.sequence, index] = matches[0]
        return receipts

    async def _recover_failed_chunks(
        self,
        *,
        job: Job,
        key_id: str,
        synthesizer: RestSynthesizer,
        chunks_dir: Path,
        extension: str,
        control: JobControl,
        effective_region: str,
        recovery_receipts: dict[tuple[int, int], JobStageAttempt],
    ) -> None:
        recoverable_codes = {"NETWORK_READ", "NETWORK_CONNECT", "RATE_LIMITED", "AZURE_SERVICE"}
        stored_chunks = await self._offload(self.repository.list_chunks, job.id)
        source_starts: dict[int, int] = {}
        source_cursor = 0
        for stored_chunk in sorted(stored_chunks, key=lambda item: item.sequence):
            source_starts[stored_chunk.sequence] = source_cursor
            source_cursor += len(stored_chunk.text)
        failed_chunks = [
            chunk
            for chunk in stored_chunks
            if chunk.status != ChunkStatus.COMPLETED and (
                (chunk.status == ChunkStatus.FAILED_RETRYABLE
                 and chunk.error_code in recoverable_codes)
                or any(sequence == chunk.sequence for sequence, _index in recovery_receipts)
            )
        ]
        if not failed_chunks:
            return

        for chunk in failed_chunks:
            await control.before_next_chunk()
            parts = split_for_rest_recovery(chunk.text)
            output_path = chunks_dir / f"{chunk.sequence:04d}{extension}"
            part_paths: list[AudioPart] = []
            request_ids: list[str] = []
            source_cursor = source_starts[chunk.sequence]
            try:
                for index, part_text in enumerate(parts, start=1):
                    await control.before_next_chunk()
                    source_span = {"start": source_cursor, "end": source_cursor + len(part_text)}
                    source_cursor += len(part_text)
                    part_path = chunks_dir / (
                        f"{chunk.sequence:04d}.recovery-{index:02d}{extension}"
                    )
                    ssml = build_ssml(
                        part_text,
                        language=job.language,
                        settings=job.voice,
                    )
                    details = self._recovery_details(
                        job, chunk, index, len(parts), part_text, source_span,
                        ssml, effective_region,
                    )
                    receipt = recovery_receipts.get((chunk.sequence, index))
                    if receipt is not None and await self._offload(
                        self._receipt_matches_audio, part_path, receipt,
                    ):
                        request_id = receipt.safe_details.get("request_id")
                        await self._offload(
                            self.repository.record_usage_event,
                            account_id=job.account_id, job_id=job.id,
                            scope=f"rest-recovery-{chunk.sequence:04d}-{index:02d}",
                            text=part_text, mode="recovery", region=effective_region,
                            voice_name=job.voice.short_name,
                            request_id=request_id, physical_attempt_id=receipt.id,
                        )
                        part_paths.append(AudioPart(index, part_path))
                        if request_id:
                            request_ids.append(str(request_id))
                        continue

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
                        physical_attempt_id = (
                            f"{job.id}:rest_recovery:{chunk.sequence:04d}:"
                            f"{index:02d}:{attempt:02d}:{uuid.uuid4().hex}"
                        )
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
                                await self._offload(
                                    self.repository.record_stage_attempt,
                                    job_id=job.id, stage="rest_recovery_part", status="running",
                                    attempt=attempt, provider="azure-rest-recovery",
                                    safe_details=details, started_at=chunk.request_started_at,
                                    attempt_id=physical_attempt_id,
                                )
                                result = await synthesizer.synthesize(
                                    ssml=ssml,
                                    output_path=part_path,
                                    output_format=job.voice.output_format,
                                    progress_callback=update_progress,
                                )
                            break
                        except asyncio.CancelledError:
                            await self._offload(
                                self.repository.record_stage_attempt,
                                job_id=job.id, stage="rest_recovery_part", status="interrupted",
                                attempt=attempt, provider="azure-rest-recovery",
                                safe_details={**details, "received_bytes": chunk.received_bytes},
                                error_code="CANCELLED",
                                started_at=chunk.request_started_at,
                                finished_at=datetime.now(UTC), attempt_id=physical_attempt_id,
                            )
                            if chunk.received_bytes > 0:
                                await self._offload(
                                    self.repository.record_usage_event,
                                    account_id=job.account_id, job_id=job.id,
                                    scope=f"rest-recovery-{chunk.sequence:04d}-{index:02d}",
                                    text=part_text, mode="recovery", region=effective_region,
                                    voice_name=job.voice.short_name,
                                    charge_basis="possibly_charged",
                                    physical_attempt_id=physical_attempt_id,
                                )
                            raise
                        except TtsError as error:
                            part_path.unlink(missing_ok=True)
                            if isinstance(error, NetworkReadError) and chunk.received_bytes > 0:
                                await self._offload(
                                    self.repository.record_usage_event,
                                    account_id=job.account_id,
                                    job_id=job.id,
                                    scope=f"rest-recovery-{chunk.sequence:04d}-{index:02d}",
                                    text=part_text,
                                    mode="recovery",
                                    region=effective_region,
                                    voice_name=job.voice.short_name,
                                    charge_basis="possibly_charged",
                                    physical_attempt_id=physical_attempt_id,
                                )
                            await self._offload(
                                self.repository.record_stage_attempt,
                                job_id=job.id,
                                stage="rest_recovery_part",
                                status=(
                                    "failed_retryable" if error.retryable else "failed_terminal"
                                ),
                                attempt=attempt,
                                provider="azure-rest-recovery",
                                safe_details={
                                    **details,
                                    "received_bytes": chunk.received_bytes,
                                    "request_id": getattr(error, "request_id", None),
                                },
                                error_code=error.code,
                                error_message=str(error),
                                started_at=chunk.request_started_at,
                                finished_at=datetime.now(UTC),
                                attempt_id=physical_attempt_id,
                            )
                            if not error.retryable or attempt >= REST_RECOVERY_ATTEMPTS:
                                raise
                            retry_after = getattr(error, "retry_after_seconds", None)
                            backoff = 1.5 * (2 ** (attempt - 1))
                            delay = (
                                min(60.0, max(backoff, float(retry_after)))
                                if retry_after is not None
                                else backoff
                            )
                            await asyncio.sleep(delay)
                            await control.before_next_chunk()
                        except Exception as error:
                            await self._offload(
                                self.repository.record_stage_attempt,
                                job_id=job.id, stage="rest_recovery_part", status="failed_terminal",
                                attempt=attempt, provider="azure-rest-recovery",
                                safe_details={**details, "received_bytes": chunk.received_bytes},
                                error_code="REST_RECOVERY_FAILED",
                                error_message=f"{type(error).__name__}: {error}"[:500],
                                started_at=chunk.request_started_at, finished_at=datetime.now(UTC),
                                attempt_id=physical_attempt_id,
                            )
                            if chunk.received_bytes > 0:
                                await self._offload(
                                    self.repository.record_usage_event,
                                    account_id=job.account_id, job_id=job.id,
                                    scope=f"rest-recovery-{chunk.sequence:04d}-{index:02d}",
                                    text=part_text, mode="recovery", region=effective_region,
                                    voice_name=job.voice.short_name,
                                    charge_basis="possibly_charged",
                                    physical_attempt_id=physical_attempt_id,
                                )
                            raise
                    try:
                        audio_receipt = await self._offload(self._audio_receipt, result.output_path)
                    except (OSError, ValueError) as error:
                        await self._offload(
                            self.repository.record_stage_attempt,
                            job_id=job.id, stage="rest_recovery_part", status="failed_terminal",
                            attempt=attempt, provider="azure-rest-recovery",
                            safe_details={**details, "received_bytes": chunk.received_bytes,
                                          "request_id": result.request_id},
                            error_code="REST_RECOVERY_AUDIO_INVALID", error_message=str(error),
                            started_at=chunk.request_started_at, finished_at=datetime.now(UTC),
                            attempt_id=physical_attempt_id,
                        )
                        await self._offload(
                            self.repository.record_usage_event,
                            account_id=job.account_id, job_id=job.id,
                            scope=f"rest-recovery-{chunk.sequence:04d}-{index:02d}",
                            text=part_text, mode="recovery", region=effective_region,
                            voice_name=job.voice.short_name, request_id=result.request_id,
                            physical_attempt_id=physical_attempt_id,
                            charge_basis="possibly_charged",
                        )
                        raise
                    await self._offload(
                        self.repository.record_stage_attempt,
                        job_id=job.id,
                        stage="rest_recovery_part",
                        status="completed",
                        attempt=attempt,
                        provider="azure-rest-recovery",
                        safe_details={
                            **details,
                            **audio_receipt,
                            "received_bytes": chunk.received_bytes,
                            "request_id": result.request_id,
                        },
                        started_at=chunk.request_started_at,
                        finished_at=datetime.now(UTC),
                        attempt_id=physical_attempt_id,
                    )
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
                        region=effective_region,
                        voice_name=job.voice.short_name,
                        request_id=result.request_id,
                        physical_attempt_id=physical_attempt_id,
                    )

                await self._offload(
                    merge_audio, part_paths, output_path,
                    ffmpeg_path=self._ffmpeg_path_for_merge(extension),
                )
                info = await self._offload(validate_audio, output_path)
            except TtsError as error:
                chunk.error_code = error.code
                chunk.error_message = str(error)
                chunk.status = (
                    ChunkStatus.FAILED_RETRYABLE if error.retryable else ChunkStatus.FAILED_TERMINAL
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

    async def _persist_paused_after_slot_release(self, job_id: str) -> Job:
        paused = await self._offload(self.repository.get_job, job_id)
        if paused.status == JobStatus.PAUSING:
            paused.transition(JobStatus.PAUSED)
            await self._offload(self.repository.save_job, paused)
        elif paused.status == JobStatus.RUNNING:
            paused.transition(JobStatus.PAUSING)
            paused.transition(JobStatus.PAUSED)
            await self._offload(self.repository.save_job, paused)
        return paused
