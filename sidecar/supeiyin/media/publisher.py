from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from supeiyin.domain.models import InvalidTransition
from supeiyin.media.atomic import atomic_replace
from supeiyin.media.windows_locks import windows_locking_processes


def same_file(a: Path, b: Path) -> bool:
    if a.resolve() == b.resolve():
        return True
    try:
        return a.samefile(b)
    except FileNotFoundError:
        return False


class PublicationLedger(Protocol):
    def create_artifact_publication(self, **kwargs) -> dict[str, object]: ...

    def update_artifact_publication(self, publication_id: str, **kwargs) -> None: ...

    def list_recoverable_artifact_publications(
        self,
        *,
        job_id: str | None = None,
        limit: int = 200,
        after: tuple[str, str] | None = None,
    ) -> list[dict[str, object]]: ...

    def list_artifact_publications(
        self, job_id: str | None
    ) -> list[dict[str, object]]: ...

    def get_artifact_publication(self, publication_id: str) -> dict[str, object]: ...

    def retarget_artifact_publication(self, publication_id: str, **kwargs) -> None: ...


class ArtifactPublisher:
    """Validate and atomically publish a prepared artifact without rebuilding it."""

    _publication_lock = threading.RLock()

    def __init__(
        self,
        ledger: PublicationLedger,
        *,
        retry_delays: tuple[float, ...] = (0.15, 0.35, 0.75, 1.5),
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.ledger = ledger
        self.retry_delays = tuple(max(0.0, float(delay)) for delay in retry_delays)
        self.sleeper = sleeper

    @staticmethod
    def staging_path(destination_path: Path) -> Path:
        """Return the same-directory path where a producer builds an artifact."""

        destination = Path(destination_path)
        return destination.with_name(
            f".{destination.stem}.publish-{uuid4().hex}{destination.suffix}"
        )

    def publish(
        self,
        *,
        job_id: str | None,
        artifact_kind: str,
        prepared_path: Path,
        destination_path: Path,
        validator: Callable[[Path], object],
    ) -> Path:
        with self._publication_lock:
            return self._publish_locked(
                job_id=job_id,
                artifact_kind=artifact_kind,
                prepared_path=prepared_path,
                destination_path=destination_path,
                validator=validator,
            )

    def _publish_locked(
        self,
        *,
        job_id: str | None,
        artifact_kind: str,
        prepared_path: Path,
        destination_path: Path,
        validator: Callable[[Path], object],
    ) -> Path:
        prepared = Path(prepared_path)
        destination = self._resolve_destination(job_id, Path(destination_path), artifact_kind)
        if prepared.parent.resolve() != destination.parent.resolve():
            raise ValueError("prepared artifact and destination must share a directory")
        validator(prepared)
        byte_size = prepared.stat().st_size
        sha256 = self.sha256(prepared)
        publication = self.ledger.create_artifact_publication(
            publication_id=f"publication_{uuid4().hex}",
            job_id=job_id,
            artifact_kind=artifact_kind,
            prepared_path=prepared,
            destination_path=destination,
            state="prepared",
            byte_size=byte_size,
            sha256=sha256,
        )
        publication_id = str(publication["id"])
        self._flush(prepared)
        try:
            self._replace_with_retry(prepared, destination)
            self._flush_directory(destination.parent)
        except PermissionError as exc:
            self.ledger.update_artifact_publication(
                publication_id,
                state="destination_locked",
                error_code="ARTIFACT_DESTINATION_LOCKED",
                error_message=self._lock_diagnostics(prepared, destination, exc),
            )
            raise
        validator(destination)
        if not self._matches_identity(destination, byte_size=byte_size, sha256=sha256):
            self.ledger.update_artifact_publication(
                publication_id,
                state="failed",
                error_code="ARTIFACT_VERIFY_FAILED",
                error_message="published artifact identity changed",
            )
            raise OSError("published artifact identity changed")
        self.ledger.update_artifact_publication(
            publication_id,
            state="completed",
        )
        return destination

    def _resolve_destination(
        self, job_id: str | None, requested: Path, kind: str
    ) -> Path:
        if not requested.exists():
            return requested
        if job_id is not None:
            prior = self.ledger.list_artifact_publications(job_id)
            if any(
                item.get("artifact_kind") == kind
                and Path(str(item.get("destination_path", ""))) == requested
                for item in prior
            ):
                return requested
        index = 2
        while True:
            candidate = requested.with_name(
                f"{requested.stem} ({index}){requested.suffix}"
            )
            if not candidate.exists():
                return candidate
            index += 1

    @staticmethod
    def _lock_diagnostics(prepared: Path, destination: Path, exc: PermissionError) -> str:
        parent_writable = False
        with suppress(OSError):
            parent_writable = destination.parent.is_dir() and os.access(
                destination.parent, os.W_OK
            )
        payload = {
            "error": str(exc),
            "destination": str(destination),
            "destination_exists": destination.exists(),
            "prepared": str(prepared),
            "prepared_exists": prepared.exists(),
            "parent_writable": parent_writable,
            "platform": os.name,
            "locking_processes": windows_locking_processes(destination),
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def recover_pending(
        self,
        *,
        job_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, object]:
        """Resume verified final renames without rebuilding their artifacts."""

        result: dict[str, object] = {
            "completed": 0,
            "destination_locked": 0,
            "failed": 0,
            "completed_job_ids": [],
        }
        cursor: tuple[str, str] | None = None
        with self._publication_lock:
            while True:
                publications = self.ledger.list_recoverable_artifact_publications(
                    job_id=job_id,
                    limit=limit,
                    after=cursor,
                )
                if not publications:
                    break
                for publication in publications:
                    outcome = self._recover_one(publication)
                    result[outcome] = int(result[outcome]) + 1
                    if outcome == "completed":
                        completed_job_ids = result["completed_job_ids"]
                        if isinstance(completed_job_ids, list) and publication["job_id"] is not None:
                            completed_job_ids.append(str(publication["job_id"]))
                last = publications[-1]
                cursor = (str(last["created_at"]), str(last["id"]))
            completed_job_ids = result["completed_job_ids"]
            if isinstance(completed_job_ids, list):
                result["completed_job_ids"] = sorted(set(completed_job_ids))
        return result

    def recover_to(self, publication_id: str, destination_path: Path) -> Path:
        """Publish an already verified temporary artifact to a user-selected path."""

        with self._publication_lock:
            publication = self.ledger.get_artifact_publication(publication_id)
            prepared = Path(str(publication["prepared_path"]))
            byte_size = int(publication["byte_size"])
            sha256 = str(publication["sha256"])
            if not self._matches_identity(prepared, byte_size=byte_size, sha256=sha256):
                raise FileNotFoundError("verified temporary artifact is unavailable")
            requested = Path(destination_path)
            kind = str(publication["artifact_kind"])
            expected = Path(str(publication["destination_path"])).suffix.lower()
            if kind == "subtitle":
                expected = ".srt"
            if not expected or requested.suffix.lower() != expected:
                raise InvalidTransition(f"另存文件必须使用 {expected} 扩展名")
            if publication["state"] != "destination_locked":
                raise InvalidTransition("该文件已处理，请刷新任务")
            job_id = str(publication["job_id"]) if publication.get("job_id") else None
            if job_id:
                for item in self.ledger.list_artifact_publications(job_id):
                    if item["artifact_kind"] != kind and same_file(
                        requested, Path(str(item["destination_path"]))
                    ):
                        raise InvalidTransition("不能覆盖其他类型的成品")
            if same_file(requested, prepared):
                raise InvalidTransition("不能覆盖临时文件")
            requested.parent.mkdir(parents=True, exist_ok=True)
            destination = self._resolve_destination(job_id, requested, kind)
            target_prepared = self.staging_path(destination)
            shutil.copy2(prepared, target_prepared)
            self._flush(target_prepared)
            if not self._matches_identity(
                target_prepared, byte_size=byte_size, sha256=sha256
            ):
                target_prepared.unlink(missing_ok=True)
                raise OSError("copied temporary artifact identity changed")
            self.ledger.retarget_artifact_publication(
                publication_id,
                prepared_path=target_prepared,
                destination_path=destination,
            )
            try:
                self._replace_with_retry(target_prepared, destination)
                self._flush_directory(destination.parent)
            except PermissionError as exc:
                self.ledger.update_artifact_publication(
                    publication_id,
                    state="destination_locked",
                    error_code="ARTIFACT_DESTINATION_LOCKED",
                    error_message=self._lock_diagnostics(target_prepared, destination, exc),
                )
                raise
            if not self._matches_identity(destination, byte_size=byte_size, sha256=sha256):
                self.ledger.update_artifact_publication(
                    publication_id,
                    state="failed",
                    error_code="ARTIFACT_VERIFY_FAILED",
                    error_message="save-as artifact identity changed",
                )
                raise OSError("save-as artifact identity changed")
            if prepared != target_prepared:
                prepared.unlink(missing_ok=True)
            self.ledger.update_artifact_publication(publication_id, state="completed")
            return destination

    def _recover_one(self, publication: dict[str, object]) -> str:
        publication_id = str(publication["id"])
        prepared = Path(str(publication["prepared_path"]))
        destination = Path(str(publication["destination_path"]))
        byte_size = int(publication["byte_size"])
        sha256 = str(publication["sha256"])

        if self._matches_identity(destination, byte_size=byte_size, sha256=sha256):
            prepared.unlink(missing_ok=True)
            self.ledger.update_artifact_publication(publication_id, state="completed")
            return "completed"

        if not self._matches_identity(prepared, byte_size=byte_size, sha256=sha256):
            self.ledger.update_artifact_publication(
                publication_id,
                state="failed",
                error_code="ARTIFACT_PREPARED_IDENTITY_LOST",
                error_message="prepared artifact is missing or its identity changed",
            )
            return "failed"

        self._flush(prepared)
        try:
            self._replace_with_retry(prepared, destination)
            self._flush_directory(destination.parent)
        except PermissionError as exc:
            self.ledger.update_artifact_publication(
                publication_id,
                state="destination_locked",
                error_code="ARTIFACT_DESTINATION_LOCKED",
                error_message=self._lock_diagnostics(prepared, destination, exc),
            )
            return "destination_locked"

        if not self._matches_identity(destination, byte_size=byte_size, sha256=sha256):
            self.ledger.update_artifact_publication(
                publication_id,
                state="failed",
                error_code="ARTIFACT_VERIFY_FAILED",
                error_message="published artifact identity changed during recovery",
            )
            return "failed"
        self.ledger.update_artifact_publication(publication_id, state="completed")
        return "completed"

    def _replace_with_retry(self, prepared: Path, destination: Path) -> None:
        for delay in (*self.retry_delays, None):
            try:
                atomic_replace(prepared, destination)
                return
            except PermissionError:
                if delay is None:
                    raise
                self.sleeper(delay)

    @staticmethod
    def _flush(path: Path) -> None:
        with path.open("r+b") as stream:
            os.fsync(stream.fileno())

    @staticmethod
    def sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @classmethod
    def _matches_identity(cls, path: Path, *, byte_size: int, sha256: str) -> bool:
        try:
            return (
                path.is_file()
                and path.stat().st_size == byte_size
                and cls.sha256(path) == sha256
            )
        except OSError:
            return False

    @staticmethod
    def _flush_directory(directory: Path) -> None:
        """Best-effort directory sync; Windows may reject opening directories."""

        descriptor: int | None = None
        try:
            descriptor = os.open(directory, os.O_RDONLY)
            os.fsync(descriptor)
        except OSError:
            return
        finally:
            if descriptor is not None:
                os.close(descriptor)
