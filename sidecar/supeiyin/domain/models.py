from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from uuid import uuid4


class InvalidTransition(ValueError):
    """Raised when a job is moved to an invalid state."""


class JobStatus(StrEnum):
    DRAFT = "draft"
    QUEUED = "queued"
    PREPARING = "preparing"
    RUNNING = "running"
    DOWNLOADING = "downloading"
    VALIDATING = "validating"
    MERGING = "merging"
    SUBTITLING = "subtitling"
    PACKAGING = "packaging"
    PAUSING = "pausing"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    RETRY_WAIT = "retry_wait"
    RECOVERABLE_FAILED = "recoverable_failed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"


class JobDesiredState(StrEnum):
    RUN = "run"
    PAUSE_AFTER_CURRENT = "pause_after_current"
    CANCEL_AFTER_CURRENT = "cancel_after_current"


class TtsMode(StrEnum):
    REST = "rest"
    BATCH = "batch"


class UsageMode(StrEnum):
    REST = "rest"
    BATCH = "batch"
    PREVIEW = "preview"
    RECOVERY = "recovery"


@dataclass(frozen=True, slots=True)
class UserIntent:
    job_id: str
    desired_state: JobDesiredState
    revision: int = 0
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class JobStageAttempt:
    id: str
    job_id: str
    stage: str
    attempt: int
    status: str
    provider: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    elapsed_ms: int | None = None
    safe_details: dict[str, object] = field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None

    @classmethod
    def new(
        cls,
        *,
        job_id: str,
        stage: str,
        status: str,
        attempt: int = 1,
        provider: str | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        elapsed_ms: int | None = None,
        safe_details: dict[str, object] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> JobStageAttempt:
        return cls(
            id=f"stage_attempt_{uuid4().hex}",
            job_id=job_id,
            stage=stage,
            attempt=max(1, int(attempt)),
            status=status,
            provider=provider,
            started_at=started_at or datetime.now(UTC),
            finished_at=finished_at,
            elapsed_ms=elapsed_ms,
            safe_details=dict(safe_details or {}),
            error_code=error_code,
            error_message=error_message,
        )


@dataclass(frozen=True, slots=True)
class TimingCandidate:
    id: str
    job_id: str
    provider: str
    scope: str
    language: str
    confidence: float | None = None
    anchor_count: int = 0
    max_anchor_chars: int = 0
    max_anchor_seconds: float = 0.0
    rejected_reason: str | None = None
    quality: dict[str, object] = field(default_factory=dict)
    artifact_path: Path | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def new(
        cls,
        *,
        job_id: str,
        provider: str,
        language: str,
        scope: str = "job",
        confidence: float | None = None,
        anchor_count: int = 0,
        max_anchor_chars: int = 0,
        max_anchor_seconds: float = 0.0,
        rejected_reason: str | None = None,
        quality: dict[str, object] | None = None,
        artifact_path: Path | None = None,
    ) -> TimingCandidate:
        return cls(
            id=f"timing_candidate_{uuid4().hex}",
            job_id=job_id,
            provider=provider,
            scope=scope,
            language=language,
            confidence=confidence,
            anchor_count=max(0, int(anchor_count)),
            max_anchor_chars=max(0, int(max_anchor_chars)),
            max_anchor_seconds=max(0.0, float(max_anchor_seconds)),
            rejected_reason=rejected_reason,
            quality=dict(quality or {}),
            artifact_path=artifact_path,
        )


class AudioArtifactStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    RECOVERABLE_FAILED = "recoverable_failed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"


class SubtitleArtifactStatus(StrEnum):
    PENDING = "pending"
    GENERATING = "generating"
    COMPLETED = "completed"
    NEEDS_REPAIR = "needs_repair"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class SubtitleStatus(StrEnum):
    PENDING = "pending"
    GENERATING = "generating"
    COMPLETED = "completed"
    NEEDS_REPAIR = "needs_repair"
    SKIPPED = "skipped"


class ChunkStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DOWNLOADED = "downloaded"
    VALIDATED = "validated"
    COMPLETED = "completed"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_TERMINAL = "failed_terminal"


class OutputFormat(StrEnum):
    MP3_24K_160K = "audio-24khz-160kbitrate-mono-mp3"
    MP3_24K_96K = "audio-24khz-96kbitrate-mono-mp3"
    WAV_24K_16BIT_MONO = "riff-24khz-16bit-mono-pcm"


@dataclass(frozen=True, slots=True)
class VoiceSettings:
    short_name: str
    output_format: OutputFormat
    rate: float = 1.0
    pitch_hz: int = 0
    volume: float = 1.0
    style: str = "default"
    style_degree: float = 1.0


@dataclass(frozen=True, slots=True)
class JobCreate:
    display_name: str
    mode: TtsMode
    language: str
    account_id: str
    region: str
    voice: VoiceSettings
    input_path: Path
    output_dir: Path
    subtitle_source_path: Path | None = None
    subtitle_requested: bool = True


@dataclass(frozen=True, slots=True)
class AzureAccount:
    id: str
    display_name: str
    region: str
    credential_id: str
    credential_version: int = 1
    enabled: bool = True
    initial_billable_characters: int = 0
    quota_characters: int = 2_000_000
    reset_cycle: str = "none"
    note: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def new(
        cls,
        *,
        display_name: str,
        region: str,
        credential_id: str,
        initial_billable_characters: int = 0,
        quota_characters: int = 2_000_000,
        reset_cycle: str = "none",
        note: str = "",
        credential_version: int = 1,
    ) -> AzureAccount:
        return cls(
            id=f"account_{uuid4().hex}",
            display_name=display_name,
            region=region,
            credential_id=credential_id,
            credential_version=max(1, int(credential_version)),
            initial_billable_characters=initial_billable_characters,
            quota_characters=quota_characters,
            reset_cycle=reset_cycle,
            note=note,
        )


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    id: str
    job_id: str
    account_id: str
    display_name: str
    region: str
    credential_id: str
    credential_version: int
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class AzureVoice:
    short_name: str
    locale: str
    gender: str
    local_name: str
    voice_type: str
    sample_rate_hertz: int = 0
    styles: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class UsageEvent:
    id: str
    account_id: str
    job_id: str
    scope: str
    characters: int
    text_characters: int
    azure_billable_chars: int
    mode: str
    region: str
    voice_name: str
    provider_reported_chars: int | None = None
    submitted_billable_characters: int = 0
    charge_basis: str = "success"
    request_id: str | None = None
    logical_operation_id: str = ""
    physical_attempt_id: str = ""
    account_snapshot_id: str | None = None
    quota_period: str = "lifetime"
    adjustment_characters: int = 0
    note: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class QuotaPeriod:
    id: str
    account_id: str
    starts_at: datetime
    timezone: str = "UTC"
    opening_balance: int = 0
    ends_at: datetime | None = None
    closed_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class AccountUsageSummary:
    account_id: str
    total_characters: int
    total_text_characters: int = 0
    total_billable_characters: int = 0
    submitted_billable_characters: int = 0
    provider_reported_characters: int = 0
    rest_billable_characters: int = 0
    batch_billable_characters: int = 0
    preview_billable_characters: int = 0
    recovery_billable_characters: int = 0
    today_billable_characters: int = 0
    daily_quota_characters: int = 1_000_000
    daily_warning_threshold: int = 800_000
    daily_critical_threshold: int = 1_000_000
    quota_characters: int = 2_000_000
    warning_threshold: int = 1_600_000
    critical_threshold: int = 1_900_000
    quota_period: str = "lifetime"

    @property
    def warning_level(self) -> str:
        if self.total_characters >= self.critical_threshold:
            return "critical"
        if self.total_characters >= self.warning_threshold:
            return "warning"
        return "ok"

    @property
    def usage_ratio(self) -> float:
        if self.quota_characters <= 0:
            return 0.0
        return min(1.0, self.total_characters / self.quota_characters)

    @property
    def daily_warning_level(self) -> str:
        if self.today_billable_characters >= self.daily_critical_threshold:
            return "critical"
        if self.today_billable_characters >= self.daily_warning_threshold:
            return "warning"
        return "ok"

    @property
    def daily_usage_ratio(self) -> float:
        if self.daily_quota_characters <= 0:
            return 0.0
        return min(1.0, self.today_billable_characters / self.daily_quota_characters)

    @property
    def remaining_billable_characters(self) -> int:
        return max(0, self.quota_characters - self.total_characters)


@dataclass(frozen=True, slots=True)
class AudioArtifact:
    job_id: str
    status: AudioArtifactStatus
    merged_path: Path | None = None
    total_chunks: int = 0
    completed_chunks: int = 0
    failed_chunks: int = 0
    duration_ms: int = 0
    revision: int = 0
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class SubtitleArtifact:
    job_id: str
    status: SubtitleArtifactStatus
    source: str | None = None
    timing_source: str | None = None
    srt_path: Path | None = None
    pipeline_version: str | None = None
    cache_hit: bool = False
    quality: dict[str, object] | None = None
    revision: int = 0
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


_ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.DRAFT: frozenset({JobStatus.QUEUED, JobStatus.CANCELLED}),
    JobStatus.QUEUED: frozenset(
        {JobStatus.PREPARING, JobStatus.PAUSED, JobStatus.CANCELLING, JobStatus.FAILED}
    ),
    JobStatus.PREPARING: frozenset(
        {JobStatus.RUNNING, JobStatus.CANCELLING, JobStatus.FAILED, JobStatus.INTERRUPTED}
    ),
    JobStatus.RUNNING: frozenset(
        {
            JobStatus.DOWNLOADING,
            JobStatus.VALIDATING,
            JobStatus.PAUSING,
            JobStatus.CANCELLING,
            JobStatus.RETRY_WAIT,
            JobStatus.RECOVERABLE_FAILED,
            JobStatus.FAILED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.DOWNLOADING: frozenset(
        {
            JobStatus.VALIDATING,
            JobStatus.PAUSING,
            JobStatus.CANCELLING,
            JobStatus.RETRY_WAIT,
            JobStatus.RECOVERABLE_FAILED,
            JobStatus.FAILED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.VALIDATING: frozenset(
        {
            JobStatus.MERGING,
            JobStatus.RETRY_WAIT,
            JobStatus.RECOVERABLE_FAILED,
            JobStatus.FAILED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.MERGING: frozenset(
        {JobStatus.SUBTITLING, JobStatus.PACKAGING, JobStatus.FAILED, JobStatus.INTERRUPTED}
    ),
    JobStatus.SUBTITLING: frozenset(
        {
            JobStatus.COMPLETED,
            JobStatus.PACKAGING,
            JobStatus.CANCELLING,
            JobStatus.FAILED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.PACKAGING: frozenset(
        {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.INTERRUPTED}
    ),
    JobStatus.PAUSING: frozenset({JobStatus.PAUSED, JobStatus.FAILED, JobStatus.INTERRUPTED}),
    JobStatus.PAUSED: frozenset(
        {JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.CANCELLING}
    ),
    JobStatus.CANCELLING: frozenset({JobStatus.CANCELLED, JobStatus.FAILED}),
    JobStatus.CANCELLED: frozenset({JobStatus.QUEUED}),
    JobStatus.RETRY_WAIT: frozenset(
        {JobStatus.QUEUED, JobStatus.CANCELLING, JobStatus.FAILED, JobStatus.INTERRUPTED}
    ),
    JobStatus.RECOVERABLE_FAILED: frozenset(
        {JobStatus.QUEUED, JobStatus.CANCELLED}
    ),
    JobStatus.FAILED: frozenset({JobStatus.QUEUED, JobStatus.CANCELLED}),
    JobStatus.INTERRUPTED: frozenset({JobStatus.QUEUED, JobStatus.CANCELLED}),
    JobStatus.COMPLETED: frozenset(),
}


@dataclass(slots=True)
class Job:
    id: str
    display_name: str
    mode: TtsMode
    language: str
    account_id: str
    region: str
    voice: VoiceSettings
    input_path: Path
    output_dir: Path
    account_snapshot_id: str | None = None
    subtitle_source_path: Path | None = None
    subtitle_requested: bool = True
    status: JobStatus = JobStatus.DRAFT
    total_chunks: int = 0
    completed_chunks: int = 0
    failed_chunks: int = 0
    input_snapshot_path: Path | None = None
    input_sha256: str | None = None
    input_characters: int = 0
    merged_path: Path | None = None
    srt_path: Path | None = None
    zip_path: Path | None = None
    subtitle_source: str | None = None
    subtitle_status: SubtitleStatus = SubtitleStatus.PENDING
    subtitle_pipeline_version: str | None = None
    subtitle_timing_source: str | None = None
    subtitle_quality: dict[str, object] | None = None
    error_code: str | None = None
    error_message: str | None = None
    batch_synthesis_id: str | None = None
    batch_submitted: bool = False
    batch_result_url: str | None = None
    batch_generation_seconds: float | None = None
    batch_download_seconds: float | None = None
    batch_download_method: str | None = None
    desired_state: JobDesiredState = JobDesiredState.RUN
    revision: int = 0
    persisted_revision: int = field(default=0, repr=False, compare=False)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def new(cls, request: JobCreate) -> Job:
        job = cls(
            id=f"job_{int(datetime.now(UTC).timestamp() * 1000)}_{uuid4().hex[:8]}",
            display_name=request.display_name,
            mode=request.mode,
            language=request.language,
            account_id=request.account_id,
            region=request.region,
            voice=request.voice,
            input_path=request.input_path,
            output_dir=request.output_dir,
            subtitle_source_path=request.subtitle_source_path,
            subtitle_requested=request.subtitle_requested,
        )
        if not request.subtitle_requested:
            job.subtitle_status = SubtitleStatus.SKIPPED
        job.persisted_revision = job.revision
        return job

    def transition(self, target: JobStatus) -> None:
        if target not in _ALLOWED_TRANSITIONS[self.status]:
            raise InvalidTransition(f"cannot transition job from {self.status} to {target}")
        self.status = target
        if target in {
            JobStatus.QUEUED,
            JobStatus.PREPARING,
            JobStatus.RUNNING,
            JobStatus.DOWNLOADING,
            JobStatus.VALIDATING,
            JobStatus.MERGING,
            JobStatus.SUBTITLING,
            JobStatus.PACKAGING,
            JobStatus.RETRY_WAIT,
        }:
            self.desired_state = JobDesiredState.RUN
        elif target in {JobStatus.PAUSING, JobStatus.PAUSED}:
            self.desired_state = JobDesiredState.PAUSE_AFTER_CURRENT
        elif target in {JobStatus.CANCELLING, JobStatus.CANCELLED}:
            self.desired_state = JobDesiredState.CANCEL_AFTER_CURRENT
        self.revision += 1
        self.updated_at = datetime.now(UTC)


@dataclass(slots=True)
class Chunk:
    job_id: str
    sequence: int
    chunk_id: str
    text: str
    text_sha256: str
    ssml_sha256: str
    status: ChunkStatus = ChunkStatus.PENDING
    attempt: int = 0
    output_path: Path | None = None
    byte_size: int | None = None
    duration_ms: int | None = None
    audio_sha256: str | None = None
    request_id: str | None = None
    request_started_at: datetime | None = None
    first_byte_at: datetime | None = None
    last_byte_at: datetime | None = None
    received_bytes: int = 0
    error_code: str | None = None
    error_message: str | None = None

    @classmethod
    def from_text(
        cls,
        job_id: str,
        sequence: int,
        text: str,
        settings_hash: str,
    ) -> Chunk:
        text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        identity = f"{settings_hash}:{sequence}:{text_sha256}"
        return cls(
            job_id=job_id,
            sequence=sequence,
            chunk_id=hashlib.sha256(identity.encode("utf-8")).hexdigest(),
            text=text,
            text_sha256=text_sha256,
            ssml_sha256=settings_hash,
        )
