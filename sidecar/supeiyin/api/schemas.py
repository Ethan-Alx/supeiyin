from __future__ import annotations

from typing import TYPE_CHECKING

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from supeiyin.domain.models import Job, OutputFormat, TtsMode

if TYPE_CHECKING:
    from supeiyin.persistence.repository import Repository


_AZURE_REGION_RE = re.compile(r"^[a-z0-9-]{2,40}$")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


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

def _validate_azure_region(value: str) -> str:
    cleaned = value.strip().lower()
    if not _AZURE_REGION_RE.fullmatch(cleaned):
        raise ValueError("region must be a valid Azure Speech region identifier")
    return cleaned

def _csv_safe_row(row: Mapping[str, object], fieldnames: list[str]) -> dict[str, object]:
    safe: dict[str, object] = {}
    for field in fieldnames:
        value = row.get(field, "")
        if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
            safe[field] = f"'{value}"
        else:
            safe[field] = value
    return safe

class CreateAccountPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=100)
    region: str = Field(min_length=2, max_length=40)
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

    @field_validator("region")
    @classmethod
    def validate_region(cls, value: str) -> str:
        return _validate_azure_region(value)

class UpdateAccountPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    region: str | None = Field(default=None, min_length=2, max_length=40)
    api_key: str | None = Field(default=None, min_length=1, max_length=4_096)
    enabled: bool | None = None
    initial_billable_characters: int | None = Field(default=None, ge=0)
    quota_characters: int | None = Field(default=None, ge=1)
    reset_cycle: str | None = Field(default=None, min_length=1, max_length=40)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("region")
    @classmethod
    def validate_region(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_azure_region(value)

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
