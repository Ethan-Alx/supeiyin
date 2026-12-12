from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from supeiyin.domain.models import (
    AccountSnapshot,
    AudioArtifact,
    AudioArtifactStatus,
    Chunk,
    ChunkStatus,
    Job,
    JobDesiredState,
    JobStatus,
    OutputFormat,
    SubtitleArtifact,
    SubtitleArtifactStatus,
    SubtitleStatus,
    TtsMode,
    UserIntent,
    VoiceSettings,
)
from supeiyin.persistence.errors import ConcurrentUpdateError
from supeiyin.persistence.chunks_store import ChunksStoreMixin
from supeiyin.persistence.recovery_store import (
    RecoveryStoreMixin,
    _RECOVERABLE_JOB_STATES,
)


_ACTIVE = """(status IN ('queued','preparing','running','downloading','validating',
    'merging','subtitling','packaging','pausing','cancelling','retry_wait')
    OR (status = 'completed' AND subtitle_status IN ('pending', 'generating')))"""
_QUEUED = """(status = 'queued' OR (status IN ('completed', 'subtitling') AND
    (subtitle_status = 'pending' OR (subtitle_status = 'generating' AND
    COALESCE(json_extract(CASE WHEN json_valid(subtitle_quality_json)
    THEN subtitle_quality_json END, '$.alignment_progress.stage'), '')
    IN ('queued', 'waiting_subtitle_slot')))))"""
_SEARCH_LABEL = """CASE status
    WHEN 'running' THEN '合成中' WHEN 'queued' THEN '排队中' WHEN 'preparing' THEN '准备中'
    WHEN 'downloading' THEN '下载中' WHEN 'validating' THEN '校验中' WHEN 'merging' THEN '合并中'
    WHEN 'subtitling' THEN '字幕中' WHEN 'packaging' THEN '打包中' WHEN 'pausing' THEN '暂停中'
    WHEN 'paused' THEN '已暂停' WHEN 'cancelling' THEN '取消中' WHEN 'cancelled' THEN '已取消'
    WHEN 'retry_wait' THEN '等待重试' WHEN 'recoverable_failed' THEN '缺失分段，可补跑'
    WHEN 'failed' THEN '失败' WHEN 'interrupted' THEN '已中断'
    WHEN 'completed' THEN '已完成 音频完成' ELSE '' END || ' ' || CASE subtitle_status
    WHEN 'pending' THEN CASE WHEN status='completed' THEN '字幕等待匹配 字幕排队中'
        ELSE '未生成' END WHEN 'generating' THEN '字幕匹配中 字幕生成中'
    WHEN 'needs_repair' THEN CASE
        WHEN subtitle_quality_json LIKE '%"quality_level":"cancelled"%' THEN '字幕已取消'
        WHEN subtitle_quality_json LIKE '%"quality_level":"interrupted"%' THEN '字幕已中断'
        ELSE '字幕待修复' END
    WHEN 'completed' THEN '字幕已完成 音频+字幕完成' WHEN 'skipped' THEN '字幕未请求'
    ELSE '' END"""


class JobsStoreMixin(ChunksStoreMixin, RecoveryStoreMixin):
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

    def get_job(self, job_id: str) -> Job:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._job_from_row(row)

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
            where_clauses.append(_ACTIVE)
        elif status_filter == "completed":
            where_clauses.append(f"status = 'completed' AND NOT {_ACTIVE}")
        elif status_filter == "failed":
            where_clauses.append("status IN ('failed','recoverable_failed','interrupted')")
        elif status_filter == "needs_repair":
            where_clauses.append("subtitle_status = 'needs_repair'")

        normalized_query = query.strip()
        if normalized_query:
            columns = ("display_name", "id", "language", "mode", "status", "subtitle_status",
                       "voice_json", _SEARCH_LABEL)
            where_clauses.append("(" + " OR ".join(
                f"instr(lower(({column})), lower(?)) > 0" for column in columns
            ) + ")")
            params.extend([normalized_query] * len(columns))

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        active_order = f"CASE WHEN {_ACTIVE} THEN 0 ELSE 1 END, " if active_first else ""
        with self._connect() as connection:
            totals = connection.execute(
                f"""SELECT COUNT(*) AS total,
                    COUNT(*) FILTER (WHERE {_ACTIVE}) AS active,
                    COUNT(*) FILTER (WHERE {_ACTIVE} AND {_QUEUED}) AS queued FROM jobs"""
            ).fetchone()
            total_row = connection.execute(
                f"SELECT COUNT(*) AS total FROM jobs {where_sql}", params,
            ).fetchone() if where_sql else totals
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
            "running_count": totals["active"] - totals["queued"],
            "queued_count": totals["queued"],
            "all_count": totals["total"],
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

    def delete_job(self, job_id: str) -> None:
        with self._write_lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            if cursor.rowcount != 1:
                raise KeyError(job_id)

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
