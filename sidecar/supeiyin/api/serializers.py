from __future__ import annotations

from typing import TYPE_CHECKING

import hashlib
import os
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.config.feature_flags import FeatureFlagRegistry, feature_flags_path
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import (
    AccountUsageSummary,
    AudioArtifact,
    AzureAccount,
    Chunk,
    ChunkStatus,
    Job,
    JobStageAttempt,
    JobStatus,
    SubtitleArtifact,
    SubtitleStatus,
    TimingCandidate,
    TtsMode,
)
from supeiyin.domain.voice_capabilities import voice_capabilities
from supeiyin.engine.job_output import safe_output_name
from supeiyin.media.atomic import atomic_replace, file_sha256
from supeiyin.persistence.executor import shared_database_executor
from supeiyin.persistence.repository import Repository


if TYPE_CHECKING:
    from supeiyin.api.schemas import CreateJobPayload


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
        "locked_artifact": next((
            {"kind": item["artifact_kind"], "path": str(item["destination_path"])}
            for item in reversed(repository.list_artifact_publications(job.id))
            if item["state"] == "destination_locked"
        ), None) if job.error_code == "ARTIFACT_DESTINATION_LOCKED" else None,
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
    if len(api_key) <= 4:
        return "****"
    if len(api_key) <= 8:
        return f"{api_key[:1]}****{api_key[-1:]}"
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

_file_sha256 = file_sha256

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
