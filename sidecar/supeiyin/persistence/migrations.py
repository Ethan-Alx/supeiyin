from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from supeiyin.domain.models import JobStatus


class MigrationsMixin:
    @staticmethod
    def _ensure_v29_contract_tables(connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS source_documents (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
                raw_path TEXT NOT NULL,
                raw_sha256 TEXT NOT NULL,
                canonical_sha256 TEXT NOT NULL,
                language TEXT NOT NULL,
                text_characters INTEGER NOT NULL,
                azure_billable_chars INTEGER NOT NULL,
                normalized_profile TEXT NOT NULL DEFAULT 'default',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_source_documents_hash
                ON source_documents(raw_sha256, canonical_sha256);

            CREATE TABLE IF NOT EXISTS job_stage_attempts (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                stage TEXT NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,
                provider TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                elapsed_ms INTEGER,
                safe_details_json TEXT NOT NULL DEFAULT '{}',
                error_code TEXT,
                error_message TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_job_stage_attempts_job_stage
                ON job_stage_attempts(job_id, stage, attempt);

            CREATE TABLE IF NOT EXISTS timing_candidates (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                provider TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'job',
                language TEXT NOT NULL,
                confidence REAL,
                anchor_count INTEGER NOT NULL DEFAULT 0,
                max_anchor_chars INTEGER NOT NULL DEFAULT 0,
                max_anchor_seconds REAL NOT NULL DEFAULT 0,
                rejected_reason TEXT,
                quality_json TEXT NOT NULL DEFAULT '{}',
                artifact_path TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_timing_candidates_job_provider
                ON timing_candidates(job_id, provider, created_at);

            """
        )

    @staticmethod
    def _drop_unused_contract_tables(connection: sqlite3.Connection) -> None:
        """Deprecated compatibility hook; 3.0 migrations are non-destructive."""

        return None

    @staticmethod
    def _ensure_v30_command_tables(connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS job_commands (
                job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
                scope TEXT NOT NULL,
                client_request_id TEXT NOT NULL,
                payload_fingerprint TEXT NOT NULL,
                accepted_at TEXT NOT NULL,
                queue_since TEXT,
                queue_reason TEXT NOT NULL DEFAULT 'accepted',
                waiting_gate TEXT,
                position_hint INTEGER,
                current_stage TEXT NOT NULL DEFAULT 'accepted',
                local_stage TEXT NOT NULL DEFAULT 'accepted',
                remote_stage TEXT NOT NULL DEFAULT 'not_started',
                artifact_stage TEXT NOT NULL DEFAULT 'pending',
                UNIQUE(scope, client_request_id)
            );
            CREATE INDEX IF NOT EXISTS idx_job_commands_request
                ON job_commands(scope, client_request_id);
            CREATE INDEX IF NOT EXISTS idx_job_commands_queue
                ON job_commands(queue_reason, accepted_at);
            CREATE TABLE IF NOT EXISTS account_commands (
                account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                client_request_id TEXT NOT NULL UNIQUE,
                payload_fingerprint TEXT NOT NULL,
                accepted_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_account_commands_request
                ON account_commands(client_request_id);
            CREATE TABLE IF NOT EXISTS batch_remote_operations (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                synthesis_id TEXT NOT NULL,
                payload_fingerprint TEXT NOT NULL,
                state TEXT NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                submitted_at TEXT,
                terminal_at TEXT,
                provider_code TEXT,
                provider_message TEXT,
                request_id TEXT,
                response_excerpt TEXT,
                sequence_map_json TEXT,
                result_etag TEXT,
                result_content_length INTEGER,
                result_sha256 TEXT,
                verified_members_json TEXT,
                UNIQUE(job_id, synthesis_id)
            );
            CREATE INDEX IF NOT EXISTS idx_batch_remote_operations_job
                ON batch_remote_operations(job_id, updated_at);
            CREATE INDEX IF NOT EXISTS idx_batch_remote_operations_state
                ON batch_remote_operations(state, updated_at);
            CREATE TABLE IF NOT EXISTS batch_remote_operation_attempts (
                id TEXT PRIMARY KEY,
                operation_id TEXT NOT NULL
                    REFERENCES batch_remote_operations(id) ON DELETE CASCADE,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                synthesis_id TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                state TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                provider_code TEXT,
                provider_message TEXT,
                request_id TEXT,
                response_excerpt TEXT,
                retry_reason TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_batch_remote_attempts_operation
                ON batch_remote_operation_attempts(operation_id, started_at, id);
            CREATE INDEX IF NOT EXISTS idx_batch_remote_attempts_job
                ON batch_remote_operation_attempts(job_id, started_at, id);
            CREATE TABLE IF NOT EXISTS subtitle_recovery_plans (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                fingerprint TEXT NOT NULL,
                failure_class TEXT NOT NULL,
                changed_dimensions_json TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                status TEXT NOT NULL,
                outcome TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(job_id, fingerprint)
            );
            CREATE INDEX IF NOT EXISTS idx_subtitle_recovery_plans_job
                ON subtitle_recovery_plans(job_id, updated_at);
            CREATE TABLE IF NOT EXISTS subtitle_attempts (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                source_hash TEXT NOT NULL,
                audio_hash TEXT NOT NULL,
                pipeline_version TEXT NOT NULL,
                provider TEXT NOT NULL,
                timing_hash TEXT,
                target_scope TEXT NOT NULL,
                mapping_strategy TEXT NOT NULL,
                layout_strategy TEXT NOT NULL,
                plan_fingerprint TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                outcome TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_subtitle_attempts_job
                ON subtitle_attempts(job_id, started_at, id);
            CREATE TABLE IF NOT EXISTS subtitle_failures (
                id TEXT PRIMARY KEY,
                attempt_id TEXT NOT NULL
                    REFERENCES subtitle_attempts(id) ON DELETE CASCADE,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                failure_class TEXT NOT NULL,
                error_code TEXT,
                evidence_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_subtitle_failures_job
                ON subtitle_failures(job_id, created_at, id);
            CREATE TABLE IF NOT EXISTS artifact_publications (
                id TEXT PRIMARY KEY,
                job_id TEXT REFERENCES jobs(id) ON DELETE CASCADE,
                artifact_kind TEXT NOT NULL,
                prepared_path TEXT NOT NULL,
                destination_path TEXT NOT NULL,
                state TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                error_code TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_artifact_publications_job
                ON artifact_publications(job_id, updated_at, id);
            CREATE TABLE IF NOT EXISTS maintenance_tasks (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                client_request_id TEXT,
                status TEXT NOT NULL,
                request_json TEXT NOT NULL DEFAULT '{}',
                result_json TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                UNIQUE(kind, client_request_id)
            );
            CREATE INDEX IF NOT EXISTS idx_maintenance_tasks_status
                ON maintenance_tasks(kind, status, updated_at);
            """
        )
        command_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(job_commands)").fetchall()
        }
        command_additions = {
            "queue_since": "TEXT",
            "local_stage": "TEXT NOT NULL DEFAULT 'accepted'",
            "remote_stage": "TEXT NOT NULL DEFAULT 'not_started'",
            "artifact_stage": "TEXT NOT NULL DEFAULT 'pending'",
        }
        for column, declaration in command_additions.items():
            if column not in command_columns:
                connection.execute(
                    f"ALTER TABLE job_commands ADD COLUMN {column} {declaration}"
                )
        connection.execute(
            "UPDATE job_commands SET queue_since = accepted_at WHERE queue_since IS NULL"
        )

    @staticmethod
    def _ensure_global_artifact_publications(connection: sqlite3.Connection) -> None:
        columns = connection.execute(
            "PRAGMA table_info(artifact_publications)"
        ).fetchall()
        job_id = next((row for row in columns if str(row[1]) == "job_id"), None)
        if job_id is not None and int(job_id[3]) != 0:
            connection.executescript(
                """
                ALTER TABLE artifact_publications
                    RENAME TO artifact_publications_job_only;
                CREATE TABLE artifact_publications (
                    id TEXT PRIMARY KEY,
                    job_id TEXT REFERENCES jobs(id) ON DELETE CASCADE,
                    artifact_kind TEXT NOT NULL,
                    prepared_path TEXT NOT NULL,
                    destination_path TEXT NOT NULL,
                    state TEXT NOT NULL,
                    byte_size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    error_code TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO artifact_publications (
                    id, job_id, artifact_kind, prepared_path, destination_path,
                    state, byte_size, sha256, error_code, error_message,
                    created_at, updated_at
                )
                SELECT
                    id, job_id, artifact_kind, prepared_path, destination_path,
                    state, byte_size, sha256, error_code, error_message,
                    created_at, updated_at
                FROM artifact_publications_job_only;
                DROP TABLE artifact_publications_job_only;
                CREATE INDEX idx_artifact_publications_job
                    ON artifact_publications(job_id, updated_at, id);
                """
            )
        batch_columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(batch_remote_operations)"
            ).fetchall()
        }
        if "sequence_map_json" not in batch_columns:
            connection.execute(
                "ALTER TABLE batch_remote_operations ADD COLUMN sequence_map_json TEXT"
            )

    @staticmethod
    def _ensure_performance_indexes(connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_jobs_created_id
                ON jobs(created_at DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_jobs_status_created
                ON jobs(status, created_at DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_jobs_subtitle_status
                ON jobs(subtitle_status, status);
            CREATE INDEX IF NOT EXISTS idx_jobs_account_id
                ON jobs(account_id);
            CREATE INDEX IF NOT EXISTS idx_usage_attempts_acct_period
                ON usage_attempts(account_id, quota_period);
            CREATE INDEX IF NOT EXISTS idx_usage_attempts_acct_created
                ON usage_attempts(account_id, created_at DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_usage_attempts_acct_job
                ON usage_attempts(account_id, job_id);
            CREATE INDEX IF NOT EXISTS idx_usage_attempts_logical_op
                ON usage_attempts(logical_operation_id);
            CREATE INDEX IF NOT EXISTS idx_chunks_status_incomplete
                ON chunks(status) WHERE status != 'completed';
            CREATE INDEX IF NOT EXISTS idx_chunks_job_stats
                ON chunks(job_id, status, duration_ms, attempt, error_code);
            CREATE INDEX IF NOT EXISTS idx_artifact_pub_recoverable
                ON artifact_publications(state, created_at ASC, id ASC)
                WHERE state IN ('prepared', 'destination_locked');
            CREATE INDEX IF NOT EXISTS idx_account_snapshots_cred
                ON account_snapshots(credential_id);
            """
        )

    @staticmethod
    def _ensure_batch_result_identity(connection: sqlite3.Connection) -> None:
        columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(batch_remote_operations)"
            ).fetchall()
        }
        additions = {
            "result_etag": "TEXT",
            "result_content_length": "INTEGER",
            "result_sha256": "TEXT",
            "verified_members_json": "TEXT",
        }
        for column, sql_type in additions.items():
            if column not in columns:
                connection.execute(
                    f"ALTER TABLE batch_remote_operations ADD COLUMN {column} {sql_type}"
                )

    @staticmethod
    def _ensure_job_columns(connection: sqlite3.Connection) -> None:
        existing = {
            row["name"] for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
        }
        migrations = {
            "input_snapshot_path": "TEXT",
            "input_sha256": "TEXT",
            "input_characters": "INTEGER NOT NULL DEFAULT 0",
            "subtitle_source_path": "TEXT",
            "subtitle_requested": "INTEGER NOT NULL DEFAULT 1",
            "merged_path": "TEXT",
            "srt_path": "TEXT",
            "zip_path": "TEXT",
            "subtitle_source": "TEXT",
            "subtitle_status": "TEXT NOT NULL DEFAULT 'pending'",
            "subtitle_pipeline_version": "TEXT",
            "subtitle_timing_source": "TEXT",
            "subtitle_quality_json": "TEXT",
            "error_code": "TEXT",
            "error_message": "TEXT",
            "batch_synthesis_id": "TEXT",
            "batch_submitted": "INTEGER NOT NULL DEFAULT 0",
            "batch_result_url": "TEXT",
            "batch_generation_seconds": "REAL",
            "batch_download_seconds": "REAL",
            "batch_download_method": "TEXT",
            "desired_state": "TEXT NOT NULL DEFAULT 'run'",
            "revision": "INTEGER NOT NULL DEFAULT 0",
            "account_snapshot_id": "TEXT",
        }
        for column, declaration in migrations.items():
            if column not in existing:
                connection.execute(f"ALTER TABLE jobs ADD COLUMN {column} {declaration}")

    @staticmethod
    def _ensure_chunk_columns(connection: sqlite3.Connection) -> None:
        existing = {
            row["name"] for row in connection.execute("PRAGMA table_info(chunks)").fetchall()
        }
        migrations = {
            "request_started_at": "TEXT",
            "first_byte_at": "TEXT",
            "last_byte_at": "TEXT",
            "received_bytes": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, declaration in migrations.items():
            if column not in existing:
                connection.execute(f"ALTER TABLE chunks ADD COLUMN {column} {declaration}")

    @staticmethod
    def _ensure_artifact_columns(connection: sqlite3.Connection) -> None:
        for table in ("audio_artifacts", "subtitle_artifacts"):
            existing = {
                row["name"]
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "revision" not in existing:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
                )

    @staticmethod
    def _backfill_user_intents(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO user_intents (
                job_id, desired_state, revision, updated_at
            )
            SELECT id, desired_state, revision, updated_at FROM jobs
            """
        )

    @staticmethod
    def _ensure_account_columns(connection: sqlite3.Connection) -> None:
        existing = {
            row["name"] for row in connection.execute("PRAGMA table_info(accounts)").fetchall()
        }
        migrations = {
            "initial_billable_characters": "INTEGER NOT NULL DEFAULT 0",
            "quota_characters": "INTEGER NOT NULL DEFAULT 2000000",
            "reset_cycle": "TEXT NOT NULL DEFAULT 'none'",
            "note": "TEXT NOT NULL DEFAULT ''",
            "credential_version": "INTEGER NOT NULL DEFAULT 1",
        }
        for column, declaration in migrations.items():
            if column not in existing:
                connection.execute(f"ALTER TABLE accounts ADD COLUMN {column} {declaration}")

    @staticmethod
    def _ensure_usage_columns(
        connection: sqlite3.Connection,
        *,
        backfill: bool = False,
    ) -> None:
        existing = {
            row["name"] for row in connection.execute("PRAGMA table_info(usage_events)").fetchall()
        }
        migrations = {
            "text_characters": "INTEGER NOT NULL DEFAULT 0",
            "azure_billable_chars": "INTEGER NOT NULL DEFAULT 0",
            "submitted_billable_characters": "INTEGER NOT NULL DEFAULT 0",
            "provider_reported_chars": "INTEGER",
            "charge_basis": "TEXT NOT NULL DEFAULT 'success'",
            "request_id": "TEXT",
        }
        for column, declaration in migrations.items():
            if column not in existing:
                connection.execute(f"ALTER TABLE usage_events ADD COLUMN {column} {declaration}")
        if backfill:
            connection.execute(
                """
                UPDATE usage_events
                SET text_characters = characters
                WHERE text_characters = 0 AND characters > 0
                """
            )
        attempt_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(usage_attempts)").fetchall()
        }
        if "note" not in attempt_columns:
            connection.execute(
                "ALTER TABLE usage_attempts ADD COLUMN note TEXT NOT NULL DEFAULT ''"
            )
        if "submitted_billable_characters" not in attempt_columns:
            connection.execute(
                "ALTER TABLE usage_attempts ADD COLUMN "
                "submitted_billable_characters INTEGER NOT NULL DEFAULT 0"
            )
        if backfill:
            connection.execute(
                """
                UPDATE usage_attempts
                SET submitted_billable_characters = azure_billable_chars
                WHERE submitted_billable_characters = 0
                  AND azure_billable_chars > 0
                  AND charge_basis != 'adjustment'
                """
            )

    @staticmethod
    def _backfill_usage_attempts(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO usage_attempts (
                id, account_id, account_snapshot_id, job_id,
                logical_operation_id, physical_attempt_id, scope,
                characters, text_characters, azure_billable_chars,
                submitted_billable_characters, provider_reported_chars,
                adjustment_characters,
                mode, region, voice_name, charge_basis, quota_period,
                request_id, created_at
            )
            SELECT
                id, account_id, NULL, job_id,
                job_id || ':' || scope,
                'legacy:' || id,
                scope, characters, text_characters, azure_billable_chars,
                azure_billable_chars, provider_reported_chars, 0,
                mode, region, voice_name, charge_basis, 'lifetime',
                request_id, created_at
            FROM usage_events
            """
        )
        connection.execute(
            """
            UPDATE usage_events
            SET azure_billable_chars = characters
            WHERE azure_billable_chars = 0 AND characters > 0
            """
        )

    @staticmethod
    def _backfill_artifact_tables(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO audio_artifacts (
                job_id, status, merged_path, total_chunks, completed_chunks,
                failed_chunks, duration_ms, updated_at
            )
            SELECT
                jobs.id,
                CASE
                    WHEN jobs.merged_path IS NOT NULL THEN 'completed'
                    WHEN jobs.status = 'recoverable_failed' THEN 'recoverable_failed'
                    WHEN jobs.status IN ('failed', 'interrupted') THEN 'failed'
                    WHEN jobs.status IN ('cancelled', 'cancelling') THEN 'cancelled'
                    WHEN jobs.status = 'paused' THEN 'paused'
                    WHEN jobs.status = 'queued' THEN 'queued'
                    ELSE 'running'
                END,
                jobs.merged_path,
                jobs.total_chunks,
                jobs.completed_chunks,
                jobs.failed_chunks,
                COALESCE(chunk_durations.duration_ms, 0),
                jobs.updated_at
            FROM jobs
            LEFT JOIN (
                SELECT job_id, COALESCE(SUM(duration_ms), 0) AS duration_ms
                FROM chunks
                GROUP BY job_id
            ) AS chunk_durations ON chunk_durations.job_id = jobs.id
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO subtitle_artifacts (
                job_id, status, source, timing_source, srt_path, pipeline_version,
                cache_hit, quality_json, updated_at
            )
            SELECT
                id, subtitle_status, subtitle_source, subtitle_timing_source,
                srt_path, subtitle_pipeline_version, 0, subtitle_quality_json, updated_at
            FROM jobs
            """
        )
