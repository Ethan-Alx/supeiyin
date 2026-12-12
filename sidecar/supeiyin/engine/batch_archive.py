from __future__ import annotations

import hashlib
import json
import os
import shutil
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from supeiyin.domain.models import ChunkStatus, Job
from supeiyin.engine.errors import (
    AuthenticationError,
    BatchJobExpiredError,
    BatchSynthesisError,
    BatchVoiceUnsupportedError,
)
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.media.atomic import atomic_replace
from supeiyin.text.ssml import build_ssml

MAX_BATCH_ARCHIVE_MEMBERS = 4096
MAX_BATCH_ARCHIVE_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024


def _batch_job_module():
    from supeiyin.engine import batch_job

    return batch_job


def _is_safe_zip_member(name: str) -> bool:
    if not name or "\\" in name or "\x00" in name:
        return False
    path = PurePosixPath(name)
    if path.is_absolute():
        return False
    return all(part not in {"", ".", ".."} and not part.endswith(":") for part in path.parts)

def validate_batch_zip_members(
    archive: zipfile.ZipFile,
    extension: str,
    *,
    expected_count: int,
) -> tuple[list[str], list[str]]:
    allowed_suffixes = (
        extension.lower(),
        ".word.json",
        ".sentence.json",
        ".debug.json",
        ".json",
    )
    audio_members: list[str] = []
    word_members: list[str] = []
    for member in archive.namelist():
        if member.endswith("/"):
            continue
        if not _is_safe_zip_member(member):
            raise ValueError(f"Azure Batch result ZIP contains unsafe member: {member}")
        lowered = member.lower()
        if not lowered.endswith(allowed_suffixes):
            raise ValueError(f"Azure Batch result ZIP contains unexpected member: {member}")
        if lowered.endswith(extension.lower()):
            audio_members.append(member)
        elif lowered.endswith(".word.json"):
            word_members.append(member)
    audio_members.sort()
    word_members.sort()
    return audio_members, word_members

def _member_sequence(member: str) -> str:
    filename = PurePosixPath(member).name
    if filename.endswith(".word.json"):
        return filename.removesuffix(".word.json")
    return filename.rsplit(".", 1)[0]


