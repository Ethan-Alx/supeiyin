from __future__ import annotations

import pytest

from supeiyin.api.lifecycle import LifecycleRegistry


@pytest.mark.asyncio
async def test_lifecycle_runs_startup_in_order_and_shutdown_in_reverse_order() -> None:
    events: list[str] = []
    lifecycle = LifecycleRegistry()

    async def async_start() -> None:
        events.append("start-async")

    async def async_stop() -> None:
        events.append("stop-async")

    lifecycle.add_startup(lambda: events.append("start-sync"))
    lifecycle.add_startup(async_start)
    lifecycle.add_shutdown(lambda: events.append("stop-sync"))
    lifecycle.add_shutdown(async_stop)

    async with lifecycle.lifespan(object()):
        events.append("running")

    assert events == [
        "start-sync",
        "start-async",
        "running",
        "stop-async",
        "stop-sync",
    ]


@pytest.mark.asyncio
async def test_lifecycle_rejects_hook_mutation_while_running() -> None:
    lifecycle = LifecycleRegistry()

    async with lifecycle.lifespan(object()):
        with pytest.raises(RuntimeError, match="cannot change"):
            lifecycle.add_startup(lambda: None)
