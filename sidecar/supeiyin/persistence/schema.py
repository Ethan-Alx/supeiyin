from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from supeiyin.domain.models import JobStatus
from supeiyin.persistence.migrations import MigrationsMixin

_SCHEMA_VERSION = 2030082501
_SCHEMA_MIGRATION_ID = "2030082501_v30_account_command_idempotency"


class SchemaMixin(MigrationsMixin):
    def _initialize(self) -> None:
        try:
            self._initialize_schema()
        except Exception as exc:
            self._record_schema_migration_failure(exc)
            raise

    def _initialize_schema(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            previous_user_version = self._database_user_version(connection)
            has_existing_schema = self._has_user_tables(connection)
            migration_required = previous_user_version < _SCHEMA_VERSION
            backup_path: Path | None = None
            if previous_user_version < _SCHEMA_VERSION and has_existing_schema:
                backup_path = self._create_pre_migration_backup(
                    connection,
                    previous_user_version=previous_user_version,
                    target_user_version=_SCHEMA_VERSION,
                )
            self._ensure_migration_infrastructure(connection)
            if migration_required:
                self._begin_schema_migration(
                    connection,
                    previous_user_version=previous_user_version,
                    target_user_version=_SCHEMA_VERSION,
                    backup_path=backup_path,
                )
                connection.commit()
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    language TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    account_snapshot_id TEXT,
                    region TEXT NOT NULL,
                    voice_json TEXT NOT NULL,
                    input_path TEXT NOT NULL,
                    output_dir TEXT NOT NULL,
                    subtitle_source_path TEXT,
                    subtitle_requested INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL,
                    total_chunks INTEGER NOT NULL DEFAULT 0,
                    completed_chunks INTEGER NOT NULL DEFAULT 0,
                    failed_chunks INTEGER NOT NULL DEFAULT 0,
                    input_snapshot_path TEXT,
                    input_sha256 TEXT,
                    input_characters INTEGER NOT NULL DEFAULT 0,
                    merged_path TEXT,
                    srt_path TEXT,
                    zip_path TEXT,
                    subtitle_source TEXT,
                    subtitle_status TEXT NOT NULL DEFAULT 'pending',
                    subtitle_pipeline_version TEXT,
                    subtitle_timing_source TEXT,
                    subtitle_quality_json TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    batch_synthesis_id TEXT,
                    batch_submitted INTEGER NOT NULL DEFAULT 0,
                    batch_result_url TEXT,
                    batch_generation_seconds REAL,
                    batch_download_seconds REAL,
                    batch_download_method TEXT,
                    desired_state TEXT NOT NULL DEFAULT 'run',
                    revision INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    region TEXT NOT NULL,
                    credential_id TEXT NOT NULL UNIQUE,
                    credential_version INTEGER NOT NULL DEFAULT 1,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    initial_billable_characters INTEGER NOT NULL DEFAULT 0,
                    quota_characters INTEGER NOT NULL DEFAULT 2000000,
                    reset_cycle TEXT NOT NULL DEFAULT 'none',
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account_snapshots (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
                    account_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    region TEXT NOT NULL,
                    credential_id TEXT NOT NULL,
                    credential_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL,
                    chunk_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    text_sha256 TEXT NOT NULL,
                    ssml_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    output_path TEXT,
                    byte_size INTEGER,
                    duration_ms INTEGER,
                    audio_sha256 TEXT,
                    request_id TEXT,
                    request_started_at TEXT,
                    first_byte_at TEXT,
                    last_byte_at TEXT,
                    received_bytes INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT,
                    error_message TEXT,
                    PRIMARY KEY (job_id, sequence),
                    UNIQUE (job_id, chunk_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    safe_details_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (job_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS usage_events (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    characters INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    region TEXT NOT NULL,
                    voice_name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(job_id, scope)
                );
                CREATE TABLE IF NOT EXISTS usage_attempts (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    account_snapshot_id TEXT,
                    job_id TEXT NOT NULL,
                    logical_operation_id TEXT NOT NULL,
                    physical_attempt_id TEXT NOT NULL UNIQUE,
                    scope TEXT NOT NULL,
                    characters INTEGER NOT NULL,
                    text_characters INTEGER NOT NULL,
                    azure_billable_chars INTEGER NOT NULL,
                    submitted_billable_characters INTEGER NOT NULL DEFAULT 0,
                    provider_reported_chars INTEGER,
                    adjustment_characters INTEGER NOT NULL DEFAULT 0,
                    mode TEXT NOT NULL,
                    region TEXT NOT NULL,
                    voice_name TEXT NOT NULL,
                    charge_basis TEXT NOT NULL,
                    quota_period TEXT NOT NULL DEFAULT 'lifetime',
                    note TEXT NOT NULL DEFAULT '',
                    request_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS quota_periods (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    starts_at TEXT NOT NULL,
                    ends_at TEXT,
                    timezone TEXT NOT NULL DEFAULT 'UTC',
                    opening_balance INTEGER NOT NULL DEFAULT 0,
                    closed_at TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account_quota_state (
                    account_id TEXT PRIMARY KEY,
                    current_period_id TEXT NOT NULL REFERENCES quota_periods(id)
                );
                CREATE TABLE IF NOT EXISTS audio_artifacts (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
                    status TEXT NOT NULL,
                    merged_path TEXT,
                    total_chunks INTEGER NOT NULL DEFAULT 0,
                    completed_chunks INTEGER NOT NULL DEFAULT 0,
                    failed_chunks INTEGER NOT NULL DEFAULT 0,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS subtitle_artifacts (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
                    status TEXT NOT NULL,
                    source TEXT,
                    timing_source TEXT,
                    srt_path TEXT,
                    pipeline_version TEXT,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    quality_json TEXT,
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_intents (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
                    desired_state TEXT NOT NULL DEFAULT 'run',
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._ensure_job_columns(connection)
            self._ensure_chunk_columns(connection)
            self._ensure_account_columns(connection)
            # Data backfills are deliberately not part of every startup.  The
            # old implementation replayed several INSERT/UPDATE ... SELECT
            # statements on every launch, which made a large jobs.db look like
            # a dead local service even though the schema was already current.
            # A schema migration (or an explicit maintenance opt-in) is the
            # only time we need to scan historical rows.
            run_data_backfill = migration_required or os.environ.get(
                "SUPEIYIN_DB_BACKFILL"
            ) == "1"
            self._ensure_usage_columns(connection, backfill=run_data_backfill)
            if run_data_backfill:
                self._backfill_usage_attempts(connection)
            self._ensure_artifact_columns(connection)
            self._ensure_v29_contract_tables(connection)
            self._ensure_v30_command_tables(connection)
            self._ensure_global_artifact_publications(connection)
            self._ensure_batch_result_identity(connection)
            self._ensure_performance_indexes(connection)
            if run_data_backfill:
                self._backfill_artifact_tables(connection)
                self._backfill_user_intents(connection)
            if migration_required:
                self._record_schema_migration(
                    connection,
                    previous_user_version=previous_user_version,
                    target_user_version=_SCHEMA_VERSION,
                )
                connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            # A full integrity_check is O(database size) and must not run on
            # every sidecar start.  Run it after a schema migration (where it
            # protects the new layout) or when an operator explicitly asks for
            # a maintenance check.  Readiness uses a constant-time probe.
            if migration_required or os.environ.get("SUPEIYIN_DB_INTEGRITY_CHECK") == "1":
                self._verify_integrity(connection)

    @staticmethod
    def _database_user_version(connection: sqlite3.Connection) -> int:
        row = connection.execute("PRAGMA user_version").fetchone()
        return int(row[0] or 0)

    @staticmethod
    def _has_user_tables(connection: sqlite3.Connection) -> bool:
        row = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table'
              AND name NOT LIKE 'sqlite_%'
              AND name != 'schema_migrations'
            LIMIT 1
            """
        ).fetchone()
        return row is not None

    def _create_pre_migration_backup(
        self,
        connection: sqlite3.Connection,
        *,
        previous_user_version: int,
        target_user_version: int,
    ) -> Path | None:
        if self.database_path.name == ":memory:" or not self.database_path.exists():
            return None
        backup_dir = self.database_path.parent / "migration_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_path = backup_dir / (
            f"{self.database_path.stem}."
            f"v{previous_user_version}-to-v{target_user_version}."
            f"{timestamp}.sqlite3"
        )
        backup_connection = sqlite3.connect(backup_path)
        try:
            with backup_connection:
                connection.backup(backup_connection)
        finally:
            backup_connection.close()
        return backup_path

    @staticmethod
    def _ensure_migration_infrastructure(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                migration_id TEXT PRIMARY KEY,
                previous_user_version INTEGER NOT NULL,
                target_user_version INTEGER NOT NULL,
                applied_at TEXT NOT NULL,
                app_version TEXT NOT NULL,
                details_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        existing = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(schema_migrations)").fetchall()
        }
        additions = {
            "status": "TEXT NOT NULL DEFAULT 'completed'",
            "started_at": "TEXT",
            "finished_at": "TEXT",
            "failure_reason": "TEXT",
            "backup_path": "TEXT",
        }
        for column, declaration in additions.items():
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE schema_migrations ADD COLUMN {column} {declaration}"
                )

    @staticmethod
    def _begin_schema_migration(
        connection: sqlite3.Connection,
        *,
        previous_user_version: int,
        target_user_version: int,
        backup_path: Path | None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        connection.execute(
            """
            INSERT INTO schema_migrations (
                migration_id, previous_user_version, target_user_version,
                applied_at, app_version, details_json, status, started_at,
                finished_at, failure_reason, backup_path
            ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, NULL, NULL, ?)
            ON CONFLICT(migration_id) DO UPDATE SET
                status = 'running', started_at = excluded.started_at,
                finished_at = NULL, failure_reason = NULL,
                backup_path = excluded.backup_path
            """,
            (
                _SCHEMA_MIGRATION_ID,
                previous_user_version,
                target_user_version,
                now,
                "3.0.0",
                json.dumps({"source": "Repository._initialize"}, ensure_ascii=False),
                now,
                str(backup_path) if backup_path is not None else None,
            ),
        )

    @staticmethod
    def _record_schema_migration(
        connection: sqlite3.Connection,
        *,
        previous_user_version: int,
        target_user_version: int,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        connection.execute(
            """
            INSERT INTO schema_migrations (
                migration_id, previous_user_version, target_user_version,
                applied_at, app_version, details_json, status, started_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, ?)
            ON CONFLICT(migration_id) DO UPDATE SET
                status = 'completed', applied_at = excluded.applied_at,
                finished_at = excluded.finished_at, failure_reason = NULL
            """,
            (
                _SCHEMA_MIGRATION_ID,
                previous_user_version,
                target_user_version,
                now,
                "3.0.0",
                json.dumps({"source": "Repository._initialize"}, ensure_ascii=False),
                now,
                now,
            ),
        )

    def _record_schema_migration_failure(self, exc: Exception) -> None:
        if self.database_path.name == ":memory:" or not self.database_path.exists():
            return
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(self.database_path)
            with connection:
                connection.execute(
                    """
                    UPDATE schema_migrations
                    SET status = 'failed', finished_at = ?, failure_reason = ?
                    WHERE migration_id = ? AND status = 'running'
                    """,
                    (
                        datetime.now(UTC).isoformat(),
                        f"{type(exc).__name__}: {exc}"[:1000],
                        _SCHEMA_MIGRATION_ID,
                    ),
                )
        except sqlite3.Error:
            return
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _verify_integrity(connection: sqlite3.Connection) -> None:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        result = row[0] if row else "missing"
        if result != "ok":
            raise RuntimeError(f"database integrity check failed: {result}")

    def integrity_check(self) -> str:
        """Run the intentionally expensive integrity check on demand."""
        with self._connect() as connection:
            row = connection.execute("PRAGMA integrity_check").fetchone()
        return str(row[0] if row else "missing")

    def readiness_probe(self, *, timeout_seconds: float = 1.0) -> str:
        """Run the constant-time DB readiness probe through observed I/O."""

        with self._connect(timeout=timeout_seconds) as connection:
            row = connection.execute("SELECT 1").fetchone()
        return "ok" if row and row[0] == 1 else "missing"

    def database_status(self, *, timeout_seconds: float = 10.0) -> dict[str, object]:
        """Return cheap support metadata without bypassing connection metrics."""

        with self._connect(timeout=timeout_seconds) as connection:
            probe = connection.execute("SELECT 1").fetchone()
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
            page_count = connection.execute("PRAGMA page_count").fetchone()
            page_size = connection.execute("PRAGMA page_size").fetchone()
            freelist_count = connection.execute("PRAGMA freelist_count").fetchone()
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        return {
            "probe": "ok" if probe and probe[0] == 1 else "unknown",
            "integrity_check": "not_run",
            "journal_mode": journal_mode[0] if journal_mode else "unknown",
            "page_count": int(page_count[0]) if page_count else 0,
            "page_size": int(page_size[0]) if page_size else 0,
            "freelist_count": int(freelist_count[0]) if freelist_count else 0,
            "tables": [str(row[0]) for row in tables],
        }

    def checkpoint_wal(self, *, mode: str = "PASSIVE") -> dict[str, object]:
        """Checkpoint WAL without truncating an active database."""
        normalized_mode = mode.upper()
        if normalized_mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError(f"unsupported WAL checkpoint mode: {mode}")
        with self._write_lock, self._connect() as connection:
            row = connection.execute(
                f"PRAGMA wal_checkpoint({normalized_mode})"
            ).fetchone()
        return {
            "mode": normalized_mode,
            "busy": int(row[0]) if row else None,
            "log_frames": int(row[1]) if row and len(row) > 1 else None,
            "checkpointed_frames": int(row[2]) if row and len(row) > 2 else None,
        }

    def schema_metadata(self) -> dict[str, object]:
        with self._connect() as connection:
            migrations = [
                {
                    "migration_id": row["migration_id"],
                    "previous_user_version": int(row["previous_user_version"]),
                    "target_user_version": int(row["target_user_version"]),
                    "applied_at": row["applied_at"],
                    "app_version": row["app_version"],
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "failure_reason": row["failure_reason"],
                    "backup_path": row["backup_path"],
                    "details": json.loads(row["details_json"] or "{}"),
                }
                for row in connection.execute(
                    """
                    SELECT migration_id, previous_user_version, target_user_version,
                        applied_at, app_version, details_json, status,
                        started_at, finished_at, failure_reason, backup_path
                    FROM schema_migrations
                    ORDER BY applied_at
                    """
                ).fetchall()
            ]
            tables = [
                row["name"]
                for row in connection.execute(
                    """
                    SELECT name
                    FROM sqlite_master
                    WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                    ORDER BY name
                    """
                ).fetchall()
            ]
            return {
                "user_version": self._database_user_version(connection),
                "migrations": migrations,
                "tables": tables,
            }
