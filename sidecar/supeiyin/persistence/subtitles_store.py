from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from supeiyin.domain.models import JobStageAttempt, TimingCandidate


class SubtitlesStoreMixin:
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
        if row is None:
            raise RuntimeError("failed to reload persisted row in record_subtitle_recovery_plan")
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
        if row is None:
            raise RuntimeError("failed to reload persisted row in begin_subtitle_attempt")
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
