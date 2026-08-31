from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager


class StartupTimingRecorder:
    """Thread-safe, privacy-safe timings for startup resource stages."""

    schema_version = 1

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stages: dict[str, dict[str, float | int]] = {}
        self._first_request_claimed = False

    @contextmanager
    def measure(self, stage: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.record(stage, (time.perf_counter() - started) * 1000)

    def record(self, stage: str, elapsed_ms: float) -> None:
        value = max(0.0, float(elapsed_ms))
        with self._lock:
            current = self._stages.get(stage)
            if current is None:
                self._stages[stage] = {
                    "count": 1,
                    "latest_ms": value,
                    "total_ms": value,
                    "min_ms": value,
                    "max_ms": value,
                }
                return
            current["count"] = int(current["count"]) + 1
            current["latest_ms"] = value
            current["total_ms"] = float(current["total_ms"]) + value
            current["min_ms"] = min(float(current["min_ms"]), value)
            current["max_ms"] = max(float(current["max_ms"]), value)

    def claim_first_request(self) -> bool:
        with self._lock:
            if self._first_request_claimed:
                return False
            self._first_request_claimed = True
            return True

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            stages = {
                name: {
                    **values,
                    "average_ms": (
                        float(values["total_ms"]) / int(values["count"])
                    ),
                }
                for name, values in self._stages.items()
            }
        return {"schema_version": self.schema_version, "stages": stages}
