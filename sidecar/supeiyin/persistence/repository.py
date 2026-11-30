from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from supeiyin.domain.models import (
    AccountSnapshot,
    AccountUsageSummary,
    AudioArtifact,
    AudioArtifactStatus,
    AzureAccount,
    Chunk,
    ChunkStatus,
    Job,
    JobDesiredState,
    JobStageAttempt,
    JobStatus,
    OutputFormat,
    QuotaPeriod,
    SubtitleArtifact,
    SubtitleArtifactStatus,
    SubtitleStatus,
    TimingCandidate,
    TtsMode,
    UsageEvent,
    UserIntent,
    VoiceSettings,
)
from supeiyin.text.source_document import SourceDocument
from supeiyin.usage.billing import estimate_billable_characters

_RECOVERABLE_JOB_STATES = (
    JobStatus.PREPARING,
    JobStatus.RUNNING,
    JobStatus.DOWNLOADING,
    JobStatus.VALIDATING,
    JobStatus.MERGING,
    JobStatus.SUBTITLING,
    JobStatus.PACKAGING,
    JobStatus.PAUSING,
    JobStatus.CANCELLING,
    JobStatus.RETRY_WAIT,
    JobStatus.INTERRUPTED,
)

_SCHEMA_VERSION = 2030082501
_SCHEMA_MIGRATION_ID = "2030082501_v30_account_command_idempotency"


class ConcurrentUpdateError(RuntimeError):
    """Raised when a stale job aggregate attempts to overwrite a newer revision."""


class _ObservedLock:
    def __init__(self, observer) -> None:
        self._lock = threading.RLock()
        self._observer = observer

    def __enter__(self):
        started = time.perf_counter()
        self._lock.acquire()
        self._observer((time.perf_counter() - started) * 1000)
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self._lock.release()


class _ObservedConnection:
    def __init__(self, connection: sqlite3.Connection, observer) -> None:
        self._connection = connection
        self._observer = observer

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        # sqlite3.Connection.__exit__ only commits or rolls back; it does not
        # close the underlying Windows file handle.  Repository connections
        # are intentionally short lived, so always close after transaction
        # finalization.  Leaking these handles prevents cleanup/upgrade and
        # eventually amplifies local-service latency on long-running clients.
        try:
            return self._connection.__exit__(exc_type, exc, traceback)
        finally:
            self._connection.close()

    def execute(self, sql: str, parameters=()):
        return self._timed("execute", sql, self._connection.execute, sql, parameters)

    def executemany(self, sql: str, parameters):
        return self._timed("executemany", sql, self._connection.executemany, sql, parameters)

    def executescript(self, sql: str):
        return self._timed("executescript", sql, self._connection.executescript, sql)

    def _timed(self, operation: str, sql: str, callback, *args):
        started = time.perf_counter()
        error: BaseException | None = None
        try:
            return callback(*args)
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._observer(
                operation,
                sql,
                (time.perf_counter() - started) * 1000,
                error,
            )

    def __getattr__(self, name: str):
        return getattr(self._connection, name)


