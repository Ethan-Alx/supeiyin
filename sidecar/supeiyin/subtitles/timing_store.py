"""Durable timing evidence, independent of subtitle layout and publication."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

from supeiyin.media.atomic import atomic_replace

TIMING_STORE_SCHEMA = 1
_MAX_CANDIDATE_BYTES = 32 * 1024 * 1024
_MAX_STORE_BYTES = 128 * 1024 * 1024
_LOCK_STRIPES = tuple(threading.Lock() for _ in range(64))
_CANDIDATE_NAME = re.compile(r"([a-f0-9]{64})\.json")
_PART_NAME = re.compile(r"(?:[a-f0-9]{64}|index)\.[a-f0-9]{32}\.part")


@contextmanager
def _index_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    stripe = _LOCK_STRIPES[hash(str(root.resolve()).casefold()) % len(_LOCK_STRIPES)]
    if not stripe.acquire(timeout=30):
        raise TimeoutError("timing candidate store is busy")
    try:
        with (root / "index.lock").open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            deadline = time.monotonic() + 30
            while True:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "timing candidate store is locked by another process"
                        ) from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                handle.seek(0)
                with suppress(OSError):
                    if os.name == "nt":
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        stripe.release()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def write_atomic_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.part")
    try:
        with temporary.open("wb") as stream:
            stream.write(_encoded(payload))
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class TimingCandidateStore:
    def __init__(self, root: Path, identity: dict[str, object]) -> None:
        self.root = root
        self.identity = identity
        self.index_path = root / "index.json"

    def _entries(self) -> list[str]:
        try:
            if self.index_path.stat().st_size > 64 * 1024:
                return []
            payload = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(payload, dict) or payload.get("schema") != TIMING_STORE_SCHEMA:
            return []
        entries = payload.get("entries")
        if not isinstance(entries, list):
            return []
        return [
            entry
            for entry in entries[-32:]
            if isinstance(entry, str)
            and len(entry) == 64
            and all(char in "0123456789abcdef" for char in entry)
        ]

    def _inventory(self) -> dict[str, tuple[int, int]]:
        """Reconcile the private cache namespace under its exclusive write lock.

        A committed payload can outlive an index crash. Indexing its reserved
        digest filename recovers it; candidates() still verifies bytes, schema,
        scope and input identity before offering it for reuse.
        """
        files = {}
        root = self.root.resolve()
        with os.scandir(self.root) as entries:
            for index, entry in enumerate(entries):
                if index >= 4096:
                    raise OSError("timing candidate capacity scan exceeded 4096 files")
                candidate = _CANDIDATE_NAME.fullmatch(entry.name)
                partial = _PART_NAME.fullmatch(entry.name)
                if not (candidate or partial) or not entry.is_file(follow_symlinks=False):
                    continue
                path = Path(entry.path)
                if path.resolve().parent != root:
                    continue
                if partial:
                    # All candidate/index staging writes hold this lock, so no
                    # active writer can own a matching .part at this point.
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as exc:
                        raise OSError("timing candidate capacity cleanup is blocked") from exc
                else:
                    metadata = entry.stat(follow_symlinks=False)
                    files[candidate.group(1)] = (metadata.st_mtime_ns, metadata.st_size)
        return files

    def _retention_rank(self, digest):
        try:
            with (self.root / f"{digest}.json").open("rb") as stream:
                data = stream.read(_MAX_CANDIDATE_BYTES + 1)
            if len(data) > _MAX_CANDIDATE_BYTES or hashlib.sha256(data).hexdigest() != digest:
                return (False, 0, 0, 0)
            payload = json.loads(data)
            rank = payload.get("mapping_rank")
            if (payload.get("identity") == self.identity and payload.get("scope") == "job"
                    and isinstance(rank, list) and len(rank) == 4
                    and isinstance(rank[0], bool) and all(type(v) is int for v in rank[1:])):
                return tuple(rank)
        except (OSError, ValueError, AttributeError):
            pass
        return (False, 0, 0, 0)

    def save(self, candidate: dict[str, object]) -> str:
        payload = {**candidate, "schema": TIMING_STORE_SCHEMA, "identity": self.identity}
        encoded = _encoded(payload)
        if len(encoded) > _MAX_CANDIDATE_BYTES:
            raise ValueError("timing candidate exceeds 32MiB")
        digest = hashlib.sha256(encoded).hexdigest()
        with _index_lock(self.root):
            files = self._inventory()
            positions = {entry: index for index, entry in enumerate(self._entries())}
            entries = sorted(
                (entry for entry in files if entry != digest),
                key=lambda entry: (files[entry][0], positions.get(entry, -1), entry),
            )
            if len(entries) >= 32 or len(encoded) + sum(files[e][1] for e in entries) > _MAX_STORE_BYTES:
                # A series of weaker/rejected attempts must not evict the best
                # baseline. The service computes this rank from actual mapping;
                # publication still revalidates all retained candidates.
                entries.sort(key=self._retention_rank)
            retained = []
            # Reserve the incoming candidate before publishing it. A locked
            # eviction must not turn successive saves into unbounded disk growth.
            total = len(encoded)
            for entry in reversed(entries):
                size = files[entry][1]
                if len(retained) >= 31 or total + size > _MAX_STORE_BYTES:
                    continue
                retained.append(entry)
                total += size
            evicted = set(entries) - set(retained)
            if evicted:
                previous = retained[::-1] + ([digest] if digest in files else [])
                write_atomic_json(
                    self.index_path, {"schema": TIMING_STORE_SCHEMA, "entries": previous}
                )
                for entry in evicted:
                    path = self.root / f"{entry}.json"
                    if path.is_symlink() or path.resolve().parent != self.root.resolve():
                        raise OSError("timing candidate capacity path changed during cleanup")
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as exc:
                        raise OSError("timing candidate capacity cleanup is blocked") from exc
            write_atomic_json(self.root / f"{digest}.json", payload)
            write_atomic_json(
                self.index_path,
                {"schema": TIMING_STORE_SCHEMA, "entries": retained[::-1] + [digest]},
            )
        return digest

    def candidates(self):
        # Missing media identity is diagnostic evidence only, never reusable.
        if not self.identity.get("audio_sha256"):
            return
        for digest in reversed(self._entries()):
            try:
                with (self.root / f"{digest}.json").open("rb") as stream:
                    data = stream.read(_MAX_CANDIDATE_BYTES + 1)
                if len(data) > _MAX_CANDIDATE_BYTES:
                    continue
                if hashlib.sha256(data).hexdigest() != digest:
                    continue
                payload = json.loads(data)
                if (
                    payload.get("schema") == TIMING_STORE_SCHEMA
                    and payload.get("identity") == self.identity
                    and payload.get("scope") == "job"
                ):
                    yield payload
            except (OSError, ValueError, AttributeError):
                continue
