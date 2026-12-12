from __future__ import annotations

from typing import TYPE_CHECKING

import asyncio
import hashlib
import json
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from supeiyin.domain.models import (
    Chunk,
    ChunkStatus,
    InvalidTransition,
    Job,
    JobDesiredState,
    JobStatus,
    SubtitleStatus,
)
from supeiyin.engine.job_output import safe_output_name
from supeiyin.engine.preparer import write_source_document_snapshot
from supeiyin.engine.scheduler import JobCancelled, JobControl
from supeiyin.media.atomic import atomic_replace, file_sha256, write_atomic_json
from supeiyin.media.audio import AudioValidationError
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.subtitles.bundle_import import load_materialized_timings, materialize_bundle_entry
from supeiyin.subtitles.failure import (
    apply_subtitle_failure_diagnostics,
    diagnostics_for_subtitle_error,
)
from supeiyin.subtitles.pipeline import SubtitlePipeline
from supeiyin.subtitles.recovery import (
    SubtitleRecoveryPlan,
    assert_plan_is_new,
    build_recovery_plan,
    classify_subtitle_failure,
    derive_repair_windows,
)
from supeiyin.subtitles.timing_store import TimingCandidateStore
from supeiyin.text.ingest import SnapshotResult, read_document, snapshot_document
from supeiyin.text.language_service import default_language_service
from supeiyin.text.source_document import SourceDocument


if TYPE_CHECKING:
    from supeiyin.engine.subtitle_workflow import _PreparedSubtitleRebuild


def _jm_module():
    from supeiyin.engine import job_manager

    return job_manager


