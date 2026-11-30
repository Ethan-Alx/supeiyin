from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

_SHARED_EXECUTOR: DatabaseExecutor | None = None
_SHARED_EXECUTOR_LOCK = threading.Lock()


class DatabaseExecutor:
    """Bounded executor for SQLite work with queue-wait diagnostics."""

    def __init__(self, *, max_workers: int = 6, max_queue: int = 64) -> None:
        self.max_workers = max(1, int(max_workers))
        self.max_queue = max(1, int(max_queue))
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="supeiyin-db",
        )
        self._capacity = threading.BoundedSemaphore(self.max_workers + self.max_queue)
        self._metrics_lock = threading.Lock()
        self._submitted = 0
        self._completed = 0
        self._active = 0
        self._queue_wait_total_ms = 0.0
        self._queue_wait_max_ms = 0.0
        self._execution_total_ms = 0.0
        self._execution_max_ms = 0.0

    async def run(self, callback: Callable[..., Any], /, *args, **kwargs):
        queued_at = time.perf_counter()
        while not self._capacity.acquire(blocking=False):
            await asyncio.sleep(0.005)
        with self._metrics_lock:
            self._submitted += 1
        loop = asyncio.get_running_loop()

        def invoke():
            started = time.perf_counter()
            queue_wait_ms = (started - queued_at) * 1000
            with self._metrics_lock:
                self._active += 1
                self._queue_wait_total_ms += queue_wait_ms
                self._queue_wait_max_ms = max(self._queue_wait_max_ms, queue_wait_ms)
            try:
                return callback(*args, **kwargs)
            finally:
                execution_ms = (time.perf_counter() - started) * 1000
                with self._metrics_lock:
                    self._active -= 1
                    self._completed += 1
                    self._execution_total_ms += execution_ms
                    self._execution_max_ms = max(
                        self._execution_max_ms,
                        execution_ms,
                    )

        try:
            future = self._executor.submit(partial(invoke))
        except BaseException:
            self._capacity.release()
            raise
        # Cancelling an asyncio waiter cannot stop work already running in a
        # thread. Keep its capacity until that work (or queued cancellation)
        # actually completes, otherwise repeated cancellation defeats the bound.
        future.add_done_callback(lambda _completed: self._capacity.release())
        return await asyncio.wrap_future(future, loop=loop)

    def snapshot(self) -> dict[str, object]:
        with self._metrics_lock:
            return {
                "max_workers": self.max_workers,
                "max_queue": self.max_queue,
                "submitted": self._submitted,
                "completed": self._completed,
                "active": self._active,
                "queue_wait_average_ms": round(
                    self._queue_wait_total_ms / max(1, self._submitted), 3
                ),
                "queue_wait_max_ms": round(self._queue_wait_max_ms, 3),
                "execution_average_ms": round(
                    self._execution_total_ms / max(1, self._completed), 3
                ),
                "execution_max_ms": round(self._execution_max_ms, 3),
            }

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=False)


def shared_database_executor() -> DatabaseExecutor:
    global _SHARED_EXECUTOR
    with _SHARED_EXECUTOR_LOCK:
        if _SHARED_EXECUTOR is None:
            _SHARED_EXECUTOR = DatabaseExecutor()
        return _SHARED_EXECUTOR
