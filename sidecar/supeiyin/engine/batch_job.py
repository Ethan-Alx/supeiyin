from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import shutil
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import ChunkStatus, Job, JobStatus, SubtitleStatus
from supeiyin.engine.batch import BatchClient
from supeiyin.engine.coordinator import CoordinatedRepository, JobCoordinator
from supeiyin.engine.errors import (
    AuthenticationError,
    AzureServiceError,
    BatchJobExpiredError,
    BatchRemoteConflictError,
    BatchSynthesisError,
    BatchVoiceUnsupportedError,
    NetworkConnectError,
    NetworkReadError,
)
from supeiyin.engine.gates import ConnectionBudget, SchedulerGates
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.engine.preparer import JobPreparer
from supeiyin.engine.scheduler import JobControl
from supeiyin.media.atomic import atomic_replace
from supeiyin.media.audio import AudioPart, merge_audio, validate_audio
from supeiyin.media.downloader import BatchDownloader, default_batch_downloader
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

BatchFactory = Callable[[str, str], BatchClient]


def _is_safe_zip_member(name: str) -> bool:
    if not name or "\\" in name or "\x00" in name:
        return False
    path = PurePosixPath(name)
    if path.is_absolute():
        return False
    return all(part not in {"", ".", ".."} and not part.endswith(":") for part in path.parts)


def validate_batch_zip_members(
    archive: zipfile.ZipFile,
    extension: str,
    *,
    expected_count: int,
) -> tuple[list[str], list[str]]:
    allowed_suffixes = (
        extension.lower(),
        ".word.json",
        ".sentence.json",
        ".debug.json",
        ".json",
    )
    audio_members: list[str] = []
    word_members: list[str] = []
    for member in archive.namelist():
        if member.endswith("/"):
            continue
        if not _is_safe_zip_member(member):
            raise ValueError(f"Azure Batch result ZIP contains unsafe member: {member}")
        lowered = member.lower()
        if not lowered.endswith(allowed_suffixes):
            raise ValueError(f"Azure Batch result ZIP contains unexpected member: {member}")
        if lowered.endswith(extension.lower()):
            audio_members.append(member)
        elif lowered.endswith(".word.json"):
            word_members.append(member)
    audio_members.sort()
    word_members.sort()
    return audio_members, word_members


def _member_sequence(member: str) -> str:
    filename = PurePosixPath(member).name
    if filename.endswith(".word.json"):
        return filename.removesuffix(".word.json")
    return filename.rsplit(".", 1)[0]


