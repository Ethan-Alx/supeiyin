from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from supeiyin.domain.models import (
    AudioArtifact,
    AudioArtifactStatus,
    Job,
    JobStatus,
    SubtitleArtifact,
    SubtitleArtifactStatus,
    SubtitleStatus,
)
from supeiyin.persistence.errors import ConcurrentUpdateError
from supeiyin.text.source_document import SourceDocument


class ArtifactsStoreMixin:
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
        if row is None:
            raise RuntimeError("failed to reload persisted row in create_artifact_publication")
        return dict(row)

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
