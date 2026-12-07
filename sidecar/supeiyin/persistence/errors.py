from __future__ import annotations


class ConcurrentUpdateError(RuntimeError):
    """Raised when a stale job aggregate attempts to overwrite a newer revision."""
