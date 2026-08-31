"""One explicit ASGI lifespan seam for the Sidecar's long-lived resources."""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

LifecycleHook = Callable[[], Awaitable[None] | None]


class LifecycleRegistry:
    """Collect startup/shutdown hooks before the ASGI lifespan begins.

    FastAPI 0.139 removed the application-level ``add_event_handler`` method.
    Keeping registration behind this small module prevents API assembly and the
    executable factory from depending on Starlette's deprecated event surface.
    Shutdown runs in reverse acquisition order so the job manager stops before
    its named-pipe transport and diagnostics monitor.
    """

    def __init__(self) -> None:
        self._startup: list[LifecycleHook] = []
        self._shutdown: list[LifecycleHook] = []
        self._running = False

    def add_startup(self, hook: LifecycleHook) -> None:
        self._ensure_mutable()
        self._startup.append(hook)

    def add_shutdown(self, hook: LifecycleHook) -> None:
        self._ensure_mutable()
        self._shutdown.append(hook)

    def _ensure_mutable(self) -> None:
        if self._running:
            raise RuntimeError("Sidecar lifecycle hooks cannot change while running")

    @staticmethod
    async def _call(hook: LifecycleHook) -> None:
        result = hook()
        if inspect.isawaitable(result):
            await result

    @asynccontextmanager
    async def lifespan(self, _app: Any) -> AsyncIterator[None]:
        if self._running:
            raise RuntimeError("Sidecar lifespan is already running")
        self._running = True
        try:
            for hook in self._startup:
                await self._call(hook)
            yield
        finally:
            failures: list[BaseException] = []
            for hook in reversed(self._shutdown):
                try:
                    await self._call(hook)
                except BaseException as exc:  # finish every owned resource
                    failures.append(exc)
            self._running = False
            if failures:
                raise ExceptionGroup("Sidecar shutdown hooks failed", failures)