class BatchArchiveMixin:
    def _mark_batch_unsupported(
        self,
        job: Job,
        account_scope: str,
        exc: BatchVoiceUnsupportedError,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        self.batch_capability_cache.mark_unsupported(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            str(exc),
            account_scope=account_scope,
        )

    def _mark_batch_auth_failed(
        self,
        job: Job,
        account_scope: str,
        exc: AuthenticationError,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        self.batch_capability_cache.mark_auth_failed(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            str(exc),
            account_scope=account_scope,
        )

    def _mark_batch_supported(
        self,
        job: Job,
        account_scope: str,
        word_path_count: int,
        chunk_count: int,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        if chunk_count > 0 and word_path_count == chunk_count:
            reason = "Batch succeeded with complete word boundary files"
        else:
            reason = (
                "Batch audio succeeded; word boundary was incomplete and may require "
                "local alignment"
            )
        self.batch_capability_cache.mark_supported(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            reason,
            account_scope=account_scope,
        )

    def _mark_batch_transient(
        self,
        job: Job,
        account_scope: str,
        exc: Exception,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        self.batch_capability_cache.mark_transient_failed(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            str(exc),
            account_scope=account_scope,
        )

    def _mark_batch_expired(
        self,
        job: Job,
        account_scope: str,
        exc: BatchJobExpiredError,
    ) -> None:
        if self.batch_capability_cache is None:
            return
        self.batch_capability_cache.mark_expired_job(
            job.region,
            job.voice.short_name,
            job.voice.output_format.value,
            str(exc),
            account_scope=account_scope,
            request_id=exc.request_id or "",
        )

    @staticmethod
    def _payload(job: Job, chunks) -> dict[str, object]:
        identity_material = "|".join(
            f"{chunk.sequence}:{chunk.text_sha256}:{chunk.ssml_sha256}" for chunk in chunks
        )
        identity = hashlib.sha256(identity_material.encode("utf-8")).hexdigest()[:24]
        return {
            "description": (
                f"SuPeiYin/{identity}/{job.id}/{safe_output_name(job.display_name)[:80]}"
            ),
            "inputKind": "SSML",
            "inputs": [
                {"content": build_ssml(chunk.text, language=job.language, settings=job.voice)}
                for chunk in chunks
            ],
            "properties": {
                "outputFormat": job.voice.output_format.value,
                "wordBoundaryEnabled": True,
                "sentenceBoundaryEnabled": True,
                "concatenateResult": False,
                "decompressOutputFiles": False,
            },
        }

    def _extract(
        self,
        job: Job,
        chunks,
        results_zip: Path,
        input_sequences: list[int] | None = None,
    ) -> tuple[dict[int, Path], list[dict[str, object]]]:
        extension = output_extension(job.voice.output_format)
        chunks_dir = self.jobs_root / job.id / "chunks"
        chunks_dir.mkdir(parents=True, exist_ok=True)
        input_sequences = input_sequences or [chunk.sequence for chunk in chunks]
        remote_sequence_by_chunk = {
            sequence: index for index, sequence in enumerate(input_sequences, start=1)
        }
        word_paths: dict[int, Path] = {}
        verified_members: list[dict[str, object]] = []
        with zipfile.ZipFile(results_zip) as archive:
            if archive.testzip() is not None:
                raise ValueError("Azure Batch result ZIP is corrupt")
            audio_members, word_members = validate_batch_zip_members(
                archive,
                extension,
                expected_count=len(input_sequences),
            )
            word_members_by_sequence = {_member_sequence(member): member for member in word_members}
            audio_members_by_sequence = {
                _member_sequence(member): member for member in audio_members
            }
            summary_member = next(
                (
                    member
                    for member in archive.namelist()
                    if PurePosixPath(member).name.lower() == "summary.json"
                ),
                None,
            )
            summary_results = self._read_summary_results(archive, summary_member)
            if summary_member is not None:
                summary_path = chunks_dir.parent / f"batch-summary-{job.batch_synthesis_id}.json"
                verified_members.append(
                    self._copy_member(
                        job.id,
                        archive,
                        summary_member,
                        summary_path,
                        artifact_kind="batch_summary_member",
                        source_sequence=0,
                        remote_sequence=0,
                    )
                )
            for chunk in chunks:
                remote_sequence = remote_sequence_by_chunk.get(chunk.sequence)
                # Completed chunks from an earlier Batch operation are retained;
                # a replacement Batch result only contains the missing inputs.
                if remote_sequence is None:
                    existing_word_path = chunks_dir / f"{chunk.sequence:04d}.word.json"
                    if existing_word_path.is_file():
                        word_paths[chunk.sequence] = existing_word_path
                    continue
                audio_path = chunks_dir / f"{chunk.sequence:04d}{extension}"
                word_path = chunks_dir / f"{chunk.sequence:04d}.word.json"
                audio_member = audio_members_by_sequence.get(f"{remote_sequence:04d}")
                summary_entry = (
                    summary_results[remote_sequence - 1]
                    if summary_results is not None and remote_sequence <= len(summary_results)
                    else None
                )
                if summary_results is not None and summary_entry is None:
                    self._mark_missing_batch_chunk(
                        chunk,
                        error_code="BATCH_SUMMARY_INPUT_MISSING",
                        error_message=(
                            "Azure Batch summary did not include a result for this input"
                        ),
                    )
                    continue
                if summary_entry is not None and not self._summary_succeeded(summary_entry):
                    self._mark_missing_batch_chunk(
                        chunk,
                        error_code="BATCH_INPUT_FAILED",
                        error_message=self._summary_failure_message(summary_entry),
                    )
                    continue
                if not audio_member:
                    self._mark_missing_batch_chunk(
                        chunk,
                        error_code="BATCH_AUDIO_MISSING",
                        error_message=("Azure Batch result did not include audio for this input"),
                    )
                    continue
                expected_audio_name = (
                    str(summary_entry.get("audioFileName") or "")
                    if summary_entry is not None
                    else ""
                )
                if expected_audio_name and (
                    PurePosixPath(expected_audio_name).name.lower()
                    != PurePosixPath(audio_member).name.lower()
                ):
                    self._mark_missing_batch_chunk(
                        chunk,
                        error_code="BATCH_AUDIO_IDENTITY_MISMATCH",
                        error_message=(
                            "Azure Batch summary audio identity does not match the ZIP member"
                        ),
                    )
                    continue
                audio_member_record = self._copy_member(
                    job.id,
                    archive,
                    audio_member,
                    audio_path,
                    artifact_kind="batch_audio_member",
                    source_sequence=chunk.sequence,
                    remote_sequence=remote_sequence,
                )
                verified_members.append(audio_member_record)
                published_audio_path = Path(str(audio_member_record.get("published_path") or audio_path))
                word_member = word_members_by_sequence.get(f"{remote_sequence:04d}")
                if word_member:
                    word_member_record = self._copy_member(
                        job.id,
                        archive,
                        word_member,
                        word_path,
                        artifact_kind="batch_timing_member",
                        source_sequence=chunk.sequence,
                        remote_sequence=remote_sequence,
                    )
                    verified_members.append(word_member_record)
                    word_paths[chunk.sequence] = Path(
                        str(word_member_record.get("published_path") or word_path)
                    )
                info = _batch_job_module().validate_audio(published_audio_path)
                chunk.output_path = published_audio_path
                chunk.byte_size = info.byte_size
                chunk.duration_ms = round(info.duration_seconds * 1_000)
                chunk.error_code = None
                chunk.error_message = None
                chunk.status = ChunkStatus.COMPLETED
                self.repository.save_chunk(chunk)
        return word_paths, verified_members

    @staticmethod
    def _read_summary_results(
        archive: zipfile.ZipFile,
        summary_member: str | None,
    ) -> list[dict[str, object]] | None:
        if summary_member is None:
            return None
        try:
            payload = json.loads(archive.read(summary_member).decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Azure Batch summary.json is not valid UTF-8 JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("Azure Batch summary.json must contain an object")
        results = payload.get("results")
        if results is None:
            return None
        if not isinstance(results, list) or any(not isinstance(item, dict) for item in results):
            raise ValueError("Azure Batch summary results must be an array of objects")
        return results

    @staticmethod
    def _summary_succeeded(entry: dict[str, object]) -> bool:
        return str(entry.get("status") or "").strip().lower() in {
            "success",
            "succeeded",
        }

    @staticmethod
    def _summary_failure_message(entry: dict[str, object]) -> str:
        error = entry.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or "Azure Batch input failed")
            message = str(error.get("message") or "")
            return f"{code}: {message}"[:500]
        return f"Azure Batch input status: {entry.get('status') or 'unknown'}"[:500]

    def _mark_missing_batch_chunk(
        self,
        chunk,
        *,
        error_code: str,
        error_message: str,
    ) -> None:
        chunk.output_path = None
        chunk.byte_size = None
        chunk.duration_ms = None
        chunk.audio_sha256 = None
        chunk.request_id = None
        chunk.error_code = error_code
        chunk.error_message = error_message[:500]
        chunk.status = ChunkStatus.FAILED_RETRYABLE
        self.repository.save_chunk(chunk)

    def _batch_input_map_path(self, job: Job) -> Path:
        return self.jobs_root / job.id / "batch-input-map.json"

    def _read_batch_input_map(self, job: Job) -> list[int] | None:
        path = self._batch_input_map_path(job)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("synthesis_id") != job.batch_synthesis_id:
            return None
        values = payload.get("input_sequences")
        if not isinstance(values, list) or not values:
            return None
        try:
            return [int(value) for value in values]
        except (TypeError, ValueError):
            return None

    def _write_batch_input_map(self, job: Job, input_sequences: list[int]) -> None:
        path = self._batch_input_map_path(job)
        path.parent.mkdir(parents=True, exist_ok=True)
        part_path = path.with_suffix(path.suffix + ".part")
        part_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "synthesis_id": job.batch_synthesis_id,
                    "input_sequences": [int(value) for value in input_sequences],
                    "created_at": datetime.now(UTC).isoformat(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        atomic_replace(part_path, path)

    def _copy_member(
        self,
        job_id: str,
        archive: zipfile.ZipFile,
        member: str,
        output_path: Path,
        *,
        artifact_kind: str,
        source_sequence: int,
        remote_sequence: int,
    ) -> dict[str, object]:
        part_path = self.artifact_publisher.staging_path(output_path)
        part_path.unlink(missing_ok=True)
        try:
            with archive.open(member) as source, part_path.open("wb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
                destination.flush()
                os.fsync(destination.fileno())
            validator = (
                _batch_job_module().validate_audio
                if artifact_kind == "batch_audio_member"
                else self._validate_json_member
            )
            published_path = self.artifact_publisher.publish(
                job_id=job_id,
                artifact_kind=artifact_kind,
                prepared_path=part_path,
                destination_path=output_path,
                validator=validator,
            )
            return {
                "name": member,
                "source_sequence": source_sequence,
                "remote_sequence": remote_sequence,
                "artifact_kind": artifact_kind,
                "published_path": str(published_path),
                "byte_size": published_path.stat().st_size,
                "sha256": self.artifact_publisher.sha256(published_path),
            }
        except PermissionError:
            raise
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _validate_json_member(path: Path) -> object:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