class SubtitleImportMixin:
    def prepare_subtitle_import(self, job_id: str) -> None:
        """Prepare an imported audio/source pair after durable API acceptance.

        The work is deliberately scheduled after the job and command have been
        committed.  The preparation routine is idempotent so startup recovery
        can safely resume a task that stopped between any two persistence steps.
        """
        if not self._accepting:
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if self._owner_loop is not None and current_loop is not self._owner_loop:
            # Named-pipe fallback requests execute the ASGI endpoint on a
            # short-lived event loop.  Never attach durable subtitle work to
            # that loop: asyncio.run() would cancel it as soon as the response
            # is returned.  Schedule it on the manager's lifecycle loop just
            # like normal synthesis submissions.
            self._owner_loop.call_soon_threadsafe(self.prepare_subtitle_import, job_id)
            return
        existing = self._subtitle_tasks.get(job_id)
        if existing is not None and not existing.done():
            return
        task = _jm_module().asyncio.create_task(
            self._prepare_subtitle_import_and_run(job_id),
            name=f"supeiyin-subtitle-import-{job_id}",
        )
        self._subtitle_tasks[job_id] = task
        task.add_done_callback(
            lambda completed, current_job_id=job_id: self._release_subtitle_task(
                current_job_id,
                completed,
            )
        )

    async def _prepare_subtitle_import_and_run(self, job_id: str) -> Job:
        try:
            await asyncio.to_thread(self._prepare_subtitle_import, job_id)
            job = await self.database_executor.run(self.repository.get_job, job_id)
            job.subtitle_status = SubtitleStatus.GENERATING
            job.subtitle_pipeline_version = SubtitlePipeline.version
            quality = dict(job.subtitle_quality or {})
            quality.update(
                {
                    "subtitle_renderer": "fast_reliable",
                    "quality_level": "pending",
                    "alignment_progress": {
                        "stage": "queued",
                        "event": "queued",
                        "message": "subtitle alignment queued",
                        "updated_at": datetime.now(UTC).isoformat(),
                    },
                }
            )
            job.subtitle_quality = quality
            await self.database_executor.run(self.repository.save_job, job)
            return await self._run_subtitles(job_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failed = await self.database_executor.run(self.repository.get_job, job_id)
            failed.status = JobStatus.COMPLETED if failed.merged_path else JobStatus.FAILED
            failed.subtitle_status = SubtitleStatus.NEEDS_REPAIR
            failed.subtitle_pipeline_version = SubtitlePipeline.version
            failed.error_code = "SUBTITLE_IMPORT_PREFLIGHT_FAILED"
            failed.error_message = f"{type(exc).__name__}: {exc}"[:500]
            quality = dict(failed.subtitle_quality or {})
            quality.update(
                {
                    "quality_level": "needs_repair",
                    "message": (
                        "subtitle import validation or preparation failed; "
                        "imported audio is preserved"
                    ),
                }
            )
            failed.subtitle_quality = quality
            await self.database_executor.run(
                self.repository.save_job,
                failed,
                command_state={
                    "queue_reason": "failed",
                    "current_stage": "subtitle_import_preflight_failed",
                },
            )
            return failed

    def _prepare_subtitle_import(self, job_id: str) -> Job:
        job = self.repository.get_job(job_id)
        if job.account_id != "local-subtitle":
            raise ValueError("job is not a local subtitle import")
        if job.merged_path is None:
            raise ValueError("imported audio path is missing")
        audio_path = Path(job.merged_path)
        job_dir = self.jobs_root / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        imported_timings = None
        import_request = (job.subtitle_quality or {}).get("timing_bundle")
        if isinstance(import_request, dict):
            manifest_path = job_dir / "imported-timings.json"
            fingerprint = str(import_request["fingerprint"])
            if manifest_path.is_file():
                imported_timings = load_materialized_timings(manifest_path, fingerprint)
            else:
                imported_timings = materialize_bundle_entry(
                    bundle_path=Path(import_request["bundle_path"]),
                    entry_id=str(import_request["entry_id"]), fingerprint=fingerprint,
                    audio_path=audio_path, manifest_path=manifest_path,
                    input_text=read_document(job.input_path)
                    if import_request.get("source_origin") == "user_source" else None,
                )
        audio_info = _jm_module().validate_audio(audio_path)
        job.output_dir.mkdir(parents=True, exist_ok=True)
        # The API's initial input_snapshot_path may still point to the external
        # input (including DOCX). Only our own published text file is a prepared
        # checkpoint. First import must go through the document reader.
        snapshot_path = job_dir / "input.txt"
        try:
            source_metadata = self.repository.get_source_document_metadata(job.id)
        except KeyError:
            source_metadata = {}
        expected_hashes = {
            value for value in (job.input_sha256, source_metadata.get("raw_sha256")) if value
        }
        if (
            expected_hashes
            and not snapshot_path.exists()
            and job.input_snapshot_path
            and job.input_snapshot_path != snapshot_path
        ):
            legacy_bytes = job.input_snapshot_path.read_bytes()
            if expected_hashes != {hashlib.sha256(legacy_bytes).hexdigest()}:
                raise ValueError("subtitle import source snapshot identity mismatch")
            temporary = snapshot_path.with_suffix(f".{uuid.uuid4().hex}.part")
            try:
                temporary.write_bytes(legacy_bytes)
                atomic_replace(temporary, snapshot_path)
            finally:
                temporary.unlink(missing_ok=True)
        # A published input snapshot is the preparation checkpoint. Never read
        # the mutable external manuscript again after that atomic publication.
        if snapshot_path.exists() or expected_hashes:
            snapshot_bytes = snapshot_path.read_bytes()
            snapshot_hash = hashlib.sha256(snapshot_bytes).hexdigest()
            if expected_hashes and expected_hashes != {snapshot_hash}:
                raise ValueError("subtitle import source snapshot identity mismatch")
            snapshot = SnapshotResult(
                path=snapshot_path,
                sha256=snapshot_hash,
                character_count=len(snapshot_bytes.decode("utf-8")),
            )
        else:
            snapshot = snapshot_document(job.input_path, snapshot_path)
        text = snapshot.path.read_text(encoding="utf-8")
        document = SourceDocument.from_text(
            text,
            language=job.language,
            document_id=f"source_{job.id}",
        )
        chunks = self.repository.list_chunks(job.id)
        if len(chunks) > 1:
            raise ValueError("subtitle import unexpectedly contains multiple chunks")
        audio_sha256 = self._path_sha256(audio_path)
        if imported_timings is not None and (
            imported_timings.get("source_sha256") != snapshot.sha256
            or imported_timings.get("audio_sha256") != audio_sha256
        ):
            raise ValueError("imported timing source/audio identity mismatch")
        if chunks:
            if chunks[0].text != document.speech_text:
                raise ValueError("subtitle import chunk/source identity mismatch")
            if chunks[0].audio_sha256 and chunks[0].audio_sha256 != audio_sha256:
                raise ValueError("subtitle import audio identity mismatch")
        boundary_graph = default_language_service.analyze(
            document.speech_text,
            job.language,
        )
        self.repository.save_source_document(
            job_id=job.id,
            document=document,
            raw_path=snapshot.path,
            metadata_extra={
                "language_profile": boundary_graph.profile.code,
                "language_unit_count": len(boundary_graph.units),
                "legal_boundary_count": len(boundary_graph.boundaries),
                "source_document_path": str(job_dir / "source-document.json"),
                "imported_audio": True,
            },
        )
        write_source_document_snapshot(job_dir / "source-document.json", document)

        if chunks:
            chunk = chunks[0]
        else:
            chunk = Chunk.from_text(
                job.id,
                1,
                document.speech_text,
                "local-subtitle-import-v1",
            )
            self.repository.add_chunks(job.id, [chunk])
        chunk.status = ChunkStatus.COMPLETED
        chunk.attempt = max(1, chunk.attempt)
        chunk.output_path = audio_path
        chunk.byte_size = audio_info.byte_size
        chunk.duration_ms = round(audio_info.duration_seconds * 1000)
        chunk.audio_sha256 = audio_sha256
        chunk.request_id = chunk.request_id or "local-subtitle-import"
        chunk.received_bytes = audio_info.byte_size
        chunk.error_code = None
        chunk.error_message = None
        self.repository.save_chunk(chunk)

        if imported_timings is not None:
            TimingCandidateStore(job_dir / "timing-candidates", {
                "source_sha256": document.subtitle_sha256,
                "audio_sha256": audio_sha256, "language": job.language,
                "audio_duration_ms": chunk.duration_ms,
            }).save({
                "provider": "imported_azure_word_boundary", "scope": "job",
                "timings": imported_timings["timings"], "details": [],
                "runtime": {"inference_executed": False}, "alignment_identity": None,
                "provenance": {"source_origin": imported_timings["source_origin"],
                               "zero_duration_word_runs": imported_timings.get("zero_duration_word_runs", []),
                               "bundle_fingerprint": imported_timings["fingerprint"],
                               "acoustic_match_verified": False},
            })

        # Preparation runs in a thread and may finish after its awaiter was
        # cancelled. Preserve the latest user intent and terminal diagnostics.
        job = self.repository.get_job(job.id)
        job.input_snapshot_path = snapshot.path
        job.subtitle_source_path = snapshot.path
        job.input_sha256 = snapshot.sha256
        job.input_characters = snapshot.character_count
        job.total_chunks = 1
        job.completed_chunks = 1
        job.failed_chunks = 0
        job.merged_path = audio_path
        if job.desired_state != JobDesiredState.CANCEL_AFTER_CURRENT:
            job.subtitle_status = SubtitleStatus.PENDING
            job.error_code = None
            job.error_message = None
        self.repository.save_job(job)
        return job

    def _begin_subtitle_recovery_report(
        self,
        job: Job,
        previous_quality: dict[str, object],
        *,
        plan: SubtitleRecoveryPlan | None = None,
        prepared: _PreparedSubtitleRebuild | None = None,
    ) -> None:
        job_dir = self.jobs_root / job.id
        job_dir.mkdir(parents=True, exist_ok=True)
        existing_srt = Path(job.srt_path) if job.srt_path else None
        payload: dict[str, object] = {
            "schema_version": 1,
            "job_id": job.id,
            "started_at": datetime.now(UTC).isoformat(),
            "existing_audio_reused": True,
            "audio_path": str(job.merged_path),
            "tts_invoked": False,
            "old_failure": {
                "subtitle_status": job.subtitle_status.value,
                "subtitle_source": job.subtitle_source,
                "timing_source": job.subtitle_timing_source,
                "pipeline_version": job.subtitle_pipeline_version,
                "error_code": job.error_code,
                "error_message": job.error_message,
                "quality_level": previous_quality.get("quality_level"),
                "failure_stage": previous_quality.get("failure_stage"),
                "diagnostic_path": previous_quality.get("diagnostic_path"),
                "srt_path": str(existing_srt) if existing_srt else None,
                "srt_sha256": (
                    prepared.existing_srt_sha256
                    if prepared is not None
                    else self._path_sha256(existing_srt)
                    if existing_srt is not None and existing_srt.is_file()
                    else None
                ),
            },
            "usage_before": self._subtitle_usage_snapshot(job),
        }
        if plan is not None:
            payload["plan_fingerprint"] = plan.fingerprint
            payload["recovery_plan"] = plan.as_dict()
        self._write_internal_json(job_dir / "subtitle_recovery_pending.json", payload)

    def _finish_subtitle_recovery_report(
        self,
        job: Job,
        *,
        outcome: str,
        validation: dict[str, object],
    ) -> None:
        job_dir = self.jobs_root / job.id
        pending_path = job_dir / "subtitle_recovery_pending.json"
        if not pending_path.is_file():
            return
        try:
            raw = json.loads(pending_path.read_text(encoding="utf-8"))
            payload = raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            payload = {}
        usage_before = payload.get("usage_before")
        if not isinstance(usage_before, dict):
            usage_before = {"event_count": 0, "azure_billable_characters": 0}
        usage_after = self._subtitle_usage_snapshot(job)
        payload.update(
            {
                "schema_version": 1,
                "job_id": job.id,
                "finished_at": datetime.now(UTC).isoformat(),
                "outcome": outcome,
                "existing_audio_reused": True,
                "tts_invoked": False,
                "new_validation": {
                    "subtitle_status": job.subtitle_status.value,
                    "subtitle_source": job.subtitle_source,
                    "timing_source": job.subtitle_timing_source,
                    "pipeline_version": job.subtitle_pipeline_version,
                    "source_coverage": validation.get("source_coverage"),
                    "quality_level": validation.get("quality_level"),
                    "word_split_count": validation.get("word_split_count"),
                    "hard_issue_count": validation.get("hard_issue_count"),
                    "srt_path": str(job.srt_path) if job.srt_path else None,
                    "srt_sha256": (
                        self._path_sha256(Path(job.srt_path))
                        if job.srt_path and Path(job.srt_path).is_file()
                        else None
                    ),
                },
                "usage_after": usage_after,
                "usage_delta": {
                    "event_count": int(usage_after["event_count"])
                    - int(usage_before.get("event_count") or 0),
                    "azure_billable_characters": int(usage_after["azure_billable_characters"])
                    - int(usage_before.get("azure_billable_characters") or 0),
                },
            }
        )
        self._write_internal_json(job_dir / "subtitle_recovery.json", payload)
        pending_path.unlink(missing_ok=True)

    def _subtitle_usage_snapshot(self, job: Job) -> dict[str, int]:
        try:
            events = self.repository.list_account_usage_events(
                job.account_id,
                job_id=job.id,
                limit=10_000,
            )
        except KeyError:
            events = []
        return {
            "event_count": len(events),
            "azure_billable_characters": sum(int(event.azure_billable_chars) for event in events),
        }

    @staticmethod
    def _path_sha256(path: Path) -> str:
        return file_sha256(path)

    @staticmethod
    def _write_internal_json(path: Path, payload: dict[str, object]) -> None:
        write_atomic_json(path, payload, indent=2, sort_keys=False, allow_nan=True)

    def _record_timing_candidates(
        self,
        job: Job,
        quality: dict[str, object] | None,
    ) -> None:
        if not isinstance(quality, dict):
            return
        candidates = quality.get("timing_candidates")
        if not isinstance(candidates, list | tuple):
            return
        for index, candidate in enumerate(candidates):
            if not isinstance(candidate, dict):
                continue
            provider = str(candidate.get("provider") or "").strip()
            if not provider:
                continue
            reasons = [
                str(reason) for reason in candidate.get("reasons", ()) if str(reason).strip()
            ]
            rejected_reason = "; ".join(reasons) if reasons else None
            scope = str(candidate.get("scope") or "job")
            stable_payload = json.dumps(
                {
                    "provider": provider,
                    "scope": scope,
                    "anchor_count": candidate.get("anchor_count"),
                    "reasons": reasons,
                    "index": index,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            stable_hash = hashlib.sha256(stable_payload.encode("utf-8")).hexdigest()[:16]
            self.repository.record_timing_candidate(
                job_id=job.id,
                provider=provider,
                language=job.language,
                scope=scope,
                anchor_count=int(candidate.get("anchor_count") or 0),
                max_anchor_chars=int(candidate.get("max_anchor_chars") or 0),
                max_anchor_seconds=(float(candidate.get("max_anchor_duration_ms") or 0) / 1_000.0),
                rejected_reason=rejected_reason,
                quality=dict(candidate),
                candidate_id=f"timing_candidate_{job.id}_{stable_hash}",
            )
