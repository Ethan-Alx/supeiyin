from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Mapping
from contextlib import suppress
from csv import DictWriter
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from supeiyin import __version__
from supeiyin.accounts.azure import VoiceCatalogClient
from supeiyin.accounts.credentials import CredentialStore
from supeiyin.accounts.voice_cache import VoiceCatalogCache
from supeiyin.alignment.runtime import AlignmentRuntimeManager, AlignmentRuntimeStatus
from supeiyin.api.lifecycle import LifecycleRegistry
from supeiyin.build_identity import current_build_identity
from supeiyin.config.feature_flags import FeatureFlagRegistry, feature_flags_path
from supeiyin.diagnostics.bundle import create_diagnostic_bundle
from supeiyin.diagnostics.event_loop import EventLoopLagMonitor
from supeiyin.diagnostics.preflight import PreflightDiagnostics, PreflightRequest
from supeiyin.diagnostics.startup import StartupTimingRecorder
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import (
    AccountUsageSummary,
    AudioArtifact,
    AzureAccount,
    Chunk,
    ChunkStatus,
    InvalidTransition,
    Job,
    JobCreate,
    JobStageAttempt,
    JobStatus,
    OutputFormat,
    SubtitleArtifact,
    SubtitleStatus,
    TimingCandidate,
    TtsMode,
    VoiceSettings,
)
from supeiyin.domain.voice_capabilities import voice_capabilities
from supeiyin.engine.coordinator import JobCoordinator
from supeiyin.engine.errors import (
    AuthenticationError,
    AzureServiceError,
    NetworkConnectError,
    NetworkReadError,
    RateLimitError,
)
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.engine.rest import RestSynthesizer
from supeiyin.media.atomic import atomic_replace
from supeiyin.persistence.executor import shared_database_executor
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.bundle_import import load_bundle_entry_async, preview_bundle_async
from supeiyin.subtitles.pipeline import SubtitlePipeline
from supeiyin.text.ssml import build_ssml

_PROCESS_STARTED_MONOTONIC = time.monotonic()


def _idempotent_job_id(kind: str, client_request_id: str | None) -> str | None:
    if not client_request_id:
        return None
    digest = hashlib.sha256(f"{kind}:{client_request_id}".encode()).hexdigest()[:24]
    return f"job_request_{digest}"


def _payload_fingerprint(payload: BaseModel) -> str:
    """Hash the accepted command payload, excluding the idempotency key itself."""
    body = payload.model_dump(mode="json", exclude={"client_request_id"})
    canonical = json.dumps(
        body,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _check_existing_command(
    repository: Repository,
    *,
    scope: str,
    client_request_id: str | None,
    payload_fingerprint: str,
) -> Job | None:
    if not client_request_id:
        return None
    command = repository.get_job_command(scope, client_request_id)
    if command is None:
        return None
    if command["payload_fingerprint"] != payload_fingerprint:
        raise HTTPException(
            status_code=409,
            detail=("client_request_id 已被另一份请求占用；请使用新的请求 ID，不会覆盖原任务。"),
        )
    try:
        return repository.get_job(str(command["job_id"]))
    except KeyError as exc:
        # A command row without its job is an integrity problem; do not silently
        # create a second remote operation under the same idempotency key.
        raise HTTPException(
            status_code=409,
            detail="client_request_id 记录存在但关联任务缺失，请先导出诊断包。",
        ) from exc


class VoicePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    short_name: str = Field(min_length=1, max_length=160)
    output_format: OutputFormat
    rate: float = Field(default=1.0, ge=0.5, le=2.0)
    pitch_hz: int = Field(default=0, ge=-50, le=50)
    volume: float = Field(default=1.0, ge=0.1, le=2.0)
    style: str = Field(default="default", min_length=1, max_length=100)
    style_degree: float = Field(default=1.0, ge=0.01, le=2.0)


class CreateJobPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=180)
    mode: TtsMode
    language: str = Field(min_length=2, max_length=20)
    account_id: str = Field(min_length=1, max_length=100)
    region: str = Field(min_length=1, max_length=60)
    voice: VoicePayload
    input_path: Path | None = None
    input_text: str | None = Field(default=None, max_length=2_000_000)
    output_dir: Path
    clean_redundant_whitespace: bool = False
    subtitle_requested: bool = True
    client_request_id: str | None = Field(
        default=None,
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )


class CreateAccountPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=100)
    region: str = Field(min_length=1, max_length=60)
    api_key: str = Field(min_length=1, max_length=4_096)
    initial_billable_characters: int = Field(default=0, ge=0)
    quota_characters: int = Field(default=2_000_000, ge=1)
    reset_cycle: str = Field(default="none", min_length=1, max_length=40)
    note: str = Field(default="", max_length=500)
    client_request_id: str | None = Field(
        default=None,
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )


class UpdateAccountPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    region: str | None = Field(default=None, min_length=1, max_length=60)
    api_key: str | None = Field(default=None, min_length=1, max_length=4_096)
    enabled: bool | None = None
    initial_billable_characters: int | None = Field(default=None, ge=0)
    quota_characters: int | None = Field(default=None, ge=1)
    reset_cycle: str | None = Field(default=None, min_length=1, max_length=40)
    note: str | None = Field(default=None, max_length=500)


class UsageAdjustmentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    characters: int
    note: str = Field(default="", max_length=500)

    @field_validator("characters")
    @classmethod
    def validate_non_zero_characters(cls, value: int) -> int:
        if value == 0:
            raise ValueError("characters must not be zero")
        return value


class QuotaPeriodResetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    opening_balance: int = Field(default=0, ge=0)
    timezone: str = Field(default="UTC", min_length=1, max_length=80)


class JobPreflightPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str = Field(min_length=2, max_length=20)
    input_path: Path | None = None
    input_text: str | None = Field(default=None, max_length=2_000_000)
    clean_redundant_whitespace: bool = False
    account_id: str | None = None
    voice: VoicePayload | None = None
    mode: TtsMode | None = None
    output_dir: Path | None = None
    task_name: str | None = Field(default=None, max_length=200)
    subtitle_requested: bool = True


class PreviewVoicePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str = Field(min_length=2, max_length=20)
    voice: VoicePayload
    text: str | None = Field(default=None, max_length=200)


class RebuildSubtitlesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force_local: bool = False
    clear_cache: bool = False
    low_confidence_only: bool = False
    relayout_only: bool = False


class RuntimeRepairPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prefer_cuda: bool | None = None
    model: str = Field(default="base", pattern=r"^[A-Za-z0-9._-]{1,40}$")


class ArtifactSaveAsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    destination_path: Path


class SubtitleBundlePreviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_path: Path
    input_path: Path | None = None
    input_text: str | None = Field(default=None, max_length=2_000_000)


class CreateSubtitleJobPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=180)
    language: str = Field(min_length=2, max_length=20)
    audio_path: Path | None = None
    timing_bundle_path: Path | None = None
    bundle_entry_id: str | None = Field(default=None, pattern=r"^\d{1,4}$")
    bundle_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    input_path: Path | None = None
    input_text: str | None = Field(default=None, max_length=2_000_000)
    output_dir: Path
    client_request_id: str | None = Field(
        default=None,
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )


class JobSubmitter(Protocol):
    def submit(self, job_id: str) -> None: ...

    def pause(self, job_id: str) -> Job: ...

    def resume(self, job_id: str) -> Job: ...

    def cancel(self, job_id: str) -> Job: ...

    def retry(self, job_id: str) -> Job: ...

    def save_locked_artifact_as(self, job_id: str, destination_path: Path) -> Job: ...

    def recover_missing(self, job_id: str) -> Job: ...

    def rebuild_subtitles(
        self,
        job_id: str,
        *,
        force_local: bool = False,
        clear_cache: bool = False,
        low_confidence_only: bool = False,
        relayout_only: bool = False,
    ) -> Job: ...

    def preview_subtitle_recovery(
        self,
        job_id: str,
        **options: bool,
    ) -> dict[str, object]: ...

    def delete(self, job_id: str) -> None: ...


def _capabilities_for_job(
    job: Job,
    repository: Repository,
    batch_capability_cache: BatchCapabilityCache | None = None,
    *,
    account_scope: str | None = None,
    account_scope_loaded: bool = False,
):
    capabilities = voice_capabilities(job.voice.short_name)
    if not account_scope_loaded:
        try:
            account_scope = repository.get_account_snapshot_for_job(job.id).credential_id
        except KeyError:
            account_scope = None
    if batch_capability_cache is not None:
        cached = batch_capability_cache.lookup(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            account_scope=account_scope,
        )
        if cached and cached.state == "unsupported":
            capabilities = replace(
                capabilities,
                supports_batch=False,
                batch_state="unsupported",
                batch_warning=cached.reason,
            )
        elif cached and cached.state == "auth_failed":
            capabilities = replace(
                capabilities,
                supports_batch=False,
                batch_state="auth_failed",
                batch_warning=cached.reason,
            )
        elif cached and cached.state in {
            "supported",
            "live_supported",
            "static_supported",
        }:
            capabilities = replace(
                capabilities,
                supports_batch=True,
                recommended_mode="batch",
                batch_state="live_supported" if cached.state == "supported" else cached.state,
                batch_warning=cached.reason,
            )
    return capabilities


def _serialize_job(
    job: Job,
    repository: Repository,
    batch_capability_cache: BatchCapabilityCache | None = None,
    *,
    include_chunks: bool = True,
    include_quality: bool = True,
    command: dict[str, object] | None = None,
    command_loaded: bool = False,
    summary_context: Mapping[str, object] | None = None,
    feature_flags: FeatureFlagRegistry | None = None,
) -> dict[str, object]:
    feature_flags = feature_flags or FeatureFlagRegistry(
        feature_flags_path(repository.database_path.parent)
    )
    if summary_context is None:
        capabilities = _capabilities_for_job(job, repository, batch_capability_cache)
        audio_artifact = repository.get_audio_artifact(job.id)
        subtitle_artifact = repository.get_subtitle_artifact(job.id)
    else:
        capabilities = _capabilities_for_job(
            job,
            repository,
            batch_capability_cache,
            account_scope=(
                str(summary_context["account_scope"])
                if summary_context.get("account_scope") is not None
                else None
            ),
            account_scope_loaded=True,
        )
        audio_artifact = summary_context.get("audio_artifact")
        subtitle_artifact = summary_context.get("subtitle_artifact")
        if not isinstance(audio_artifact, AudioArtifact):
            raise TypeError(f"missing audio summary projection for {job.id}")
        if not isinstance(subtitle_artifact, SubtitleArtifact):
            raise TypeError(f"missing subtitle summary projection for {job.id}")
    chunks = repository.list_chunks(job.id) if include_chunks and job.total_chunks else []
    request_attempts = (
        sum(chunk.attempt for chunk in chunks)
        if include_chunks
        else (
            int(summary_context.get("request_attempts", 0))
            if summary_context is not None
            else repository.chunk_attempt_sum(job.id)
        )
    )
    duration_ms = audio_artifact.duration_ms or sum(chunk.duration_ms or 0 for chunk in chunks)
    audio_duration_seconds = duration_ms / 1_000 if duration_ms else None
    real_time_factor = (
        job.batch_generation_seconds / audio_duration_seconds
        if job.batch_generation_seconds is not None and audio_duration_seconds
        else None
    )
    now = datetime.now(UTC)
    if command is None and not command_loaded:
        command = repository.get_job_command_for_job(job.id)

    def chunk_elapsed_seconds(chunk: Chunk) -> float | None:
        if chunk.request_started_at is None:
            return None
        end = chunk.last_byte_at or (
            now if chunk.status == ChunkStatus.RUNNING else chunk.request_started_at
        )
        return max(0.0, round((end - chunk.request_started_at).total_seconds(), 3))

    return {
        "schema_version": 2,
        "job_kind": (
            "subtitle_only"
            if job.account_id == "local-subtitle" or job.voice.short_name == "local-subtitle-only"
            else "synthesis"
        ),
        "id": job.id,
        "display_name": job.display_name,
        "mode": job.mode.value,
        "language": job.language,
        "account_id": job.account_id,
        "region": job.region,
        "voice": {
            "short_name": job.voice.short_name,
            "output_format": job.voice.output_format.value,
            "rate": job.voice.rate,
            "pitch_hz": job.voice.pitch_hz,
            "volume": job.voice.volume,
            "style": job.voice.style,
            "style_degree": job.voice.style_degree,
        },
        "input_path": str(job.input_path),
        "output_dir": str(job.output_dir),
        "subtitle_requested": job.subtitle_requested,
        "status": job.status.value,
        "desired_state": job.desired_state.value,
        "revision": job.revision,
        "total_chunks": job.total_chunks,
        "completed_chunks": job.completed_chunks,
        "failed_chunks": job.failed_chunks,
        "input_characters": job.input_characters,
        "merged_path": str(job.merged_path) if job.merged_path else None,
        "srt_path": str(job.srt_path) if job.srt_path else None,
        "zip_path": str(job.zip_path) if job.zip_path else None,
        "subtitle_source": job.subtitle_source,
        "subtitle_status": job.subtitle_status.value,
        "audio_artifact": {
            "status": audio_artifact.status.value,
            "merged_path": (
                str(audio_artifact.merged_path) if audio_artifact.merged_path else None
            ),
            "total_chunks": audio_artifact.total_chunks,
            "completed_chunks": audio_artifact.completed_chunks,
            "failed_chunks": audio_artifact.failed_chunks,
            "duration_ms": audio_artifact.duration_ms,
            "updated_at": audio_artifact.updated_at.isoformat(),
        },
        "subtitle_artifact": {
            "status": subtitle_artifact.status.value,
            "source": subtitle_artifact.source,
            "timing_source": subtitle_artifact.timing_source,
            "srt_path": (str(subtitle_artifact.srt_path) if subtitle_artifact.srt_path else None),
            "pipeline_version": subtitle_artifact.pipeline_version,
            "cache_hit": subtitle_artifact.cache_hit,
            "updated_at": subtitle_artifact.updated_at.isoformat(),
        },
        "subtitle_pipeline_version": job.subtitle_pipeline_version,
        "subtitle_timing_source": job.subtitle_timing_source,
        "subtitle_quality": (
            job.subtitle_quality
            if include_quality
            else _summarize_subtitle_quality(job.subtitle_quality)
        ),
        "error_code": job.error_code,
        "error_message": job.error_message,
        "batch_synthesis_id": job.batch_synthesis_id,
        "batch_submitted": job.batch_submitted,
        "batch_generation_seconds": job.batch_generation_seconds,
        "batch_download_seconds": job.batch_download_seconds,
        "batch_download_method": job.batch_download_method,
        "voice_family": capabilities.voice_family,
        "supports_batch": capabilities.supports_batch,
        "recommended_mode": capabilities.recommended_mode,
        "batch_state": capabilities.batch_state,
        "batch_warning": capabilities.batch_warning,
        "input_count": job.total_chunks,
        "audio_duration_seconds": audio_duration_seconds,
        "real_time_factor": real_time_factor,
        "request_attempts": request_attempts,
        "feature_flags": feature_flags.snapshot(job.id, account_id=job.account_id),
        "timing_metrics": _job_timing_metrics(
            job,
            chunks=chunks,
            audio_updated_at=audio_artifact.updated_at,
            subtitle_updated_at=subtitle_artifact.updated_at,
        )
        if include_chunks
        else None,
        **(
            {
                "chunk_summaries": [
                    {
                        "sequence": chunk.sequence,
                        "status": chunk.status.value,
                        "attempt": chunk.attempt,
                        "duration_ms": chunk.duration_ms,
                        "request_id": chunk.request_id,
                        "request_started_at": (
                            chunk.request_started_at.isoformat()
                            if chunk.request_started_at
                            else None
                        ),
                        "first_byte_at": (
                            chunk.first_byte_at.isoformat() if chunk.first_byte_at else None
                        ),
                        "last_byte_at": (
                            chunk.last_byte_at.isoformat() if chunk.last_byte_at else None
                        ),
                        "received_bytes": chunk.received_bytes,
                        "active_elapsed_seconds": chunk_elapsed_seconds(chunk),
                        "error_code": chunk.error_code,
                    }
                    for chunk in chunks
                ],
            }
            if include_chunks
            else {}
        ),
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
        "queue": {
            "client_request_id": command.get("client_request_id") if command else None,
            "accepted_at": command.get("accepted_at") if command else job.created_at.isoformat(),
            "queue_since": command.get("queue_since") if command else job.created_at.isoformat(),
            "queue_reason": command.get("queue_reason") if command else None,
            "waiting_gate": command.get("waiting_gate") if command else None,
            "position_hint": command.get("position_hint") if command else None,
            "current_stage": command.get("current_stage") if command else job.status.value,
            "local_stage": command.get("local_stage") if command else job.status.value,
            "remote_stage": command.get("remote_stage") if command else None,
            "artifact_stage": command.get("artifact_stage") if command else None,
        },
    }