class BatchJobRunner:
    def __init__(
        self,
        *,
        repository: Repository,
        credentials: CredentialStore,
        jobs_root: Path,
        gates: SchedulerGates,
        connection_budget: ConnectionBudget,
        batch_factory: BatchFactory | None = None,
        downloader: BatchDownloader | None = None,
        subtitle_service: SubtitleService | None = None,
        defer_subtitles: bool = False,
        ffmpeg_path: Path | None = None,
        ffmpeg_resolver: Callable[[], Path] | None = None,
        batch_capability_cache: BatchCapabilityCache | None = None,
        coordinator: JobCoordinator | None = None,
        feature_flags: FeatureFlagRegistry | None = None,
        database_executor: DatabaseExecutor | None = None,
    ) -> None:
        self.coordinator = coordinator or JobCoordinator(repository)
        self.repository = CoordinatedRepository(repository, self.coordinator)
        self.database_executor = database_executor or shared_database_executor()
        self.credentials = credentials
        self.jobs_root = Path(jobs_root)
        self.gates = gates
        self.connection_budget = connection_budget
        self.batch_factory = batch_factory or BatchClient
        self.downloader = downloader or default_batch_downloader(max_connections=8)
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
        self.preparer = JobPreparer(
            self.repository,
            jobs_root,
            coordinator=self.coordinator,
            feature_flags=self.feature_flags,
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
            chunks = await self._offload(self.repository.list_chunks, job.id)
            pending_chunks = [
                chunk for chunk in chunks if chunk.status != ChunkStatus.COMPLETED
            ]
            input_sequences = self._read_batch_input_map(job)
            chunks_by_sequence = {chunk.sequence: chunk for chunk in chunks}
            if input_sequences is None:
                input_chunks = (
                    pending_chunks
                    if pending_chunks and len(pending_chunks) < len(chunks)
                    else chunks
                )
            else:
                input_chunks = [
                    chunks_by_sequence[sequence]
                    for sequence in input_sequences
                    if sequence in chunks_by_sequence
                ]
                if not input_chunks:
                    input_chunks = chunks
                    input_sequences = None
            batch = self.batch_factory(api_key, account_snapshot.region)
            payload = self._payload(job, input_chunks)
            payload_fingerprint = hashlib.sha256(
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            if not job.batch_synthesis_id:
                job.batch_synthesis_id = f"supeiyin-{uuid.uuid4().hex}"
                input_sequences = [chunk.sequence for chunk in input_chunks]
                self._write_batch_input_map(job, input_sequences)
                await self._offload(self.repository.save_job, job)
            elif input_sequences is None:
                input_sequences = [chunk.sequence for chunk in input_chunks]
                self._write_batch_input_map(job, input_sequences)
            remote_operation = await self._offload(
                self.repository.get_batch_remote_operation,
                job.id,
                job.batch_synthesis_id,
            )
            operation_attempt = (
                int(remote_operation.get("attempt", 0) or 0) + 1
                if remote_operation
                else 1
            )
            await self._offload(
                self.repository.record_batch_remote_operation,
                job_id=job.id,
                synthesis_id=job.batch_synthesis_id,
                payload_fingerprint=payload_fingerprint,
                state="prepared" if not job.batch_submitted else "submitted",
                attempt=operation_attempt,
                sequence_map=input_sequences,
            )
            reconcile = getattr(batch, "reconcile", None)
            if not job.batch_submitted and callable(reconcile):
                # A GET-before-PUT gate is required even for the first local
                # attempt.  It prevents stale local state or a lost earlier
                # response from creating a second remote synthesis.
                try:
                    existing_remote = await reconcile(job.batch_synthesis_id)
                except (AzureServiceError, NetworkConnectError, NetworkReadError) as exc:
                    self._mark_batch_transient(job, account_snapshot.credential_id, exc)
                    job.transition(JobStatus.RECOVERABLE_FAILED)
                    job.error_code = getattr(exc, "code", "BATCH_RECONCILE_TRANSIENT")
                    job.error_message = (
                        f"{type(exc).__name__}: {exc}. "
                        "Cannot confirm that the Azure Batch operation is absent; "
                        "retry will reconcile before any PUT."
                    )[:500]
                    await self._offload(
                        self.repository.record_batch_remote_operation,
                        job_id=job.id,
                        synthesis_id=job.batch_synthesis_id,
                        payload_fingerprint=payload_fingerprint,
                        state="ambiguous",
                        attempt=operation_attempt,
                        provider_code=getattr(exc, "code", type(exc).__name__),
                        provider_message=str(exc),
                    )
                    await self._offload(self.repository.save_job, job)
                    return job
                if existing_remote is not None:
                    expected_description = str(payload.get("description") or "")
                    actual_description = str(existing_remote.get("description") or "")
                    if not actual_description or actual_description != expected_description:
                        conflict = BatchRemoteConflictError(
                            job.batch_synthesis_id,
                            expected_identity=expected_description,
                            actual_identity=actual_description or "missing",
                        )
                        job.transition(JobStatus.FAILED)
                        job.error_code = conflict.code
                        job.error_message = str(conflict)[:500]
                        await self._offload(
                            self.repository.record_batch_remote_operation,
                            job_id=job.id,
                            synthesis_id=job.batch_synthesis_id,
                            payload_fingerprint=payload_fingerprint,
                            state="failed",
                            attempt=operation_attempt,
                            provider_code=conflict.code,
                            provider_message=str(conflict),
                        )
                        await self._offload(self.repository.save_job, job)
                        return job
                    job.batch_submitted = True
                    await self._offload(
                        self.repository.record_batch_remote_operation,
                        job_id=job.id,
                        synthesis_id=job.batch_synthesis_id,
                        payload_fingerprint=payload_fingerprint,
                        state="adopted",
                        attempt=operation_attempt,
                        submitted_at=(
                            remote_operation.get("submitted_at")
                            if remote_operation
                            else datetime.now(UTC).isoformat()
                        ),
                    )
            if not job.batch_submitted:
                await control.before_next_chunk()
                await self._offload(
                    self.repository.update_job_command_state,
                    job.id,
                    waiting_gate="batch_create",
                    current_stage="batch_submitting",
                    remote_stage="submitting",
                )
                await self._offload(
                    self.repository.record_batch_remote_operation,
                    job_id=job.id,
                    synthesis_id=job.batch_synthesis_id,
                    payload_fingerprint=payload_fingerprint,
                    state="submitting",
                    attempt=operation_attempt,
                )
                try:
                    await batch.submit(job.batch_synthesis_id, payload)
                except BatchRemoteConflictError as exc:
                    job.transition(JobStatus.FAILED)
                    job.error_code = exc.code
                    job.error_message = (
                        f"{exc}. 已停止提交，避免覆盖已有 Azure Batch 任务。"
                    )[:500]
                    await self._offload(
                        self.repository.record_batch_remote_operation,
                        job_id=job.id,
                        synthesis_id=job.batch_synthesis_id,
                        payload_fingerprint=payload_fingerprint,
                        state="conflict",
                        attempt=operation_attempt,
                        provider_code=exc.code,
                        provider_message=str(exc),
                    )
                    await self._offload(self.repository.save_job, job)
                    return job
                except AuthenticationError as exc:
                    self._mark_batch_auth_failed(job, account_snapshot.credential_id, exc)
                    job.transition(JobStatus.FAILED)
                    job.error_code = exc.code
                    job.error_message = str(exc)[:500]
                    await self._offload(
                        self.repository.record_batch_remote_operation,
                        job_id=job.id,
                        synthesis_id=job.batch_synthesis_id,
                        payload_fingerprint=payload_fingerprint,
                        state="auth_failed",
                        attempt=operation_attempt,
                        provider_code=exc.code,
                        provider_message=str(exc),
                    )
                    await self._offload(self.repository.save_job, job)
                    return job
                except BatchVoiceUnsupportedError as exc:
                    self._mark_batch_unsupported(job, account_snapshot.credential_id, exc)
                    job.transition(JobStatus.FAILED)
                    job.error_code = exc.code
                    job.error_message = str(exc)[:500]
                    await self._offload(
                        self.repository.record_batch_remote_operation,
                        job_id=job.id,
                        synthesis_id=job.batch_synthesis_id,
                        payload_fingerprint=payload_fingerprint,
                        state="unsupported",
                        attempt=operation_attempt,
                        provider_code=exc.code,
                        provider_message=str(exc),
                    )
                    await self._offload(self.repository.save_job, job)
                    return job
                except (AzureServiceError, NetworkConnectError, NetworkReadError) as exc:
                    self._mark_batch_transient(job, account_snapshot.credential_id, exc)
                    await self._offload(
                        self.repository.record_batch_remote_operation,
                        job_id=job.id,
                        synthesis_id=job.batch_synthesis_id,
                        payload_fingerprint=payload_fingerprint,
                        state="submit_unconfirmed",
                        attempt=operation_attempt,
                        provider_code=getattr(exc, "code", type(exc).__name__),
                        provider_message=str(exc),
                    )
                    existing_remote = None
                    reconcile_error: Exception | None = None
                    if callable(reconcile):
                        try:
                            existing_remote = await reconcile(job.batch_synthesis_id)
                        except (
                            AzureServiceError,
                            NetworkConnectError,
                            NetworkReadError,
                        ) as reconcile_exc:
                            reconcile_error = reconcile_exc
                    if existing_remote is not None:
                        expected_description = str(payload.get("description") or "")
                        actual_description = str(existing_remote.get("description") or "")
                        if not actual_description or actual_description != expected_description:
                            conflict = BatchRemoteConflictError(
                                job.batch_synthesis_id,
                                expected_identity=expected_description,
                                actual_identity=actual_description or "missing",
                            )
                            job.transition(JobStatus.FAILED)
                            job.error_code = conflict.code
                            job.error_message = str(conflict)[:500]
                            await self._offload(
                                self.repository.record_batch_remote_operation,
                                job_id=job.id,
                                synthesis_id=job.batch_synthesis_id,
                                payload_fingerprint=payload_fingerprint,
                                state="conflict",
                                attempt=operation_attempt,
                                provider_code=conflict.code,
                                provider_message=str(conflict),
                            )
                            await self._offload(self.repository.save_job, job)
                            return job
                        await self._offload(
                            self.repository.record_batch_remote_operation,
                            job_id=job.id,
                            synthesis_id=job.batch_synthesis_id,
                            payload_fingerprint=payload_fingerprint,
                            state="adopted_after_submit_timeout",
                            attempt=operation_attempt,
                            submitted_at=datetime.now(UTC).isoformat(),
                        )
                    else:
                        job.transition(JobStatus.RECOVERABLE_FAILED)
                        if callable(reconcile) and reconcile_error is None:
                            job.error_code = "BATCH_SUBMIT_CONFIRMED_ABSENT"
                            job.error_message = (
                                f"{type(exc).__name__}: {exc}. Azure confirmed that "
                                "the Batch operation does not exist; retry may safely PUT "
                                "the same operation id."
                            )[:500]
                            reconcile_state = "reconciled_absent"
                        else:
                            job.error_code = getattr(
                                reconcile_error or exc,
                                "code",
                                "BATCH_SUBMIT_TRANSIENT",
                            )
                            job.error_message = (
                                f"{type(exc).__name__}: {exc}. The Batch request and "
                                "follow-up reconciliation were not confirmed; retry will "
                                "GET before any PUT."
                            )[:500]
                            reconcile_state = "reconcile_unconfirmed"
                        await self._offload(
                            self.repository.record_batch_remote_operation,
                            job_id=job.id,
                            synthesis_id=job.batch_synthesis_id,
                            payload_fingerprint=payload_fingerprint,
                            state=reconcile_state,
                            attempt=operation_attempt,
                            provider_code=getattr(
                                reconcile_error or exc,
                                "code",
                                type(reconcile_error or exc).__name__,
                            ),
                            provider_message=str(reconcile_error or exc),
                        )
                        await self._offload(self.repository.save_job, job)
                        return job
                await self._offload(
                    self.repository.record_usage_event,
                    account_id=job.account_id,
                    job_id=job.id,
                    scope="batch-submitted",
                    text="".join(chunk.text for chunk in input_chunks),
                    mode=job.mode,
                    region=job.region,
                    voice_name=job.voice.short_name,
                    charge_basis="submitted",
                    logical_operation_id=(
                        f"{job.id}:batch:{job.batch_synthesis_id}"
                    ),
                    physical_attempt_id=f"batch:{job.batch_synthesis_id}",
                )
                job.batch_submitted = True
                await self._offload(
                    self.repository.record_batch_remote_operation,
                    job_id=job.id,
                    synthesis_id=job.batch_synthesis_id,
                    payload_fingerprint=payload_fingerprint,
                    state="submitted",
                    attempt=operation_attempt,
                    submitted_at=datetime.now(UTC).isoformat(),
                )
                await self._offload(
                    self.repository.save_job,
                    job,
                    command_state={
                        "waiting_gate": "batch_poll",
                        "current_stage": "batch_polling",
                        "remote_stage": "polling",
                    },
                )
            else:
                await self._offload(
                    self.repository.update_job_command_state,
                    job.id,
                    waiting_gate="batch_poll",
                    current_stage="batch_polling",
                    remote_stage="polling",
                )
            try:
                result = await batch.wait_for_result(job.batch_synthesis_id)
            except TimeoutError as exc:
                job.transition(JobStatus.RECOVERABLE_FAILED)
                job.error_code = "BATCH_POLL_TIMEOUT"
                job.error_message = f"{exc}。请稍后点击重试继续查询同一个 Azure Batch 任务。"[:500]
                await self._offload(
                    self.repository.record_batch_remote_operation,
                    job_id=job.id,
                    synthesis_id=job.batch_synthesis_id,
                    payload_fingerprint=payload_fingerprint,
                    state="polling_timeout",
                    attempt=operation_attempt,
                    provider_message=str(exc),
                )
                await self._offload(self.repository.save_job, job)
                return job
            except AuthenticationError as exc:
                self._mark_batch_auth_failed(job, account_snapshot.credential_id, exc)
                job.transition(JobStatus.FAILED)
                job.error_code = exc.code
                job.error_message = str(exc)[:500]
                await self._offload(self.repository.save_job, job)
                return job
            except BatchVoiceUnsupportedError as exc:
                self._mark_batch_unsupported(job, account_snapshot.credential_id, exc)
                job.transition(JobStatus.FAILED)
                job.error_code = exc.code
                job.error_message = str(exc)[:500]
                await self._offload(self.repository.save_job, job)
                return job
            except BatchJobExpiredError as exc:
                self._mark_batch_expired(job, account_snapshot.credential_id, exc)
                job.transition(JobStatus.RECOVERABLE_FAILED)
                job.error_code = exc.code
                job.error_message = (
                    f"{exc}. Retry will create a new Azure Batch synthesis and may "
                    "consume characters again."
                )[:500]
                await self._offload(
                    self.repository.record_batch_remote_operation,
                    job_id=job.id,
                    synthesis_id=exc.synthesis_id,
                    payload_fingerprint=payload_fingerprint,
                    state="expired",
                    attempt=operation_attempt,
                    terminal_at=datetime.now(UTC).isoformat(),
                    provider_code=exc.code,
                    provider_message=str(exc),
                    request_id=exc.request_id,
                    response_excerpt=exc.response_excerpt,
                )
                await self._offload(self.repository.save_job, job)
                return job
            except BatchSynthesisError as exc:
                # A terminal remote failure cannot be resumed by polling the
                # same synthesis id. Preserve the provider evidence, retire
                # the failed remote operation, and let the recovery action
                # create a fresh operation (or switch to REST/smaller chunks).
                self._mark_batch_transient(job, account_snapshot.credential_id, exc)
                await self._offload(
                    self.repository.record_stage_attempt,
                    job_id=job.id,
                    stage="batch_poll",
                    status="failed",
                    provider="azure-batch",
                    safe_details={
                        "synthesis_id": exc.synthesis_id,
                        "provider_code": exc.provider_code,
                        "provider_message": exc.provider_message[:500],
                        "request_id": exc.request_id,
                        "response_excerpt": exc.response_excerpt[:600],
                        "remote_terminal": True,
                    },
                    error_code=exc.code,
                    error_message=str(exc)[:500],
                )
                await self._offload(
                    self.repository.record_batch_remote_operation,
                    job_id=job.id,
                    synthesis_id=exc.synthesis_id,
                    payload_fingerprint=payload_fingerprint,
                    state="failed",
                    attempt=operation_attempt,
                    terminal_at=datetime.now(UTC).isoformat(),
                    provider_code=exc.provider_code or exc.code,
                    provider_message=exc.provider_message or str(exc),
                    request_id=exc.request_id,
                    response_excerpt=exc.response_excerpt,
                )
                job.batch_synthesis_id = None
                job.batch_submitted = False
                job.batch_result_url = None
                job.transition(JobStatus.RECOVERABLE_FAILED)
                job.error_code = exc.code
                job.error_message = (
                    f"{exc}. Azure Batch 已返回终止结果，旧远端任务不会重复轮询；"
                    "再次运行会创建新的 Batch 任务，建议先查看远端原因或切换 REST。"
                )[:500]
                await self._offload(self.repository.save_job, job)
                return job
            except (AzureServiceError, NetworkConnectError, NetworkReadError) as exc:
                self._mark_batch_transient(job, account_snapshot.credential_id, exc)
                job.transition(JobStatus.RECOVERABLE_FAILED)
                job.error_code = getattr(exc, "code", "BATCH_POLL_TRANSIENT")
                job.error_message = (
                    f"{type(exc).__name__}: {exc}. "
                    "Retry will continue polling the same Azure Batch synthesis."
                )[:500]
                await self._offload(
                    self.repository.record_batch_remote_operation,
                    job_id=job.id,
                    synthesis_id=job.batch_synthesis_id,
                    payload_fingerprint=payload_fingerprint,
                    state="poll_unconfirmed",
                    attempt=operation_attempt,
                    provider_code=getattr(exc, "code", type(exc).__name__),
                    provider_message=str(exc),
                )
                await self._offload(self.repository.save_job, job)
                return job
            job.batch_result_url = result.result_url
            await self._offload(
                self.repository.record_batch_remote_operation,
                job_id=job.id,
                synthesis_id=job.batch_synthesis_id,
                payload_fingerprint=payload_fingerprint,
                state="result_ready",
                attempt=operation_attempt,
            )
            job.batch_generation_seconds = result.elapsed_seconds
            if result.provider_reported_chars:
                await self._offload(
                    self.repository.update_usage_provider_reported_chars,
                    job_id=job.id,
                    scope="batch-submitted",
                    provider_reported_chars=result.provider_reported_chars,
                    logical_operation_id=(
                        f"{job.id}:batch:{job.batch_synthesis_id}"
                    ),
                )
            job.transition(JobStatus.DOWNLOADING)
            await self._offload(
                self.repository.save_job,
                job,
                command_state={
                    "waiting_gate": "batch_download",
                    "current_stage": "downloading",
                    "remote_stage": "completed",
                    "artifact_stage": "downloading",
                },
            )
            job_dir = self.jobs_root / job.id
            job_dir.mkdir(parents=True, exist_ok=True)
            results_zip = job_dir / "azure-results.zip"
            resume_manifest = job_dir / "azure-results.download.json"
            async with self.connection_budget.lease(8) as granted_connections:
                try:
                    download_kwargs: dict[str, object] = {"max_connections": granted_connections}
                    if "resume_manifest_path" in inspect.signature(
                        self.downloader.download
                    ).parameters:
                        download_kwargs["resume_manifest_path"] = resume_manifest
                    download = await self.downloader.download(
                        result.result_url,
                        results_zip,
                        **download_kwargs,
                    )
                except (
                    AzureServiceError,
                    NetworkConnectError,
                    NetworkReadError,
                    OSError,
                ) as exc:
                    job.transition(JobStatus.RECOVERABLE_FAILED)
                    job.error_code = "BATCH_RESULT_DOWNLOAD_FAILED"
                    job.error_message = (
                        f"{type(exc).__name__}: {exc}. Azure Batch result is ready; "
                        "retry will reuse the same synthesis task and download again."
                    )[:500]
                    await self._offload(self.repository.save_job, job)
                    return job
            job.batch_download_seconds = download.elapsed_seconds
            job.batch_download_method = download.method
            result_content_length = download.content_length or download.byte_size
            result_sha256 = download.sha256 or await self._offload(
                self.artifact_publisher.sha256,
                results_zip,
            )
            await self._offload(
                self.repository.record_batch_remote_operation,
                job_id=job.id,
                synthesis_id=job.batch_synthesis_id,
                payload_fingerprint=payload_fingerprint,
                state="downloaded",
                attempt=operation_attempt,
                result_etag=download.etag,
                result_content_length=result_content_length,
                result_sha256=result_sha256,
            )
            job.transition(JobStatus.VALIDATING)
            await self._offload(self.repository.save_job, job)
            word_paths, verified_members = await self._offload(
                self._extract,
                job,
                chunks,
                results_zip,
                input_sequences,
            )
            await self._offload(self.repository.refresh_job_counts, job.id)
            chunks = await self._offload(self.repository.list_chunks, job.id)
            job = await self._offload(self.repository.get_job, job.id)
            results_complete = job.completed_chunks == job.total_chunks
            await self._offload(
                self.repository.record_batch_remote_operation,
                job_id=job.id,
                synthesis_id=job.batch_synthesis_id,
                payload_fingerprint=payload_fingerprint,
                state="validated" if results_complete else "results_incomplete",
                attempt=operation_attempt,
                result_etag=download.etag,
                result_content_length=result_content_length,
                result_sha256=result_sha256,
                verified_members=verified_members,
            )
            if not results_complete:
                missing = [
                    str(chunk.sequence)
                    for chunk in chunks
                    if chunk.status != ChunkStatus.COMPLETED
                ]
                job.transition(JobStatus.RECOVERABLE_FAILED)
                job.error_code = "INCOMPLETE_BATCH_RESULTS"
                job.error_message = (
                    "Azure Batch returned incomplete audio results; "
                    f"missing audio sequences: {', '.join(missing) or 'unknown'}"
                )[:500]
                await self._offload(self.repository.save_job, job)
                return job
            self._mark_batch_supported(
                job,
                account_snapshot.credential_id,
                len(word_paths),
                len(chunks),
            )
            results_zip.unlink(missing_ok=True)
            self._batch_input_map_path(job).unlink(missing_ok=True)
            job.transition(JobStatus.MERGING)
            await self._offload(self.repository.save_job, job)
            extension = output_extension(job.voice.output_format)
            safe_name = safe_output_name(job.display_name)
            merged_path = job.output_dir / f"{safe_name}_full{extension}"
            audio_parts = [
                AudioPart(chunk.sequence, chunk.output_path)
                for chunk in chunks
                if chunk.output_path
            ]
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
                        azure_word_paths=word_paths,
                        progress_callback=on_alignment_progress,
                    )
            except Exception as exc:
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

    def _mark_batch_unsupported(
        self,
        job: Job,
        account_scope: str,
        exc: BatchVoiceUnsupportedError,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        self.batch_capability_cache.mark_unsupported(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            str(exc),
            account_scope=account_scope,
        )

    def _mark_batch_auth_failed(
        self,
        job: Job,
        account_scope: str,
        exc: AuthenticationError,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        self.batch_capability_cache.mark_auth_failed(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            str(exc),
            account_scope=account_scope,
        )

    def _mark_batch_supported(
        self,
        job: Job,
        account_scope: str,
        word_path_count: int,
        chunk_count: int,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        if chunk_count > 0 and word_path_count == chunk_count:
            reason = "Batch succeeded with complete word boundary files"
        else:
            reason = (
                "Batch audio succeeded; word boundary was incomplete and may require "
                "local alignment"
            )
        self.batch_capability_cache.mark_supported(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            reason,
            account_scope=account_scope,
        )

    def _mark_batch_transient(
        self,
        job: Job,
        account_scope: str,
        exc: Exception,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        self.batch_capability_cache.mark_transient_failed(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            str(exc),
            account_scope=account_scope,
        )

    def _mark_batch_expired(
        self,
        job: Job,
        account_scope: str,
        exc: BatchJobExpiredError,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        self.batch_capability_cache.mark_expired_job(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            str(exc),
            account_scope=account_scope,
            request_id=exc.request_id or "",
        )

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
                    "waiting_gate": "batch_create",
                    "position_hint": 0,
                    "current_stage": "batch_reconciling",
                    "local_stage": "running",
                    "remote_stage": "reconciling",
                    "artifact_stage": "pending",
                },
            )

    @staticmethod
    def _payload(job: Job, chunks) -> dict[str, object]:
        identity_material = "|".join(
            f"{chunk.sequence}:{chunk.text_sha256}:{chunk.ssml_sha256}"
            for chunk in chunks
        )
        identity = hashlib.sha256(identity_material.encode("utf-8")).hexdigest()[:24]
        return {
            "description": (
                f"SuPeiYin/{identity}/{job.id}/"
                f"{safe_output_name(job.display_name)[:80]}"
            ),
            "inputKind": "SSML",
            "inputs": [
                {"content": build_ssml(chunk.text, language=job.language, settings=job.voice)}
                for chunk in chunks
            ],
            "properties": {
                "outputFormat": job.voice.output_format.value,
                "wordBoundaryEnabled": True,
                "sentenceBoundaryEnabled": True,
                "concatenateResult": False,
                "decompressOutputFiles": False,
            },
        }

    def _extract(
        self,
        job: Job,
        chunks,
        results_zip: Path,
        input_sequences: list[int] | None = None,
    ) -> tuple[dict[int, Path], list[dict[str, object]]]:
        extension = output_extension(job.voice.output_format)
        chunks_dir = self.jobs_root / job.id / "chunks"
        chunks_dir.mkdir(parents=True, exist_ok=True)
        input_sequences = input_sequences or [chunk.sequence for chunk in chunks]
        remote_sequence_by_chunk = {
            sequence: index for index, sequence in enumerate(input_sequences, start=1)
        }
        word_paths: dict[int, Path] = {}
        verified_members: list[dict[str, object]] = []
        with zipfile.ZipFile(results_zip) as archive:
            if archive.testzip() is not None:
                raise ValueError("Azure Batch result ZIP is corrupt")
            audio_members, word_members = validate_batch_zip_members(
                archive,
                extension,
                expected_count=len(input_sequences),
            )
            word_members_by_sequence = {
                _member_sequence(member): member for member in word_members
            }
            audio_members_by_sequence = {
                _member_sequence(member): member for member in audio_members
            }
            summary_member = next(
                (
                    member
                    for member in archive.namelist()
                    if PurePosixPath(member).name.lower() == "summary.json"
                ),
                None,
            )
            summary_results = self._read_summary_results(archive, summary_member)
            if summary_member is not None:
                summary_path = (
                    chunks_dir.parent / f"batch-summary-{job.batch_synthesis_id}.json"
                )
                verified_members.append(
                    self._copy_member(
                        job.id,
                        archive,
                        summary_member,
                        summary_path,
                        artifact_kind="batch_summary_member",
                        source_sequence=0,
                        remote_sequence=0,
                    )
                )
            for chunk in chunks:
                remote_sequence = remote_sequence_by_chunk.get(chunk.sequence)
                # Completed chunks from an earlier Batch operation are retained;
                # a replacement Batch result only contains the missing inputs.
                if remote_sequence is None:
                    continue
                audio_path = chunks_dir / f"{chunk.sequence:04d}{extension}"
                word_path = chunks_dir / f"{chunk.sequence:04d}.word.json"
                audio_member = audio_members_by_sequence.get(f"{remote_sequence:04d}")
                summary_entry = (
                    summary_results[remote_sequence - 1]
                    if summary_results is not None
                    and remote_sequence <= len(summary_results)
                    else None
                )
                if summary_results is not None and summary_entry is None:
                    self._mark_missing_batch_chunk(
                        chunk,
                        error_code="BATCH_SUMMARY_INPUT_MISSING",
                        error_message=(
                            "Azure Batch summary did not include a result for this input"
                        ),
                    )
                    continue
                if summary_entry is not None and not self._summary_succeeded(summary_entry):
                    self._mark_missing_batch_chunk(
                        chunk,
                        error_code="BATCH_INPUT_FAILED",
                        error_message=self._summary_failure_message(summary_entry),
                    )
                    continue
                if not audio_member:
                    self._mark_missing_batch_chunk(
                        chunk,
                        error_code="BATCH_AUDIO_MISSING",
                        error_message=(
                            "Azure Batch result did not include audio for this input"
                        ),
                    )
                    continue
                expected_audio_name = (
                    str(summary_entry.get("audioFileName") or "")
                    if summary_entry is not None
                    else ""
                )
                if expected_audio_name and (
                    PurePosixPath(expected_audio_name).name.lower()
                    != PurePosixPath(audio_member).name.lower()
                ):
                    self._mark_missing_batch_chunk(
                        chunk,
                        error_code="BATCH_AUDIO_IDENTITY_MISMATCH",
                        error_message=(
                            "Azure Batch summary audio identity does not match the ZIP member"
                        ),
                    )
                    continue
                verified_members.append(
                    self._copy_member(
                    job.id,
                    archive,
                    audio_member,
                    audio_path,
                    artifact_kind="batch_audio_member",
                        source_sequence=chunk.sequence,
                        remote_sequence=remote_sequence,
                    )
                )
                word_member = word_members_by_sequence.get(f"{remote_sequence:04d}")
                if word_member:
                    verified_members.append(
                        self._copy_member(
                            job.id,
                            archive,
                            word_member,
                            word_path,
                            artifact_kind="batch_timing_member",
                            source_sequence=chunk.sequence,
                            remote_sequence=remote_sequence,
                        )
                    )
                    word_paths[chunk.sequence] = word_path
                info = validate_audio(audio_path)
                chunk.output_path = audio_path
                chunk.byte_size = info.byte_size
                chunk.duration_ms = round(info.duration_seconds * 1_000)
                chunk.error_code = None
                chunk.error_message = None
                chunk.status = ChunkStatus.COMPLETED
                self.repository.save_chunk(chunk)
        return word_paths, verified_members

    @staticmethod
    def _read_summary_results(
        archive: zipfile.ZipFile,
        summary_member: str | None,
    ) -> list[dict[str, object]] | None:
        if summary_member is None:
            return None
        try:
            payload = json.loads(archive.read(summary_member).decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Azure Batch summary.json is not valid UTF-8 JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("Azure Batch summary.json must contain an object")
        results = payload.get("results")
        if results is None:
            return None
        if not isinstance(results, list) or any(not isinstance(item, dict) for item in results):
            raise ValueError("Azure Batch summary results must be an array of objects")
        return results

    @staticmethod
    def _summary_succeeded(entry: dict[str, object]) -> bool:
        return str(entry.get("status") or "").strip().lower() in {
            "success",
            "succeeded",
        }

    @staticmethod
    def _summary_failure_message(entry: dict[str, object]) -> str:
        error = entry.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or "Azure Batch input failed")
            message = str(error.get("message") or "")
            return f"{code}: {message}"[:500]
        return f"Azure Batch input status: {entry.get('status') or 'unknown'}"[:500]

    def _mark_missing_batch_chunk(
        self,
        chunk,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        chunk.output_path = None
        chunk.byte_size = None
        chunk.duration_ms = None
        chunk.audio_sha256 = None
        chunk.request_id = None
        chunk.error_code = error_code
        chunk.error_message = error_message[:500]
        chunk.status = ChunkStatus.FAILED_RETRYABLE
        self.repository.save_chunk(chunk)

    def _batch_input_map_path(self, job: Job) -> Path:
        return self.jobs_root / job.id / "batch-input-map.json"

    def _read_batch_input_map(self, job: Job) -> list[int] | None:
        path = self._batch_input_map_path(job)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("synthesis_id") != job.batch_synthesis_id:
            return None
        values = payload.get("input_sequences")
        if not isinstance(values, list) or not values:
            return None
        try:
            return [int(value) for value in values]
        except (TypeError, ValueError):
            return None

    def _write_batch_input_map(self, job: Job, input_sequences: list[int]) -> None:
        path = self._batch_input_map_path(job)
        path.parent.mkdir(parents=True, exist_ok=True)
        part_path = path.with_suffix(path.suffix + ".part")
        part_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "synthesis_id": job.batch_synthesis_id,
                    "input_sequences": [int(value) for value in input_sequences],
                    "created_at": datetime.now(UTC).isoformat(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        atomic_replace(part_path, path)

    def _copy_member(
        self,
        job_id: str,
        archive: zipfile.ZipFile,
        member: str,
        output_path: Path,
        *,
        artifact_kind: str,
        source_sequence: int,
        remote_sequence: int,
    ) -> dict[str, object]:
        part_path = self.artifact_publisher.staging_path(output_path)
        part_path.unlink(missing_ok=True)
        try:
            with archive.open(member) as source, part_path.open("wb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
                destination.flush()
                os.fsync(destination.fileno())
            validator = (
                validate_audio
                if artifact_kind == "batch_audio_member"
                else self._validate_json_member
            )
            published_path = self.artifact_publisher.publish(
                job_id=job_id,
                artifact_kind=artifact_kind,
                prepared_path=part_path,
                destination_path=output_path,
                validator=validator,
            )
            return {
                "name": member,
                "source_sequence": source_sequence,
                "remote_sequence": remote_sequence,
                "artifact_kind": artifact_kind,
                "byte_size": published_path.stat().st_size,
                "sha256": self.artifact_publisher.sha256(output_path),
            }
        except PermissionError:
            raise
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _validate_json_member(path: Path) -> object:
        return json.loads(Path(path).read_text(encoding="utf-8"))
