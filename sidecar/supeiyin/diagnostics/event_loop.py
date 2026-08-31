from __future__ import annotations

import asyncio
import threading
from collections import deque
from contextlib import suppress


class EventLoopLagMonitor:
    """Bounded event-loop responsiveness probe for local-service diagnostics."""

    def __init__(self, *, interval_seconds: float = 0.25, max_samples: int = 240) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self.interval_seconds = interval_seconds
        self._samples: deque[float] = deque(maxlen=max_samples)
        self._lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._run(),
                name="supeiyin-event-loop-lag",
            )

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.interval_seconds
        while True:
            await asyncio.sleep(max(0.0, deadline - loop.time()))
            now = loop.time()
            lag_ms = max(0.0, now - deadline) * 1000
            with self._lock:
                self._samples.append(lag_ms)
            deadline = now + self.interval_seconds

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            samples = list(self._samples)
        if not samples:
            return {
                "sample_count": 0,
                "last_ms": None,
                "max_ms": None,
                "p95_ms": None,
                "blocked": False,
            }
        ordered = sorted(samples)
        p95_index = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1))
        return {
            "sample_count": len(samples),
            "last_ms": round(samples[-1], 1),
            "max_ms": round(max(samples), 1),
            "p95_ms": round(ordered[p95_index], 1),
            "blocked": max(samples) >= 1000.0,
        }
