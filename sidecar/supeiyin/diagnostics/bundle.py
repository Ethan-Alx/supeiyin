from __future__ import annotations

import hashlib
import json
import platform
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from supeiyin import __version__
from supeiyin.config.feature_flags import FeatureFlagRegistry, feature_flags_path
from supeiyin.diagnostics.redaction import redact
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.repository import Repository

_SENSITIVE_KEYS = {
    "api_key",
    "key",
    "password",
    "token",
    "authorization",
    "subscription_key",
    "credential",
    "secret",
    "sig",
}


def _sanitize(value: Any, key: str = "") -> Any:
    lowered = key.lower().replace("-", "_")
    if any(part in lowered for part in _SENSITIVE_KEYS):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            str(item_key): _sanitize(item_value, str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, list | tuple):
        return [_sanitize(item) for item in value]
    return redact(value) if isinstance(value, str) else value


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


def _validate_diagnostic_zip(path: Path) -> None:
    if not zipfile.is_zipfile(path):
        raise ValueError("diagnostic bundle is not a readable ZIP file")
    with zipfile.ZipFile(path) as archive:
        required = {"summary.json", "settings.json", "jobs.json", "accounts.json"}
        if not required.issubset(archive.namelist()):
            raise ValueError("diagnostic bundle is missing required members")


def create_diagnostic_bundle(
    output_path: Path,
    *,
    repository: Repository,
    log_paths: list[Path],
    safe_settings: dict[str, Any],
) -> Path:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    publisher = ArtifactPublisher(repository)
    part_path = publisher.staging_path(output_path)
    part_path.unlink(missing_ok=True)
    jobs = []
    feature_flags = FeatureFlagRegistry(feature_flags_path(repository.database_path.parent))
    for job in repository.list_jobs():
        audio_artifact = repository.get_audio_artifact(job.id)
        subtitle_artifact = repository.get_subtitle_artifact(job.id)
        input_name_hash = hashlib.sha256(job.input_path.name.encode("utf-8")).hexdigest()[:12]
        jobs.append(
            {
                "id": job.id,
                "status": job.status.value,
                "mode": job.mode.value,
                "language": job.language,
                "region": job.region,
                "voice": job.voice.short_name,
                "voice_style": job.voice.style,
                "voice_rate": job.voice.rate,
                "voice_pitch_hz": job.voice.pitch_hz,
                "input_name_hash": input_name_hash,
                "total_chunks": job.total_chunks,
                "completed_chunks": job.completed_chunks,
                "failed_chunks": job.failed_chunks,
                "input_characters": job.input_characters,
                "audio_artifact": {
                    "status": audio_artifact.status.value,
                    "has_merged_path": audio_artifact.merged_path is not None,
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
                    "has_srt_path": subtitle_artifact.srt_path is not None,
                    "pipeline_version": subtitle_artifact.pipeline_version,
                    "cache_hit": subtitle_artifact.cache_hit,
                    "updated_at": subtitle_artifact.updated_at.isoformat(),
                },
                "subtitle_source": job.subtitle_source,
                "subtitle_status": job.subtitle_status.value,
                "subtitle_pipeline_version": job.subtitle_pipeline_version,
                "subtitle_timing_source": job.subtitle_timing_source,
                "subtitle_quality": _sanitize(job.subtitle_quality or {}),
                "error_code": job.error_code,
                "error_message": redact(job.error_message or ""),
                "batch_synthesis_id": job.batch_synthesis_id,
                "batch_submitted": job.batch_submitted,
                "batch_generation_seconds": job.batch_generation_seconds,
                "batch_download_seconds": job.batch_download_seconds,
                "batch_download_method": job.batch_download_method,
                "created_at": job.created_at.isoformat(),
                "updated_at": job.updated_at.isoformat(),
                "feature_flags": feature_flags.snapshot(job.id, account_id=job.account_id),
            }
        )
    accounts = [
        {
            "id": account.id,
            "region": account.region,
            "enabled": account.enabled,
            "created_at": account.created_at.isoformat(),
        }
        for account in repository.list_accounts()
    ]
    summary = {
        "version": __version__,
        "generated_at": datetime.now(UTC).isoformat(),
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "job_count": len(jobs),
        "account_count": len(accounts),
    }
    try:
        with zipfile.ZipFile(part_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("summary.json", _json_bytes(summary))
            archive.writestr("settings.json", _json_bytes(_sanitize(safe_settings)))
            archive.writestr("jobs.json", _json_bytes(jobs))
            archive.writestr("accounts.json", _json_bytes(accounts))
            for index, log_path in enumerate(log_paths, start=1):
                if not Path(log_path).is_file():
                    continue
                content = Path(log_path).read_text(encoding="utf-8", errors="replace")
                archive.writestr(f"logs/log-{index:02d}.txt", redact(content))
        output_path = publisher.publish(
            job_id=None,
            artifact_kind="diagnostic_bundle",
            prepared_path=part_path,
            destination_path=output_path,
            validator=_validate_diagnostic_zip,
        )
    except PermissionError:
        raise
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise
    return output_path
