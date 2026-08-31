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
    semaphore: asyncio.Semaphore
    lock: asyncio.Lock
    waiting: int = 0
    active: int = 0


_GATE: _SubtitleWorkerGate | None = None


def _gate() -> _SubtitleWorkerGate:
    global _GATE
    if _GATE is None:
        _GATE = _SubtitleWorkerGate(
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
    try:
        async with gate.lock:
            gate.waiting = max(0, gate.waiting - 1)
            gate.active += 1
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
            gate.active = max(0, gate.active - 1)
        gate.semaphore.release()
