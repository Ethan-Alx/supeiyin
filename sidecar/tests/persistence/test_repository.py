import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from supeiyin.domain.models import (
    AudioArtifactStatus,
    AzureAccount,
    Chunk,
    ChunkStatus,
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
from supeiyin.persistence.repository import ConcurrentUpdateError, Repository


def test_repository_initializes_versioned_schema_contracts(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")

    metadata = repository.schema_metadata()

    assert metadata["user_version"] == 2030082501
    migration_ids = {migration["migration_id"] for migration in metadata["migrations"]}
    assert "2030082501_v30_account_command_idempotency" in migration_ids
    assert metadata["migrations"][-1]["status"] == "completed"
    assert metadata["migrations"][-1]["started_at"]
    assert metadata["migrations"][-1]["finished_at"]
    assert {
        "schema_migrations",
        "source_documents",
        "job_stage_attempts",
        "timing_candidates",
        "job_commands",
        "batch_remote_operations",
        "maintenance_tasks",
        "batch_remote_operation_attempts",
        "subtitle_recovery_plans",
        "subtitle_attempts",
        "subtitle_failures",
        "artifact_publications",
        "account_commands",
    }.issubset(set(metadata["tables"]))


def test_job_command_persists_queue_clock_and_three_stage_axes(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(
        make_running_job(),
        command_scope="synthesis",
        client_request_id="queue-contract",
        payload_fingerprint="payload-v1",
    )

    accepted = repository.get_job_command("synthesis", "queue-contract")
    assert accepted is not None
    assert accepted["queue_since"] == accepted["accepted_at"]
    assert accepted["local_stage"] == "accepted"
    assert accepted["remote_stage"] == "not_started"
    assert accepted["artifact_stage"] == "pending"

    repository.update_job_command_state(
        job.id,
        queue_since="2026-08-24T12:00:00+00:00",
        queue_reason="waiting_scheduler",
        waiting_gate="account_job_limit",
        position_hint=3,
        current_stage="awaiting_provider_slot",
        local_stage="prepared",
        remote_stage="not_started",
        artifact_stage="pending",
    )

    queued = repository.get_job_command_for_job(job.id)
    assert queued is not None
    assert queued["queue_since"] == "2026-08-24T12:00:00+00:00"
    assert queued["waiting_gate"] == "account_job_limit"
    assert queued["position_hint"] == 3
    assert queued["current_stage"] == "awaiting_provider_slot"
    assert queued["local_stage"] == "prepared"
    assert queued["remote_stage"] == "not_started"
    assert queued["artifact_stage"] == "pending"


def test_job_save_atomically_updates_command_and_artifact_projections(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(
        make_running_job(),
        command_scope="synthesis",
        client_request_id="aggregate-projection",
        payload_fingerprint="payload-v1",
    )
    merged = tmp_path / "output" / "finished.wav"
    job.status = JobStatus.COMPLETED
    job.merged_path = merged

    repository.save_job(job)

    stored = repository.get_job(job.id)
    command = repository.get_job_command_for_job(job.id)
    artifact = repository.get_audio_artifact(job.id)
    assert stored.status == JobStatus.COMPLETED
    assert command is not None
    assert command["queue_reason"] == "completed"
    assert command["waiting_gate"] == ""
    assert command["position_hint"] == 0
    assert command["current_stage"] == "completed"
    assert command["local_stage"] == "completed"
    assert command["remote_stage"] == "completed"
    assert command["artifact_stage"] == "published"
    assert artifact.status == AudioArtifactStatus.COMPLETED
    assert artifact.merged_path == merged


def test_migration_preserves_legacy_contract_tables_and_rows(tmp_path: Path) -> None:
    database_path = tmp_path / "jobs.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE health_windows (id TEXT PRIMARY KEY, note TEXT)")
        connection.execute("INSERT INTO health_windows VALUES ('legacy', 'keep me')")
        connection.execute("PRAGMA user_version = 2030082405")

    repository = Repository(database_path)

    assert "health_windows" in repository.schema_metadata()["tables"]
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT note FROM health_windows").fetchone()[0] == "keep me"


def test_repository_exposes_query_and_write_lock_metrics(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")

    repository.list_jobs()
    repository.checkpoint_wal(mode="PASSIVE")
    metrics = repository.metrics_snapshot()

    assert metrics["connection_count"] >= 3
    assert metrics["query_count"] >= metrics["connection_count"] * 2
    assert metrics["query_average_ms"] >= 0
    assert metrics["query_max_ms"] >= 0
    assert metrics["write_lock_wait_count"] >= 1
    assert metrics["busy_error_count"] == 0
    assert metrics["slow_query_threshold_ms"] == 100


def test_readiness_and_diagnostic_probes_use_observed_connections(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    before = int(repository.metrics_snapshot()["connection_count"])

    assert repository.readiness_probe(timeout_seconds=1.0) == "ok"
    status = repository.database_status(timeout_seconds=1.0)

    assert status["probe"] == "ok"
    assert status["integrity_check"] == "not_run"
    assert "jobs" in status["tables"]
    assert int(repository.metrics_snapshot()["connection_count"]) == before + 2


def test_repository_closes_every_sqlite_connection_after_public_operations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SQLite context manager commits but does not close its file handle."""

    from supeiyin.persistence import repository as repository_module

    original_connect = sqlite3.connect
    opened = 0
    closed = 0

    class TrackingConnection(sqlite3.Connection):
        def close(self) -> None:
            nonlocal closed
            closed += 1
            super().close()

    def tracking_connect(*args, **kwargs):
        nonlocal opened
        opened += 1
        kwargs["factory"] = TrackingConnection
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(repository_module.sqlite3, "connect", tracking_connect)

    repository = Repository(tmp_path / "jobs.db")
    repository.list_jobs_page(page=1, page_size=80)
    repository.checkpoint_wal(mode="PASSIVE")

    assert opened > 0
    assert closed == opened


def test_repository_snapshots_existing_database_before_schema_upgrade(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "jobs.db"
    Repository(database_path)
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA user_version = 1")
        connection.execute("DELETE FROM schema_migrations")

    Repository(database_path)

    backups = list((tmp_path / "migration_backups").glob("*.sqlite3"))
    assert backups
    with sqlite3.connect(backups[0]) as backup:
        row = backup.execute("PRAGMA user_version").fetchone()
    assert int(row[0]) == 1


def test_stage_attempts_roundtrip_in_timeline_order(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())
    start = datetime(2026, 7, 14, 8, 30, tzinfo=UTC)

    second = repository.record_stage_attempt(
        job_id=job.id,
        stage="subtitles",
        attempt=2,
        status="failed",
        provider="local_forced_alignment",
        started_at=start + timedelta(seconds=10),
        finished_at=start + timedelta(seconds=16),
        elapsed_ms=6_000,
        safe_details={"chunk": 2, "confidence": 0.81},
        error_code="mapping_low_confidence",
        error_message="timing mapping confidence below threshold",
    )
    first = repository.record_stage_attempt(
        job_id=job.id,
        stage="subtitles",
        attempt=1,
        status="completed",
        provider="azure_word_boundary",
        started_at=start,
        finished_at=start + timedelta(seconds=4),
        elapsed_ms=4_000,
        safe_details={"chunk": 1, "confidence": 0.99},
    )

    attempts = repository.list_stage_attempts(job.id)

    assert [attempt.id for attempt in attempts] == [first.id, second.id]
    assert attempts[0].stage == "subtitles"
    assert attempts[0].status == "completed"
    assert attempts[0].safe_details == {"chunk": 1, "confidence": 0.99}
    assert attempts[1].error_code == "mapping_low_confidence"


def test_batch_remote_operation_roundtrip_is_idempotent(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())

    first = repository.record_batch_remote_operation(
        job_id=job.id,
        synthesis_id="synth-1",
        payload_fingerprint="payload-a",
        state="submit_unconfirmed",
        request_id="req-1",
        sequence_map=[2, 5],
    )
    second = repository.record_batch_remote_operation(
        job_id=job.id,
        synthesis_id="synth-1",
        payload_fingerprint="payload-a",
        state="failed",
        provider_code="BadRequest",
        provider_message="remote rejected request",
        result_etag='"result-v1"',
        result_content_length=1234,
        result_sha256="a" * 64,
        verified_members=[
            {
                "name": "0001.wav",
                "source_sequence": 2,
                "remote_sequence": 1,
                "artifact_kind": "batch_audio_member",
                "byte_size": 456,
                "sha256": "b" * 64,
            }
        ],
    )

    operation = repository.get_batch_remote_operation(job.id, "synth-1")

    assert first["id"] == second["id"]
    assert operation is not None
    assert operation["state"] == "failed"
    assert operation["request_id"] == "req-1"
    assert operation["provider_code"] == "BadRequest"
    assert operation["sequence_map_json"] == "[2,5]"
    assert operation["result_etag"] == '"result-v1"'
    assert operation["result_content_length"] == 1234
    assert operation["result_sha256"] == "a" * 64
    assert json.loads(str(operation["verified_members_json"])) == [
        {
            "name": "0001.wav",
            "source_sequence": 2,
            "remote_sequence": 1,
            "artifact_kind": "batch_audio_member",
            "byte_size": 456,
            "sha256": "b" * 64,
        }
    ]
    attempts = repository.list_batch_remote_operation_attempts(
        job.id,
        synthesis_id="synth-1",
    )
    assert [item["state"] for item in attempts] == [
        "submit_unconfirmed",
        "failed",
    ]
    assert attempts[0]["request_id"] == "req-1"
    assert attempts[1]["provider_code"] == "BadRequest"


def test_maintenance_task_survives_restart_and_running_work_is_interrupted(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "jobs.db"
    repository = Repository(database_path)
    created = repository.create_maintenance_task(
        task_id="cleanup-1",
        kind="cache_cleanup",
        client_request_id="request-1",
        request={"dry_run": False},
    )
    repository.update_maintenance_task("cleanup-1", status="running")

    reopened = Repository(database_path)
    assert reopened.get_maintenance_task("cleanup-1")["status"] == "running"
    assert (
        reopened.get_maintenance_task_by_request(
            "cache_cleanup",
            "request-1",
        )["id"]
        == created["id"]
    )

    assert reopened.interrupt_active_maintenance_tasks() == 1
    interrupted = reopened.get_maintenance_task("cleanup-1")
    assert interrupted["status"] == "interrupted"
    assert interrupted["error"] == "sidecar restarted before maintenance completed"

    reopened.update_maintenance_task(
        "cleanup-1",
        status="completed",
        result={"files_deleted": 3, "bytes_reclaimed": 99},
    )
    completed = Repository(database_path).get_maintenance_task("cleanup-1")
    assert completed["result"] == {"files_deleted": 3, "bytes_reclaimed": 99}


def test_subtitle_recovery_ledger_survives_process_restart(tmp_path: Path) -> None:
    database_path = tmp_path / "jobs.db"
    repository = Repository(database_path)
    job = repository.create_job(make_running_job())

    plan = repository.record_subtitle_recovery_plan(
        job_id=job.id,
        fingerprint="plan-a",
        failure_class="mapping_ambiguous",
        changed_dimensions=["mapping_strategy", "scope"],
        plan={"mapping_strategy": "windowed_monotonic_mapping_v2"},
        status="running",
    )
    attempt = repository.begin_subtitle_attempt(
        job_id=job.id,
        source_hash="source-a",
        audio_hash="audio-a",
        pipeline_version="3.3.0",
        provider="local_forced_alignment",
        timing_hash="timing-a",
        target_scope="window:2",
        mapping_strategy="windowed_monotonic_mapping_v2",
        layout_strategy="language_aware_layout_v2",
        plan_fingerprint="plan-a",
    )
    repository.finish_subtitle_attempt(
        attempt["id"],
        outcome="failed",
        failure_class="mapping_ambiguous",
        error_code="MAPPING_LOW_CONFIDENCE",
        evidence={"first_source_offset": 977, "confidence": 0.63},
    )

    reopened = Repository(database_path)
    saved_plan = reopened.get_subtitle_recovery_plan(job.id, "plan-a")
    attempts = reopened.list_subtitle_attempts(job.id)
    failures = reopened.list_subtitle_failures(job.id)

    assert saved_plan is not None
    assert saved_plan["id"] == plan["id"]
    assert saved_plan["status"] == "failed"
    assert attempts[0]["outcome"] == "failed"
    assert failures[0]["failure_class"] == "mapping_ambiguous"
    assert failures[0]["evidence"]["first_source_offset"] == 977


def test_timing_candidates_roundtrip_in_creation_order(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())
    start = datetime(2026, 7, 14, 9, 0, tzinfo=UTC)

    rejected = repository.record_timing_candidate(
        job_id=job.id,
        provider="azure_word_boundary",
        scope="chunk:2",
        language="en-US",
        confidence=0.82,
        anchor_count=41,
        max_anchor_chars=153,
        max_anchor_seconds=8.4,
        rejected_reason="continuous unmatched source run",
        quality={"monotonic": False},
        artifact_path=tmp_path / "timing" / "azure-2.json",
        created_at=start + timedelta(seconds=5),
    )
    accepted = repository.record_timing_candidate(
        job_id=job.id,
        provider="local_forced_alignment",
        scope="chunk:2",
        language="en-US",
        confidence=0.982,
        anchor_count=74,
        max_anchor_chars=16,
        max_anchor_seconds=2.7,
        quality={"monotonic": True},
        artifact_path=tmp_path / "timing" / "local-2.json",
        created_at=start,
    )

    candidates = repository.list_timing_candidates(job.id)

    assert [candidate.id for candidate in candidates] == [accepted.id, rejected.id]
    assert candidates[0].provider == "local_forced_alignment"
    assert candidates[0].quality == {"monotonic": True}
    assert candidates[0].artifact_path == tmp_path / "timing" / "local-2.json"
    assert candidates[1].rejected_reason == "continuous unmatched source run"


def make_running_job() -> Job:
    job = Job.new(
        JobCreate(
            display_name="恢复测试",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account-1",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-OnyxTurboMultilingualNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=Path("C:/input/story.txt"),
            output_dir=Path("C:/output"),
        )
    )
    job.transition(JobStatus.QUEUED)
    job.transition(JobStatus.PREPARING)
    job.transition(JobStatus.RUNNING)
    job.total_chunks = 2
    job.completed_chunks = 1
    return job


def test_recover_keeps_completed_chunks_and_requeues_running(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())
    completed = Chunk.from_text(job.id, 1, "First sentence.", "settings-hash")
    completed.status = ChunkStatus.COMPLETED
    completed.output_path = tmp_path / "001.mp3"
    running = Chunk.from_text(job.id, 2, "Second sentence.", "settings-hash")
    running.status = ChunkStatus.RUNNING
    repository.add_chunks(job.id, [completed, running])

    repository.recover_after_process_start()

    assert repository.get_chunk(job.id, 1).status == ChunkStatus.COMPLETED
    assert repository.get_chunk(job.id, 2).status == ChunkStatus.PENDING
    assert repository.get_job(job.id).status == JobStatus.QUEUED
    assert repository.get_job(job.id).completed_chunks == 1


def test_recovery_jobs_page_uses_a_stable_keyset_as_jobs_leave_the_filter(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    created = []
    for index in range(5):
        job = make_running_job()
        job.id = f"job-recovery-{index}"
        job.display_name = f"recovery {index}"
        job.status = JobStatus.QUEUED
        created.append(repository.create_job(job))

    first = repository.list_recovery_jobs_page(page_size=2)
    first_items = first["items"]
    assert len(first_items) == 2
    assert first["total"] == 5
    assert first["next_cursor"] is not None

    for job in first_items:
        current = repository.get_job(job.id)
        current.status = JobStatus.COMPLETED
        repository.save_job(current)

    recovered_ids = {job.id for job in first_items}
    cursor = first["next_cursor"]
    while cursor is not None:
        page = repository.list_recovery_jobs_page(page_size=2, cursor=cursor)
        recovered_ids.update(job.id for job in page["items"])
        cursor = page["next_cursor"]

    assert recovered_ids == {job.id for job in created}


def test_job_snapshot_metadata_survives_repository_roundtrip(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = make_running_job()
    job.input_snapshot_path = tmp_path / "jobs" / job.id / "input.txt"
    job.input_sha256 = "abc123"
    job.input_characters = 12_345

    repository.create_job(job)
    restored = repository.get_job(job.id)

    assert restored.input_snapshot_path == job.input_snapshot_path
    assert restored.input_sha256 == "abc123"
    assert restored.input_characters == 12_345


def test_list_jobs_page_filters_and_prioritizes_active_jobs(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    completed = make_running_job()
    completed.display_name = "older completed story"
    completed.status = JobStatus.COMPLETED
    repository.create_job(completed)

    active = make_running_job()
    active.display_name = "urgent running story"
    active.status = JobStatus.RUNNING
    repository.create_job(active)

    repair = make_running_job()
    repair.display_name = "subtitle repair story"
    repair.status = JobStatus.COMPLETED
    repair.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    repository.create_job(repair)

    first_page = repository.list_jobs_page(page=1, page_size=2)
    assert first_page["total"] == 3
    assert [job.id for job in first_page["items"]][0] == active.id

    queried = repository.list_jobs_page(query="repair", page_size=10)
    assert queried["total"] == 1
    assert queried["items"][0].id == repair.id

    needs_repair = repository.list_jobs_page(status_filter="needs_repair", page_size=10)
    assert needs_repair["total"] == 1
    assert needs_repair["items"][0].id == repair.id


def test_job_user_intent_and_revision_survive_repository_roundtrip(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = make_running_job()
    job.transition(JobStatus.PAUSING)

    repository.create_job(job)
    restored = repository.get_job(job.id)

    assert restored.desired_state == JobDesiredState.PAUSE_AFTER_CURRENT
    assert restored.revision == job.revision


def test_repository_rejects_stale_job_revision(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    repository.create_job(make_running_job())
    job_id = repository.list_jobs()[0].id
    first = repository.get_job(job_id)
    stale = repository.get_job(job_id)
    first_revision = first.revision

    first.transition(JobStatus.RETRY_WAIT)
    repository.save_job(first, expected_revision=first_revision)

    stale.transition(JobStatus.RETRY_WAIT)
    with pytest.raises(ConcurrentUpdateError):
        repository.save_job(stale, expected_revision=first_revision)

    current = repository.get_job(job_id)
    assert current.status == JobStatus.RETRY_WAIT
    assert current.revision == first_revision + 1


def test_recover_after_restart_preserves_cancel_and_pause_intent(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    cancelling = repository.create_job(make_running_job())
    cancelling.transition(JobStatus.CANCELLING)
    repository.save_job(cancelling)

    pausing = make_running_job()
    pausing.id = "job-pausing"
    pausing.transition(JobStatus.PAUSING)
    repository.create_job(pausing)

    repository.recover_after_process_start()

    recovered_cancel = repository.get_job(cancelling.id)
    recovered_pause = repository.get_job(pausing.id)
    assert recovered_cancel.status == JobStatus.CANCELLED
    assert recovered_cancel.desired_state == JobDesiredState.CANCEL_AFTER_CURRENT
    assert recovered_pause.status == JobStatus.PAUSED
    assert recovered_pause.desired_state == JobDesiredState.PAUSE_AFTER_CURRENT


def test_recover_after_restart_resumes_subtitle_without_requeueing_audio(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = make_running_job()
    job.status = JobStatus.SUBTITLING
    job.merged_path = tmp_path / "story_full.mp3"
    job.merged_path.write_bytes(b"audio")
    job.subtitle_status = SubtitleStatus.GENERATING
    repository.create_job(job)

    repository.recover_after_process_start()

    recovered = repository.get_job(job.id)
    assert recovered.status == JobStatus.COMPLETED
    assert recovered.merged_path == job.merged_path
    assert recovered.subtitle_status == SubtitleStatus.PENDING


@pytest.mark.parametrize("state", [JobStatus.RUNNING, JobStatus.PAUSING, JobStatus.CANCELLING])
def test_restart_recovery_advances_revision_once_and_fences_old_writers(tmp_path, state):
    repository = Repository(tmp_path / "jobs.db")
    job = make_running_job()
    if state != JobStatus.RUNNING:
        job.transition(state)
    repository.create_job(job)
    stale = repository.get_job(job.id)
    repository.recover_after_process_start()
    recovered = repository.get_job(job.id)
    assert recovered.revision == stale.revision + 1
    repository.recover_after_process_start()
    again = repository.get_job(job.id)
    assert again.revision == recovered.revision
    assert again.updated_at == recovered.updated_at
    stale.revision += 1
    with pytest.raises(ConcurrentUpdateError):
        repository.save_job(stale, expected_revision=stale.persisted_revision)
    assert repository.get_job(job.id).status == recovered.status


def test_shutdown_interruption_advances_revision_only_for_changed_jobs(tmp_path):
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())
    assert repository.mark_active_jobs_interrupted() == 1
    interrupted = repository.get_job(job.id)
    assert interrupted.revision == job.revision + 1
    assert repository.mark_active_jobs_interrupted() == 0
    assert repository.get_job(job.id).revision == interrupted.revision


def test_metadata_save_advances_job_revision_for_summary_and_detail_readers(tmp_path):
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())
    before = job.revision
    job.subtitle_quality = {"quality_level": "pending", "alignment_progress": {"stage": "layout"}}
    repository.save_job(job)
    restored = repository.get_job(job.id)
    assert restored.revision == before + 1
    assert job.persisted_revision == restored.revision
    assert repository.list_jobs_page()["items"][0].revision == restored.revision


def test_chunk_count_refresh_advances_revision_only_when_counts_change(tmp_path):
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())
    first = Chunk.from_text(job.id, 1, "First.", "settings")
    first.status = ChunkStatus.COMPLETED
    second = Chunk.from_text(job.id, 2, "Second.", "settings")
    repository.add_chunks(job.id, [first, second])
    repository.refresh_job_counts(job.id)
    stale = repository.get_job(job.id)
    second.status = ChunkStatus.COMPLETED
    repository.save_chunk(second)

    repository.refresh_job_counts(job.id)

    current = repository.get_job(job.id)
    assert current.completed_chunks == 2
    assert current.revision == stale.revision + 1
    assert repository.list_jobs_page()["items"][0].revision == current.revision
    repository.refresh_job_counts(job.id)
    repeated = repository.get_job(job.id)
    assert repeated.revision == current.revision
    assert repeated.updated_at == current.updated_at
    stale.revision += 1
    with pytest.raises(ConcurrentUpdateError):
        repository.save_job(stale, expected_revision=stale.persisted_revision)
    assert repository.get_job(job.id).completed_chunks == 2


def test_subtitle_pipeline_metadata_survives_repository_roundtrip(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = make_running_job()
    job.subtitle_status = SubtitleStatus.COMPLETED
    job.subtitle_pipeline_version = "2"
    job.subtitle_timing_source = "azure_word_boundary"
    job.subtitle_quality = {
        "source_coverage": 1.0,
        "mapping_confidence": 0.997,
        "warnings": [],
    }

    repository.create_job(job)
    restored = repository.get_job(job.id)

    assert restored.subtitle_status == SubtitleStatus.COMPLETED
    assert restored.subtitle_pipeline_version == "2"
    assert restored.subtitle_timing_source == "azure_word_boundary"
    assert restored.subtitle_quality == job.subtitle_quality


def test_repository_persists_audio_and_subtitle_artifacts(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())

    audio = repository.get_audio_artifact(job.id)
    subtitle = repository.get_subtitle_artifact(job.id)

    assert audio.status == AudioArtifactStatus.RUNNING
    assert audio.total_chunks == 2
    assert audio.completed_chunks == 1
    assert subtitle.status == SubtitleArtifactStatus.PENDING

    job.merged_path = tmp_path / "story_full.mp3"
    job.srt_path = tmp_path / "story.srt"
    job.subtitle_status = SubtitleStatus.COMPLETED
    job.subtitle_source = "local_forced_alignment"
    job.subtitle_timing_source = "local_forced_alignment"
    job.subtitle_pipeline_version = "3.1.0"
    job.subtitle_quality = {"cache_hit": True, "quality_level": "publishable"}
    job.status = JobStatus.COMPLETED
    repository.save_job(job)

    audio = repository.get_audio_artifact(job.id)
    subtitle = repository.get_subtitle_artifact(job.id)

    assert audio.status == AudioArtifactStatus.COMPLETED
    assert audio.merged_path == job.merged_path
    assert subtitle.status == SubtitleArtifactStatus.COMPLETED
    assert subtitle.srt_path == job.srt_path
    assert subtitle.cache_hit is True
    assert subtitle.quality == job.subtitle_quality


def test_account_usage_events_are_idempotent_and_summarized(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())

    first = repository.record_usage_event(
        account_id=job.account_id,
        job_id=job.id,
        scope="batch-submitted",
        characters=42_000,
        mode=TtsMode.BATCH,
        region=job.region,
        voice_name=job.voice.short_name,
    )
    duplicate = repository.record_usage_event(
        account_id=job.account_id,
        job_id=job.id,
        scope="batch-submitted",
        characters=42_000,
        mode=TtsMode.BATCH,
        region=job.region,
        voice_name=job.voice.short_name,
    )
    second = repository.record_usage_event(
        account_id=job.account_id,
        job_id=job.id,
        scope="rest-chunk-0001",
        characters=1_000,
        mode=TtsMode.REST,
        region=job.region,
        voice_name=job.voice.short_name,
    )

    summary = repository.account_usage_summary(job.account_id)
    recent = repository.list_account_usage_events(job.account_id, limit=5)

    assert first is True
    assert duplicate is False
    assert second is True
    assert summary.total_characters == 43_000
    assert summary.warning_level == "ok"
    assert [event.scope for event in recent] == ["rest-chunk-0001", "batch-submitted"]


def test_account_usage_tracks_text_and_estimated_billable_characters(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())

    repository.record_usage_event(
        account_id=job.account_id,
        job_id=job.id,
        scope="rest-chunk-0001",
        text_characters=4,
        azure_billable_chars=6,
        submitted_billable_characters=4,
        provider_reported_chars=5,
        mode="rest",
        region=job.region,
        voice_name=job.voice.short_name,
        charge_basis="success",
        request_id="request-1",
    )
    repository.record_usage_event(
        account_id=job.account_id,
        job_id="preview-1",
        scope="preview",
        text_characters=5,
        azure_billable_chars=7,
        mode="preview",
        region=job.region,
        voice_name=job.voice.short_name,
        charge_basis="success",
    )

    summary = repository.account_usage_summary(job.account_id)
    recent = repository.list_account_usage_events(job.account_id, limit=5)

    assert summary.total_text_characters == 9
    assert summary.total_billable_characters == 13
    assert summary.submitted_billable_characters == 11
    assert summary.provider_reported_characters == 5
    assert summary.total_characters == 13
    assert summary.rest_billable_characters == 6
    assert summary.preview_billable_characters == 7
    assert recent[0].mode == "preview"
    assert recent[1].text_characters == 4
    assert recent[1].azure_billable_chars == 6
    assert recent[1].submitted_billable_characters == 4
    assert recent[1].provider_reported_chars == 5
    assert recent[1].request_id == "request-1"


def test_usage_provider_reported_chars_can_be_backfilled(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())
    repository.record_usage_event(
        account_id=job.account_id,
        job_id=job.id,
        scope="batch-submitted",
        text_characters=100,
        azure_billable_chars=120,
        mode="batch",
        region=job.region,
        voice_name=job.voice.short_name,
        charge_basis="submitted",
    )

    changed = repository.update_usage_provider_reported_chars(
        job_id=job.id,
        scope="batch-submitted",
        provider_reported_chars=118,
    )
    summary = repository.account_usage_summary(job.account_id)
    event = repository.list_account_usage_events(job.account_id, job_id=job.id)[0]

    assert changed is True
    assert summary.total_billable_characters == 120
    assert summary.provider_reported_characters == 118
    assert event.charge_basis == "provider_reported"
    assert event.provider_reported_chars == 118


def test_account_usage_ledger_groups_by_job_and_expands_events(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = repository.create_job(make_running_job())

    repository.record_usage_event(
        account_id=job.account_id,
        job_id=job.id,
        scope="rest-chunk-0001",
        text_characters=10,
        azure_billable_chars=12,
        mode="rest",
        region=job.region,
        voice_name=job.voice.short_name,
    )
    repository.record_usage_event(
        account_id=job.account_id,
        job_id=job.id,
        scope="rest-chunk-0002",
        text_characters=11,
        azure_billable_chars=13,
        mode="rest",
        region=job.region,
        voice_name=job.voice.short_name,
    )

    ledger = repository.account_usage_ledger(job.account_id, page=1, page_size=10)
    events = repository.list_account_usage_events(job.account_id, job_id=job.id, limit=10)

    assert ledger["total"] == 1
    assert ledger["items"][0]["job_id"] == job.id
    assert ledger["items"][0]["job_name"] == job.display_name
    assert ledger["items"][0]["event_count"] == 2
    assert ledger["items"][0]["text_characters"] == 21
    assert ledger["items"][0]["azure_billable_chars"] == 25
    assert [event.scope for event in events] == ["rest-chunk-0002", "rest-chunk-0001"]


def test_usage_adjustment_is_recorded_without_rewriting_existing_events(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    account = AzureAccount.new(
        display_name="adjustable",
        region="southeastasia",
        credential_id="credential-adjustable",
        reset_cycle="manual",
    )
    repository.create_account(account)
    job = repository.create_job(
        replace(
            make_running_job(),
            account_id=account.id,
            region=account.region,
        )
    )
    repository.record_usage_event(
        account_id=account.id,
        job_id=job.id,
        scope="rest-chunk-0001",
        text_characters=100,
        azure_billable_chars=120,
        mode="rest",
        region=account.region,
        voice_name=job.voice.short_name,
    )

    adjustment = repository.record_usage_adjustment(
        account_id=account.id,
        characters=-20,
        note="Azure portal reconciliation",
    )

    summary = repository.account_usage_summary(account.id)
    events = repository.list_account_usage_events(account.id, limit=10)
    assert summary.total_billable_characters == 100
    assert adjustment.mode == "adjustment"
    assert adjustment.adjustment_characters == -20
    assert adjustment.text_characters == 0
    assert adjustment.azure_billable_chars == 0
    assert any(event.id == adjustment.id for event in events)
    assert any(event.scope == "rest-chunk-0001" for event in events)


def test_manual_quota_reset_opens_new_period_without_deleting_history(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    account = AzureAccount.new(
        display_name="manual period",
        region="southeastasia",
        credential_id="credential-manual-period",
        reset_cycle="manual",
    )
    repository.create_account(account)
    job = repository.create_job(
        replace(
            make_running_job(),
            account_id=account.id,
            region=account.region,
        )
    )
    repository.record_usage_event(
        account_id=account.id,
        job_id=job.id,
        scope="rest-chunk-0001",
        text_characters=100,
        azure_billable_chars=120,
        mode="rest",
        region=account.region,
        voice_name=job.voice.short_name,
    )
    previous_period = repository.account_usage_summary(account.id).quota_period

    next_period = repository.start_new_quota_period(
        account.id,
        opening_balance=30,
        timezone="Asia/Shanghai",
    )

    summary = repository.account_usage_summary(account.id)
    all_events = repository.list_account_usage_events(account.id, limit=10)
    assert next_period.id != previous_period
    assert next_period.opening_balance == 30
    assert next_period.timezone == "Asia/Shanghai"
    assert summary.quota_period == next_period.id
    assert summary.total_billable_characters == 30
    assert any(event.scope == "rest-chunk-0001" for event in all_events)


def test_job_account_snapshot_survives_account_edit_and_delete(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    account = AzureAccount.new(
        display_name="original",
        region="southeastasia",
        credential_id="credential-v1",
    )
    repository.create_account(account)
    job = Job.new(
        JobCreate(
            display_name="snapshot",
            mode=TtsMode.REST,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=tmp_path / "story.txt",
            output_dir=tmp_path / "output",
        )
    )
    repository.create_job(job)

    snapshot = repository.get_account_snapshot_for_job(job.id)
    assert snapshot.account_id == account.id
    assert snapshot.display_name == "original"
    assert snapshot.region == "southeastasia"
    assert snapshot.credential_id == "credential-v1"
    assert snapshot.credential_version == 1

    repository.update_account(
        account.id,
        display_name="edited",
        region="westus3",
        credential_id="credential-v2",
        credential_version=2,
    )
    repository.delete_account(account.id)

    preserved = repository.get_account_snapshot_for_job(job.id)
    assert preserved == snapshot


def test_active_page_includes_pending_subtitles_and_chinese_search(tmp_path):
    repo = Repository(tmp_path / "jobs.db")
    old = make_running_job()
    old.status = JobStatus.COMPLETED
    old.subtitle_status = SubtitleStatus.PENDING
    repo.create_job(old)
    active = make_running_job()
    active.status = JobStatus.RUNNING
    repo.create_job(active)
    page = repo.list_jobs_page(query="合成中")
    assert [j.id for j in page["items"]] == [active.id]
    assert page["queued_count"] == page["running_count"] == 1
    assert repo.list_jobs_page(status_filter="active")["total"] == 2
    assert repo.list_jobs_page(status_filter="completed")["total"] == 0
    assert repo.list_jobs_page(query="字幕排队")["items"][0].id == old.id