async def _serialize_job_async(
    job: Job,
    repository: Repository,
    batch_capability_cache: BatchCapabilityCache | None = None,
    *,
    include_chunks: bool = True,
    include_quality: bool = True,
    command: dict[str, object] | None = None,
) -> dict[str, object]:
    """Serialize a job without running SQLite work on the ASGI event loop.

    ``_serialize_job`` deliberately remains synchronous because it is also used
    by background workers and tests.  HTTP handlers must use this adapter: a
    job detail contains several artifact/chunk queries and can otherwise hold
    the single Uvicorn event loop behind a SQLite busy timeout while another
    request is trying to refresh the task list or accept a new command.
    """

    return await shared_database_executor().run(
        _serialize_job,
        job,
        repository,
        batch_capability_cache,
        include_chunks=include_chunks,
        include_quality=include_quality,
        command=command,
    )


def _serialize_stage_attempt(stage_attempt: JobStageAttempt) -> dict[str, object]:
    return {
        "id": stage_attempt.id,
        "job_id": stage_attempt.job_id,
        "stage": stage_attempt.stage,
        "attempt": stage_attempt.attempt,
        "status": stage_attempt.status,
        "provider": stage_attempt.provider,
        "started_at": stage_attempt.started_at.isoformat(),
        "finished_at": (
            stage_attempt.finished_at.isoformat() if stage_attempt.finished_at is not None else None
        ),
        "elapsed_ms": stage_attempt.elapsed_ms,
        "safe_details": stage_attempt.safe_details,
        "error_code": stage_attempt.error_code,
        "error_message": stage_attempt.error_message,
    }


def _serialize_timing_candidate(candidate: TimingCandidate) -> dict[str, object]:
    return {
        "id": candidate.id,
        "job_id": candidate.job_id,
        "provider": candidate.provider,
        "scope": candidate.scope,
        "language": candidate.language,
        "confidence": candidate.confidence,
        "anchor_count": candidate.anchor_count,
        "max_anchor_chars": candidate.max_anchor_chars,
        "max_anchor_seconds": candidate.max_anchor_seconds,
        "rejected_reason": candidate.rejected_reason,
        "quality": candidate.quality,
        "artifact_path": str(candidate.artifact_path) if candidate.artifact_path else None,
        "created_at": candidate.created_at.isoformat(),
    }


def _summarize_subtitle_quality(quality: dict[str, object] | None) -> dict[str, object] | None:
    if not isinstance(quality, dict):
        return None
    timing_trust = quality.get("timing_trust")
    timing_candidates = quality.get("timing_candidates")
    alignment_runtime = quality.get("alignment_runtime")
    layout_quality = quality.get("layout_quality")
    return {
        "quality_level": quality.get("quality_level"),
        "subtitle_renderer": quality.get("subtitle_renderer"),
        "alignment_progress": quality.get("alignment_progress"),
        "timing_trust": timing_trust if isinstance(timing_trust, dict) else None,
        "timing_candidates": (
            list(timing_candidates)[:3] if isinstance(timing_candidates, list) else []
        ),
        "alignment_runtime": alignment_runtime if isinstance(alignment_runtime, dict) else None,
        "source_coverage": quality.get("source_coverage"),
        "mapping_confidence": quality.get("mapping_confidence"),
        "max_chars": quality.get("max_chars"),
        "warnings": list(quality.get("warnings") or [])[:5],
        "hard_issues": list(quality.get("hard_issues") or [])[:3],
        "layout_quality": layout_quality if isinstance(layout_quality, dict) else None,
        "short_cue_ratio": quality.get("short_cue_ratio"),
        "cue_density_per_minute": quality.get("cue_density_per_minute"),
        # Missing measurements remain absent, including explicit legacy nulls.
        # A recorded zero is a real measurement and must still be returned.
        **{
            name: int(quality[name])
            for name in (
                "word_split_count", "overlap_count", "flash_count", "hard_issue_count",
                "large_gap_count", "max_gap_ms", "language_unit_break_count",
                "line_width_violation_count", "flicker_cue_count",
            )
            if quality.get(name) is not None
        },
    }


def _audio_artifact_status(job: Job) -> str:
    if job.merged_path:
        return "completed"
    if job.status == JobStatus.RECOVERABLE_FAILED:
        return "recoverable_failed"
    if job.status in {JobStatus.FAILED, JobStatus.INTERRUPTED}:
        return "failed"
    if job.status in {JobStatus.CANCELLED, JobStatus.CANCELLING}:
        return "cancelled"
    if job.status == JobStatus.QUEUED:
        return "queued"
    if job.status == JobStatus.PAUSED:
        return "paused"
    return "running"


def _serialize_account(account: AzureAccount) -> dict[str, object]:
    return {
        "id": account.id,
        "display_name": account.display_name,
        "region": account.region,
        "credential_version": account.credential_version,
        "enabled": account.enabled,
        "initial_billable_characters": account.initial_billable_characters,
        "quota_characters": account.quota_characters,
        "reset_cycle": account.reset_cycle,
        "note": account.note,
        "created_at": account.created_at.isoformat(),
    }


def _key_preview(api_key: str | None) -> str:
    if not api_key:
        return "missing"
    if len(api_key) <= 8:
        return f"{api_key[:2]}****{api_key[-2:]}"
    return f"{api_key[:4]}****{api_key[-4:]}"


def _serialize_usage_summary(summary: AccountUsageSummary) -> dict[str, object]:
    return {
        "account_id": summary.account_id,
        "total_characters": summary.total_characters,
        "total_text_characters": summary.total_text_characters,
        "total_billable_characters": summary.total_billable_characters,
        "submitted_billable_characters": summary.submitted_billable_characters,
        "provider_reported_characters": summary.provider_reported_characters,
        "rest_billable_characters": summary.rest_billable_characters,
        "batch_billable_characters": summary.batch_billable_characters,
        "preview_billable_characters": summary.preview_billable_characters,
        "recovery_billable_characters": summary.recovery_billable_characters,
        "today_billable_characters": summary.today_billable_characters,
        "daily_quota_characters": summary.daily_quota_characters,
        "daily_warning_threshold": summary.daily_warning_threshold,
        "daily_critical_threshold": summary.daily_critical_threshold,
        "daily_warning_level": summary.daily_warning_level,
        "daily_usage_ratio": summary.daily_usage_ratio,
        "remaining_billable_characters": summary.remaining_billable_characters,
        "quota_characters": summary.quota_characters,
        "warning_threshold": summary.warning_threshold,
        "critical_threshold": summary.critical_threshold,
        "quota_period": summary.quota_period,
        "warning_level": summary.warning_level,
        "usage_ratio": summary.usage_ratio,
    }


def _job_timing_metrics(
    job: Job,
    *,
    chunks: list[Chunk],
    audio_updated_at: datetime,
    subtitle_updated_at: datetime,
) -> dict[str, object]:
    request_windows: list[tuple[datetime, datetime]] = []
    now = datetime.now(UTC)
    active_count = 0
    first_byte_waits: list[float] = []
    for chunk in chunks:
        if chunk.status == ChunkStatus.RUNNING:
            active_count += 1
        if chunk.request_started_at is None:
            continue
        end = chunk.last_byte_at or (
            now if chunk.status == ChunkStatus.RUNNING else chunk.request_started_at
        )
        if chunk.first_byte_at is not None:
            first_byte_waits.append(
                max(0.0, (chunk.first_byte_at - chunk.request_started_at).total_seconds())
            )
        request_windows.append((chunk.request_started_at, end))
    first_started = min((start for start, _ in request_windows), default=None)
    last_seen = max((end for _, end in request_windows), default=None)
    request_sum = sum(max(0.0, (end - start).total_seconds()) for start, end in request_windows)
    rest_wall = (
        max(0.0, (last_seen - first_started).total_seconds())
        if first_started is not None and last_seen is not None
        else None
    )
    quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
    alignment_details = quality.get("alignment_details")
    alignment_seconds = None
    if isinstance(alignment_details, list):
        for item in alignment_details:
            if not isinstance(item, dict):
                continue
            try:
                if item.get("alignment_seconds") is not None:
                    alignment_seconds = (alignment_seconds or 0) + float(item["alignment_seconds"])
            except (TypeError, ValueError):
                continue
    alignment_progress = quality.get("alignment_progress")
    progress_elapsed = None
    model_load_seconds = None
    runtime = quality.get("alignment_runtime")
    if isinstance(runtime, dict):
        if runtime.get("inference_executed") is False:
            alignment_seconds = 0.
            model_load_seconds = 0.
        elif runtime.get("model_load_seconds") is not None:
            with suppress(TypeError, ValueError):
                model_load_seconds = float(runtime["model_load_seconds"])
    if isinstance(alignment_progress, dict):
        try:
            progress_elapsed = float(alignment_progress.get("elapsed_seconds") or 0)
        except (TypeError, ValueError):
            progress_elapsed = None
        try:
            if alignment_progress.get("model_load_seconds") is not None:
                model_load_seconds = float(alignment_progress["model_load_seconds"])
        except (TypeError, ValueError):
            model_load_seconds = None
    execution = quality.get("subtitle_execution")
    if job.subtitle_status == SubtitleStatus.GENERATING:
        execution = (alignment_progress.get("subtitle_execution")
                     if isinstance(alignment_progress, dict) else None)
    if isinstance(execution, dict):
        alignment_seconds = execution.get("alignment_seconds")
        model_load_seconds = execution.get("model_load_seconds")
        progress_elapsed = execution.get("elapsed_seconds")
    return {
        "job_created_at": job.created_at.isoformat(),
        "job_updated_at": job.updated_at.isoformat(),
        "audio_updated_at": audio_updated_at.isoformat(),
        "subtitle_updated_at": subtitle_updated_at.isoformat(),
        "rest_first_request_at": first_started.isoformat() if first_started else None,
        "rest_last_activity_at": last_seen.isoformat() if last_seen else None,
        "rest_wall_seconds": round(rest_wall, 3) if rest_wall is not None else None,
        "rest_request_seconds_sum": round(request_sum, 3),
        "rest_active_request_count": active_count,
        "rest_first_byte_wait_seconds_max": (
            round(max(first_byte_waits), 3) if first_byte_waits else None
        ),
        "subtitle_alignment_seconds_sum": (
            round(alignment_seconds, 3) if alignment_seconds is not None else None
        ),
        "subtitle_progress_elapsed_seconds": (
            round(progress_elapsed, 3) if progress_elapsed is not None else None
        ),
        "subtitle_model_load_seconds": (
            round(model_load_seconds, 3) if model_load_seconds is not None else None
        ),
    }


