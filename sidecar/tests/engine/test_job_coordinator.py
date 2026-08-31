import sqlite3
from pathlib import Path

import pytest

from supeiyin.domain.models import (
    AudioArtifactStatus,
    Job,
    JobCreate,
    JobDesiredState,
    JobStatus,
    OutputFormat,
    SubtitleArtifactStatus,
    SubtitleStatus,
    TtsMode,
    VoiceSettings,
)
from supeiyin.engine.coordinator import (
    CoordinatedRepository,
    JobCoordinator,
    StaleJobAggregateError,
)
from supeiyin.persistence.repository import Repository


def _job(tmp_path: Path) -> Job:
    source = tmp_path / "story.txt"
    source.write_text("hello world", encoding="utf-8")
    return Job.new(
        JobCreate(
            display_name="coordinator",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )


def test_coordinator_persists_intent_and_artifacts_as_one_aggregate(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = _job(tmp_path)
    repository.create_job(job)
    coordinator = JobCoordinator(repository)

    job.transition(JobStatus.QUEUED)
    job.desired_state = JobDesiredState.PAUSE_AFTER_CURRENT
    job.total_chunks = 1
    job.completed_chunks = 1
    job.merged_path = tmp_path / "output" / "story.wav"
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    coordinator.persist(job)

    intent = repository.get_user_intent(job.id)
    assert intent.desired_state == JobDesiredState.PAUSE_AFTER_CURRENT
    assert repository.get_audio_artifact(job.id).status == AudioArtifactStatus.COMPLETED
    assert (
        repository.get_subtitle_artifact(job.id).status
        == SubtitleArtifactStatus.NEEDS_REPAIR
    )
    stages = repository.list_stage_attempts(job.id)
    assert len(stages) == 1
    assert stages[0].stage == JobStatus.QUEUED.value
    assert stages[0].status == "entered"
    assert stages[0].safe_details["previous_status"] == JobStatus.DRAFT.value


def test_coordinator_atomically_persists_job_and_precise_command_stage(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = _job(tmp_path)
    repository.create_job(
        job,
        command_scope="synthesis",
        client_request_id="coordinator-stage-request",
        payload_fingerprint="payload-v1",
    )
    coordinator = JobCoordinator(repository)
    job.transition(JobStatus.QUEUED)

    coordinator.persist(
        job,
        command_state={
            "queue_reason": "waiting_scheduler",
            "waiting_gate": "account_job_limit",
            "position_hint": 2,
            "current_stage": "awaiting_scheduler",
            "local_stage": "queued",
            "remote_stage": "not_started",
            "artifact_stage": "pending",
        },
    )

    stored = repository.get_job(job.id)
    command = repository.get_job_command_for_job(job.id)
    assert stored.status == JobStatus.QUEUED
    assert command is not None
    assert command["waiting_gate"] == "account_job_limit"
    assert command["position_hint"] == 2
    assert command["current_stage"] == "awaiting_scheduler"


def test_coordinator_rejects_stale_aggregate(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = _job(tmp_path)
    repository.create_job(job)
    coordinator = JobCoordinator(repository)
    stale = repository.get_job(job.id)
    current = repository.get_job(job.id)

    coordinator.transition(current, JobStatus.QUEUED)

    with pytest.raises(StaleJobAggregateError):
        coordinator.persist(stale)


def test_coordinator_rolls_back_job_intent_and_stage_when_domain_commit_fails(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = _job(tmp_path)
    repository.create_job(job)
    coordinator = JobCoordinator(repository)

    with sqlite3.connect(repository.database_path) as connection:
        connection.execute(
            """
            CREATE TRIGGER force_stage_attempt_failure
            BEFORE INSERT ON job_stage_attempts
            BEGIN
                SELECT RAISE(ABORT, 'forced stage failure');
            END
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="forced stage failure"):
        coordinator.transition(job, JobStatus.QUEUED)

    restored = repository.get_job(job.id)
    assert restored.status == JobStatus.DRAFT
    assert restored.desired_state == JobDesiredState.RUN
    assert repository.get_user_intent(job.id).desired_state == JobDesiredState.RUN
    assert repository.list_stage_attempts(job.id) == []


def test_coordinated_repository_does_not_expose_aggregate_write_bypasses(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    coordinated = CoordinatedRepository(repository)

    for method_name in (
        "commit_job_aggregate",
        "save_audio_artifact",
        "save_subtitle_artifact",
        "save_user_intent",
    ):
        with pytest.raises(AttributeError, match="JobCoordinator"):
            getattr(coordinated, method_name)


def test_coordinated_repository_expected_revision_cannot_bypass_coordinator(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = _job(tmp_path)
    repository.create_job(job)
    coordinated = CoordinatedRepository(repository)
    job.transition(JobStatus.QUEUED)

    coordinated.save_job(job, expected_revision=job.persisted_revision)

    stored = repository.get_job(job.id)
    assert stored.status == JobStatus.QUEUED
    assert repository.list_stage_attempts(job.id)[-1].stage == JobStatus.QUEUED.value

    with pytest.raises(ValueError, match="expected_revision"):
        coordinated.save_job(stored, expected_revision=stored.persisted_revision - 1)
