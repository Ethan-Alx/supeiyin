from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path


def atomic_replace(
    source: Path,
    destination: Path,
    *,
    attempts: int = 6,
    initial_delay_seconds: float = 0.15,
) -> None:
    """Publish a completed artifact while tolerating short Windows file locks.

    Antivirus/indexer processes can briefly hold a newly-created ``.part`` file
    or the previous destination.  Retrying only the final replace keeps the
    artifact atomic and avoids rerunning synthesis.  A final PermissionError
    includes both paths and the attempt count so the UI/support bundle can tell
    a transient lock from a missing or corrupt artifact.
    """

    source = Path(source)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    attempts = max(1, int(attempts))
    last_error: PermissionError | None = None
    for attempt in range(1, attempts + 1):
        try:
            os.replace(source, destination)
            return
        except PermissionError as exc:
            last_error = exc
            if attempt >= attempts:
                raise PermissionError(
                    f"artifact publish blocked after {attempts} attempts: "
                    f"{source} -> {destination}; {exc}"
                ) from exc
            time.sleep(max(0.0, initial_delay_seconds) * (2 ** (attempt - 1)))
    # The loop always returns or raises; keep a defensive fallback for type
    # checkers and unusual monkeypatched os.replace implementations.
    if last_error is not None:
        raise last_error


def file_sha256(path: Path) -> str:
    """Compute a streaming SHA-256 hex digest for a file without loading it into memory."""

    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_atomic_json(
    path: Path,
    payload: object,
    *,
    indent: int | None = None,
    sort_keys: bool = True,
    allow_nan: bool = False,
) -> None:
    """Atomically write JSON with fsync and a unique temporary part file."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(f".{uuid.uuid4().hex}.part")
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        indent=indent,
        sort_keys=sort_keys,
        allow_nan=allow_nan,
    ).encode("utf-8")
    try:
        with temporary.open("wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