def _account_health_payload(
    *,
    usage: AccountUsageSummary,
    voice_count: int,
    status_value: str,
    last_error: str | None = None,
) -> dict[str, object]:
    if status_value == "ok":
        if usage.warning_level == "critical":
            tone = "danger"
            label = "Azure account quota critical"
            detail = (
                f"{voice_count} voices available; "
                f"{usage.total_characters:,}/{usage.quota_characters:,} characters used"
            )
        elif usage.warning_level == "warning":
            tone = "warning"
            label = "Azure account quota warning"
            detail = (
                f"{voice_count} voices available; "
                f"{usage.total_characters:,}/{usage.quota_characters:,} characters used"
            )
        else:
            tone = "ok"
            label = "Azure account available"
            detail = f"{voice_count} voices available; quota is normal"
        return {
            "ok": True,
            "voice_count": voice_count,
            "status": status_value,
            "tone": tone,
            "label": label,
            "detail": detail,
            "last_error": last_error,
        }
    if status_value == "invalid_key":
        return {
            "ok": False,
            "voice_count": 0,
            "status": status_value,
            "tone": "danger",
            "label": "Azure account unavailable",
            "detail": "The key or region is invalid, disabled, or not authorized.",
            "last_error": last_error,
        }
    if status_value == "rate_limited":
        return {
            "ok": False,
            "voice_count": 0,
            "status": status_value,
            "tone": "warning",
            "label": "Azure account temporarily limited",
            "detail": "Azure returned a rate-limit response. Retry later or reduce concurrency.",
            "last_error": last_error,
        }
    if status_value == "azure_error":
        return {
            "ok": False,
            "voice_count": 0,
            "status": status_value,
            "tone": "warning",
            "label": "Azure service returned an error",
            "detail": "The account could not be verified against Azure Speech right now.",
            "last_error": last_error,
        }
    return {
        "ok": False,
        "voice_count": 0,
        "status": "unreachable",
        "tone": "warning",
        "label": "Azure account status unknown",
        "detail": "Network timeout or connection failure; local service is still running.",
        "last_error": last_error,
    }


def _serialize_account_detail(
    account: AzureAccount,
    *,
    api_key: str | None,
    repository: Repository,
) -> dict[str, object]:
    detail = _serialize_account(account)
    detail["key_preview"] = _key_preview(api_key)
    detail["usage"] = _serialize_usage_summary(
        usage := repository.account_usage_summary(account.id)
    )
    detail["health"] = _account_health_payload(
        usage=usage,
        voice_count=0,
        status_value="unknown",
        last_error=None,
    )
    detail["recent_usage"] = [
        {
            "id": event.id,
            "job_id": event.job_id,
            "scope": event.scope,
            "characters": event.characters,
            "text_characters": event.text_characters,
            "azure_billable_chars": event.azure_billable_chars,
            "provider_reported_chars": event.provider_reported_chars,
            "adjustment_characters": event.adjustment_characters,
            "mode": event.mode,
            "region": event.region,
            "voice_name": event.voice_name,
            "charge_basis": event.charge_basis,
            "quota_period": event.quota_period,
            "note": event.note,
            "request_id": event.request_id,
            "created_at": event.created_at.isoformat(),
        }
        for event in repository.list_account_usage_events(account.id, limit=20)
    ]
    return detail


def _persist_inline_input(
    repository: Repository,
    *,
    display_name: str,
    text: str,
) -> Path:
    input_dir = repository.database_path.parent / "text-inputs"
    input_dir.mkdir(parents=True, exist_ok=True)
    input_path = input_dir / f"{safe_output_name(display_name)}-{uuid4().hex}.txt"
    part_path = input_path.with_suffix(".txt.part")
    try:
        with part_path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(part_path, input_path)
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise
    return input_path


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_cjk_language(language: str) -> bool:
    return language.lower().startswith(("zh", "ja", "ko"))


def _should_block_long_cjk_rest(
    *,
    payload: CreateJobPayload,
    text: str,
    capabilities,
) -> bool:
    return (
        payload.mode == TtsMode.REST
        and _is_cjk_language(payload.language)
        and len(text) > 10_000
        and capabilities.supports_batch
        and capabilities.batch_state == "live_supported"
        and capabilities.recommended_mode == "batch"
    )


