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
from supeiyin.engine.base_runner import BaseSynthesisRunner
from supeiyin.engine.batch_archive import (
    BatchArchiveMixin,
    _is_safe_zip_member,
    _member_sequence,
    validate_batch_zip_members,
)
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
    RateLimitError,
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
from supeiyin.subtitles.failure import (
    apply_subtitle_failure_diagnostics,
    diagnostics_for_subtitle_error,
)
from supeiyin.subtitles.pipeline import SubtitlePipeline
from supeiyin.subtitles.service import SubtitleService
from supeiyin.text.ssml import build_ssml

BatchFactory = Callable[[str, str], BatchClient]


class BatchJobRunner(BatchArchiveMixin, BaseSynthesisRunner):
    _running_command_state: dict[str, object] = {
        "queue_reason": "running",
        "waiting_gate": "batch_create",
        "position_hint": 0,
        "current_stage": "batch_reconciling",
        "local_stage": "running",
        "remote_stage": "reconciling",
        "artifact_stage": "pending",
    }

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
            pass_batch_cache_to_preparer=False,
            database_executor=database_executor,
        )
        self.connection_budget = connection_budget
        self.batch_factory = batch_factory or BatchClient
        self.downloader = downloader or default_batch_downloader(max_connections=8)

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
            pending_chunks = [chunk for chunk in chunks if chunk.status != ChunkStatus.COMPLETED]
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
                int(remote_operation.get("attempt", 0) or 0) + 1 if remote_operation else 1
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
                except (AzureServiceError, NetworkConnectError, NetworkReadError, RateLimitError) as exc:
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
                    job.error_message = (f"{exc}. 已停止提交，避免覆盖已有 Azure Batch 任务。")[
                        :500
                    ]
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
                except (AzureServiceError, NetworkConnectError, NetworkReadError, RateLimitError) as exc:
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
            # Both a confirmed PUT and GET adoption refer to the same remote
            # operation. Reconcile its ledger entry on every resume; the remote
            # ID makes this idempotent even after a crash between these writes.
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
                logical_operation_id=f"{job.id}:batch:{job.batch_synthesis_id}",
                physical_attempt_id=f"batch:{job.batch_synthesis_id}",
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
            except (AzureServiceError, NetworkConnectError, NetworkReadError, RateLimitError) as exc:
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
                    logical_operation_id=(f"{job.id}:batch:{job.batch_synthesis_id}"),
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
                    if (
                        "resume_manifest_path"
                        in inspect.signature(self.downloader.download).parameters
                    ):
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
                    str(chunk.sequence) for chunk in chunks if chunk.status != ChunkStatus.COMPLETED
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
            extension = output_extension(job.voice.output_format)
            audio_parts = [
                AudioPart(chunk.sequence, chunk.output_path)
                for chunk in chunks
                if chunk.output_path
            ]
            return await self._finalize_audio_and_subtitles(
                job=job,
                chunks=chunks,
                audio_parts=audio_parts,
                extension=extension,
                azure_word_paths=word_paths,
                merge_fn=merge_audio,
                validate_fn=validate_audio,
            )
