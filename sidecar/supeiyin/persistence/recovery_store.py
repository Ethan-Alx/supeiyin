from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from supeiyin.domain.models import ChunkStatus, JobDesiredState, JobStatus, SubtitleStatus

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


class RecoveryStoreMixin:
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
                    AND status != 'completed'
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
