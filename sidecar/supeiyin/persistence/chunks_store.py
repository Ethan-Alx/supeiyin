from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from supeiyin.domain.models import Chunk, ChunkStatus


class ChunksStoreMixin:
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
