from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from supeiyin.persistence.accounts_store import AccountsStoreMixin
from supeiyin.persistence.artifacts_store import ArtifactsStoreMixin
from supeiyin.persistence.errors import ConcurrentUpdateError
from supeiyin.persistence.jobs_store import JobsStoreMixin, _RECOVERABLE_JOB_STATES
from supeiyin.persistence.operations_store import OperationsStoreMixin
from supeiyin.persistence.schema import (
    SchemaMixin,
    _SCHEMA_MIGRATION_ID,
    _SCHEMA_VERSION,
)
from supeiyin.persistence.subtitles_store import SubtitlesStoreMixin

__all__ = [
    "ConcurrentUpdateError",
    "Repository",
    "_RECOVERABLE_JOB_STATES",
    "_SCHEMA_MIGRATION_ID",
    "_SCHEMA_VERSION",
]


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


class Repository(
    SchemaMixin,
    AccountsStoreMixin,
    ArtifactsStoreMixin,
    SubtitlesStoreMixin,
    OperationsStoreMixin,
    JobsStoreMixin,
):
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
        observed.execute("PRAGMA synchronous=NORMAL")
        observed.execute("PRAGMA temp_store=MEMORY")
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
