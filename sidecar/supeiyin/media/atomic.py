from __future__ import annotations

import os
import time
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
