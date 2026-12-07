from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

_SHARED_EXECUTOR: DatabaseExecutor | None = None
_SHARED_EXECUTOR_LOCK = threading.Lock()


class DatabaseExecutor:
    """Bounded executor for SQLite work with event-driven backpressure."""

    def __init__(self, *, max_workers: int = 6, max_queue: int = 64) -> None:
        self.max_workers = max(1, int(max_workers))
        self.max_queue = max(1, int(max_queue))
        self._limit = self.max_workers + self.max_queue
        self._in_flight = 0
        self._waiters: deque[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = deque()
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="supeiyin-db",
        )
        self._metrics_lock = threading.Lock()
        self._submitted = 0
        self._started = 0
        self._completed = 0
        self._active = 0
        self._queue_wait_total_ms = 0.0
        self._queue_wait_max_ms = 0.0
        self._execution_total_ms = 0.0
        self._execution_max_ms = 0.0

    async def _acquire_slot(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            waiter: asyncio.Future[None] | None = None
            with self._metrics_lock:
                if self._in_flight < self._limit:
                    self._in_flight += 1
                    return
                waiter = loop.create_future()
                self._waiters.append((loop, waiter))
            try:
                await waiter
            except BaseException:
                with self._metrics_lock:
                    if waiter.done() and not waiter.cancelled():
                        # Slot was already granted to this waiter; release it.
                        self._release_slot_locked()
                raise
            return

    def _release_slot_locked(self) -> None:
        while self._waiters:
            waiter_loop, waiter = self._waiters.popleft()
            if waiter.done():
                continue
            if waiter_loop.is_closed():
                continue
            try:
                waiter_loop.call_soon_threadsafe(
                    lambda fut=waiter: None if fut.done() else fut.set_result(None)
                )
                # Ownership of the slot transfers directly to the awakened waiter.
                return
            except RuntimeError:
                continue
        self._in_flight = max(0, self._in_flight - 1)

    def _release_slot(self) -> None:
        with self._metrics_lock:
            self._release_slot_locked()

    async def run(self, callback: Callable[..., Any], /, *args, **kwargs):
        queued_at = time.perf_counter()
        await self._acquire_slot()
        with self._metrics_lock:
            self._submitted += 1
        loop = asyncio.get_running_loop()

        def invoke():
            started = time.perf_counter()
            queue_wait_ms = (started - queued_at) * 1000
            with self._metrics_lock:
                self._started += 1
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
            self._release_slot()
            raise
        # Cancelling an asyncio waiter cannot stop work already running in a
        # thread. Keep its capacity until that work (or queued cancellation)
        # actually completes, otherwise repeated cancellation defeats the bound.
        future.add_done_callback(lambda _completed: self._release_slot())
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
                    self._queue_wait_total_ms / max(1, self._started), 3
                ),
                "queue_wait_max_ms": round(self._queue_wait_max_ms, 3),
                "execution_average_ms": round(
                    self._execution_total_ms / max(1, self._completed), 3
                ),
                "execution_max_ms": round(self._execution_max_ms, 3),
            }

    def shutdown(self, *, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=False)


def shared_database_executor() -> DatabaseExecutor:
    global _SHARED_EXECUTOR
    with _SHARED_EXECUTOR_LOCK:
        if _SHARED_EXECUTOR is None:
            _SHARED_EXECUTOR = DatabaseExecutor()
        return _SHARED_EXECUTOR
