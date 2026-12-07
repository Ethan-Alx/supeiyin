from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from uuid import uuid4


class OperationsStoreMixin:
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
        if row is None:
            raise RuntimeError("failed to reload persisted row in record_batch_remote_operation")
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
        if row is None:
            raise RuntimeError("failed to reload persisted row in create_maintenance_task")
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
        if row is None:
            raise KeyError(f"maintenance task not found: {task_id}")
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