class Repository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._metrics_lock = threading.Lock()
        self._query_count = 0
        self._query_total_ms = 0.0
        self._query_max_ms = 0.0
        self._connection_count = 0
        self._connection_total_ms = 0.0
        self._connection_max_ms = 0.0
        self._write_lock_wait_count = 0
        self._write_lock_wait_total_ms = 0.0
        self._write_lock_wait_max_ms = 0.0
        self._busy_error_count = 0
        self._slow_queries: list[dict[str, object]] = []
        self._write_lock = _ObservedLock(self._record_write_lock_wait)
        self._initialize()

    def _connect(self, *, timeout: float = 30.0) -> _ObservedConnection:
        started = time.perf_counter()
        connection = sqlite3.connect(self.database_path, timeout=timeout)
        elapsed_ms = (time.perf_counter() - started) * 1000
        with self._metrics_lock:
            self._connection_count += 1
            self._connection_total_ms += elapsed_ms
            self._connection_max_ms = max(self._connection_max_ms, elapsed_ms)
        connection.row_factory = sqlite3.Row
        observed = _ObservedConnection(connection, self._record_query)
        observed.execute("PRAGMA foreign_keys=ON")
        observed.execute("PRAGMA busy_timeout=30000")
        return observed

    def _record_write_lock_wait(self, elapsed_ms: float) -> None:
        with self._metrics_lock:
            self._write_lock_wait_count += 1
            self._write_lock_wait_total_ms += elapsed_ms
            self._write_lock_wait_max_ms = max(self._write_lock_wait_max_ms, elapsed_ms)

    def _record_query(
        self,
        operation: str,
        sql: str,
        elapsed_ms: float,
        error: BaseException | None,
    ) -> None:
        statement = " ".join(str(sql).split())[:160]
        with self._metrics_lock:
            self._query_count += 1
            self._query_total_ms += elapsed_ms
            self._query_max_ms = max(self._query_max_ms, elapsed_ms)
            if isinstance(error, sqlite3.OperationalError) and any(
                token in str(error).lower() for token in ("locked", "busy")
            ):
                self._busy_error_count += 1
            if elapsed_ms >= 100:
                self._slow_queries.append(
                    {
                        "operation": operation,
                        "statement": statement,
                        "elapsed_ms": round(elapsed_ms, 1),
                        "failed": error is not None,
                    }
                )
                del self._slow_queries[:-20]

    def metrics_snapshot(self) -> dict[str, object]:
        with self._metrics_lock:
            return {
                "connection_count": self._connection_count,
                "connection_average_ms": round(
                    self._connection_total_ms / max(1, self._connection_count), 3
                ),
                "connection_max_ms": round(self._connection_max_ms, 3),
                "query_count": self._query_count,
                "query_average_ms": round(
                    self._query_total_ms / max(1, self._query_count), 3
                ),
                "query_max_ms": round(self._query_max_ms, 3),
                "write_lock_wait_count": self._write_lock_wait_count,
                "write_lock_wait_average_ms": round(
                    self._write_lock_wait_total_ms
                    / max(1, self._write_lock_wait_count),
                    3,
                ),
                "write_lock_wait_max_ms": round(self._write_lock_wait_max_ms, 3),
                "busy_error_count": self._busy_error_count,
                "slow_query_threshold_ms": 100,
                "recent_slow_queries": [dict(item) for item in self._slow_queries],
            }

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
        if job_id is None or int(job_id[3]) == 0:
            return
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
        columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(batch_remote_operations)"
            ).fetchall()
        }
        if "sequence_map_json" not in columns:
            connection.execute(
                "ALTER TABLE batch_remote_operations ADD COLUMN sequence_map_json TEXT"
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

    def save_source_document(
        self,
        *,
        job_id: str | None,
        document: SourceDocument,
        raw_path: Path,
        metadata_extra: dict[str, object] | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        metadata = {
            "speech_sha256": document.speech_sha256,
            "subtitle_sha256": document.subtitle_sha256,
            "alignment_sha256": document.alignment_sha256,
            "span_count": len(document.span_map),
        }
        if metadata_extra:
            metadata.update(metadata_extra)
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO source_documents (
                    id, job_id, raw_path, raw_sha256, canonical_sha256,
                    language, text_characters, azure_billable_chars,
                    normalized_profile, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    raw_path = excluded.raw_path,
                    raw_sha256 = excluded.raw_sha256,
                    canonical_sha256 = excluded.canonical_sha256,
                    language = excluded.language,
                    text_characters = excluded.text_characters,
                    azure_billable_chars = excluded.azure_billable_chars,
                    normalized_profile = excluded.normalized_profile,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    document.id,
                    job_id,
                    str(raw_path),
                    document.raw_sha256,
                    document.canonical_sha256,
                    document.language,
                    document.text_characters,
                    document.azure_billable_chars,
                    "line_endings_v1",
                    json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                ),
            )

    def get_source_document_metadata(self, job_id: str) -> dict[str, object]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM source_documents WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        return {
            "id": row["id"],
            "job_id": row["job_id"],
            "raw_path": row["raw_path"],
            "raw_sha256": row["raw_sha256"],
            "canonical_sha256": row["canonical_sha256"],
            "language": row["language"],
            "text_characters": int(row["text_characters"]),
            "azure_billable_chars": int(row["azure_billable_chars"]),
            "normalized_profile": row["normalized_profile"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def record_stage_attempt(
        self,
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
        attempt_id: str | None = None,
    ) -> JobStageAttempt:
        stage_attempt = JobStageAttempt(
            id=attempt_id or f"stage_attempt_{uuid4().hex}",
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
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO job_stage_attempts (
                    id, job_id, stage, attempt, status, provider, started_at,
                    finished_at, elapsed_ms, safe_details_json, error_code,
                    error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    stage = excluded.stage,
                    attempt = excluded.attempt,
                    status = excluded.status,
                    provider = excluded.provider,
                    started_at = excluded.started_at,
                    finished_at = excluded.finished_at,
                    elapsed_ms = excluded.elapsed_ms,
                    safe_details_json = excluded.safe_details_json,
                    error_code = excluded.error_code,
                    error_message = excluded.error_message
                """,
                (
                    stage_attempt.id,
                    stage_attempt.job_id,
                    stage_attempt.stage,
                    stage_attempt.attempt,
                    stage_attempt.status,
                    stage_attempt.provider,
                    stage_attempt.started_at.isoformat(),
                    (
                        stage_attempt.finished_at.isoformat()
                        if stage_attempt.finished_at is not None
                        else None
                    ),
                    stage_attempt.elapsed_ms,
                    json.dumps(
                        stage_attempt.safe_details,
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    stage_attempt.error_code,
                    stage_attempt.error_message,
                ),
            )
        return stage_attempt

    def list_stage_attempts(
        self,
        job_id: str,
        *,
        limit: int = 200,
        stage: str | None = None,
        status: str | None = None,
        recovery_identity: str | None = None,
    ) -> list[JobStageAttempt]:
        predicates = ["job_id = ?"]
        parameters: list[object] = [job_id]
        for column, value in (("stage", stage), ("status", status)):
            if value is not None:
                predicates.append(f"{column} = ?")
                parameters.append(value)
        if recovery_identity is not None:
            predicates.append("json_extract(safe_details_json, '$.recovery_identity') = ?")
            parameters.append(recovery_identity)
        # Receipt lookup must not depend on the first page of unrelated history.
        order = "started_at DESC, id DESC" if recovery_identity else (
            "started_at ASC, stage ASC, attempt ASC, id ASC"
        )
        parameters.append(max(1, min(int(limit), 1_000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM job_stage_attempts
                WHERE {' AND '.join(predicates)}
                ORDER BY {order}
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [self._stage_attempt_from_row(row) for row in rows]

    @staticmethod
    def _stage_attempt_from_row(row: sqlite3.Row) -> JobStageAttempt:
        return JobStageAttempt(
            id=row["id"],
            job_id=row["job_id"],
            stage=row["stage"],
            attempt=int(row["attempt"]),
            status=row["status"],
            provider=row["provider"],
            started_at=datetime.fromisoformat(row["started_at"]),
            finished_at=(
                datetime.fromisoformat(row["finished_at"])
                if row["finished_at"] is not None
                else None
            ),
            elapsed_ms=(
                int(row["elapsed_ms"]) if row["elapsed_ms"] is not None else None
            ),
            safe_details=json.loads(row["safe_details_json"] or "{}"),
            error_code=row["error_code"],
            error_message=row["error_message"],
        )

    def record_timing_candidate(
        self,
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
        candidate_id: str | None = None,
        created_at: datetime | None = None,
    ) -> TimingCandidate:
        candidate = TimingCandidate(
            id=candidate_id or f"timing_candidate_{uuid4().hex}",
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
            created_at=created_at or datetime.now(UTC),
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO timing_candidates (
                    id, job_id, provider, scope, language, confidence,
                    anchor_count, max_anchor_chars, max_anchor_seconds,
                    rejected_reason, quality_json, artifact_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    provider = excluded.provider,
                    scope = excluded.scope,
                    language = excluded.language,
                    confidence = excluded.confidence,
                    anchor_count = excluded.anchor_count,
                    max_anchor_chars = excluded.max_anchor_chars,
                    max_anchor_seconds = excluded.max_anchor_seconds,
                    rejected_reason = excluded.rejected_reason,
                    quality_json = excluded.quality_json,
                    artifact_path = excluded.artifact_path,
                    created_at = excluded.created_at
                """,
                (
                    candidate.id,
                    candidate.job_id,
                    candidate.provider,
                    candidate.scope,
                    candidate.language,
                    candidate.confidence,
                    candidate.anchor_count,
                    candidate.max_anchor_chars,
                    candidate.max_anchor_seconds,
                    candidate.rejected_reason,
                    json.dumps(candidate.quality, ensure_ascii=False, sort_keys=True),
                    str(candidate.artifact_path) if candidate.artifact_path else None,
                    candidate.created_at.isoformat(),
                ),
            )
        return candidate

    def list_timing_candidates(
        self,
        job_id: str,
        *,
        limit: int = 200,
    ) -> list[TimingCandidate]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM timing_candidates
                WHERE job_id = ?
                ORDER BY created_at ASC, provider ASC, id ASC
                LIMIT ?
                """,
                (job_id, max(1, min(int(limit), 1_000))),
            ).fetchall()
        return [self._timing_candidate_from_row(row) for row in rows]

    @staticmethod
    def _timing_candidate_from_row(row: sqlite3.Row) -> TimingCandidate:
        return TimingCandidate(
            id=row["id"],
            job_id=row["job_id"],
            provider=row["provider"],
            scope=row["scope"],
            language=row["language"],
            confidence=(
                float(row["confidence"]) if row["confidence"] is not None else None
            ),
            anchor_count=int(row["anchor_count"]),
            max_anchor_chars=int(row["max_anchor_chars"]),
            max_anchor_seconds=float(row["max_anchor_seconds"]),
            rejected_reason=row["rejected_reason"],
            quality=json.loads(row["quality_json"] or "{}"),
            artifact_path=Path(row["artifact_path"]) if row["artifact_path"] else None,
            created_at=datetime.fromisoformat(row["created_at"]),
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

    @staticmethod
    def _audio_artifact_status_from_job(job: Job) -> AudioArtifactStatus:
        if job.merged_path:
            return AudioArtifactStatus.COMPLETED
        if job.status == JobStatus.RECOVERABLE_FAILED:
            return AudioArtifactStatus.RECOVERABLE_FAILED
        if job.status in {JobStatus.FAILED, JobStatus.INTERRUPTED}:
            return AudioArtifactStatus.FAILED
        if job.status in {JobStatus.CANCELLED, JobStatus.CANCELLING}:
            return AudioArtifactStatus.CANCELLED
        if job.status == JobStatus.QUEUED:
            return AudioArtifactStatus.QUEUED
        if job.status == JobStatus.PAUSED:
            return AudioArtifactStatus.PAUSED
        return AudioArtifactStatus.RUNNING

    @staticmethod
    def _subtitle_artifact_status_from_job(job: Job) -> SubtitleArtifactStatus:
        if job.subtitle_status == SubtitleStatus.PENDING:
            return SubtitleArtifactStatus.PENDING
        if job.subtitle_status == SubtitleStatus.GENERATING:
            return SubtitleArtifactStatus.GENERATING
        if job.subtitle_status == SubtitleStatus.COMPLETED:
            return SubtitleArtifactStatus.COMPLETED
        if job.subtitle_status == SubtitleStatus.NEEDS_REPAIR:
            return SubtitleArtifactStatus.NEEDS_REPAIR
        if job.subtitle_status == SubtitleStatus.SKIPPED:
            return SubtitleArtifactStatus.SKIPPED
        return SubtitleArtifactStatus.PENDING

    def _upsert_artifacts_for_job(self, connection: sqlite3.Connection, job: Job) -> None:
        duration_row = connection.execute(
            "SELECT COALESCE(SUM(duration_ms), 0) AS duration_ms FROM chunks WHERE job_id = ?",
            (job.id,),
        ).fetchone()
        duration_ms = int(duration_row["duration_ms"] or 0)
        now = job.updated_at.isoformat()
        connection.execute(
            """
            INSERT INTO audio_artifacts (
                job_id, status, merged_path, total_chunks, completed_chunks,
                failed_chunks, duration_ms, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                status = excluded.status,
                merged_path = excluded.merged_path,
                total_chunks = excluded.total_chunks,
                completed_chunks = excluded.completed_chunks,
                failed_chunks = excluded.failed_chunks,
                duration_ms = excluded.duration_ms,
                updated_at = excluded.updated_at
            """,
            (
                job.id,
                self._audio_artifact_status_from_job(job).value,
                str(job.merged_path) if job.merged_path else None,
                job.total_chunks,
                job.completed_chunks,
                job.failed_chunks,
                duration_ms,
                now,
            ),
        )
        quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
        connection.execute(
            """
            INSERT INTO subtitle_artifacts (
                job_id, status, source, timing_source, srt_path, pipeline_version,
                cache_hit, quality_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                status = excluded.status,
                source = excluded.source,
                timing_source = excluded.timing_source,
                srt_path = excluded.srt_path,
                pipeline_version = excluded.pipeline_version,
                cache_hit = excluded.cache_hit,
                quality_json = excluded.quality_json,
                updated_at = excluded.updated_at
            """,
            (
                job.id,
                self._subtitle_artifact_status_from_job(job).value,
                job.subtitle_source,
                job.subtitle_timing_source,
                str(job.srt_path) if job.srt_path else None,
                job.subtitle_pipeline_version,
                int(bool(quality.get("cache_hit"))),
                (
                    json.dumps(job.subtitle_quality, ensure_ascii=False, separators=(",", ":"))
                    if job.subtitle_quality is not None
                    else None
                ),
                now,
            ),
        )

    def create_account(
        self,
        account: AzureAccount,
        *,
        client_request_id: str | None = None,
        payload_fingerprint: str | None = None,
    ) -> AzureAccount:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO accounts (
                    id, display_name, region, credential_id, credential_version, enabled,
                    initial_billable_characters, quota_characters, reset_cycle, note,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account.id,
                    account.display_name,
                    account.region,
                    account.credential_id,
                    account.credential_version,
                    int(account.enabled),
                    max(0, int(account.initial_billable_characters)),
                    max(1, int(account.quota_characters)),
                    account.reset_cycle,
                    account.note,
                    account.created_at.isoformat(),
                ),
            )
            if client_request_id and payload_fingerprint:
                connection.execute(
                    """
                    INSERT INTO account_commands (
                        account_id, client_request_id, payload_fingerprint, accepted_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        account.id,
                        client_request_id,
                        payload_fingerprint,
                        account.created_at.isoformat(),
                    ),
                )
        return account

    def get_account_command(self, client_request_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT account_id, client_request_id, payload_fingerprint, accepted_at
                FROM account_commands
                WHERE client_request_id = ?
                """,
                (client_request_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "account_id": row["account_id"],
            "client_request_id": row["client_request_id"],
            "payload_fingerprint": row["payload_fingerprint"],
            "accepted_at": row["accepted_at"],
        }

    def list_accounts(self) -> list[AzureAccount]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM accounts ORDER BY created_at").fetchall()
        return [
            AzureAccount(
                id=row["id"],
                display_name=row["display_name"],
                region=row["region"],
                credential_id=row["credential_id"],
                credential_version=int(row["credential_version"] or 1),
                enabled=bool(row["enabled"]),
                initial_billable_characters=int(row["initial_billable_characters"] or 0),
                quota_characters=int(row["quota_characters"] or 2_000_000),
                reset_cycle=row["reset_cycle"] or "none",
                note=row["note"] or "",
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]

    def get_account(self, account_id: str) -> AzureAccount:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
        if row is None:
            raise KeyError(account_id)
        return AzureAccount(
            id=row["id"],
            display_name=row["display_name"],
            region=row["region"],
            credential_id=row["credential_id"],
            credential_version=int(row["credential_version"] or 1),
            enabled=bool(row["enabled"]),
            initial_billable_characters=int(row["initial_billable_characters"] or 0),
            quota_characters=int(row["quota_characters"] or 2_000_000),
            reset_cycle=row["reset_cycle"] or "none",
            note=row["note"] or "",
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def get_account_snapshot_for_job(self, job_id: str) -> AccountSnapshot:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM account_snapshots WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is not None:
            return self._account_snapshot_from_row(row)
        job = self.get_job(job_id)
        account = self.get_account(job.account_id)
        snapshot = AccountSnapshot(
            id=job.account_snapshot_id or f"account_snapshot_{job.id}",
            job_id=job.id,
            account_id=account.id,
            display_name=account.display_name,
            region=account.region,
            credential_id=account.credential_id,
            credential_version=account.credential_version,
            created_at=job.created_at,
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT OR IGNORE INTO account_snapshots (
                    id, job_id, account_id, display_name, region,
                    credential_id, credential_version, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot.id,
                    snapshot.job_id,
                    snapshot.account_id,
                    snapshot.display_name,
                    snapshot.region,
                    snapshot.credential_id,
                    snapshot.credential_version,
                    snapshot.created_at.isoformat(),
                ),
            )
            connection.execute(
                "UPDATE jobs SET account_snapshot_id = ? WHERE id = ?",
                (snapshot.id, job.id),
            )
        return snapshot

    @staticmethod
    def _account_snapshot_from_row(row: sqlite3.Row) -> AccountSnapshot:
        return AccountSnapshot(
            id=row["id"],
            job_id=row["job_id"],
            account_id=row["account_id"],
            display_name=row["display_name"],
            region=row["region"],
            credential_id=row["credential_id"],
            credential_version=int(row["credential_version"] or 1),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def update_account(
        self,
        account_id: str,
        *,
        display_name: str | None = None,
        region: str | None = None,
        credential_id: str | None = None,
        credential_version: int | None = None,
        enabled: bool | None = None,
        initial_billable_characters: int | None = None,
        quota_characters: int | None = None,
        reset_cycle: str | None = None,
        note: str | None = None,
    ) -> AzureAccount:
        current = self.get_account(account_id)
        next_display_name = display_name if display_name is not None else current.display_name
        next_region = region if region is not None else current.region
        next_credential_id = (
            credential_id if credential_id is not None else current.credential_id
        )
        next_credential_version = (
            max(1, int(credential_version))
            if credential_version is not None
            else current.credential_version
        )
        next_enabled = enabled if enabled is not None else current.enabled
        next_initial = (
            max(0, int(initial_billable_characters))
            if initial_billable_characters is not None
            else current.initial_billable_characters
        )
        next_quota = (
            max(1, int(quota_characters))
            if quota_characters is not None
            else current.quota_characters
        )
        next_reset_cycle = reset_cycle if reset_cycle is not None else current.reset_cycle
        next_note = note if note is not None else current.note
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE accounts SET display_name = ?, region = ?, credential_id = ?,
                    credential_version = ?, enabled = ?,
                    initial_billable_characters = ?, quota_characters = ?,
                    reset_cycle = ?, note = ?
                WHERE id = ?
                """,
                (
                    next_display_name,
                    next_region,
                    next_credential_id,
                    next_credential_version,
                    int(next_enabled),
                    next_initial,
                    next_quota,
                    next_reset_cycle,
                    next_note,
                    account_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(account_id)
        return self.get_account(account_id)

    def delete_account(self, account_id: str) -> None:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            if cursor.rowcount != 1:
                raise KeyError(account_id)

    def credential_snapshot_reference_count(self, credential_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS reference_count
                FROM account_snapshots
                WHERE credential_id = ?
                """,
                (credential_id,),
            ).fetchone()
        return int(row["reference_count"] or 0)

    def record_usage_event(
        self,
        *,
        account_id: str,
        job_id: str,
        scope: str,
        characters: int | None = None,
        text: str | None = None,
        text_characters: int | None = None,
        azure_billable_chars: int | None = None,
        submitted_billable_characters: int | None = None,
        provider_reported_chars: int | None = None,
        mode: TtsMode | str,
        region: str,
        voice_name: str,
        charge_basis: str = "success",
        request_id: str | None = None,
        logical_operation_id: str | None = None,
        physical_attempt_id: str | None = None,
        account_snapshot_id: str | None = None,
        quota_period: str | None = None,
        adjustment_characters: int = 0,
    ) -> bool:
        if text is not None:
            text_characters = len(text)
            azure_billable_chars = estimate_billable_characters(text)
        if text_characters is None:
            text_characters = characters or 0
        if azure_billable_chars is None:
            azure_billable_chars = characters if characters is not None else text_characters
        if characters is None:
            characters = azure_billable_chars
        if submitted_billable_characters is None:
            submitted_billable_characters = (
                azure_billable_chars if charge_basis != "adjustment" else 0
            )
        if azure_billable_chars <= 0:
            return False
        now = datetime.now(UTC)
        mode_value = mode.value if isinstance(mode, TtsMode) else str(mode)
        logical_operation_id = logical_operation_id or f"{job_id}:{scope}"
        physical_attempt_id = physical_attempt_id or (
            f"request:{request_id}" if request_id else f"logical:{logical_operation_id}"
        )
        if account_snapshot_id is None:
            try:
                account_snapshot_id = self.get_job(job_id).account_snapshot_id
            except KeyError:
                account_snapshot_id = None
        quota_period = quota_period or self._quota_period(account_id, now)
        event = UsageEvent(
            id=f"usage_attempt_{physical_attempt_id}",
            account_id=account_id,
            job_id=job_id,
            scope=scope,
            characters=azure_billable_chars,
            text_characters=text_characters,
            azure_billable_chars=azure_billable_chars,
            mode=mode_value,
            region=region,
            voice_name=voice_name,
            provider_reported_chars=provider_reported_chars,
            submitted_billable_characters=max(0, int(submitted_billable_characters)),
            charge_basis=charge_basis,
            request_id=request_id,
            logical_operation_id=logical_operation_id,
            physical_attempt_id=physical_attempt_id,
            account_snapshot_id=account_snapshot_id,
            quota_period=quota_period,
            adjustment_characters=int(adjustment_characters),
            created_at=now,
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO usage_attempts (
                    id, account_id, account_snapshot_id, job_id,
                    logical_operation_id, physical_attempt_id, scope,
                    characters, text_characters, azure_billable_chars,
                    submitted_billable_characters, provider_reported_chars,
                    adjustment_characters,
                mode, region, voice_name, charge_basis, quota_period,
                note, request_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.account_id,
                    event.account_snapshot_id,
                    event.job_id,
                    event.logical_operation_id,
                    event.physical_attempt_id,
                    event.scope,
                    event.characters,
                    event.text_characters,
                    event.azure_billable_chars,
                    event.submitted_billable_characters,
                    event.provider_reported_chars,
                    event.adjustment_characters,
                    event.mode,
                    event.region,
                    event.voice_name,
                    event.charge_basis,
                    event.quota_period,
                    event.note,
                    event.request_id,
                    event.created_at.isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def _quota_period(self, account_id: str, at: datetime) -> str:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT current_period_id
                FROM account_quota_state
                WHERE account_id = ?
                """,
                (account_id,),
            ).fetchone()
        if row is not None:
            return str(row["current_period_id"])
        try:
            reset_cycle = self.get_account(account_id).reset_cycle.lower()
        except KeyError:
            return "lifetime"
        if reset_cycle == "monthly":
            return at.strftime("%Y-%m")
        if reset_cycle in {"yearly", "annual"}:
            return at.strftime("%Y")
        return "lifetime"

    def record_usage_adjustment(
        self,
        *,
        account_id: str,
        characters: int,
        note: str = "",
    ) -> UsageEvent:
        if int(characters) == 0:
            raise ValueError("usage adjustment cannot be zero")
        account = self.get_account(account_id)
        now = datetime.now(UTC)
        period = self._quota_period(account_id, now)
        adjustment_id = f"usage_adjustment_{uuid4().hex}"
        event = UsageEvent(
            id=adjustment_id,
            account_id=account_id,
            job_id=adjustment_id,
            scope="manual-adjustment",
            characters=0,
            text_characters=0,
            azure_billable_chars=0,
            mode="adjustment",
            region=account.region,
            voice_name="-",
            charge_basis="manual_adjustment",
            logical_operation_id=adjustment_id,
            physical_attempt_id=adjustment_id,
            quota_period=period,
            adjustment_characters=int(characters),
            note=note.strip(),
            created_at=now,
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO usage_attempts (
                    id, account_id, account_snapshot_id, job_id,
                    logical_operation_id, physical_attempt_id, scope,
                    characters, text_characters, azure_billable_chars,
                    provider_reported_chars, adjustment_characters,
                    mode, region, voice_name, charge_basis, quota_period,
                    note, request_id, created_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, 0, 0, 0, NULL, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    event.id,
                    event.account_id,
                    event.job_id,
                    event.logical_operation_id,
                    event.physical_attempt_id,
                    event.scope,
                    event.adjustment_characters,
                    event.mode,
                    event.region,
                    event.voice_name,
                    event.charge_basis,
                    event.quota_period,
                    event.note,
                    event.created_at.isoformat(),
                ),
            )
        return event

    def start_new_quota_period(
        self,
        account_id: str,
        *,
        opening_balance: int = 0,
        timezone: str = "UTC",
    ) -> QuotaPeriod:
        self.get_account(account_id)
        now = datetime.now(UTC)
        period = QuotaPeriod(
            id=f"quota_period_{uuid4().hex}",
            account_id=account_id,
            starts_at=now,
            timezone=timezone.strip() or "UTC",
            opening_balance=max(0, int(opening_balance)),
            created_at=now,
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT current_period_id FROM account_quota_state WHERE account_id = ?",
                (account_id,),
            ).fetchone()
            if current is not None:
                connection.execute(
                    "UPDATE quota_periods SET closed_at = ? WHERE id = ?",
                    (now.isoformat(), current["current_period_id"]),
                )
            connection.execute(
                """
                INSERT INTO quota_periods (
                    id, account_id, starts_at, ends_at, timezone,
                    opening_balance, closed_at, created_at
                ) VALUES (?, ?, ?, NULL, ?, ?, NULL, ?)
                """,
                (
                    period.id,
                    period.account_id,
                    period.starts_at.isoformat(),
                    period.timezone,
                    period.opening_balance,
                    period.created_at.isoformat(),
                ),
            )
            connection.execute(
                """
                INSERT INTO account_quota_state (account_id, current_period_id)
                VALUES (?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    current_period_id = excluded.current_period_id
                """,
                (account_id, period.id),
            )
        return period

    def get_quota_period(self, period_id: str) -> QuotaPeriod:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM quota_periods WHERE id = ?",
                (period_id,),
            ).fetchone()
        if row is None:
            raise KeyError(period_id)
        return QuotaPeriod(
            id=row["id"],
            account_id=row["account_id"],
            starts_at=datetime.fromisoformat(row["starts_at"]),
            timezone=row["timezone"],
            opening_balance=int(row["opening_balance"] or 0),
            ends_at=(
                datetime.fromisoformat(row["ends_at"]) if row["ends_at"] else None
            ),
            closed_at=(
                datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None
            ),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def account_usage_summary(self, account_id: str) -> AccountUsageSummary:
        try:
            account = self.get_account(account_id)
            initial_billable_characters = max(0, int(account.initial_billable_characters))
            quota_characters = max(1, int(account.quota_characters))
        except KeyError:
            # Older local ledgers and tests can contain usage events before an
            # account row exists. Keep summaries readable instead of failing.
            initial_billable_characters = 0
            quota_characters = 2_000_000
        quota_period = self._quota_period(account_id, datetime.now(UTC))
        try:
            opening_balance = self.get_quota_period(quota_period).opening_balance
        except KeyError:
            opening_balance = initial_billable_characters
        today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT
                    COALESCE(SUM(text_characters), 0) AS total_text_characters,
                    COALESCE(
                        SUM(azure_billable_chars + adjustment_characters),
                        0
                    ) AS total_billable_characters,
                    COALESCE(SUM(provider_reported_chars), 0)
                        AS provider_reported_characters,
                    COALESCE(SUM(submitted_billable_characters), 0)
                        AS submitted_billable_characters,
                    COALESCE(SUM(CASE WHEN mode = 'rest'
                        THEN azure_billable_chars + adjustment_characters ELSE 0 END), 0)
                        AS rest_billable_characters,
                    COALESCE(SUM(CASE WHEN mode = 'batch'
                        THEN azure_billable_chars + adjustment_characters ELSE 0 END), 0)
                        AS batch_billable_characters,
                    COALESCE(
                        SUM(CASE WHEN mode = 'preview'
                            THEN azure_billable_chars + adjustment_characters ELSE 0 END),
                        0
                    )
                        AS preview_billable_characters,
                    COALESCE(
                        SUM(CASE WHEN mode = 'recovery'
                            THEN azure_billable_chars + adjustment_characters ELSE 0 END),
                        0
                    )
                        AS recovery_billable_characters
                FROM usage_attempts
                WHERE account_id = ? AND quota_period = ?
                """,
                (account_id, quota_period),
            ).fetchone()
            today_row = connection.execute(
                """
                SELECT COALESCE(SUM(azure_billable_chars + adjustment_characters), 0)
                    AS today_billable_characters
                FROM usage_attempts
                WHERE account_id = ? AND created_at >= ?
                """,
                (account_id, today_start.isoformat()),
            ).fetchone()
        ledger_billable = int(row["total_billable_characters"] or 0)
        total_billable = max(0, ledger_billable + opening_balance)
        today_billable = int(today_row["today_billable_characters"] or 0)
        return AccountUsageSummary(
            account_id=account_id,
            total_characters=total_billable,
            total_text_characters=int(row["total_text_characters"] or 0),
            total_billable_characters=total_billable,
            submitted_billable_characters=int(
                row["submitted_billable_characters"] or 0
            ),
            provider_reported_characters=int(row["provider_reported_characters"] or 0),
            rest_billable_characters=int(row["rest_billable_characters"] or 0),
            batch_billable_characters=int(row["batch_billable_characters"] or 0),
            preview_billable_characters=int(row["preview_billable_characters"] or 0),
            recovery_billable_characters=int(row["recovery_billable_characters"] or 0),
            today_billable_characters=max(0, today_billable),
            daily_quota_characters=1_000_000,
            daily_warning_threshold=800_000,
            daily_critical_threshold=1_000_000,
            quota_characters=quota_characters,
            warning_threshold=round(quota_characters * 0.8),
            critical_threshold=round(quota_characters * 0.95),
            quota_period=quota_period,
        )

    def update_usage_provider_reported_chars(
        self,
        *,
        job_id: str,
        scope: str,
        provider_reported_chars: int,
        logical_operation_id: str | None = None,
    ) -> bool:
        if provider_reported_chars <= 0:
            return False
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE usage_attempts
                SET provider_reported_chars = ?, charge_basis = ?
                WHERE logical_operation_id = ?
                """,
                (
                    int(provider_reported_chars),
                    "provider_reported",
                    logical_operation_id or f"{job_id}:{scope}",
                ),
            )
        return cursor.rowcount > 0

    def list_account_usage_events(
        self,
        account_id: str,
        *,
        job_id: str | None = None,
        limit: int = 20,
    ) -> list[UsageEvent]:
        with self._connect() as connection:
            clauses = ["account_id = ?"]
            params: list[object] = [account_id]
            if job_id is not None:
                clauses.append("job_id = ?")
                params.append(job_id)
            params.append(limit)
            rows = connection.execute(
                f"""
                SELECT * FROM usage_attempts
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._usage_event_from_row(row) for row in rows]

    def account_usage_ledger(
        self,
        account_id: str,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, object]:
        page = max(1, page)
        page_size = min(200, max(1, page_size))
        offset = (page - 1) * page_size
        with self._connect() as connection:
            total_row = connection.execute(
                """
                SELECT COUNT(*) AS total FROM (
                    SELECT job_id FROM usage_attempts WHERE account_id = ? GROUP BY job_id
                )
                """,
                (account_id,),
            ).fetchone()
            rows = connection.execute(
                """
                SELECT
                    usage_attempts.job_id AS job_id,
                    COALESCE(jobs.display_name,
                        CASE
                            WHEN usage_attempts.job_id LIKE 'preview%' THEN '试听'
                            ELSE usage_attempts.job_id
                        END
                    ) AS job_name,
                    MIN(usage_attempts.mode) AS mode,
                    MAX(usage_attempts.region) AS region,
                    MAX(usage_attempts.voice_name) AS voice_name,
                    COUNT(*) AS event_count,
                    SUM(usage_attempts.text_characters) AS text_characters,
                    SUM(
                        usage_attempts.azure_billable_chars
                        + usage_attempts.adjustment_characters
                    ) AS azure_billable_chars,
                    SUM(usage_attempts.submitted_billable_characters)
                        AS submitted_billable_characters,
                    SUM(COALESCE(usage_attempts.provider_reported_chars, 0))
                        AS provider_reported_chars,
                    MAX(usage_attempts.created_at) AS created_at
                FROM usage_attempts
                LEFT JOIN jobs ON jobs.id = usage_attempts.job_id
                WHERE usage_attempts.account_id = ?
                GROUP BY usage_attempts.job_id
                ORDER BY created_at DESC, usage_attempts.job_id DESC
                LIMIT ? OFFSET ?
                """,
                (account_id, page_size, offset),
            ).fetchall()
        return {
            "page": page,
            "page_size": page_size,
            "total": int(total_row["total"] or 0),
            "items": [
                {
                    "job_id": row["job_id"],
                    "job_name": row["job_name"],
                    "mode": row["mode"],
                    "region": row["region"],
                    "voice_name": row["voice_name"],
                    "event_count": int(row["event_count"] or 0),
                    "text_characters": int(row["text_characters"] or 0),
                    "azure_billable_chars": int(row["azure_billable_chars"] or 0),
                    "submitted_billable_characters": int(
                        row["submitted_billable_characters"] or 0
                    ),
                    "provider_reported_chars": int(row["provider_reported_chars"] or 0),
                    "created_at": row["created_at"],
                }
                for row in rows
            ],
        }

    @staticmethod
    def _usage_event_from_row(row: sqlite3.Row) -> UsageEvent:
        return UsageEvent(
            id=row["id"],
            account_id=row["account_id"],
            job_id=row["job_id"],
            scope=row["scope"],
            characters=int(row["characters"]),
            text_characters=int(row["text_characters"] or row["characters"] or 0),
            azure_billable_chars=int(row["azure_billable_chars"] or row["characters"] or 0),
            mode=row["mode"],
            region=row["region"],
            voice_name=row["voice_name"],
            provider_reported_chars=(
                int(row["provider_reported_chars"])
                if row["provider_reported_chars"] is not None
                else None
            ),
            submitted_billable_characters=int(
                row["submitted_billable_characters"] or 0
            ),
            charge_basis=row["charge_basis"],
            request_id=row["request_id"],
            logical_operation_id=row["logical_operation_id"],
            physical_attempt_id=row["physical_attempt_id"],
            account_snapshot_id=row["account_snapshot_id"],
            quota_period=row["quota_period"],
            adjustment_characters=int(row["adjustment_characters"] or 0),
            note=row["note"] or "",
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def create_job(
        self,
        job: Job,
        *,
        command_scope: str | None = None,
        client_request_id: str | None = None,
        payload_fingerprint: str | None = None,
    ) -> Job:
        try:
            account = self.get_account(job.account_id)
        except KeyError:
            account = None
        if account is not None and job.account_snapshot_id is None:
            job.account_snapshot_id = f"account_snapshot_{job.id}"
        voice_json = json.dumps(
            {
                "short_name": job.voice.short_name,
                "output_format": job.voice.output_format.value,
                "rate": job.voice.rate,
                "pitch_hz": job.voice.pitch_hz,
                "volume": job.voice.volume,
                "style": job.voice.style,
                "style_degree": job.voice.style_degree,
            },
            separators=(",", ":"),
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO jobs (
                    id, display_name, mode, language, account_id, account_snapshot_id,
                    region, voice_json,
                    input_path, output_dir, subtitle_source_path, subtitle_requested,
                    status, total_chunks,
                    completed_chunks,
                    failed_chunks, input_snapshot_path, input_sha256, input_characters,
                    merged_path, srt_path, zip_path, subtitle_source, subtitle_status,
                    subtitle_pipeline_version, subtitle_timing_source, subtitle_quality_json,
                    error_code, error_message,
                    batch_synthesis_id, batch_submitted, batch_result_url,
                    batch_generation_seconds, batch_download_seconds, batch_download_method,
                    desired_state, revision,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    job.id,
                    job.display_name,
                    job.mode.value,
                    job.language,
                    job.account_id,
                    job.account_snapshot_id,
                    job.region,
                    voice_json,
                    str(job.input_path),
                    str(job.output_dir),
                    str(job.subtitle_source_path) if job.subtitle_source_path else None,
                    int(job.subtitle_requested),
                    job.status.value,
                    job.total_chunks,
                    job.completed_chunks,
                    job.failed_chunks,
                    str(job.input_snapshot_path) if job.input_snapshot_path else None,
                    job.input_sha256,
                    job.input_characters,
                    str(job.merged_path) if job.merged_path else None,
                    str(job.srt_path) if job.srt_path else None,
                    str(job.zip_path) if job.zip_path else None,
                    job.subtitle_source,
                    job.subtitle_status.value,
                    job.subtitle_pipeline_version,
                    job.subtitle_timing_source,
                    (
                        json.dumps(job.subtitle_quality, ensure_ascii=False, separators=(",", ":"))
                        if job.subtitle_quality is not None
                        else None
                    ),
                    job.error_code,
                    job.error_message,
                    job.batch_synthesis_id,
                    int(job.batch_submitted),
                    job.batch_result_url,
                    job.batch_generation_seconds,
                    job.batch_download_seconds,
                    job.batch_download_method,
                    job.desired_state.value,
                    job.revision,
                    job.created_at.isoformat(),
                    job.updated_at.isoformat(),
                ),
            )
            if account is not None and job.account_snapshot_id is not None:
                connection.execute(
                    """
                    INSERT OR REPLACE INTO account_snapshots (
                        id, job_id, account_id, display_name, region,
                        credential_id, credential_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.account_snapshot_id,
                        job.id,
                        account.id,
                        account.display_name,
                        account.region,
                        account.credential_id,
                        account.credential_version,
                        job.created_at.isoformat(),
                    ),
                )
            self._upsert_artifacts_for_job(connection, job)
            connection.execute(
                """
                INSERT INTO user_intents (job_id, desired_state, revision, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(job_id) DO NOTHING
                """,
                (
                    job.id,
                    job.desired_state.value,
                    job.revision,
                    job.updated_at.isoformat(),
                ),
            )
            if command_scope and client_request_id and payload_fingerprint:
                connection.execute(
                    """
                    INSERT INTO job_commands (
                        job_id, scope, client_request_id, payload_fingerprint,
                        accepted_at, queue_since, queue_reason, current_stage,
                        local_stage, remote_stage, artifact_stage
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.id,
                        command_scope,
                        client_request_id,
                        payload_fingerprint,
                        job.created_at.isoformat(),
                        job.created_at.isoformat(),
                        "accepted",
                        "accepted",
                        "accepted",
                        "not_started",
                        "pending",
                    ),
                )
        job.persisted_revision = job.revision
        return job

    def get_job_command(
        self,
        scope: str,
        client_request_id: str,
    ) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT job_id, scope, client_request_id, payload_fingerprint,
                       accepted_at, queue_since, queue_reason, waiting_gate,
                       position_hint, current_stage, local_stage, remote_stage,
                       artifact_stage
                FROM job_commands
                WHERE scope = ? AND client_request_id = ?
                """,
                (scope, client_request_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "scope": row["scope"],
            "client_request_id": row["client_request_id"],
            "payload_fingerprint": row["payload_fingerprint"],
            "accepted_at": row["accepted_at"],
            "queue_since": row["queue_since"],
            "queue_reason": row["queue_reason"],
            "waiting_gate": row["waiting_gate"],
            "position_hint": row["position_hint"],
            "current_stage": row["current_stage"],
            "local_stage": row["local_stage"],
            "remote_stage": row["remote_stage"],
            "artifact_stage": row["artifact_stage"],
        }

    def get_job_command_for_job(self, job_id: str) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT job_id, scope, client_request_id, payload_fingerprint,
                       accepted_at, queue_since, queue_reason, waiting_gate,
                       position_hint, current_stage, local_stage, remote_stage,
                       artifact_stage
                FROM job_commands
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "scope": row["scope"],
            "client_request_id": row["client_request_id"],
            "payload_fingerprint": row["payload_fingerprint"],
            "accepted_at": row["accepted_at"],
            "queue_since": row["queue_since"],
            "queue_reason": row["queue_reason"],
            "waiting_gate": row["waiting_gate"],
            "position_hint": row["position_hint"],
            "current_stage": row["current_stage"],
            "local_stage": row["local_stage"],
            "remote_stage": row["remote_stage"],
            "artifact_stage": row["artifact_stage"],
        }

    def list_job_commands(
        self,
        job_ids: Iterable[str] | None = None,
    ) -> dict[str, dict[str, object]]:
        query = """
            SELECT job_id, scope, client_request_id, payload_fingerprint,
                   accepted_at, queue_since, queue_reason, waiting_gate,
                   position_hint, current_stage, local_stage, remote_stage,
                   artifact_stage
            FROM job_commands
        """
        values: list[object] = []
        normalized_ids = list(job_ids or [])
        if normalized_ids:
            placeholders = ", ".join("?" for _ in normalized_ids)
            query += f" WHERE job_id IN ({placeholders})"
            values.extend(normalized_ids)
        with self._connect() as connection:
            rows = connection.execute(query, tuple(values)).fetchall()
        return {
            str(row["job_id"]): {
                "job_id": row["job_id"],
                "scope": row["scope"],
                "client_request_id": row["client_request_id"],
                "payload_fingerprint": row["payload_fingerprint"],
                "accepted_at": row["accepted_at"],
                "queue_since": row["queue_since"],
                "queue_reason": row["queue_reason"],
                "waiting_gate": row["waiting_gate"],
                "position_hint": row["position_hint"],
                "current_stage": row["current_stage"],
                "local_stage": row["local_stage"],
                "remote_stage": row["remote_stage"],
                "artifact_stage": row["artifact_stage"],
            }
            for row in rows
        }

    def update_job_command_state(
        self,
        job_id: str,
        *,
        queue_since: str | None = None,
        queue_reason: str | None = None,
        waiting_gate: str | None = None,
        position_hint: int | None = None,
        current_stage: str | None = None,
        local_stage: str | None = None,
        remote_stage: str | None = None,
        artifact_stage: str | None = None,
    ) -> None:
        command_state = {
            "queue_since": queue_since,
            "queue_reason": queue_reason,
            "waiting_gate": waiting_gate,
            "position_hint": position_hint,
            "current_stage": current_stage,
            "local_stage": local_stage,
            "remote_stage": remote_stage,
            "artifact_stage": artifact_stage,
        }
        with self._write_lock, self._connect() as connection:
            self._update_job_command_state_in_connection(
                connection,
                job_id,
                command_state,
            )

    @staticmethod
    def _update_job_command_state_in_connection(
        connection: sqlite3.Connection,
        job_id: str,
        command_state: Mapping[str, object | None],
    ) -> None:
        allowed = {
            "queue_since",
            "queue_reason",
            "waiting_gate",
            "position_hint",
            "current_stage",
            "local_stage",
            "remote_stage",
            "artifact_stage",
        }
        unknown = set(command_state) - allowed
        if unknown:
            raise ValueError(
                "unsupported job command state fields: " + ", ".join(sorted(unknown))
            )
        assignments: list[str] = []
        values: list[object] = []
        for column, value in command_state.items():
            if value is not None:
                assignments.append(f"{column} = ?")
                values.append(value)
        if not assignments:
            return
        values.append(job_id)
        connection.execute(
            f"UPDATE job_commands SET {', '.join(assignments)} WHERE job_id = ?",
            tuple(values),
        )

    def record_batch_remote_operation(
        self,
        *,
        job_id: str,
        synthesis_id: str,
        payload_fingerprint: str,
        state: str,
        attempt: int = 1,
        submitted_at: str | None = None,
        terminal_at: str | None = None,
        provider_code: str | None = None,
        provider_message: str | None = None,
        request_id: str | None = None,
        response_excerpt: str | None = None,
        sequence_map: list[int] | None = None,
        result_etag: str | None = None,
        result_content_length: int | None = None,
        result_sha256: str | None = None,
        verified_members: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        now = datetime.now(UTC).isoformat()
        operation_id = f"batch_remote_{job_id}_{synthesis_id}"
        with self._write_lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO batch_remote_operations (
                    id, job_id, synthesis_id, payload_fingerprint, state,
                    attempt, created_at, updated_at, submitted_at, terminal_at,
                    provider_code, provider_message, request_id, response_excerpt,
                    sequence_map_json, result_etag, result_content_length,
                    result_sha256, verified_members_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id, synthesis_id) DO UPDATE SET
                    payload_fingerprint = excluded.payload_fingerprint,
                    state = excluded.state,
                    attempt = excluded.attempt,
                    updated_at = excluded.updated_at,
                    submitted_at = COALESCE(
                        excluded.submitted_at, batch_remote_operations.submitted_at
                    ),
                    terminal_at = COALESCE(
                        excluded.terminal_at, batch_remote_operations.terminal_at
                    ),
                    provider_code = COALESCE(
                        excluded.provider_code, batch_remote_operations.provider_code
                    ),
                    provider_message = COALESCE(
                        excluded.provider_message, batch_remote_operations.provider_message
                    ),
                    request_id = COALESCE(
                        excluded.request_id, batch_remote_operations.request_id
                    ),
                    response_excerpt = COALESCE(
                        excluded.response_excerpt, batch_remote_operations.response_excerpt
                    ),
                    sequence_map_json = COALESCE(
                        excluded.sequence_map_json, batch_remote_operations.sequence_map_json
                    ),
                    result_etag = COALESCE(
                        excluded.result_etag, batch_remote_operations.result_etag
                    ),
                    result_content_length = COALESCE(
                        excluded.result_content_length,
                        batch_remote_operations.result_content_length
                    ),
                    result_sha256 = COALESCE(
                        excluded.result_sha256, batch_remote_operations.result_sha256
                    ),
                    verified_members_json = COALESCE(
                        excluded.verified_members_json,
                        batch_remote_operations.verified_members_json
                    )
                """,
                (
                    operation_id,
                    job_id,
                    synthesis_id,
                    payload_fingerprint,
                    state,
                    max(1, int(attempt)),
                    now,
                    now,
                    submitted_at,
                    terminal_at,
                    provider_code,
                    (provider_message or "")[:500] or None,
                    (request_id or "")[:160] or None,
                    (response_excerpt or "")[:600] or None,
                    (
                        json.dumps([int(value) for value in sequence_map], separators=(",", ":"))
                        if sequence_map is not None
                        else None
                    ),
                    (result_etag or "")[:500] or None,
                    (
                        max(0, int(result_content_length))
                        if result_content_length is not None
                        else None
                    ),
                    (result_sha256 or "")[:64] or None,
                    (
                        json.dumps(verified_members, ensure_ascii=False, separators=(",", ":"))
                        if verified_members is not None
                        else None
                    ),
                ),
            )
            row = connection.execute(
                "SELECT * FROM batch_remote_operations WHERE job_id = ? AND synthesis_id = ?",
                (job_id, synthesis_id),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO batch_remote_operation_attempts (
                    id, operation_id, job_id, synthesis_id, attempt, state,
                    started_at, finished_at, provider_code, provider_message,
                    request_id, response_excerpt, retry_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"batch_attempt_{uuid4().hex}",
                    operation_id,
                    job_id,
                    synthesis_id,
                    max(1, int(attempt)),
                    state,
                    now,
                    terminal_at,
                    provider_code,
                    (provider_message or "")[:500] or None,
                    (request_id or "")[:160] or None,
                    (response_excerpt or "")[:600] or None,
                    (
                        (provider_message or "")[:300] or None
                        if state in {
                            "submit_unconfirmed",
                            "reconcile_unconfirmed",
                            "poll_unconfirmed",
                            "polling_timeout",
                        }
                        else None
                    ),
                ),
            )
        assert row is not None
        return dict(row)

    def list_batch_remote_operation_attempts(
        self,
        job_id: str,
        *,
        synthesis_id: str | None = None,
    ) -> list[dict[str, object]]:
        query = "SELECT * FROM batch_remote_operation_attempts WHERE job_id = ?"
        values: list[object] = [job_id]
        if synthesis_id is not None:
            query += " AND synthesis_id = ?"
            values.append(synthesis_id)
        query += " ORDER BY started_at ASC, rowid ASC"
        with self._connect() as connection:
            rows = connection.execute(query, tuple(values)).fetchall()
        return [dict(row) for row in rows]

    def record_subtitle_recovery_plan(
        self,
        *,
        job_id: str,
        fingerprint: str,
        failure_class: str,
        changed_dimensions: list[str] | tuple[str, ...],
        plan: dict[str, object],
        status: str,
    ) -> dict[str, object]:
        now = datetime.now(UTC).isoformat()
        plan_id = f"subtitle_plan_{uuid4().hex}"
        with self._write_lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO subtitle_recovery_plans (
                    id, job_id, fingerprint, failure_class,
                    changed_dimensions_json, plan_json, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id, fingerprint) DO UPDATE SET
                    failure_class = excluded.failure_class,
                    changed_dimensions_json = excluded.changed_dimensions_json,
                    plan_json = excluded.plan_json,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    plan_id,
                    job_id,
                    fingerprint,
                    failure_class,
                    json.dumps(list(changed_dimensions), ensure_ascii=False),
                    json.dumps(plan, ensure_ascii=False, sort_keys=True),
                    status,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM subtitle_recovery_plans
                WHERE job_id = ? AND fingerprint = ?
                """,
                (job_id, fingerprint),
            ).fetchone()
        assert row is not None
        return self._decode_subtitle_plan(row)

    def get_subtitle_recovery_plan(
        self,
        job_id: str,
        fingerprint: str,
    ) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM subtitle_recovery_plans
                WHERE job_id = ? AND fingerprint = ?
                """,
                (job_id, fingerprint),
            ).fetchone()
        return self._decode_subtitle_plan(row) if row is not None else None

    @staticmethod
    def _decode_subtitle_plan(row: sqlite3.Row) -> dict[str, object]:
        payload = dict(row)
        payload["changed_dimensions"] = json.loads(
            str(payload.pop("changed_dimensions_json") or "[]")
        )
        payload["plan"] = json.loads(str(payload.pop("plan_json") or "{}"))
        return payload

    def begin_subtitle_attempt(
        self,
        *,
        job_id: str,
        source_hash: str,
        audio_hash: str,
        pipeline_version: str,
        provider: str,
        timing_hash: str | None,
        target_scope: str,
        mapping_strategy: str,
        layout_strategy: str,
        plan_fingerprint: str | None,
    ) -> dict[str, object]:
        now = datetime.now(UTC).isoformat()
        attempt_id = f"subtitle_attempt_{uuid4().hex}"
        with self._write_lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO subtitle_attempts (
                    id, job_id, source_hash, audio_hash, pipeline_version,
                    provider, timing_hash, target_scope, mapping_strategy,
                    layout_strategy, plan_fingerprint, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    job_id,
                    source_hash,
                    audio_hash,
                    pipeline_version,
                    provider,
                    timing_hash,
                    target_scope,
                    mapping_strategy,
                    layout_strategy,
                    plan_fingerprint,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM subtitle_attempts WHERE id = ?",
                (attempt_id,),
            ).fetchone()
        assert row is not None
        return dict(row)

    def finish_subtitle_attempt(
        self,
        attempt_id: str,
        *,
        outcome: str,
        failure_class: str | None = None,
        error_code: str | None = None,
        evidence: dict[str, object] | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT job_id, plan_fingerprint FROM subtitle_attempts WHERE id = ?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise KeyError(attempt_id)
            connection.execute(
                """
                UPDATE subtitle_attempts
                SET finished_at = ?, outcome = ?
                WHERE id = ?
                """,
                (now, outcome, attempt_id),
            )
            if failure_class:
                connection.execute(
                    """
                    INSERT INTO subtitle_failures (
                        id, attempt_id, job_id, failure_class,
                        error_code, evidence_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"subtitle_failure_{uuid4().hex}",
                        attempt_id,
                        row["job_id"],
                        failure_class,
                        error_code,
                        json.dumps(evidence or {}, ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
            if row["plan_fingerprint"]:
                connection.execute(
                    """
                    UPDATE subtitle_recovery_plans
                    SET status = ?, outcome = ?, updated_at = ?
                    WHERE job_id = ? AND fingerprint = ?
                    """,
                    (outcome, outcome, now, row["job_id"], row["plan_fingerprint"]),
                )

    def list_subtitle_attempts(self, job_id: str) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM subtitle_attempts
                WHERE job_id = ? ORDER BY started_at ASC, rowid ASC
                """,
                (job_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_subtitle_failures(self, job_id: str) -> list[dict[str, object]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM subtitle_failures
                WHERE job_id = ? ORDER BY created_at ASC, rowid ASC
                """,
                (job_id,),
            ).fetchall()
        decoded: list[dict[str, object]] = []
        for row in rows:
            payload = dict(row)
            payload["evidence"] = json.loads(str(payload.pop("evidence_json") or "{}"))
            decoded.append(payload)
        return decoded

    def create_artifact_publication(
        self,
        *,
        publication_id: str,
        job_id: str,
        artifact_kind: str,
        prepared_path: Path,
        destination_path: Path,
        state: str,
        byte_size: int,
        sha256: str,
    ) -> dict[str, object]:
        now = datetime.now(UTC).isoformat()
        with self._write_lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO artifact_publications (
                    id, job_id, artifact_kind, prepared_path,
                    destination_path, state, byte_size, sha256,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    publication_id,
                    job_id,
                    artifact_kind,
                    str(prepared_path),
                    str(destination_path),
                    state,
                    int(byte_size),
                    sha256,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM artifact_publications WHERE id = ?",
                (publication_id,),
            ).fetchone()
        assert row is not None
        return dict(row)

    def create_maintenance_task(
        self,
        *,
        task_id: str,
        kind: str,
        client_request_id: str | None = None,
        request: dict[str, object] | None = None,
    ) -> dict[str, object]:
        now = datetime.now(UTC).isoformat()
        with self._write_lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO maintenance_tasks (
                    id, kind, client_request_id, status, request_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'queued', ?, ?, ?)
                """,
                (
                    task_id,
                    kind,
                    (client_request_id or "")[:128] or None,
                    json.dumps(request or {}, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM maintenance_tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        assert row is not None
        return self._maintenance_task_from_row(row)

    def update_maintenance_task(
        self,
        task_id: str,
        *,
        status: str,
        result: dict[str, object] | None = None,
        error: str | None = None,
    ) -> dict[str, object]:
        now = datetime.now(UTC).isoformat()
        started_at = now if status == "running" else None
        finished_at = now if status in {"completed", "failed", "interrupted", "cancelled"} else None
        with self._write_lock, self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE maintenance_tasks
                SET status = ?,
                    result_json = COALESCE(?, result_json),
                    error = ?,
                    updated_at = ?,
                    started_at = COALESCE(started_at, ?),
                    finished_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    (
                        json.dumps(result, ensure_ascii=False, sort_keys=True)
                        if result is not None
                        else None
                    ),
                    (error or "")[:500] or None,
                    now,
                    started_at,
                    finished_at,
                    task_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(task_id)
            row = connection.execute(
                "SELECT * FROM maintenance_tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        assert row is not None
        return self._maintenance_task_from_row(row)

    def get_maintenance_task(self, task_id: str) -> dict[str, object]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise KeyError(task_id)
        return self._maintenance_task_from_row(row)

    def get_maintenance_task_by_request(
        self,
        kind: str,
        client_request_id: str,
    ) -> dict[str, object] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM maintenance_tasks
                WHERE kind = ? AND client_request_id = ?
                """,
                (kind, client_request_id),
            ).fetchone()
        return self._maintenance_task_from_row(row) if row is not None else None

    def list_maintenance_tasks(
        self,
        *,
        statuses: tuple[str, ...] = (),
        limit: int = 100,
    ) -> list[dict[str, object]]:
        where = ""
        values: list[object] = []
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            where = f"WHERE status IN ({placeholders})"
            values.extend(statuses)
        values.append(max(1, min(int(limit), 1_000)))
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM maintenance_tasks
                {where}
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                tuple(values),
            ).fetchall()
        return [self._maintenance_task_from_row(row) for row in rows]

    def interrupt_active_maintenance_tasks(self) -> int:
        now = datetime.now(UTC).isoformat()
        with self._write_lock, self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE maintenance_tasks
                SET status = 'interrupted',
                    error = 'sidecar restarted before maintenance completed',
                    updated_at = ?, finished_at = ?
                WHERE status IN ('queued', 'running')
                """,
                (now, now),
            )
        return int(cursor.rowcount)

    @staticmethod
    def _maintenance_task_from_row(row: sqlite3.Row) -> dict[str, object]:
        payload = dict(row)
        payload["request"] = json.loads(str(payload.pop("request_json") or "{}"))
        raw_result = payload.pop("result_json")
        payload["result"] = json.loads(str(raw_result)) if raw_result else None
        return payload

    def update_artifact_publication(
        self,
        publication_id: str,
        *,
        state: str,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        with self._write_lock, self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE artifact_publications
                SET state = ?, error_code = ?, error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    state,
                    error_code,
                    # Artifact diagnostics are structured JSON. Truncating the
                    # serialized value produces invalid JSON and discards the
                    # locking-process evidence needed for recovery.
                    error_message or None,
                    datetime.now(UTC).isoformat(),
                    publication_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(publication_id)

    def get_artifact_publication(self, publication_id: str) -> dict[str, object]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM artifact_publications WHERE id = ?",
                (publication_id,),
            ).fetchone()
        if row is None:
            raise KeyError(publication_id)
        return dict(row)

    def retarget_artifact_publication(
        self,
        publication_id: str,
        *,
        prepared_path: Path,
        destination_path: Path,
    ) -> None:
        with self._write_lock, self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE artifact_publications
                SET prepared_path = ?, destination_path = ?, state = 'prepared',
                    error_code = NULL, error_message = NULL, updated_at = ?
                WHERE id = ?
                """,
                (
                    str(prepared_path),
                    str(destination_path),
                    datetime.now(UTC).isoformat(),
                    publication_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(publication_id)

    def list_artifact_publications(
        self,
        job_id: str | None,
    ) -> list[dict[str, object]]:
        predicate = "job_id IS NULL" if job_id is None else "job_id = ?"
        values: tuple[object, ...] = () if job_id is None else (job_id,)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM artifact_publications
                WHERE {predicate} ORDER BY created_at ASC, rowid ASC
                """,
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_recoverable_artifact_publications(
        self,
        *,
        job_id: str | None = None,
        limit: int = 200,
        after: tuple[str, str] | None = None,
    ) -> list[dict[str, object]]:
        """Return bounded publication work that can be resumed after restart."""

        bounded_limit = max(1, min(int(limit), 1_000))
        where = "state IN ('prepared', 'destination_locked')"
        values: list[object] = []
        if job_id is not None:
            where += " AND job_id = ?"
            values.append(job_id)
        if after is not None:
            where += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            values.extend((after[0], after[0], after[1]))
        values.append(bounded_limit)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM artifact_publications
                WHERE {where}
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def get_batch_remote_operation(
        self,
        job_id: str,
        synthesis_id: str | None = None,
    ) -> dict[str, object] | None:
        query = "SELECT * FROM batch_remote_operations WHERE job_id = ?"
        values: list[object] = [job_id]
        if synthesis_id is not None:
            query += " AND synthesis_id = ?"
            values.append(synthesis_id)
        query += " ORDER BY updated_at DESC LIMIT 1"
        with self._connect() as connection:
            row = connection.execute(query, tuple(values)).fetchone()
        return dict(row) if row is not None else None

    def add_chunks(self, job_id: str, chunks: Iterable[Chunk]) -> None:
        rows = [
            (
                chunk.job_id,
                chunk.sequence,
                chunk.chunk_id,
                chunk.text,
                chunk.text_sha256,
                chunk.ssml_sha256,
                chunk.status.value,
                chunk.attempt,
                str(chunk.output_path) if chunk.output_path else None,
                chunk.byte_size,
                chunk.duration_ms,
                chunk.audio_sha256,
                chunk.request_id,
                chunk.request_started_at.isoformat() if chunk.request_started_at else None,
                chunk.first_byte_at.isoformat() if chunk.first_byte_at else None,
                chunk.last_byte_at.isoformat() if chunk.last_byte_at else None,
                chunk.received_bytes,
                chunk.error_code,
                chunk.error_message,
            )
            for chunk in chunks
        ]
        if any(row[0] != job_id for row in rows):
            raise ValueError("all chunks must belong to the target job")
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.executemany(
                """
                INSERT INTO chunks (
                    job_id, sequence, chunk_id, text, text_sha256, ssml_sha256,
                    status, attempt, output_path, byte_size, duration_ms, audio_sha256,
                    request_id, request_started_at, first_byte_at, last_byte_at, received_bytes,
                    error_code, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def get_job(self, job_id: str) -> Job:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._job_from_row(row)

    def get_audio_artifact(self, job_id: str) -> AudioArtifact:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM audio_artifacts WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is not None:
            return self._audio_artifact_from_row(row)
        job = self.get_job(job_id)
        return AudioArtifact(
            job_id=job.id,
            status=self._audio_artifact_status_from_job(job),
            merged_path=job.merged_path,
            total_chunks=job.total_chunks,
            completed_chunks=job.completed_chunks,
            failed_chunks=job.failed_chunks,
            updated_at=job.updated_at,
        )

    def save_audio_artifact(
        self,
        artifact: AudioArtifact,
        *,
        expected_revision: int | None = None,
    ) -> None:
        predicate = " AND revision = ?" if expected_revision is not None else ""
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"""
                UPDATE audio_artifacts SET
                    status = ?, merged_path = ?, total_chunks = ?,
                    completed_chunks = ?, failed_chunks = ?, duration_ms = ?,
                    revision = ?, updated_at = ?
                WHERE job_id = ?{predicate}
                """,
                (
                    artifact.status.value,
                    str(artifact.merged_path) if artifact.merged_path else None,
                    artifact.total_chunks,
                    artifact.completed_chunks,
                    artifact.failed_chunks,
                    artifact.duration_ms,
                    artifact.revision,
                    artifact.updated_at.isoformat(),
                    artifact.job_id,
                    *((expected_revision,) if expected_revision is not None else ()),
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError(
                    f"audio artifact {artifact.job_id} revision changed"
                )

    def get_subtitle_artifact(self, job_id: str) -> SubtitleArtifact:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM subtitle_artifacts WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is not None:
            return self._subtitle_artifact_from_row(row)
        job = self.get_job(job_id)
        quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
        return SubtitleArtifact(
            job_id=job.id,
            status=self._subtitle_artifact_status_from_job(job),
            source=job.subtitle_source,
            timing_source=job.subtitle_timing_source,
            srt_path=job.srt_path,
            pipeline_version=job.subtitle_pipeline_version,
            cache_hit=bool(quality.get("cache_hit")),
            quality=job.subtitle_quality,
            updated_at=job.updated_at,
        )

    def save_subtitle_artifact(
        self,
        artifact: SubtitleArtifact,
        *,
        expected_revision: int | None = None,
    ) -> None:
        predicate = " AND revision = ?" if expected_revision is not None else ""
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"""
                UPDATE subtitle_artifacts SET
                    status = ?, source = ?, timing_source = ?, srt_path = ?,
                    pipeline_version = ?, cache_hit = ?, quality_json = ?,
                    revision = ?, updated_at = ?
                WHERE job_id = ?{predicate}
                """,
                (
                    artifact.status.value,
                    artifact.source,
                    artifact.timing_source,
                    str(artifact.srt_path) if artifact.srt_path else None,
                    artifact.pipeline_version,
                    int(artifact.cache_hit),
                    (
                        json.dumps(
                            artifact.quality,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        if artifact.quality is not None
                        else None
                    ),
                    artifact.revision,
                    artifact.updated_at.isoformat(),
                    artifact.job_id,
                    *((expected_revision,) if expected_revision is not None else ()),
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError(
                    f"subtitle artifact {artifact.job_id} revision changed"
                )

    def get_user_intent(self, job_id: str) -> UserIntent:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM user_intents WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            job = self.get_job(job_id)
            return UserIntent(
                job_id=job.id,
                desired_state=job.desired_state,
                revision=job.revision,
                updated_at=job.updated_at,
            )
        return UserIntent(
            job_id=row["job_id"],
            desired_state=JobDesiredState(row["desired_state"]),
            revision=int(row["revision"] or 0),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def save_user_intent(
        self,
        intent: UserIntent,
        *,
        expected_revision: int | None = None,
    ) -> None:
        predicate = " AND revision = ?" if expected_revision is not None else ""
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"""
                UPDATE user_intents SET
                    desired_state = ?, revision = ?, updated_at = ?
                WHERE job_id = ?{predicate}
                """,
                (
                    intent.desired_state.value,
                    intent.revision,
                    intent.updated_at.isoformat(),
                    intent.job_id,
                    *((expected_revision,) if expected_revision is not None else ()),
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError(
                    f"user intent {intent.job_id} revision changed"
                )

    def list_jobs(self) -> list[Job]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM jobs ORDER BY created_at").fetchall()
        return [self._job_from_row(row) for row in rows]

    def list_jobs_page(
        self,
        *,
        page: int = 1,
        page_size: int = 80,
        status_filter: str = "all",
        query: str = "",
        active_first: bool = True,
    ) -> dict[str, object]:
        page = max(1, int(page))
        page_size = min(200, max(1, int(page_size)))
        offset = (page - 1) * page_size
        where_clauses: list[str] = []
        params: list[object] = []

        if status_filter == "active":
            where_clauses.append(
                "status IN ('queued','preparing','running','downloading','validating',"
                "'merging','subtitling','packaging','pausing','cancelling','retry_wait')"
            )
        elif status_filter == "completed":
            where_clauses.append("status = 'completed'")
        elif status_filter == "failed":
            where_clauses.append("status IN ('failed','recoverable_failed','interrupted')")
        elif status_filter == "needs_repair":
            where_clauses.append("subtitle_status = 'needs_repair'")

        normalized_query = query.strip()
        if normalized_query:
            like = f"%{normalized_query}%"
            where_clauses.append(
                "("
                "display_name LIKE ? OR id LIKE ? OR language LIKE ? OR mode LIKE ? "
                "OR status LIKE ? OR subtitle_status LIKE ? OR voice_json LIKE ?"
                ")"
            )
            params.extend([like, like, like, like, like, like, like])

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        active_order = (
            "CASE WHEN status IN ('queued','preparing','running','downloading',"
            "'validating','merging','subtitling','packaging','pausing','cancelling',"
            "'retry_wait') THEN 0 ELSE 1 END, "
            if active_first
            else ""
        )

        with self._connect() as connection:
            total_row = connection.execute(
                f"SELECT COUNT(*) AS total FROM jobs {where_sql}",
                params,
            ).fetchone()
            rows = connection.execute(
                f"""
                SELECT *
                FROM jobs
                {where_sql}
                ORDER BY {active_order}created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (*params, page_size, offset),
            ).fetchall()
        return {
            "page": page,
            "page_size": page_size,
            "total": int(total_row["total"] if total_row else 0),
            "items": [self._job_from_row(row) for row in rows],
        }

    def load_job_summary_context(
        self,
        jobs: Iterable[Job],
    ) -> dict[str, dict[str, object]]:
        """Load page-level artifact, attempt, and account projection in one query."""

        normalized_jobs = list(jobs)
        if not normalized_jobs:
            return {}
        jobs_by_id = {job.id: job for job in normalized_jobs}
        placeholders = ", ".join("?" for _ in normalized_jobs)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT
                    jobs.id AS job_id,
                    audio.status AS audio_status,
                    audio.merged_path AS audio_merged_path,
                    audio.total_chunks AS audio_total_chunks,
                    audio.completed_chunks AS audio_completed_chunks,
                    audio.failed_chunks AS audio_failed_chunks,
                    audio.duration_ms AS audio_duration_ms,
                    audio.revision AS audio_revision,
                    audio.updated_at AS audio_updated_at,
                    subtitles.status AS subtitle_status,
                    subtitles.source AS subtitle_source,
                    subtitles.timing_source AS subtitle_timing_source,
                    subtitles.srt_path AS subtitle_srt_path,
                    subtitles.pipeline_version AS subtitle_pipeline_version,
                    subtitles.cache_hit AS subtitle_cache_hit,
                    subtitles.quality_json AS subtitle_quality_json,
                    subtitles.revision AS subtitle_revision,
                    subtitles.updated_at AS subtitle_updated_at,
                    COALESCE(snapshots.credential_id, accounts.credential_id)
                        AS credential_id,
                    (
                        SELECT COALESCE(SUM(chunks.attempt), 0)
                        FROM chunks
                        WHERE chunks.job_id = jobs.id
                    ) AS request_attempts
                FROM jobs
                LEFT JOIN audio_artifacts AS audio ON audio.job_id = jobs.id
                LEFT JOIN subtitle_artifacts AS subtitles ON subtitles.job_id = jobs.id
                LEFT JOIN account_snapshots AS snapshots ON snapshots.job_id = jobs.id
                LEFT JOIN accounts ON accounts.id = jobs.account_id
                WHERE jobs.id IN ({placeholders})
                """,
                tuple(jobs_by_id),
            ).fetchall()

        result: dict[str, dict[str, object]] = {}
        for row in rows:
            job = jobs_by_id[str(row["job_id"])]
            if row["audio_status"] is None:
                audio_artifact = AudioArtifact(
                    job_id=job.id,
                    status=self._audio_artifact_status_from_job(job),
                    merged_path=job.merged_path,
                    total_chunks=job.total_chunks,
                    completed_chunks=job.completed_chunks,
                    failed_chunks=job.failed_chunks,
                    updated_at=job.updated_at,
                )
            else:
                audio_artifact = AudioArtifact(
                    job_id=job.id,
                    status=AudioArtifactStatus(row["audio_status"]),
                    merged_path=(
                        Path(row["audio_merged_path"])
                        if row["audio_merged_path"]
                        else None
                    ),
                    total_chunks=int(row["audio_total_chunks"] or 0),
                    completed_chunks=int(row["audio_completed_chunks"] or 0),
                    failed_chunks=int(row["audio_failed_chunks"] or 0),
                    duration_ms=int(row["audio_duration_ms"] or 0),
                    revision=int(row["audio_revision"] or 0),
                    updated_at=datetime.fromisoformat(row["audio_updated_at"]),
                )

            if row["subtitle_status"] is None:
                quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
                subtitle_artifact = SubtitleArtifact(
                    job_id=job.id,
                    status=self._subtitle_artifact_status_from_job(job),
                    source=job.subtitle_source,
                    timing_source=job.subtitle_timing_source,
                    srt_path=job.srt_path,
                    pipeline_version=job.subtitle_pipeline_version,
                    cache_hit=bool(quality.get("cache_hit")),
                    quality=job.subtitle_quality,
                    updated_at=job.updated_at,
                )
            else:
                subtitle_quality = (
                    json.loads(row["subtitle_quality_json"])
                    if row["subtitle_quality_json"]
                    else None
                )
                subtitle_artifact = SubtitleArtifact(
                    job_id=job.id,
                    status=SubtitleArtifactStatus(row["subtitle_status"]),
                    source=row["subtitle_source"],
                    timing_source=row["subtitle_timing_source"],
                    srt_path=(
                        Path(row["subtitle_srt_path"])
                        if row["subtitle_srt_path"]
                        else None
                    ),
                    pipeline_version=row["subtitle_pipeline_version"],
                    cache_hit=bool(row["subtitle_cache_hit"]),
                    quality=subtitle_quality,
                    revision=int(row["subtitle_revision"] or 0),
                    updated_at=datetime.fromisoformat(row["subtitle_updated_at"]),
                )

            result[job.id] = {
                "audio_artifact": audio_artifact,
                "subtitle_artifact": subtitle_artifact,
                "request_attempts": int(row["request_attempts"] or 0),
                "account_scope": row["credential_id"],
            }
        return result

    def list_recovery_jobs_page(
        self,
        *,
        page_size: int = 100,
        cursor: tuple[str, str] | None = None,
    ) -> dict[str, object]:
        """Return a stable keyset page of jobs that need restart recovery.

        The cursor is based on immutable ``created_at`` and ``id`` fields. Jobs may
        leave the recovery filter while a page is being processed without shifting
        later pages, unlike OFFSET pagination.
        """

        page_size = min(200, max(1, int(page_size)))
        recovery_predicate = """
            (
                status = 'queued'
                OR (
                    status = 'completed'
                    AND merged_path IS NOT NULL
                    AND subtitle_requested = 1
                    AND subtitle_status IN ('pending', 'generating')
                )
            )
        """
        cursor_predicate = ""
        params: list[object] = []
        if cursor is not None:
            created_at, job_id = cursor
            cursor_predicate = """
                AND (created_at < ? OR (created_at = ? AND id < ?))
            """
            params.extend([created_at, created_at, job_id])

        with self._connect() as connection:
            total_row = connection.execute(
                f"SELECT COUNT(*) AS total FROM jobs WHERE {recovery_predicate}"
            ).fetchone()
            rows = connection.execute(
                f"""
                SELECT *
                FROM jobs
                WHERE {recovery_predicate}
                {cursor_predicate}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (*params, page_size),
            ).fetchall()

        items = [self._job_from_row(row) for row in rows]
        next_cursor: tuple[str, str] | None = None
        if rows:
            last = rows[-1]
            next_cursor = (str(last["created_at"]), str(last["id"]))
        return {
            "page_size": page_size,
            "total": int(total_row["total"] if total_row else 0),
            "items": items,
            "next_cursor": next_cursor,
        }

    def delete_job(self, job_id: str) -> None:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            if cursor.rowcount != 1:
                raise KeyError(job_id)

    @staticmethod
    def _audio_artifact_from_row(row: sqlite3.Row) -> AudioArtifact:
        return AudioArtifact(
            job_id=row["job_id"],
            status=AudioArtifactStatus(row["status"]),
            merged_path=Path(row["merged_path"]) if row["merged_path"] else None,
            total_chunks=int(row["total_chunks"] or 0),
            completed_chunks=int(row["completed_chunks"] or 0),
            failed_chunks=int(row["failed_chunks"] or 0),
            duration_ms=int(row["duration_ms"] or 0),
            revision=int(row["revision"] or 0),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _subtitle_artifact_from_row(row: sqlite3.Row) -> SubtitleArtifact:
        quality = json.loads(row["quality_json"]) if row["quality_json"] else None
        return SubtitleArtifact(
            job_id=row["job_id"],
            status=SubtitleArtifactStatus(row["status"]),
            source=row["source"],
            timing_source=row["timing_source"],
            srt_path=Path(row["srt_path"]) if row["srt_path"] else None,
            pipeline_version=row["pipeline_version"],
            cache_hit=bool(row["cache_hit"]),
            quality=quality,
            revision=int(row["revision"] or 0),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _job_from_row(row: sqlite3.Row) -> Job:
        voice = json.loads(row["voice_json"])
        return Job(
            id=row["id"],
            display_name=row["display_name"],
            mode=TtsMode(row["mode"]),
            language=row["language"],
            account_id=row["account_id"],
            account_snapshot_id=row["account_snapshot_id"],
            region=row["region"],
            voice=VoiceSettings(
                short_name=voice["short_name"],
                output_format=OutputFormat(voice["output_format"]),
                rate=voice["rate"],
                pitch_hz=voice["pitch_hz"],
                volume=voice["volume"],
                style=voice["style"],
                style_degree=voice["style_degree"],
            ),
            input_path=Path(row["input_path"]),
            output_dir=Path(row["output_dir"]),
            subtitle_source_path=(
                Path(row["subtitle_source_path"]) if row["subtitle_source_path"] else None
            ),
            subtitle_requested=bool(row["subtitle_requested"]),
            status=JobStatus(row["status"]),
            total_chunks=row["total_chunks"],
            completed_chunks=row["completed_chunks"],
            failed_chunks=row["failed_chunks"],
            input_snapshot_path=(
                Path(row["input_snapshot_path"]) if row["input_snapshot_path"] else None
            ),
            input_sha256=row["input_sha256"],
            input_characters=row["input_characters"],
            merged_path=Path(row["merged_path"]) if row["merged_path"] else None,
            srt_path=Path(row["srt_path"]) if row["srt_path"] else None,
            zip_path=Path(row["zip_path"]) if row["zip_path"] else None,
            subtitle_source=row["subtitle_source"],
            subtitle_status=SubtitleStatus(row["subtitle_status"]),
            subtitle_pipeline_version=row["subtitle_pipeline_version"],
            subtitle_timing_source=row["subtitle_timing_source"],
            subtitle_quality=(
                json.loads(row["subtitle_quality_json"])
                if row["subtitle_quality_json"]
                else None
            ),
            error_code=row["error_code"],
            error_message=row["error_message"],
            batch_synthesis_id=row["batch_synthesis_id"],
            batch_submitted=bool(row["batch_submitted"]),
            batch_result_url=row["batch_result_url"],
            batch_generation_seconds=row["batch_generation_seconds"],
            batch_download_seconds=row["batch_download_seconds"],
            batch_download_method=row["batch_download_method"],
            desired_state=JobDesiredState(row["desired_state"] or "run"),
            revision=int(row["revision"] or 0),
            persisted_revision=int(row["revision"] or 0),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _update_job_in_connection(
        connection: sqlite3.Connection,
        job: Job,
        *,
        expected_revision: int | None = None,
    ) -> None:
        if expected_revision is not None and job.revision <= expected_revision:
            raise ValueError(
                "job revision must advance before a compare-and-swap save"
            )
        revision_predicate = " AND revision = ?" if expected_revision is not None else ""
        cursor = connection.execute(
            f"""
            UPDATE jobs SET
                subtitle_source_path = ?, subtitle_requested = ?,
                status = ?, total_chunks = ?, completed_chunks = ?,
                failed_chunks = ?, input_snapshot_path = ?, input_sha256 = ?,
                input_characters = ?, merged_path = ?, srt_path = ?, zip_path = ?,
                subtitle_source = ?, subtitle_status = ?, subtitle_pipeline_version = ?,
                subtitle_timing_source = ?, subtitle_quality_json = ?,
                error_code = ?, error_message = ?, updated_at = ?
                , batch_synthesis_id = ?, batch_submitted = ?, batch_result_url = ?,
                batch_generation_seconds = ?, batch_download_seconds = ?,
                batch_download_method = ?, desired_state = ?, revision = ?
            WHERE id = ?{revision_predicate}
            """,
            (
                str(job.subtitle_source_path) if job.subtitle_source_path else None,
                int(job.subtitle_requested),
                job.status.value,
                job.total_chunks,
                job.completed_chunks,
                job.failed_chunks,
                str(job.input_snapshot_path) if job.input_snapshot_path else None,
                job.input_sha256,
                job.input_characters,
                str(job.merged_path) if job.merged_path else None,
                str(job.srt_path) if job.srt_path else None,
                str(job.zip_path) if job.zip_path else None,
                job.subtitle_source,
                job.subtitle_status.value,
                job.subtitle_pipeline_version,
                job.subtitle_timing_source,
                (
                    json.dumps(job.subtitle_quality, ensure_ascii=False, separators=(",", ":"))
                    if job.subtitle_quality is not None
                    else None
                ),
                job.error_code,
                job.error_message,
                job.updated_at.isoformat(),
                job.batch_synthesis_id,
                int(job.batch_submitted),
                job.batch_result_url,
                job.batch_generation_seconds,
                job.batch_download_seconds,
                job.batch_download_method,
                job.desired_state.value,
                job.revision,
                job.id,
                *((expected_revision,) if expected_revision is not None else ()),
            ),
        )
        if cursor.rowcount != 1:
            exists = connection.execute(
                "SELECT 1 FROM jobs WHERE id = ?",
                (job.id,),
            ).fetchone()
            if exists is None:
                raise KeyError(job.id)
            raise ConcurrentUpdateError(
                f"job {job.id} revision changed while updating "
                f"(expected {expected_revision})"
            )

    def save_job(
        self,
        job: Job,
        *,
        expected_revision: int | None = None,
        command_state: Mapping[str, object | None] | None = None,
    ) -> None:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous_row = connection.execute(
                "SELECT status, revision FROM jobs WHERE id = ?",
                (job.id,),
            ).fetchone()
            if previous_row is None:
                raise KeyError(job.id)
            previous_status = JobStatus(str(previous_row["status"]))
            if expected_revision is None:
                # Metadata/progress saves are observable too. They must never
                # reuse or roll back a revision already delivered to clients.
                job.revision = max(job.revision, int(previous_row["revision"]) + 1)
                job.updated_at = datetime.now(UTC)
            self._update_job_in_connection(
                connection,
                job,
                expected_revision=expected_revision,
            )
            self._upsert_artifacts_for_job(connection, job)
            self._sync_user_intent_in_connection(connection, job)
            self._sync_job_command_in_connection(
                connection,
                job,
                previous_status=previous_status,
            )
            if command_state:
                self._update_job_command_state_in_connection(
                    connection,
                    job.id,
                    command_state,
                )
        job.persisted_revision = job.revision

    @staticmethod
    def _sync_user_intent_in_connection(
        connection: sqlite3.Connection,
        job: Job,
    ) -> None:
        connection.execute(
            """
            UPDATE user_intents
            SET desired_state = ?, revision = revision + 1, updated_at = ?
            WHERE job_id = ? AND desired_state != ?
            """,
            (
                job.desired_state.value,
                job.updated_at.isoformat(),
                job.id,
                job.desired_state.value,
            ),
        )

    @classmethod
    def _sync_job_command_in_connection(
        cls,
        connection: sqlite3.Connection,
        job: Job,
        *,
        previous_status: JobStatus,
    ) -> None:
        if job.status == previous_status:
            return
        terminal = job.status in {
            JobStatus.COMPLETED,
            JobStatus.CANCELLED,
            JobStatus.FAILED,
            JobStatus.RECOVERABLE_FAILED,
            JobStatus.INTERRUPTED,
        }
        queue_reason = (
            "completed" if job.status == JobStatus.COMPLETED else job.status.value
        )
        artifact_status = cls._audio_artifact_status_from_job(job)
        artifact_stage = (
            "published"
            if artifact_status == AudioArtifactStatus.COMPLETED and job.merged_path is not None
            else "recoverable"
            if artifact_status == AudioArtifactStatus.RECOVERABLE_FAILED
            else "pending"
        )
        connection.execute(
            """
            UPDATE job_commands
            SET queue_reason = ?, waiting_gate = ?, position_hint = ?,
                current_stage = ?, local_stage = ?, remote_stage = ?,
                artifact_stage = ?
            WHERE job_id = ?
            """,
            (
                queue_reason,
                "" if terminal else "worker",
                0 if terminal else None,
                job.status.value,
                job.status.value,
                queue_reason if terminal else "running",
                artifact_stage,
                job.id,
            ),
        )

    def commit_job_aggregate(
        self,
        job: Job,
        *,
        expected_revision: int,
        previous_status: JobStatus,
        command_state: Mapping[str, object | None] | None = None,
    ) -> None:
        """Atomically commit job, projections, intent, and stage transition."""

        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._update_job_in_connection(
                connection,
                job,
                expected_revision=expected_revision,
            )
            self._upsert_artifacts_for_job(connection, job)
            self._sync_user_intent_in_connection(connection, job)
            self._sync_job_command_in_connection(
                connection,
                job,
                previous_status=previous_status,
            )
            if command_state:
                self._update_job_command_state_in_connection(
                    connection,
                    job.id,
                    command_state,
                )
            if job.status != previous_status:
                connection.execute(
                    """
                    INSERT INTO job_stage_attempts (
                        id, job_id, stage, attempt, status, provider, started_at,
                        finished_at, elapsed_ms, safe_details_json, error_code,
                        error_message
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"stage_attempt_{uuid4().hex}",
                        job.id,
                        job.status.value,
                        1,
                        "entered",
                        None,
                        job.updated_at.isoformat(),
                        None,
                        None,
                        json.dumps(
                            {
                                "previous_status": previous_status.value,
                                "revision": job.revision,
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        None,
                        None,
                    ),
                )
        job.persisted_revision = job.revision

    def get_chunk(self, job_id: str, sequence: int) -> Chunk:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM chunks WHERE job_id = ? AND sequence = ?",
                (job_id, sequence),
            ).fetchone()
        if row is None:
            raise KeyError((job_id, sequence))
        return self._chunk_from_row(row)

    def list_chunks(self, job_id: str) -> list[Chunk]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM chunks WHERE job_id = ? ORDER BY sequence",
                (job_id,),
            ).fetchall()
        return [self._chunk_from_row(row) for row in rows]

    def chunk_attempt_sum(self, job_id: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM(attempt), 0) AS attempts FROM chunks WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return int(row["attempts"] or 0)

    @staticmethod
    def _chunk_from_row(row: sqlite3.Row) -> Chunk:
        return Chunk(
            job_id=row["job_id"],
            sequence=row["sequence"],
            chunk_id=row["chunk_id"],
            text=row["text"],
            text_sha256=row["text_sha256"],
            ssml_sha256=row["ssml_sha256"],
            status=ChunkStatus(row["status"]),
            attempt=row["attempt"],
            output_path=Path(row["output_path"]) if row["output_path"] else None,
            byte_size=row["byte_size"],
            duration_ms=row["duration_ms"],
            audio_sha256=row["audio_sha256"],
            request_id=row["request_id"],
            request_started_at=(
                datetime.fromisoformat(row["request_started_at"])
                if row["request_started_at"]
                else None
            ),
            first_byte_at=(
                datetime.fromisoformat(row["first_byte_at"])
                if row["first_byte_at"]
                else None
            ),
            last_byte_at=(
                datetime.fromisoformat(row["last_byte_at"])
                if row["last_byte_at"]
                else None
            ),
            received_bytes=int(row["received_bytes"] or 0),
            error_code=row["error_code"],
            error_message=row["error_message"],
        )

    def save_chunk(self, chunk: Chunk) -> None:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE chunks SET
                    ssml_sha256 = ?, status = ?, attempt = ?, output_path = ?, byte_size = ?,
                    duration_ms = ?, audio_sha256 = ?, request_id = ?,
                    request_started_at = ?, first_byte_at = ?, last_byte_at = ?, received_bytes = ?,
                    error_code = ?, error_message = ?
                WHERE job_id = ? AND sequence = ?
                """,
                (
                    chunk.ssml_sha256,
                    chunk.status.value,
                    chunk.attempt,
                    str(chunk.output_path) if chunk.output_path else None,
                    chunk.byte_size,
                    chunk.duration_ms,
                    chunk.audio_sha256,
                    chunk.request_id,
                    chunk.request_started_at.isoformat() if chunk.request_started_at else None,
                    chunk.first_byte_at.isoformat() if chunk.first_byte_at else None,
                    chunk.last_byte_at.isoformat() if chunk.last_byte_at else None,
                    chunk.received_bytes,
                    chunk.error_code,
                    chunk.error_message,
                    chunk.job_id,
                    chunk.sequence,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError((chunk.job_id, chunk.sequence))

    def refresh_job_counts(self, job_id: str) -> None:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            counts = connection.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status IN (?, ?) THEN 1 ELSE 0 END) AS failed
                FROM chunks WHERE job_id = ?
                """,
                (
                    ChunkStatus.COMPLETED.value,
                    ChunkStatus.FAILED_RETRYABLE.value,
                    ChunkStatus.FAILED_TERMINAL.value,
                    job_id,
                ),
            ).fetchone()
            connection.execute(
                """
                UPDATE jobs SET total_chunks = ?, completed_chunks = ?,
                    failed_chunks = ?, updated_at = ?, revision = revision + 1
                WHERE id = ?
                  AND (total_chunks, completed_chunks, failed_chunks) != (?, ?, ?)
                """,
                (
                    counts["total"],
                    counts["completed"] or 0,
                    counts["failed"] or 0,
                    datetime.now(UTC).isoformat(),
                    job_id,
                    counts["total"],
                    counts["completed"] or 0,
                    counts["failed"] or 0,
                ),
            )
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            self._upsert_artifacts_for_job(connection, self._job_from_row(row))

    def reset_failed_chunks(self, job_id: str) -> None:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE chunks SET
                    status = ?, attempt = 0, output_path = NULL, byte_size = NULL,
                    duration_ms = NULL, audio_sha256 = NULL, request_id = NULL,
                    error_code = NULL, error_message = NULL
                WHERE job_id = ? AND status IN (?, ?)
                """,
                (
                    ChunkStatus.PENDING.value,
                    job_id,
                    ChunkStatus.FAILED_RETRYABLE.value,
                    ChunkStatus.FAILED_TERMINAL.value,
                ),
            )
        self.refresh_job_counts(job_id)

    def recover_after_process_start(self) -> None:
        now = datetime.now(UTC).isoformat()
        resumable_states = tuple(
            state.value
            for state in _RECOVERABLE_JOB_STATES
            if state not in {JobStatus.PAUSING, JobStatus.CANCELLING}
        )
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE chunks SET status = ? WHERE status = ?",
                (ChunkStatus.PENDING.value, ChunkStatus.RUNNING.value),
            )
            connection.execute(
                """
                UPDATE jobs
                SET status = ?, desired_state = ?, updated_at = ?, revision = revision + 1
                WHERE (status = ? OR desired_state = ?)
                    AND (status != 'cancelled' OR desired_state != 'cancel_after_current')
                """,
                (
                    JobStatus.CANCELLED.value,
                    JobDesiredState.CANCEL_AFTER_CURRENT.value,
                    now,
                    JobStatus.CANCELLING.value,
                    JobDesiredState.CANCEL_AFTER_CURRENT.value,
                ),
            )
            connection.execute(
                """
                UPDATE jobs
                SET status = ?, desired_state = ?, updated_at = ?, revision = revision + 1
                WHERE (status = ? OR desired_state = ?)
                    AND status != 'cancelled'
                    AND (status != 'paused' OR desired_state != 'pause_after_current')
                """,
                (
                    JobStatus.PAUSED.value,
                    JobDesiredState.PAUSE_AFTER_CURRENT.value,
                    now,
                    JobStatus.PAUSING.value,
                    JobDesiredState.PAUSE_AFTER_CURRENT.value,
                ),
            )
            connection.execute(
                """
                UPDATE jobs
                SET status = ?, subtitle_status = ?, desired_state = ?, updated_at = ?,
                    revision = revision + 1
                WHERE status = ? AND merged_path IS NOT NULL
                """,
                (
                    JobStatus.COMPLETED.value,
                    SubtitleStatus.PENDING.value,
                    JobDesiredState.RUN.value,
                    now,
                    JobStatus.SUBTITLING.value,
                ),
            )
            placeholders = ",".join("?" for _ in resumable_states)
            connection.execute(
                "UPDATE jobs SET status = ?, updated_at = ?, revision = revision + 1 "
                f"WHERE status IN ({placeholders})",
                (JobStatus.QUEUED.value, now, *resumable_states),
            )
            connection.execute(
                """
                UPDATE audio_artifacts
                SET revision = revision + 1, status = (
                        SELECT CASE
                            WHEN jobs.merged_path IS NOT NULL THEN 'completed'
                            WHEN jobs.status = 'recoverable_failed' THEN 'recoverable_failed'
                            WHEN jobs.status IN ('failed', 'interrupted') THEN 'failed'
                            WHEN jobs.status IN ('cancelled', 'cancelling') THEN 'cancelled'
                            WHEN jobs.status = 'paused' THEN 'paused'
                            WHEN jobs.status = 'queued' THEN 'queued'
                            ELSE 'running'
                        END
                        FROM jobs
                        WHERE jobs.id = audio_artifacts.job_id
                    ),
                    updated_at = ?
                WHERE job_id IN (SELECT id FROM jobs WHERE updated_at = ?)
                """,
                (now, now),
            )
            connection.execute(
                """
                UPDATE subtitle_artifacts
                SET revision = revision + 1, status = (
                        SELECT subtitle_status
                        FROM jobs
                        WHERE jobs.id = subtitle_artifacts.job_id
                    ),
                    updated_at = ?
                WHERE job_id IN (SELECT id FROM jobs WHERE updated_at = ?)
                """,
                (now, now),
            )
            connection.execute(
                """
                UPDATE user_intents
                SET desired_state = (SELECT desired_state FROM jobs WHERE id = user_intents.job_id),
                    revision = revision + 1, updated_at = ?
                WHERE job_id IN (SELECT id FROM jobs WHERE updated_at = ?)
                    AND desired_state != (
                        SELECT desired_state FROM jobs WHERE id = user_intents.job_id
                    )
                """,
                (now, now),
            )

    def mark_active_jobs_interrupted(self) -> int:
        """Persist a restart-safe boundary before the process exits."""
        active_states = tuple(
            state.value
            for state in _RECOVERABLE_JOB_STATES
            if state not in {JobStatus.PAUSING, JobStatus.CANCELLING, JobStatus.INTERRUPTED}
        )
        now = datetime.now(UTC).isoformat()
        placeholders = ",".join("?" for _ in active_states)
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE chunks SET status = ? WHERE status = ?",
                (ChunkStatus.PENDING.value, ChunkStatus.RUNNING.value),
            )
            job_cursor = connection.execute(
                f"""
                UPDATE jobs
                SET status = ?, error_code = ?,
                    error_message = ?, updated_at = ?, revision = revision + 1
                WHERE status IN ({placeholders})
                """,
                (
                    JobStatus.INTERRUPTED.value,
                    "SERVICE_STOPPING",
                    "本地服务正在安全停止；下次启动将从已保存阶段恢复。",
                    now,
                    *active_states,
                ),
            )
            connection.execute(
                """
                UPDATE job_commands
                SET queue_reason = ?, current_stage = ?
                WHERE job_id IN (
                    SELECT id FROM jobs WHERE status = ?
                )
                """,
                ("service_stopping", JobStatus.INTERRUPTED.value, JobStatus.INTERRUPTED.value),
            )
        return max(0, int(job_cursor.rowcount))