def create_app(
    *,
    repository: Repository,
    session_token: str,
    credential_store: CredentialStore | None = None,
    voice_catalog_factory: Callable[[str, str], VoiceCatalogClient] | None = None,
    voice_catalog_cache: VoiceCatalogCache | None = None,
    job_manager: JobSubmitter | None = None,
    batch_capability_cache: BatchCapabilityCache | None = None,
    feature_flags: FeatureFlagRegistry | None = None,
    startup_timings: StartupTimingRecorder | None = None,
) -> FastAPI:
    if not session_token:
        raise ValueError("session_token cannot be empty")
    lifecycle = LifecycleRegistry()
    app = FastAPI(
        title="SuPeiYin Sidecar",
        version=__version__,
        lifespan=lifecycle.lifespan,
    )
    app.state.lifecycle = lifecycle
    database_executor = shared_database_executor()
    app.state.started_monotonic = _PROCESS_STARTED_MONOTONIC
    app_created_monotonic = time.perf_counter()
    cache_cleanup_lock = asyncio.Lock()
    cache_cleanup_task: asyncio.Task[dict[str, object]] | None = None
    cache_cleanup_state: dict[str, object] | None = None
    runtime_repair_task: asyncio.Task[dict[str, object]] | None = None
    runtime_repair_state: dict[str, object] | None = None
    account_create_lock = threading.Lock()
    job_coordinator = JobCoordinator(repository)

    def _persisted_maintenance_payload(task: dict[str, object]) -> dict[str, object]:
        result = task.get("result")
        payload = dict(result) if isinstance(result, dict) else {}
        payload.update(
            {
                "task_id": str(task["id"]),
                "status": str(task["status"]),
                "queued_at": task.get("created_at"),
                "started_at": task.get("started_at"),
                "finished_at": task.get("finished_at"),
                "error": task.get("error") or payload.get("error"),
            }
        )
        return payload

    repository.interrupt_active_maintenance_tasks()
    event_loop_lag = EventLoopLagMonitor()
    app.state.event_loop_lag = event_loop_lag
    lifecycle.add_startup(event_loop_lag.start)
    lifecycle.add_shutdown(event_loop_lag.stop)
    timing_recorder = startup_timings or StartupTimingRecorder()
    if startup_timings is None:
        with timing_recorder.measure("local_accounts_read"):
            repository.list_accounts()
    app.state.startup_timings = timing_recorder
    feature_flags = feature_flags or FeatureFlagRegistry(
        feature_flags_path(repository.database_path.parent)
    )
    app.state.feature_flags = feature_flags
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=(
            r"^(tauri|http|https)://"
            r"(localhost|127\.0\.0\.1|tauri\.localhost)"
            r"(:\d+)?$"
        ),
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["authorization", "content-type"],
        max_age=600,
    )
    credentials = credential_store or CredentialStore()
    preflight_diagnostics = PreflightDiagnostics(
        repository=repository,
        credential_store=credentials,
    )
    catalog_factory = voice_catalog_factory or (
        lambda api_key, region: VoiceCatalogClient(api_key, region)
    )
    catalog_cache = voice_catalog_cache or VoiceCatalogCache(
        repository.database_path.parent / "voice-catalog-cache.json"
    )

    @app.middleware("http")
    async def require_session_token(request: Request, call_next):
        if request.method == "OPTIONS" and request.headers.get("access-control-request-method"):
            return await call_next(request)
        authorization = request.headers.get("Authorization", "")
        if authorization != f"Bearer {session_token}":
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "invalid local session token"},
            )
        first_request = (
            request.url.path not in {"/health", "/health/ready"}
            and timing_recorder.claim_first_request()
        )
        if first_request:
            timing_recorder.record(
                "frontend_first_api_wait",
                (time.perf_counter() - app_created_monotonic) * 1000,
            )
        request_started = time.perf_counter()
        response = await call_next(request)
        if first_request:
            timing_recorder.record(
                "frontend_first_api_request",
                (time.perf_counter() - request_started) * 1000,
            )
        return response

    @app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "feature_flags_schema": feature_flags.public_snapshot()["schema_version"],
        }

    @app.post("/lifecycle/shutdown")
    async def request_shutdown(request: Request) -> dict[str, object]:
        """Ask Uvicorn to drain and exit instead of killing the process tree."""
        snapshot: dict[str, object] = {}
        begin_shutdown = getattr(job_manager, "begin_shutdown", None)
        if callable(begin_shutdown):
            snapshot = dict(begin_shutdown())
        app.state.shutdown_requested = True
        server = getattr(request.app.state, "uvicorn_server", None)
        if server is not None:
            server.should_exit = True
        return {
            "status": "stopping",
            "job_activity": snapshot,
        }

    @app.get("/health/ready")
    async def readiness(request: Request):
        database_status = "error"
        database_detail = ""
        try:
            database_status = await asyncio.to_thread(
                repository.readiness_probe,
                timeout_seconds=1.0,
            )
        except sqlite3.Error as exc:
            database_detail = f"{type(exc).__name__}: {exc}"[:300]
        manager_status = "ready" if job_manager is not None else "unavailable"
        job_activity: dict[str, int] = {}
        activity_snapshot = getattr(job_manager, "activity_snapshot", None)
        if callable(activity_snapshot):
            job_activity = activity_snapshot()
        lifecycle_snapshot = getattr(job_manager, "lifecycle_snapshot", None)
        lifecycle = lifecycle_snapshot() if callable(lifecycle_snapshot) else {"state": "ready"}
        lifecycle_state = str(lifecycle.get("state") or "ready")
        transport_ready = database_status == "ok" and manager_status == "ready"
        status_value = lifecycle_state if transport_ready else "not_ready"
        named_pipe = getattr(request.app.state, "named_pipe", None)
        payload = {
            "status": status_value,
            "ready": transport_ready,
            "version": __version__,
            "build_identity": current_build_identity().as_dict(),
            "database": database_status,
            "database_detail": database_detail,
            "job_manager": manager_status,
            "job_activity": job_activity,
            "lifecycle": lifecycle,
            "event_loop_lag": event_loop_lag.snapshot(),
            "named_pipe": named_pipe.snapshot()
            if named_pipe is not None
            else {"available": False, "name": None, "error": "not configured"},
            "pid": os.getpid(),
            "uptime_seconds": round(time.monotonic() - _PROCESS_STARTED_MONOTONIC, 3),
        }
        if not transport_ready:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content=payload,
            )
        return payload

    @app.get("/diagnostics/feature-flags")
    async def feature_flags_diagnostic() -> dict[str, object]:
        return feature_flags.public_snapshot()

    @app.post("/capabilities/batch/clear")
    async def clear_batch_capability_cache() -> dict[str, object]:
        if batch_capability_cache is not None:
            batch_capability_cache.clear()
        return {"cleared": True}

    @app.post("/jobs/preflight")
    async def job_preflight(payload: JobPreflightPayload) -> dict[str, object]:
        request = PreflightRequest(
            language=payload.language,
            input_path=payload.input_path,
            input_text=payload.input_text,
            account_id=payload.account_id,
            voice_short_name=payload.voice.short_name if payload.voice is not None else None,
            output_format=payload.voice.output_format if payload.voice is not None else None,
            mode=payload.mode,
            output_dir=payload.output_dir,
            task_name=payload.task_name,
            subtitle_requested=payload.subtitle_requested,
        )
        try:
            return await asyncio.to_thread(preflight_diagnostics.inspect, request)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/diagnostics/alignment-runtime")
    async def alignment_runtime_diagnostic() -> dict[str, object]:
        runtime_status = await asyncio.to_thread(AlignmentRuntimeManager().status)
        return _runtime_status_payload(runtime_status)

    @app.post("/diagnostics/alignment-runtime/benchmark")
    async def alignment_runtime_benchmark() -> dict[str, object]:
        benchmark = await asyncio.to_thread(AlignmentRuntimeManager().benchmark)
        return _runtime_benchmark_payload(benchmark)

    async def _run_runtime_repair(
        task_id: str,
        payload: RuntimeRepairPayload,
    ) -> dict[str, object]:
        nonlocal runtime_repair_state
        state_lock = threading.Lock()
        progress_messages: list[str] = []
        cancel_event = threading.Event()
        worker_task: asyncio.Task | None = None

        def on_progress(message: str) -> None:
            safe_message = str(message).strip()[:500]
            if not safe_message:
                return
            with state_lock:
                progress_messages.append(safe_message)
                del progress_messages[:-20]
                runtime_repair_state = {
                    "task_id": task_id,
                    "status": "running",
                    "stage": safe_message,
                    "progress_messages": list(progress_messages),
                }
            repository.update_maintenance_task(
                task_id,
                status="running",
                result=dict(runtime_repair_state),
            )

        await database_executor.run(
            repository.update_maintenance_task,
            task_id,
            status="running",
        )
        try:
            worker_task = asyncio.create_task(
                asyncio.to_thread(
                    AlignmentRuntimeManager().repair,
                    prefer_cuda=payload.prefer_cuda,
                    model=payload.model,
                    progress=on_progress,
                    cancel_event=cancel_event,
                ),
                name=f"runtime-repair-worker-{task_id}",
            )
            runtime_status = await asyncio.shield(worker_task)
            result = {
                "task_id": task_id,
                "status": "completed",
                "stage": "字幕运行环境已验证并可用",
                "progress_messages": list(progress_messages),
                "runtime": _runtime_status_payload(runtime_status),
                "finished_at": datetime.now(UTC).isoformat(),
            }
            runtime_repair_state = result
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="completed",
                result=result,
            )
            return result
        except asyncio.CancelledError:
            cancel_event.set()
            cleanup_complete = True
            if worker_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(worker_task), timeout=15)
                except TimeoutError:
                    # A worker can itself finish with TimeoutError. Distinguish
                    # that terminal result from our wait deadline expiring.
                    cleanup_complete = worker_task.done()
                except Exception:
                    # Cooperative cancellation terminates the worker with an exception.
                    pass
            result = {
                "task_id": task_id,
                "status": "interrupted",
                "stage": "运行环境修复已中断，可在下次启动时接续",
                "progress_messages": list(progress_messages),
                "cleanup_complete": cleanup_complete,
            }
            runtime_repair_state = result
            await database_executor.run(
                repository.update_maintenance_task, task_id,
                status="interrupted", result=result,
            )
            if not cleanup_complete:
                raise RuntimeError(
                    "runtime repair worker did not stop before shutdown deadline"
                ) from None
            raise
        except Exception as exc:
            failure = _classify_runtime_repair_error(exc)
            result = {
                "task_id": task_id,
                "status": "failed",
                "stage": "字幕运行环境修复失败",
                "progress_messages": list(progress_messages),
                "error": f"{type(exc).__name__}: {exc}"[:1000],
                **failure,
                "finished_at": datetime.now(UTC).isoformat(),
            }
            runtime_repair_state = result
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="failed",
                result=result,
                error=result["error"],
            )
            return result

    @app.post("/diagnostics/alignment-runtime/repair", response_model=None)
    async def repair_alignment_runtime(
        payload: RuntimeRepairPayload | None = None,
        client_request_id: str | None = None,
    ) -> dict[str, object] | Response:
        nonlocal runtime_repair_task, runtime_repair_state
        options = payload or RuntimeRepairPayload()
        if runtime_repair_task is not None and not runtime_repair_task.done():
            return JSONResponse(
                status_code=status.HTTP_202_ACCEPTED,
                content=dict(runtime_repair_state or {}),
            )
        existing = None
        if client_request_id:
            existing = await database_executor.run(
                repository.get_maintenance_task_by_request,
                "runtime_repair",
                client_request_id,
            )
            if existing is not None and str(existing["status"]) == "completed":
                return _persisted_maintenance_payload(existing)
        task_id = str(existing["id"]) if existing is not None else uuid4().hex
        if existing is None:
            await database_executor.run(
                repository.create_maintenance_task,
                task_id=task_id,
                kind="runtime_repair",
                client_request_id=client_request_id,
                request=options.model_dump(),
            )
        else:
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="queued",
            )
        runtime_repair_state = {
            "task_id": task_id,
            "status": "queued",
            "stage": "等待修复字幕运行环境",
            "progress_messages": [],
        }
        runtime_repair_task = asyncio.create_task(
            _run_runtime_repair(task_id, options),
            name=f"runtime-repair-{task_id}",
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=dict(runtime_repair_state),
        )

    @app.get("/diagnostics/alignment-runtime/repair/{task_id}")
    async def alignment_runtime_repair_status(task_id: str) -> dict[str, object]:
        try:
            task = await database_executor.run(repository.get_maintenance_task, task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="runtime repair task not found") from exc
        return _persisted_maintenance_payload(task)

    @app.post("/diagnostics/alignment-runtime/rollback")
    async def rollback_alignment_runtime() -> dict[str, object]:
        try:
            runtime_status = await asyncio.to_thread(AlignmentRuntimeManager().rollback)
        except Exception as exc:
            failure = _classify_runtime_repair_error(exc)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": f"{type(exc).__name__}: {exc}"[:1000],
                    **failure,
                },
            ) from exc
        return _runtime_status_payload(runtime_status)

    @app.post("/diagnostics/database/integrity")
    async def database_integrity() -> dict[str, object]:
        started = time.perf_counter()
        try:
            result = await database_executor.run(repository.integrity_check)
            return {
                "status": "ok" if result == "ok" else "failed",
                "result": result,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        except Exception as exc:
            return {
                "status": "failed",
                "result": "error",
                "error": f"{type(exc).__name__}: {exc}"[:500],
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

    def _support_diagnostic_payload() -> dict[str, object]:
        runtime_status = AlignmentRuntimeManager().status()
        jobs = repository.list_jobs()
        accounts = repository.list_accounts()
        data_dir = repository.database_path.parent
        log_paths = _recent_log_paths(data_dir)
        artifact_summary = _artifact_status_summary(repository, jobs)
        return {
            "version": __version__,
            "build_identity": current_build_identity().as_dict(),
            "database_path": str(repository.database_path),
            "local_service": _local_service_status(app, data_dir, log_paths),
            "account_count": len(accounts),
            "account_summary": _account_status_summary(repository, accounts),
            "job_count": len(jobs),
            "completed_job_count": sum(1 for job in jobs if job.status == JobStatus.COMPLETED),
            "failed_job_count": sum(1 for job in jobs if job.status == JobStatus.FAILED),
            "artifact_summary": artifact_summary,
            "database": {
                **_database_status(repository),
                "metrics": repository.metrics_snapshot(),
                "executor": database_executor.snapshot(),
            },
            "disk": _disk_status(data_dir),
            "gpu": _gpu_status(),
            "recent_errors": _recent_error_summary(repository, jobs),
            "alignment_runtime": {
                **_runtime_status_payload(runtime_status),
            },
            "resource_manifest": _resource_manifest_status(),
            "feature_flags": feature_flags.public_snapshot(),
            "batch_capability_cache": (
                batch_capability_cache.summary() if batch_capability_cache is not None else None
            ),
            "event_loop_lag": event_loop_lag.snapshot(),
            "startup_timings": timing_recorder.snapshot(),
        }

    @app.get("/diagnostics/support")
    async def support_diagnostic() -> dict[str, object]:
        return await asyncio.to_thread(_support_diagnostic_payload)

    def _create_support_bundle_payload() -> dict[str, object]:
        runtime_status = AlignmentRuntimeManager().status()
        created_at = datetime.now(UTC)
        diagnostics_dir = repository.database_path.parent / "diagnostics"
        bundle_path = diagnostics_dir / f"supeiyin-diagnostic-{created_at:%Y%m%d-%H%M%S}.zip"
        safe_settings = {
            "version": __version__,
            "build_identity": current_build_identity().as_dict(),
            "database_path": str(repository.database_path),
            "local_service": _local_service_status(
                app,
                repository.database_path.parent,
                _recent_log_paths(repository.database_path.parent),
            ),
            "database": {
                **_database_status(repository),
                "metrics": repository.metrics_snapshot(),
                "executor": database_executor.snapshot(),
            },
            "disk": _disk_status(repository.database_path.parent),
            "gpu": _gpu_status(),
            "recent_errors": _recent_error_summary(repository, repository.list_jobs()),
            "alignment_runtime": {
                **_runtime_status_payload(runtime_status),
            },
            "resource_manifest": _resource_manifest_status(),
            "batch_capability_cache": (
                batch_capability_cache.summary() if batch_capability_cache is not None else None
            ),
            "event_loop_lag": event_loop_lag.snapshot(),
            "artifact_summary": _artifact_status_summary(repository, repository.list_jobs()),
            "startup_timings": timing_recorder.snapshot(),
        }
        bundle_log_paths = _recent_log_paths(repository.database_path.parent)
        runtime_install_log = Path(runtime_status.runtime_dir) / "logs" / "install.log"
        if runtime_install_log.is_file() and runtime_install_log not in bundle_log_paths:
            bundle_log_paths.append(runtime_install_log)
        result_path = create_diagnostic_bundle(
            bundle_path,
            repository=repository,
            log_paths=bundle_log_paths,
            safe_settings=safe_settings,
        )
        return {
            "bundle_path": str(result_path),
            "byte_size": result_path.stat().st_size,
            "created_at": created_at.isoformat(),
        }

    @app.post("/diagnostics/support-bundle")
    async def create_support_bundle() -> dict[str, object]:
        return await asyncio.to_thread(_create_support_bundle_payload)

    async def _run_cache_cleanup(
        task_id: str,
        active_job_ids: set[str] | None = None,
    ) -> dict[str, object]:
        nonlocal cache_cleanup_state
        cache_cleanup_state = {
            "task_id": task_id,
            "status": "running",
            "started_at": datetime.now(UTC).isoformat(),
        }
        await database_executor.run(
            repository.update_maintenance_task,
            task_id,
            status="running",
        )
        try:
            async with cache_cleanup_lock:
                # Do not perform the initial jobs-table scan in the POST
                # handler.  A large/locked SQLite database was the main cause
                # of the old 60-second "local service request timed out"
                # message: the request waited for list_jobs before the
                # background cleanup task was even scheduled.  Both the scan
                # and the file walk belong to the worker so the API can always
                # acknowledge the request promptly.
                if active_job_ids is None:
                    jobs = await database_executor.run(repository.list_jobs)
                    active_job_ids = {
                        job.id
                        for job in jobs
                        if job.status
                        not in {
                            JobStatus.COMPLETED,
                            JobStatus.RECOVERABLE_FAILED,
                            JobStatus.FAILED,
                            JobStatus.CANCELLED,
                            JobStatus.INTERRUPTED,
                            JobStatus.PAUSED,
                        }
                    }
                result = await asyncio.to_thread(
                    _cleanup_disposable_cache,
                    repository.database_path.parent,
                    protected_job_ids=active_job_ids,
                )
            result = {
                **result,
                "task_id": task_id,
                "status": "completed",
                "finished_at": datetime.now(UTC).isoformat(),
            }
            cache_cleanup_state = result
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="completed",
                result=result,
            )
            return result
        except asyncio.CancelledError:
            cache_cleanup_state = {
                "task_id": task_id,
                "status": "cancelled",
                "finished_at": datetime.now(UTC).isoformat(),
            }
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="cancelled",
                error="cache cleanup cancelled",
            )
            raise
        except Exception as exc:
            result = {
                "task_id": task_id,
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}"[:500],
                "finished_at": datetime.now(UTC).isoformat(),
            }
            cache_cleanup_state = result
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="failed",
                error=result["error"],
            )
            return result

    def _cache_cleanup_snapshot(
        *,
        task_id: str,
        status_value: str,
    ) -> dict[str, object]:
        """Return a stable response shape for queued/running cleanup tasks."""
        return {
            "task_id": task_id,
            "status": status_value,
            "files_deleted": 0,
            "bytes_reclaimed": 0,
            "categories": {},
            "deleted_paths": [],
        }

    def _persisted_cleanup_payload(task: dict[str, object]) -> dict[str, object]:
        payload = _cache_cleanup_snapshot(
            task_id=str(task["id"]),
            status_value=str(task["status"]),
        )
        result = task.get("result")
        if isinstance(result, dict):
            payload.update(result)
        payload.update(
            {
                "task_id": str(task["id"]),
                "status": str(task["status"]),
                "queued_at": task.get("created_at"),
                "started_at": task.get("started_at"),
                "finished_at": task.get("finished_at"),
                "error": task.get("error"),
            }
        )
        return payload

    @app.post("/diagnostics/cache-cleanup", response_model=None)
    async def cleanup_diagnostic_cache(
        client_request_id: str | None = None,
    ) -> dict[str, object] | Response:
        nonlocal cache_cleanup_task, cache_cleanup_state
        existing_task: dict[str, object] | None = None
        if client_request_id:
            client_request_id = client_request_id.strip()
            if len(client_request_id) > 128:
                raise HTTPException(status_code=400, detail="client_request_id too long")
            existing_task = await database_executor.run(
                repository.get_maintenance_task_by_request,
                "cache_cleanup",
                client_request_id,
            )
            if existing_task is not None:
                existing_payload = _persisted_cleanup_payload(existing_task)
                status_value = str(existing_task["status"])
                if status_value in {"queued", "running"}:
                    return JSONResponse(
                        status_code=status.HTTP_202_ACCEPTED,
                        content=existing_payload,
                    )
                if status_value == "completed":
                    return existing_payload
        if cache_cleanup_task is not None and not cache_cleanup_task.done():
            raise HTTPException(
                status_code=409,
                detail="缓存清理已在进行中，请等待当前清理完成后再刷新诊断。",
            )
        if client_request_id and existing_task is not None:
            task_id = str(existing_task["id"])
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="queued",
            )
        else:
            task_id = uuid4().hex
            await database_executor.run(
                repository.create_maintenance_task,
                task_id=task_id,
                kind="cache_cleanup",
                client_request_id=client_request_id,
                request={"dry_run": False},
            )
        cache_cleanup_state = {
            **_cache_cleanup_snapshot(task_id=task_id, status_value="queued"),
            "queued_at": datetime.now(UTC).isoformat(),
        }
        cache_cleanup_task = asyncio.create_task(
            _run_cache_cleanup(task_id),
            name=f"cache-cleanup-{task_id}",
        )
        try:
            # Small caches still complete synchronously, preserving the simple
            # response for callers/tests. Large trees return immediately with a
            # task ID instead of occupying the local service request for 60s.
            result = await asyncio.wait_for(
                asyncio.shield(cache_cleanup_task),
                timeout=0.35,
            )
            return result
        except TimeoutError:
            return JSONResponse(
                status_code=status.HTTP_202_ACCEPTED,
                content=dict(
                    cache_cleanup_state
                    or _cache_cleanup_snapshot(task_id=task_id, status_value="running")
                ),
            )

    @app.get("/diagnostics/cache-cleanup/preview")
    async def cache_cleanup_preview() -> dict[str, object]:
        jobs = await database_executor.run(repository.list_jobs)
        active_job_ids = {
            job.id
            for job in jobs
            if job.status
            not in {
                JobStatus.COMPLETED,
                JobStatus.RECOVERABLE_FAILED,
                JobStatus.FAILED,
                JobStatus.CANCELLED,
                JobStatus.INTERRUPTED,
                JobStatus.PAUSED,
            }
        }
        return await asyncio.to_thread(
            _cleanup_disposable_cache,
            repository.database_path.parent,
            protected_job_ids=active_job_ids,
            dry_run=True,
        )

    @app.get("/diagnostics/cache-cleanup/{task_id}")
    async def cache_cleanup_status(task_id: str) -> dict[str, object]:
        try:
            task = await database_executor.run(repository.get_maintenance_task, task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="缓存清理任务不存在") from exc
        return _persisted_cleanup_payload(task)

    @app.get("/job-requests/lookup")
    async def lookup_job_request(
        scope: str,
        client_request_id: str,
    ) -> dict[str, object]:
        if scope not in {"synthesis", "subtitle"}:
            raise HTTPException(status_code=422, detail="unsupported job request scope")
        job_id = _idempotent_job_id(scope, client_request_id)
        if job_id is None:
            return {"found": False, "job": None}
        try:
            job = await database_executor.run(repository.get_job, job_id)
        except KeyError:
            return {"found": False, "job": None}
        return {
            "found": True,
            "job": await _serialize_job_async(
                job,
                repository,
                batch_capability_cache,
                include_chunks=False,
                include_quality=False,
            ),
        }

    @app.post("/jobs", status_code=status.HTTP_201_CREATED)
    async def create_job(payload: CreateJobPayload) -> dict[str, object]:
        payload_fingerprint = _payload_fingerprint(payload)
        idempotent_job_id = _idempotent_job_id(
            "synthesis",
            payload.client_request_id,
        )
        if idempotent_job_id is not None:
            existing_by_command = await database_executor.run(
                _check_existing_command,
                repository,
                scope="synthesis",
                client_request_id=payload.client_request_id,
                payload_fingerprint=payload_fingerprint,
            )
            if existing_by_command is not None:
                return await _serialize_job_async(
                    existing_by_command,
                    repository,
                    batch_capability_cache,
                    include_chunks=False,
                    include_quality=False,
                )
            try:
                existing_job = await database_executor.run(
                    repository.get_job,
                    idempotent_job_id,
                )
            except KeyError:
                pass
            else:
                return await _serialize_job_async(
                    existing_job,
                    repository,
                    batch_capability_cache,
                    include_chunks=False,
                    include_quality=False,
                )
        capabilities = voice_capabilities(payload.voice.short_name)
        try:
            account = await database_executor.run(repository.get_account, payload.account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        if not account.enabled:
            raise HTTPException(
                status_code=422,
                detail="当前 Azure 账号已停用；请启用账号或切换其他账号后再提交任务。",
            )
        account_scope = account.credential_id
        effective_region = account.region
        if batch_capability_cache is not None:
            cached = batch_capability_cache.lookup(
                effective_region,
                payload.voice.short_name,
                payload.voice.output_format.value,
                account_scope=account_scope,
            )
            if cached and cached.state == "unsupported":
                capabilities = replace(
                    capabilities,
                    supports_batch=False,
                    batch_state="unsupported",
                    batch_warning=cached.reason,
                )
            elif cached and cached.state == "auth_failed":
                capabilities = replace(
                    capabilities,
                    supports_batch=False,
                    batch_state="auth_failed",
                    batch_warning=cached.reason,
                )
            elif cached and cached.state in {
                "supported",
                "live_supported",
                "static_supported",
            }:
                capabilities = replace(
                    capabilities,
                    supports_batch=True,
                    recommended_mode="batch",
                    batch_state="live_supported" if cached.state == "supported" else cached.state,
                    batch_warning=cached.reason,
                )
        if (
            payload.mode == TtsMode.REST
            and _is_cjk_language(payload.language)
            and payload.input_text is not None
            and payload.input_text.strip()
        ):
            validation_text = payload.input_text
            if _should_block_long_cjk_rest(
                payload=payload,
                text=validation_text,
                capabilities=capabilities,
            ):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "中文长文当前账号和音色已验证支持 Batch。REST 长连接更容易在 "
                        "10MB 左右断流并反复重试，请切换 Batch 后提交；如果 Batch "
                        "明确不支持该组合，请改用 REST、其他音色或其他账号。"
                    ),
                )
        if payload.mode == TtsMode.BATCH and not capabilities.supports_batch:
            if capabilities.batch_state == "auth_failed":
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "Current key/region cannot access the Azure Batch endpoint; "
                        "REST and voice-list endpoints may still work. Switch to REST or "
                        "use another account/region for Batch."
                    ),
                )
            if capabilities.voice_family.startswith("MAI-Voice"):
                detail = (
                    f"{capabilities.voice_family} 音色的 Batch 支持取决于当前区域和音色；"
                    "请切换 REST 或更换已验证的普通 Neural 音色。"
                )
            else:
                detail = (
                    f"{capabilities.voice_family} 音色仅支持实时 REST；"
                    "请切换 REST 或更换普通 Neural 音色。"
                )
            raise HTTPException(
                status_code=422,
                detail=detail,
            )
        voice = VoiceSettings(
            short_name=payload.voice.short_name,
            output_format=payload.voice.output_format,
            rate=payload.voice.rate,
            pitch_hz=payload.voice.pitch_hz,
            volume=payload.voice.volume,
            style=payload.voice.style,
            style_degree=payload.voice.style_degree,
        )
        inline_input_path: Path | None = None
        subtitle_source_path: Path | None = None
        if payload.input_text is not None and payload.input_text.strip():
            inline_input_path = await database_executor.run(
                _persist_inline_input,
                repository,
                display_name=payload.display_name,
                text=payload.input_text,
            )
            input_path = inline_input_path
        elif payload.input_path is not None:
            input_path = payload.input_path
        else:
            raise HTTPException(
                status_code=422,
                detail="请选择稿件文件或粘贴文稿正文。",
            )
        job = Job.new(
            JobCreate(
                display_name=payload.display_name,
                mode=payload.mode,
                language=payload.language,
                account_id=payload.account_id,
                region=effective_region,
                voice=voice,
                input_path=input_path,
                output_dir=payload.output_dir,
                subtitle_source_path=subtitle_source_path,
                subtitle_requested=payload.subtitle_requested,
            )
        )
        if idempotent_job_id is not None:
            job.id = idempotent_job_id
        job.transition(JobStatus.QUEUED)
        try:
            await database_executor.run(
                repository.create_job,
                job,
                command_scope="synthesis" if payload.client_request_id else None,
                client_request_id=payload.client_request_id,
                payload_fingerprint=(payload_fingerprint if payload.client_request_id else None),
            )
        except sqlite3.IntegrityError as exc:
            if inline_input_path is not None:
                inline_input_path.unlink(missing_ok=True)
            if subtitle_source_path is not None:
                subtitle_source_path.unlink(missing_ok=True)
            if idempotent_job_id is None:
                raise
            existing_job = await database_executor.run(
                _check_existing_command,
                repository,
                scope="synthesis",
                client_request_id=payload.client_request_id,
                payload_fingerprint=payload_fingerprint,
            )
            if existing_job is None:
                raise HTTPException(
                    status_code=409,
                    detail="提交请求发生幂等冲突，但关联记录不可读，请先刷新任务列表。",
                ) from exc
            return await _serialize_job_async(
                existing_job,
                repository,
                batch_capability_cache,
                include_chunks=False,
                include_quality=False,
            )
        except BaseException:
            if inline_input_path is not None:
                inline_input_path.unlink(missing_ok=True)
            if subtitle_source_path is not None:
                subtitle_source_path.unlink(missing_ok=True)
            raise
        if job_manager is not None:
            job_manager.submit(job.id)
        return await _serialize_job_async(
            job,
            repository,
            batch_capability_cache,
            include_chunks=False,
            include_quality=False,
        )

    @app.post("/subtitle-imports/preview")
    async def preview_subtitle_bundle(payload: SubtitleBundlePreviewPayload) -> dict[str, object]:
        try:
            return await preview_bundle_async(
                payload.bundle_path,
                input_path=payload.input_path,
                input_text=payload.input_text,
            )
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            raise HTTPException(status_code=422, detail=str(exc)[:500]) from exc

    @app.post("/subtitle-jobs", status_code=status.HTTP_201_CREATED)
    async def create_subtitle_job(payload: CreateSubtitleJobPayload) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        payload_fingerprint = _payload_fingerprint(payload)
        idempotent_job_id = _idempotent_job_id(
            "subtitle",
            payload.client_request_id,
        )
        if idempotent_job_id is not None:
            existing_by_command = await database_executor.run(
                _check_existing_command,
                repository,
                scope="subtitle",
                client_request_id=payload.client_request_id,
                payload_fingerprint=payload_fingerprint,
            )
            if existing_by_command is not None:
                return await _serialize_job_async(
                    existing_by_command,
                    repository,
                    batch_capability_cache,
                )
            try:
                existing_job = await database_executor.run(
                    repository.get_job,
                    idempotent_job_id,
                )
            except KeyError:
                pass
            else:
                return await _serialize_job_async(
                    existing_job,
                    repository,
                    batch_capability_cache,
                )
        bundle_entry = None
        if payload.timing_bundle_path is not None:
            if payload.audio_path is not None or payload.bundle_entry_id is None:
                raise HTTPException(
                    status_code=422, detail="结果包导入需选择一项，且不能同时指定外部音频"
                )
            try:
                bundle_entry = await load_bundle_entry_async(
                    payload.timing_bundle_path, payload.bundle_entry_id,
                    expected_fingerprint=payload.bundle_fingerprint,
                    input_path=payload.input_path, input_text=payload.input_text,
                )
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                raise HTTPException(status_code=422, detail=str(exc)[:500]) from exc
            audio_path = Path(bundle_entry["_local_audio_path"] or bundle_entry["audio_name"])
        else:
            if (
                payload.audio_path is None
                or payload.bundle_entry_id is not None
                or payload.bundle_fingerprint is not None
            ):
                raise HTTPException(status_code=422, detail="请选择音频文件或有效结果包")
            audio_path = Path(payload.audio_path)
        if bundle_entry is None and not audio_path.is_file():
            raise HTTPException(status_code=422, detail=f"音频文件不存在：{audio_path}")
        output_dir = Path(payload.output_dir)
        inline_input_path: Path | None = None
        input_text = (
            bundle_entry["_source_text"] if bundle_entry is not None else payload.input_text
        )
        if input_text is not None and input_text.strip():
            inline_input_path = await database_executor.run(
                _persist_inline_input,
                repository,
                display_name=payload.display_name,
                text=input_text,
            )
            input_path = inline_input_path
        elif payload.input_path is not None:
            input_path = payload.input_path
            if not input_path.is_file():
                raise HTTPException(status_code=422, detail=f"稿件文件不存在：{input_path}")
        else:
            raise HTTPException(status_code=422, detail="请选择稿件文件或粘贴文稿正文。")
        extension = audio_path.suffix.lower()
        output_format = (
            OutputFormat.WAV_24K_16BIT_MONO if extension == ".wav" else OutputFormat.MP3_24K_160K
        )
        voice = VoiceSettings(
            short_name="local-subtitle-only",
            output_format=output_format,
        )
        job = Job.new(
            JobCreate(
                display_name=payload.display_name,
                mode=TtsMode.REST,
                language=payload.language,
                account_id="local-subtitle",
                region="local",
                voice=voice,
                input_path=input_path,
                output_dir=output_dir,
                subtitle_source_path=input_path,
                subtitle_requested=True,
            )
        )
        if idempotent_job_id is not None:
            job.id = idempotent_job_id
        if bundle_entry is not None and bundle_entry["_local_audio_path"] is None:
            jobs_root = Path(
                getattr(job_manager, "jobs_root", repository.database_path.parent / "jobs")
            )
            audio_path = jobs_root / job.id / ("imported-audio" + extension)
        job.status = JobStatus.COMPLETED
        job.total_chunks = 0
        job.completed_chunks = 0
        job.failed_chunks = 0
        job.input_snapshot_path = input_path
        job.input_sha256 = None
        job.input_characters = len(input_text) if input_text is not None else 0
        job.merged_path = audio_path
        job.srt_path = None
        job.subtitle_source = None
        job.subtitle_status = SubtitleStatus.PENDING
        job.subtitle_pipeline_version = SubtitlePipeline.version
        job.subtitle_timing_source = None
        job.subtitle_quality = {"timing_bundle": {
            "bundle_path": str(payload.timing_bundle_path), "entry_id": payload.bundle_entry_id,
            "fingerprint": bundle_entry["fingerprint"],
            "source_origin": bundle_entry["source_origin"],
            "audio_name": bundle_entry["audio_name"],
            "source_sha256": bundle_entry["source_sha256"],
            "audio_sha256": bundle_entry["audio_sha256"], "word_count": bundle_entry["word_count"],
            "usable_word_count": bundle_entry["usable_word_count"],
            "sentence_count": bundle_entry["sentence_count"],
        }} if bundle_entry is not None else None
        job.error_code = None
        job.error_message = None
        job.revision += 1
        job.updated_at = datetime.now(UTC)
        try:
            await database_executor.run(
                repository.create_job,
                job,
                command_scope="subtitle" if payload.client_request_id else None,
                client_request_id=payload.client_request_id,
                payload_fingerprint=(payload_fingerprint if payload.client_request_id else None),
            )
        except sqlite3.IntegrityError as exc:
            if inline_input_path is not None:
                inline_input_path.unlink(missing_ok=True)
            if idempotent_job_id is None:
                raise
            existing_job = await database_executor.run(
                _check_existing_command,
                repository,
                scope="subtitle",
                client_request_id=payload.client_request_id,
                payload_fingerprint=payload_fingerprint,
            )
            if existing_job is None:
                raise HTTPException(
                    status_code=409,
                    detail="提交请求发生幂等冲突，但关联记录不可读，请先刷新任务列表。",
                ) from exc
            return await _serialize_job_async(
                existing_job,
                repository,
                batch_capability_cache,
            )
        except BaseException:
            if inline_input_path is not None:
                inline_input_path.unlink(missing_ok=True)
            raise
        job_manager.prepare_subtitle_import(job.id)
        return await _serialize_job_async(
            repository.get_job(job.id),
            repository,
            batch_capability_cache,
        )

    @app.get("/jobs")
    async def list_jobs(summary: bool = False) -> list[dict[str, object]]:
        def build_response() -> list[dict[str, object]]:
            jobs = repository.list_jobs()
            commands = repository.list_job_commands(job.id for job in jobs)
            summary_contexts = repository.load_job_summary_context(jobs)
            feature_flags = FeatureFlagRegistry(feature_flags_path(repository.database_path.parent))
            return [
                _serialize_job(
                    job,
                    repository,
                    batch_capability_cache,
                    include_chunks=not summary,
                    include_quality=not summary,
                    command=commands.get(job.id),
                    command_loaded=True,
                    summary_context=summary_contexts[job.id],
                    feature_flags=feature_flags,
                )
                for job in jobs
            ]

        return await database_executor.run(build_response)

    @app.get("/jobs-page")
    async def list_jobs_page(
        summary: bool = True,
        page: int = 1,
        page_size: int = 80,
        status_filter: str = "all",
        query: str = "",
    ) -> dict[str, object]:
        def build_response() -> dict[str, object]:
            result = repository.list_jobs_page(
                page=page,
                page_size=page_size,
                status_filter=status_filter,
                query=query,
                active_first=True,
            )
            commands = repository.list_job_commands(job.id for job in result["items"])
            summary_contexts = repository.load_job_summary_context(result["items"])
            feature_flags = FeatureFlagRegistry(feature_flags_path(repository.database_path.parent))
            return {
                "schema_version": 2,
                "page": result["page"],
                "page_size": result["page_size"],
                "total": result["total"],
                "items": [
                    _serialize_job(
                        job,
                        repository,
                        batch_capability_cache,
                        include_chunks=not summary,
                        include_quality=not summary,
                        command=commands.get(job.id),
                        command_loaded=True,
                        summary_context=summary_contexts[job.id],
                        feature_flags=feature_flags,
                    )
                    for job in result["items"]
                ],
            }

        return await database_executor.run(build_response)

    @app.get("/jobs/{job_id}/stage-events")
    async def list_job_stage_events(
        job_id: str,
        limit: int = 200,
    ) -> dict[str, object]:
        def build_response() -> dict[str, object]:
            _load_job(repository, job_id)
            return {
                "schema_version": 2,
                "job_id": job_id,
                "items": [
                    _serialize_stage_attempt(stage_attempt)
                    for stage_attempt in repository.list_stage_attempts(
                        job_id,
                        limit=limit,
                    )
                ],
            }

        return await database_executor.run(build_response)

    @app.get("/jobs/{job_id}/timing-candidates")
    async def list_job_timing_candidates(
        job_id: str,
        limit: int = 200,
    ) -> dict[str, object]:
        def build_response() -> dict[str, object]:
            _load_job(repository, job_id)
            return {
                "schema_version": 2,
                "job_id": job_id,
                "items": [
                    _serialize_timing_candidate(candidate)
                    for candidate in repository.list_timing_candidates(
                        job_id,
                        limit=limit,
                    )
                ],
            }

        return await database_executor.run(build_response)

    @app.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, object]:
        return await database_executor.run(
            lambda: _serialize_job(
                _load_job(repository, job_id),
                repository,
                batch_capability_cache,
            )
        )

    @app.post("/accounts", status_code=status.HTTP_201_CREATED)
    async def create_account(payload: CreateAccountPayload) -> dict[str, object]:
        def persist() -> AzureAccount:
            fingerprint = _payload_fingerprint(payload)
            request_id = payload.client_request_id
            with account_create_lock:
                if request_id:
                    existing = repository.get_account_command(request_id)
                    if existing is not None:
                        if existing["payload_fingerprint"] != fingerprint:
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    "client_request_id 已被另一份账号请求占用；"
                                    "原账号和密钥未被覆盖。"
                                ),
                            )
                        try:
                            return repository.get_account(str(existing["account_id"]))
                        except KeyError as exc:
                            raise HTTPException(
                                status_code=409,
                                detail=("账号幂等记录存在但关联账号缺失，请先导出诊断包。"),
                            ) from exc
                request_digest = (
                    hashlib.sha256(f"account:{request_id}".encode()).hexdigest()[:24]
                    if request_id
                    else None
                )
                credential_id = credentials.put(
                    payload.api_key,
                    credential_id=(
                        f"credential_request_{request_digest}" if request_digest else None
                    ),
                )
                account = AzureAccount.new(
                    display_name=payload.display_name,
                    region=payload.region,
                    credential_id=credential_id,
                    initial_billable_characters=payload.initial_billable_characters,
                    quota_characters=payload.quota_characters,
                    reset_cycle=payload.reset_cycle,
                    note=payload.note,
                )
                if request_digest:
                    account = replace(account, id=f"account_request_{request_digest}")
                try:
                    repository.create_account(
                        account,
                        client_request_id=request_id,
                        payload_fingerprint=fingerprint if request_id else None,
                    )
                except BaseException:
                    credentials.delete(credential_id)
                    raise
                return account

        account = await database_executor.run(persist)
        return _serialize_account(account)

    @app.get("/accounts")
    async def list_accounts() -> list[dict[str, object]]:
        accounts = await database_executor.run(repository.list_accounts)
        return [_serialize_account(account) for account in accounts]

    @app.get("/accounts/{account_id}")
    async def get_account(account_id: str) -> dict[str, object]:
        try:
            account = await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        api_key = await asyncio.to_thread(
            credentials.get,
            account.credential_id,
        )
        return await database_executor.run(
            _serialize_account_detail,
            account,
            api_key=api_key,
            repository=repository,
        )

    @app.patch("/accounts/{account_id}")
    async def update_account(account_id: str, payload: UpdateAccountPayload) -> dict[str, object]:
        try:
            account = await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        should_clear_batch_cache = payload.api_key is not None or (
            payload.region is not None and payload.region != account.region
        )
        next_credential_id = account.credential_id
        next_credential_version = account.credential_version
        if payload.api_key is not None:
            next_credential_id = await asyncio.to_thread(credentials.put, payload.api_key)
            next_credential_version += 1
        try:
            updated = await database_executor.run(
                repository.update_account,
                account_id,
                display_name=payload.display_name,
                region=payload.region,
                credential_id=next_credential_id,
                credential_version=next_credential_version,
                enabled=payload.enabled,
                initial_billable_characters=payload.initial_billable_characters,
                quota_characters=payload.quota_characters,
                reset_cycle=payload.reset_cycle,
                note=payload.note,
            )
        except KeyError as exc:
            if next_credential_id != account.credential_id:
                await asyncio.to_thread(credentials.delete, next_credential_id)
            raise HTTPException(status_code=404, detail="account not found") from exc
        if (
            next_credential_id != account.credential_id
            and await database_executor.run(
                repository.credential_snapshot_reference_count,
                account.credential_id,
            )
            == 0
        ):
            await asyncio.to_thread(credentials.delete, account.credential_id)
        if should_clear_batch_cache and batch_capability_cache is not None:
            batch_capability_cache.clear_account(account.credential_id)
            batch_capability_cache.clear_account(next_credential_id)
        if should_clear_batch_cache:
            catalog_cache.delete(account_id)
        return _serialize_account(updated)

    @app.get("/accounts/{account_id}/usage-summary")
    async def account_usage_summary(account_id: str) -> dict[str, object]:
        try:
            await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        summary = await database_executor.run(repository.account_usage_summary, account_id)
        return _serialize_usage_summary(summary)

    @app.post(
        "/accounts/{account_id}/usage-adjustments",
        status_code=status.HTTP_201_CREATED,
    )
    async def create_usage_adjustment(
        account_id: str,
        payload: UsageAdjustmentPayload,
    ) -> dict[str, object]:
        try:
            event = await database_executor.run(
                repository.record_usage_adjustment,
                account_id=account_id,
                characters=payload.characters,
                note=payload.note,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        return {
            "id": event.id,
            "account_id": event.account_id,
            "job_id": event.job_id,
            "scope": event.scope,
            "mode": event.mode,
            "adjustment_characters": event.adjustment_characters,
            "quota_period": event.quota_period,
            "note": event.note,
            "created_at": event.created_at.isoformat(),
        }

    @app.post(
        "/accounts/{account_id}/quota-periods/reset",
        status_code=status.HTTP_201_CREATED,
    )
    async def reset_account_quota_period(
        account_id: str,
        payload: QuotaPeriodResetPayload,
    ) -> dict[str, object]:
        try:
            period = await database_executor.run(
                repository.start_new_quota_period,
                account_id,
                opening_balance=payload.opening_balance,
                timezone=payload.timezone,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        return {
            "id": period.id,
            "account_id": period.account_id,
            "starts_at": period.starts_at.isoformat(),
            "ends_at": period.ends_at.isoformat() if period.ends_at else None,
            "timezone": period.timezone,
            "opening_balance": period.opening_balance,
            "closed_at": period.closed_at.isoformat() if period.closed_at else None,
            "created_at": period.created_at.isoformat(),
        }

    @app.get("/accounts/{account_id}/usage-ledger")
    async def account_usage_ledger(
        account_id: str,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, object]:
        try:
            await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        return await database_executor.run(
            repository.account_usage_ledger,
            account_id,
            page=page,
            page_size=page_size,
        )

    @app.get("/accounts/{account_id}/usage-events")
    async def account_usage_events(
        account_id: str,
        job_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        try:
            await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        events = await database_executor.run(
            repository.list_account_usage_events,
            account_id,
            job_id=job_id,
            limit=limit,
        )
        return [
            {
                "id": event.id,
                "job_id": event.job_id,
                "scope": event.scope,
                "characters": event.characters,
                "text_characters": event.text_characters,
                "azure_billable_chars": event.azure_billable_chars,
                "submitted_billable_characters": event.submitted_billable_characters,
                "provider_reported_chars": event.provider_reported_chars,
                "adjustment_characters": event.adjustment_characters,
                "mode": event.mode,
                "region": event.region,
                "voice_name": event.voice_name,
                "charge_basis": event.charge_basis,
                "quota_period": event.quota_period,
                "note": event.note,
                "request_id": event.request_id,
                "created_at": event.created_at.isoformat(),
            }
            for event in events
        ]

    @app.get("/accounts/{account_id}/usage-ledger.csv")
    async def account_usage_ledger_csv(account_id: str) -> Response:
        try:
            await database_executor.run(repository.get_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        ledger = await database_executor.run(
            repository.account_usage_ledger,
            account_id,
            page=1,
            page_size=10_000,
        )
        stream = StringIO()
        fieldnames = [
            "job_id",
            "job_name",
            "mode",
            "region",
            "voice_name",
            "event_count",
            "text_characters",
            "azure_billable_chars",
            "submitted_billable_characters",
            "provider_reported_chars",
            "created_at",
        ]
        writer = DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(ledger["items"])
        return Response(content=stream.getvalue(), media_type="text/csv; charset=utf-8")

    @app.delete("/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_account(account_id: str) -> Response:
        try:
            account = await database_executor.run(repository.get_account, account_id)
            await database_executor.run(repository.delete_account, account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        if (
            await database_executor.run(
                repository.credential_snapshot_reference_count,
                account.credential_id,
            )
            == 0
        ):
            await asyncio.to_thread(credentials.delete, account.credential_id)
        catalog_cache.delete(account_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/accounts/{account_id}/test")
    async def test_account(account_id: str) -> dict[str, object]:
        with timing_recorder.measure("credential_decrypt"):
            account, api_key = await _load_account_secret(
                repository,
                credentials,
                account_id,
            )
        usage = await database_executor.run(repository.account_usage_summary, account.id)
        health_started = time.perf_counter()
        try:
            voices_started = time.perf_counter()
            try:
                voices = await catalog_factory(api_key, account.region).list_voices()
            finally:
                timing_recorder.record(
                    "voices_list",
                    (time.perf_counter() - voices_started) * 1000,
                )
        except AuthenticationError as exc:
            return _account_health_payload(
                usage=usage,
                voice_count=0,
                status_value="invalid_key",
                last_error=str(exc),
            )
        except RateLimitError as exc:
            return _account_health_payload(
                usage=usage,
                voice_count=0,
                status_value="rate_limited",
                last_error=str(exc),
            )
        except (NetworkConnectError, NetworkReadError) as exc:
            return _account_health_payload(
                usage=usage,
                voice_count=0,
                status_value="unreachable",
                last_error=str(exc),
            )
        except AzureServiceError as exc:
            return _account_health_payload(
                usage=usage,
                voice_count=0,
                status_value="azure_error",
                last_error=str(exc),
            )
        finally:
            timing_recorder.record(
                "azure_account_health",
                (time.perf_counter() - health_started) * 1000,
            )
        return _account_health_payload(
            usage=usage,
            voice_count=len(voices),
            status_value="ok",
            last_error=None,
        )

    @app.get("/accounts/{account_id}/voices")
    async def list_account_voices(
        account_id: str,
        refresh: bool = True,
    ) -> list[dict[str, object]]:
        if refresh:
            with timing_recorder.measure("credential_decrypt"):
                account, api_key = await _load_account_secret(
                    repository,
                    credentials,
                    account_id,
                )
            voices_started = time.perf_counter()
            try:
                voices = await catalog_factory(api_key, account.region).list_voices()
            finally:
                elapsed_ms = (time.perf_counter() - voices_started) * 1000
                timing_recorder.record(
                    "voices_list",
                    elapsed_ms,
                )
                # voices/list is also the startup account-health probe; record
                # both requested stages without making a duplicate Azure call.
                timing_recorder.record("azure_account_health", elapsed_ms)
            await asyncio.to_thread(catalog_cache.put, account, voices)
        else:
            try:
                account = await database_executor.run(repository.get_account, account_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="account not found") from exc
            if not account.enabled:
                raise HTTPException(status_code=422, detail="账号已停用")
            with timing_recorder.measure("cached_voices_read"):
                voices = await asyncio.to_thread(catalog_cache.get, account)
        return [
            {
                "short_name": voice.short_name,
                "locale": voice.locale,
                "gender": voice.gender,
                "local_name": voice.local_name,
                "voice_type": voice.voice_type,
                "sample_rate_hertz": voice.sample_rate_hertz,
                "styles": list(voice.styles),
            }
            for voice in voices
        ]

    @app.post("/accounts/{account_id}/preview")
    async def preview_voice(account_id: str, payload: PreviewVoicePayload) -> dict[str, object]:
        account, api_key = await _load_account_secret(
            repository,
            credentials,
            account_id,
        )
        voice = VoiceSettings(
            short_name=payload.voice.short_name,
            output_format=payload.voice.output_format,
            rate=payload.voice.rate,
            pitch_hz=payload.voice.pitch_hz,
            volume=payload.voice.volume,
            style=payload.voice.style,
            style_degree=payload.voice.style_degree,
        )
        text = (payload.text or _default_preview_text(payload.language)).strip()
        if not text:
            text = _default_preview_text(payload.language)
        preview_dir = repository.database_path.parent / "previews"
        preview_dir.mkdir(parents=True, exist_ok=True)
        safe_voice = safe_output_name(voice.short_name.replace(":", "_"))
        output_path = preview_dir / (
            f"preview_{safe_voice}_{uuid4().hex[:8]}{output_extension(voice.output_format)}"
        )
        try:
            result = await RestSynthesizer(api_key, account.region).synthesize(
                ssml=build_ssml(text, language=payload.language, settings=voice),
                output_path=output_path,
                output_format=voice.output_format,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"{type(exc).__name__}: {exc}"[:500],
            ) from exc
        await database_executor.run(
            repository.record_usage_event,
            account_id=account.id,
            job_id=f"preview-{uuid4().hex}",
            scope="preview",
            text=text,
            mode="preview",
            region=account.region,
            voice_name=voice.short_name,
            charge_basis="success",
            request_id=result.request_id,
        )
        return {
            "audio_path": str(result.output_path),
            "byte_size": result.byte_size,
            "request_id": result.request_id,
            "elapsed_seconds": result.elapsed_seconds,
        }

    @app.post("/jobs/{job_id}/pause")
    async def pause_job(job_id: str) -> dict[str, object]:
        if job_manager is not None:
            try:
                return await _serialize_job_async(
                    job_manager.pause(job_id),
                    repository,
                    batch_capability_cache,
                )
            except InvalidTransition as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        job = await asyncio.to_thread(_load_job, repository, job_id)
        try:
            target = JobStatus.PAUSING if job.status == JobStatus.RUNNING else JobStatus.PAUSED
            job.transition(target)
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await database_executor.run(job_coordinator.persist, job)
        return await _serialize_job_async(job, repository, batch_capability_cache)

    @app.post("/jobs/{job_id}/resume")
    async def resume_job(job_id: str) -> dict[str, object]:
        if job_manager is not None:
            try:
                return await _serialize_job_async(
                    job_manager.resume(job_id),
                    repository,
                    batch_capability_cache,
                )
            except InvalidTransition as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        job = await asyncio.to_thread(_load_job, repository, job_id)
        try:
            job.transition(JobStatus.QUEUED)
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await database_executor.run(job_coordinator.persist, job)
        return await _serialize_job_async(job, repository, batch_capability_cache)

    @app.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            return await _serialize_job_async(
                job_manager.cancel(job_id),
                repository,
                batch_capability_cache,
            )
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/retry")
    async def retry_job(job_id: str) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            return await _serialize_job_async(
                job_manager.retry(job_id),
                repository,
                batch_capability_cache,
            )
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/recover-missing")
    async def recover_missing_job(job_id: str) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            return await _serialize_job_async(
                job_manager.recover_missing(job_id),
                repository,
                batch_capability_cache,
            )
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/artifacts/save-as")
    async def save_locked_artifact_as(
        job_id: str,
        payload: ArtifactSaveAsPayload,
    ) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            return await _serialize_job_async(
                job_manager.save_locked_artifact_as(job_id, payload.destination_path),
                repository,
                batch_capability_cache,
            )
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/subtitles")
    async def rebuild_subtitles(
        job_id: str,
        payload: RebuildSubtitlesPayload | None = None,
    ) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        options = payload or RebuildSubtitlesPayload()
        try:
            async_rebuild = getattr(job_manager, "rebuild_subtitles_async", None)
            kwargs = dict(
                force_local=options.force_local,
                clear_cache=options.clear_cache,
                low_confidence_only=options.low_confidence_only,
                relayout_only=options.relayout_only,
            )
            job = (
                await async_rebuild(job_id, **kwargs)
                if callable(async_rebuild)
                else job_manager.rebuild_subtitles(job_id, **kwargs)
            )
            return await _serialize_job_async(
                job,
                repository,
                batch_capability_cache,
            )
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/jobs/{job_id}/subtitles/recovery-plan")
    async def preview_subtitle_recovery(
        job_id: str,
        payload: RebuildSubtitlesPayload | None = None,
    ) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        options = payload or RebuildSubtitlesPayload()
        try:
            async_preview = getattr(job_manager, "preview_subtitle_recovery_async", None)
            if callable(async_preview):
                return await async_preview(
                    job_id,
                    force_local=options.force_local,
                    clear_cache=options.clear_cache,
                    low_confidence_only=options.low_confidence_only,
                    relayout_only=options.relayout_only,
                )
            return await database_executor.run(
                job_manager.preview_subtitle_recovery,
                job_id,
                force_local=options.force_local,
                clear_cache=options.clear_cache,
                low_confidence_only=options.low_confidence_only,
                relayout_only=options.relayout_only,
            )
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_job(job_id: str) -> Response:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            job_manager.delete(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    async def _resume_interrupted_maintenance() -> None:
        nonlocal runtime_repair_task, runtime_repair_state
        nonlocal cache_cleanup_task, cache_cleanup_state
        interrupted = await database_executor.run(
            repository.list_maintenance_tasks,
            statuses=("interrupted",),
            limit=100,
        )
        latest_by_kind: dict[str, dict[str, object]] = {}
        for task in interrupted:
            latest_by_kind[str(task["kind"])] = task
        selected_ids = {str(task["id"]) for task in latest_by_kind.values()}
        for task in interrupted:
            if str(task["id"]) in selected_ids:
                continue
            await database_executor.run(
                repository.update_maintenance_task,
                str(task["id"]),
                status="cancelled",
                error="superseded by a newer interrupted maintenance task",
            )
        runtime_task = latest_by_kind.get("runtime_repair")
        if runtime_task is not None:
            options = RuntimeRepairPayload.model_validate(runtime_task.get("request") or {})
            task_id = str(runtime_task["id"])
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="queued",
            )
            runtime_repair_state = {
                "task_id": task_id,
                "status": "queued",
                "stage": "应用重启后自动继续字幕运行环境修复",
                "progress_messages": [],
                "resumed_after_restart": True,
            }
            runtime_repair_task = asyncio.create_task(
                _run_runtime_repair(task_id, options),
                name=f"runtime-repair-resumed-{task_id}",
            )
        cleanup_task = latest_by_kind.get("cache_cleanup")
        if cleanup_task is not None:
            task_id = str(cleanup_task["id"])
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="queued",
            )
            cache_cleanup_state = {
                **_cache_cleanup_snapshot(task_id=task_id, status_value="queued"),
                "resumed_after_restart": True,
            }
            cache_cleanup_task = asyncio.create_task(
                _run_cache_cleanup(task_id),
                name=f"cache-cleanup-resumed-{task_id}",
            )

    lifecycle.add_startup(_resume_interrupted_maintenance)

    async def _stop_runtime_repair() -> None:
        if runtime_repair_task is not None and not runtime_repair_task.done():
            runtime_repair_task.cancel()
            with suppress(asyncio.CancelledError):
                await runtime_repair_task

    lifecycle.add_shutdown(_stop_runtime_repair)

    return app


def _load_job(repository: Repository, job_id: str) -> Job:
    try:
        return repository.get_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="job not found") from exc


async def _load_account_secret(
    repository: Repository,
    credentials: CredentialStore,
    account_id: str,
) -> tuple[AzureAccount, str]:
    return await shared_database_executor().run(
        _load_account_secret_sync,
        repository,
        credentials,
        account_id,
    )


def _load_account_secret_sync(
    repository: Repository,
    credentials: CredentialStore,
    account_id: str,
) -> tuple[AzureAccount, str]:
    try:
        account = repository.get_account(account_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="account not found") from exc
    if not account.enabled:
        raise HTTPException(
            status_code=422,
            detail="当前 Azure 账号已停用；请启用账号或切换其他账号后再提交任务。",
        )
    api_key = credentials.get(account.credential_id)
    if not api_key:
        raise HTTPException(status_code=409, detail="account credential is missing")
    return account, api_key


def _resource_manifest_status() -> dict[str, object]:
    candidates: list[Path] = []
    configured = os.environ.get("SUPEIYIN_RESOURCE_MANIFEST")
    if configured:
        candidates.append(Path(configured))
    executable_dir = Path(sys.executable).resolve().parent
    candidates.extend(
        [
            executable_dir / "resources" / "resource-manifest.json",
            executable_dir.parent / "resources" / "resource-manifest.json",
            Path(__file__).resolve().parents[3]
            / "src-tauri"
            / "resources"
            / "resource-manifest.json",
        ]
    )
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            return {
                "present": False,
                "path": str(candidate),
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }
        resources = data.get("resources") if isinstance(data, dict) else None
        return {
            "present": True,
            "path": str(candidate),
            "schema_version": data.get("schema_version") if isinstance(data, dict) else None,
            "resource_count": len(resources) if isinstance(resources, list) else 0,
            "resources": [
                {
                    "name": item.get("name"),
                    "bundle_path": item.get("bundle_path"),
                    "size_bytes": item.get("size_bytes"),
                    "sha256": item.get("sha256"),
                }
                for item in (resources if isinstance(resources, list) else [])
                if isinstance(item, dict)
            ],
        }
    return {
        "present": False,
        "path": None,
        "error": "resource-manifest.json not found",
    }


def _classify_runtime_repair_error(exc: Exception) -> dict[str, object]:
    """Map installer failures to stable support codes and actionable recovery."""

    message = f"{type(exc).__name__}: {exc}".lower()
    if "ensurepip" in message or "venv" in message and "pip" in message:
        return {
            "error_code": "ensurepip_blocked",
            "recovery_action": (
                "检查安全软件是否隔离临时 pip 文件，将字幕 runtime 与系统临时目录"
                "加入允许列表后重试；"
                "应用会保留上一版健康环境。"
            ),
            "cpu_fallback_available": True,
        }
    if "winerror 1114" in message or "c10.dll" in message:
        return {
            "error_code": "torch_dll_initialization_failed",
            "recovery_action": (
                "更新 Microsoft VC++ x64 运行库和显卡驱动后重试；也可使用 CPU 兼容档，"
                "不会删除上一版健康环境。"
            ),
            "cpu_fallback_available": True,
        }
    if "signature" in message or "sha256" in message or "hash" in message:
        return {
            "error_code": "runtime_integrity_failed",
            "recovery_action": "不要绕过校验；切换可信镜像或网络后继续下载。",
            "cpu_fallback_available": False,
        }
    if "no space" in message or "disk" in message and "space" in message:
        return {
            "error_code": "runtime_disk_space_insufficient",
            "recovery_action": "释放字幕运行环境所在磁盘空间后继续，现有健康环境不会被删除。",
            "cpu_fallback_available": False,
        }
    if any(
        token in message
        for token in ("permissionerror", "access is denied", "拒绝访问", "quarantine")
    ):
        return {
            "error_code": "runtime_security_software_blocked",
            "recovery_action": "检查安全软件隔离记录并允许速配音字幕 runtime 目录，然后重试。",
            "cpu_fallback_available": True,
        }
    if any(
        token in message for token in ("download", "urlerror", "timed out", "connection", "network")
    ):
        return {
            "error_code": "runtime_download_failed",
            "recovery_action": "检查代理或网络后继续；已下载的 .part 会断点续传。",
            "cpu_fallback_available": True,
        }
    if "没有可回滚" in message or "上一版字幕运行环境不存在" in message:
        return {
            "error_code": "runtime_rollback_unavailable",
            "recovery_action": "当前没有可恢复的上一版环境，请执行自动修复或 CPU 兼容档修复。",
            "cpu_fallback_available": True,
        }
    return {
        "error_code": "runtime_install_failed",
        "recovery_action": "保留安装日志并重试；若仍失败，可选择 CPU 兼容档或回滚上一版。",
        "cpu_fallback_available": True,
    }


def _runtime_status_payload(status: AlignmentRuntimeStatus) -> dict[str, object]:
    return {
        "ready": status.ready,
        "runtime_dir": str(status.runtime_dir),
        "python_path": str(status.python_path),
        "message": status.message,
        "cuda_available": getattr(status, "cuda_available", None),
        "cuda_usable": getattr(status, "cuda_usable", None),
        "torch_version": getattr(status, "torch_version", None),
        "device_name": getattr(status, "device_name", None),
        "device_capability": getattr(status, "device_capability", None),
        "torch_cuda": getattr(status, "torch_cuda", None),
        "device_status": getattr(status, "device_status", None),
        "alignment_device": getattr(status, "alignment_device", None),
        "runtime_probe_warning": getattr(status, "runtime_probe_warning", None),
        "python_version": getattr(status, "python_version", None),
        "profile": getattr(status, "profile", None),
        "requested_device": getattr(status, "requested_device", None),
        "fallback_reason": getattr(status, "fallback_reason", None),
        "rollback_available": getattr(status, "rollback_available", False),
    }


def _runtime_benchmark_payload(result: object) -> dict[str, object]:
    return {
        "ok": bool(getattr(result, "ok", False)),
        "runtime_dir": str(getattr(result, "runtime_dir", "")),
        "python_path": str(getattr(result, "python_path", "")),
        "message": str(getattr(result, "message", "")),
        "cuda_available": getattr(result, "cuda_available", None),
        "cuda_usable": getattr(result, "cuda_usable", None),
        "torch_version": getattr(result, "torch_version", None),
        "device_name": getattr(result, "device_name", None),
        "device_capability": getattr(result, "device_capability", None),
        "torch_cuda": getattr(result, "torch_cuda", None),
        "device_status": getattr(result, "device_status", None),
        "alignment_device": getattr(result, "alignment_device", None),
        "runtime_probe_warning": getattr(result, "runtime_probe_warning", None),
        "python_version": getattr(result, "python_version", None),
        "benchmark_device": getattr(result, "benchmark_device", None),
        "benchmark_seconds": getattr(result, "benchmark_seconds", None),
    }


def _artifact_status_summary(repository: Repository, jobs: list[Job]) -> dict[str, object]:
    audio_states: dict[str, int] = {}
    subtitle_states: dict[str, int] = {}
    for job in jobs:
        audio = repository.get_audio_artifact(job.id)
        subtitle = repository.get_subtitle_artifact(job.id)
        audio_states[audio.status.value] = audio_states.get(audio.status.value, 0) + 1
        subtitle_states[subtitle.status.value] = subtitle_states.get(subtitle.status.value, 0) + 1
    return {
        "audio": audio_states,
        "subtitle": subtitle_states,
    }


def _account_status_summary(
    repository: Repository,
    accounts: list[AzureAccount],
) -> dict[str, object]:
    warning_count = 0
    critical_count = 0
    enabled_count = 0
    for account in accounts:
        if account.enabled:
            enabled_count += 1
        usage = repository.account_usage_summary(account.id)
        if usage.warning_level == "critical":
            critical_count += 1
        elif usage.warning_level == "warning":
            warning_count += 1
    return {
        "enabled": enabled_count,
        "disabled": max(0, len(accounts) - enabled_count),
        "usage_warning": warning_count,
        "usage_critical": critical_count,
    }


def _local_service_status(
    app: FastAPI,
    data_dir: Path,
    log_paths: list[Path],
) -> dict[str, object]:
    started_monotonic = float(getattr(app.state, "started_monotonic", _PROCESS_STARTED_MONOTONIC))
    uptime_seconds = max(0.0, time.monotonic() - started_monotonic)
    return {
        "pid": os.getpid(),
        "port": getattr(app.state, "port", None),
        "uptime_seconds": round(uptime_seconds, 1),
        "python_executable": sys.executable,
        "data_dir": str(data_dir),
        "log_paths": [str(path) for path in log_paths],
    }


def _database_status(repository: Repository) -> dict[str, object]:
    database_path = repository.database_path
    wal_path = Path(f"{database_path}-wal")
    shm_path = Path(f"{database_path}-shm")
    try:
        status = repository.database_status(timeout_seconds=10.0)
        return {
            "path": str(database_path),
            "exists": database_path.exists(),
            "byte_size": database_path.stat().st_size if database_path.exists() else 0,
            "wal_byte_size": wal_path.stat().st_size if wal_path.exists() else 0,
            "shm_byte_size": shm_path.stat().st_size if shm_path.exists() else 0,
            **status,
        }
    except Exception as exc:
        return {
            "path": str(database_path),
            "exists": database_path.exists(),
            "probe": "error",
            "integrity_check": "not_run",
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }


def _disk_status(data_dir: Path) -> dict[str, object]:
    try:
        usage = shutil.disk_usage(data_dir)
        return {
            "path": str(data_dir),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
        }
    except Exception as exc:
        return {
            "path": str(data_dir),
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }


def _cleanup_disposable_cache(
    data_dir: Path,
    *,
    now: datetime | None = None,
    protected_job_ids: set[str] | None = None,
    max_scan_seconds: float = 45.0,
    dry_run: bool = False,
) -> dict[str, object]:
    reference_time = (now or datetime.now(UTC)).timestamp()
    started = time.monotonic()
    protected_job_ids = protected_job_ids or set()
    deleted: list[str] = []
    bytes_reclaimed = 0
    counts: dict[str, int] = {}
    seen: set[Path] = set()

    def process_path(path: Path, *, max_age_seconds: float, category: str) -> bool:
        nonlocal bytes_reclaimed
        try:
            resolved = path.resolve()
        except OSError:
            return True
        if resolved in seen or not path.is_file():
            return True
        seen.add(resolved)
        try:
            stat = path.stat()
        except OSError:
            return True
        if reference_time - stat.st_mtime < max_age_seconds:
            return True
        if not dry_run:
            try:
                path.unlink()
            except OSError:
                return True
        deleted.append(str(path))
        bytes_reclaimed += stat.st_size
        counts[category] = counts.get(category, 0) + 1
        return True

    policies = (
        (data_dir / "previews", lambda _name: True, 7 * 24 * 60 * 60, "previews"),
        (
            data_dir / "diagnostics",
            lambda name: name.lower().endswith(".zip"),
            30 * 24 * 60 * 60,
            "diagnostics",
        ),
        (
            data_dir / "jobs",
            lambda name: (
                name.lower().endswith((".part", ".part.mp3", ".part.wav"))
                or ".part." in name.lower()
            ),
            24 * 60 * 60,
            "parts",
        ),
    )
    scanned_files = 0
    scan_truncated = False
    for root, matcher, max_age_seconds, category in policies:
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if time.monotonic() - started >= max(1.0, max_scan_seconds):
                scan_truncated = True
                break
            scanned_files += 1
            if category == "parts":
                try:
                    relative = path.relative_to(root)
                    job_id = relative.parts[0] if relative.parts else ""
                except ValueError:
                    job_id = ""
                if job_id in protected_job_ids:
                    continue
            if matcher(path.name):
                process_path(path, max_age_seconds=max_age_seconds, category=category)
        if scan_truncated:
            break
    return {
        "files_deleted": len(deleted),
        "bytes_reclaimed": bytes_reclaimed,
        "categories": counts,
        "deleted_paths": deleted[:50],
        "scanned_files": scanned_files,
        "scan_truncated": scan_truncated,
        "dry_run": dry_run,
    }


def _gpu_status() -> dict[str, object]:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return {
            "available": False,
            "driver": None,
            "devices": [],
            "message": "nvidia-smi not found",
        }
    try:
        result = subprocess.run(
            [
                executable,
                "--query-gpu=name,driver_version,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=4,
        )
    except Exception as exc:
        return {
            "available": False,
            "driver": None,
            "devices": [],
            "message": f"{type(exc).__name__}: {exc}"[:300],
        }
    if result.returncode != 0:
        return {
            "available": False,
            "driver": None,
            "devices": [],
            "message": (result.stderr or result.stdout or "nvidia-smi failed")[:300],
        }
    devices: list[dict[str, object]] = []
    driver: str | None = None
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        name, driver_version, memory_total = parts[:3]
        driver = driver or driver_version
        try:
            memory_mb: int | None = int(float(memory_total))
        except ValueError:
            memory_mb = None
        devices.append(
            {
                "name": name,
                "driver_version": driver_version,
                "memory_total_mb": memory_mb,
            }
        )
    return {
        "available": bool(devices),
        "driver": driver,
        "devices": devices,
        "message": "ok" if devices else "no GPU rows returned",
    }


def _recent_error_summary(repository: Repository, jobs: list[Job]) -> dict[str, object]:
    errors: list[dict[str, object]] = []
    azure_error_prefixes = (
        "Azure",
        "AuthenticationError",
        "Network",
        "RateLimit",
        "RemoteProtocol",
        "Batch",
        "HTTP",
    )
    for job in sorted(jobs, key=lambda item: item.updated_at, reverse=True)[:80]:
        if job.error_message:
            message = job.error_message[:500]
            is_azure = any(token in message for token in azure_error_prefixes)
            errors.append(
                {
                    "job_id": job.id,
                    "job_name": job.display_name,
                    "stage": job.status.value,
                    "error_code": job.error_code,
                    "message": message,
                    "is_azure_related": is_azure,
                    "updated_at": job.updated_at.isoformat(),
                }
            )
        for chunk in repository.list_chunks(job.id):
            if not chunk.error_code:
                continue
            message = (chunk.error_message or chunk.error_code)[:500]
            is_azure = any(
                token in message or token in chunk.error_code for token in azure_error_prefixes
            )
            errors.append(
                {
                    "job_id": job.id,
                    "job_name": job.display_name,
                    "stage": f"chunk-{chunk.sequence}",
                    "error_code": chunk.error_code,
                    "message": message,
                    "request_id": chunk.request_id,
                    "is_azure_related": is_azure,
                    "updated_at": job.updated_at.isoformat(),
                }
            )
            if len(errors) >= 30:
                break
        if len(errors) >= 30:
            break
    azure_related = [item for item in errors if item.get("is_azure_related")]
    return {
        "total": len(errors),
        "azure_related": len(azure_related),
        "items": errors[:20],
    }


def _recent_log_paths(
    data_dir: Path,
    *,
    limit: int = 8,
    max_bytes: int = 5 * 1024 * 1024,
) -> list[Path]:
    search_dirs = [
        data_dir / "logs",
        data_dir,
    ]
    candidates: list[Path] = []
    seen: set[Path] = set()
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for pattern in ("*.log", "*.txt"):
            for path in directory.glob(pattern):
                resolved = path.resolve()
                if resolved in seen or not path.is_file():
                    continue
                seen.add(resolved)
                try:
                    if path.stat().st_size > max_bytes:
                        continue
                except OSError:
                    continue
                candidates.append(path)
    candidates.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
    return candidates[:limit]


def _default_preview_text(language: str) -> str:
    if language.lower().startswith("zh"):
        return "这是速配音的音色试听，用于确认声音、语速和音调是否合适。"
    if language.lower().startswith("es"):
        return "Esta es una breve prueba de voz para confirmar el tono y la velocidad."
    return "This is a short voice preview for checking the voice, speed, and pitch."
