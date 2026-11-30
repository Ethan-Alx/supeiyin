from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass


def _worker_count() -> int:
    try:
        return max(1, int(os.getenv("SUPEIYIN_SUBTITLE_WORKERS", "1")))
    except ValueError:
        return 1


@dataclass
class _SubtitleWorkerGate:
    loop: asyncio.AbstractEventLoop
    semaphore: asyncio.Semaphore
    lock: asyncio.Lock
    waiting: int = 0
    active: int = 0


_GATE: _SubtitleWorkerGate | None = None
_LAYOUT_GATE: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


async def _run_layout(build, **options):
    """Bound CPU/memory work without blocking API, cancellation or heartbeats."""
    global _LAYOUT_GATE
    loop = asyncio.get_running_loop()
    if _LAYOUT_GATE is None or _LAYOUT_GATE[0] is not loop:
        _LAYOUT_GATE = (loop, asyncio.Semaphore(2))
    async with _LAYOUT_GATE[1]:
        work = asyncio.create_task(asyncio.to_thread(build, **options))
        cancelled = False
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                # The synchronous calculation cannot be cancelled halfway.
                # Keep its reservation until it finishes; never publish it.
                cancelled = True
        if cancelled:
            # Retrieve any worker error before propagating cancellation.
            if not work.cancelled():
                work.exception()
            raise asyncio.CancelledError()
        return work.result()


def _gate() -> _SubtitleWorkerGate:
    global _GATE
    loop = asyncio.get_running_loop()
    if _GATE is None or _GATE.loop is not loop:
        _GATE = _SubtitleWorkerGate(
            loop=loop,
            semaphore=asyncio.Semaphore(_worker_count()),
            lock=asyncio.Lock(),
        )
    return _GATE


@asynccontextmanager
async def subtitle_worker_slot(
    progress_callback: Callable[[dict[str, object]], None] | None = None,
) -> AsyncIterator[None]:
    gate = _gate()
    async with gate.lock:
        gate.waiting += 1
        queue_position = gate.waiting
        active = gate.active
    acquired = False
    registered_active = False
    try:
        if progress_callback is not None:
            progress_callback(
                {
                    "stage": "waiting_subtitle_slot",
                    "event": "queued",
                    "message": "waiting for local subtitle worker",
                    "queue_position": queue_position,
                    "active_workers": active,
                    "max_workers": _worker_count(),
                }
            )
        await gate.semaphore.acquire()
        acquired = True
        async with gate.lock:
            gate.waiting -= 1
            gate.active += 1
            registered_active = True
            queue_position = gate.waiting
            active = gate.active
        if progress_callback is not None:
            progress_callback(
                {
                    "stage": "subtitle_worker_acquired",
                    "event": "started",
                    "message": "local subtitle worker acquired",
                    "queue_position": queue_position,
                    "active_workers": active,
                    "max_workers": _worker_count(),
                }
            )
        yield
    finally:
        async with gate.lock:
            if registered_active:
                gate.active -= 1
            else:
                gate.waiting -= 1
        if acquired:
            gate.semaphore.release()
