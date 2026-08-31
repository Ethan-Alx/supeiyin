from __future__ import annotations

import asyncio

import pytest

from supeiyin.engine.gates import EndpointHealthRegistry


@pytest.mark.asyncio
async def test_endpoint_health_shares_and_reduces_limit_after_network_pressure() -> None:
    registry = EndpointHealthRegistry(
        failure_threshold=2,
        recovery_successes=2,
        cooldown_seconds=0,
    )
    active = 0
    peak = 0

    async def request() -> None:
        nonlocal active, peak
        async with registry.slot("key:region:voice", 4):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1

    await asyncio.gather(*(request() for _ in range(4)))
    assert peak == 4
    registry.record_failure("key:region:voice", error="断流")
    registry.record_failure("key:region:voice", error="429")
    assert registry.snapshot("key:region:voice")["current_limit"] == 2

    registry.record_success("key:region:voice", duration_seconds=1.0)
    registry.record_success(
        "key:region:voice",
        duration_seconds=2.0,
        first_byte_seconds=0.25,
    )
    snapshot = registry.snapshot("key:region:voice")
    assert snapshot["current_limit"] == 3
    assert snapshot["p50_request_seconds"] == 1.5
    assert snapshot["success_rate"] == 0.5
    assert snapshot["p50_first_byte_seconds"] == 0.25


@pytest.mark.asyncio
async def test_endpoint_health_cooldown_does_not_cancel_inflight_requests() -> None:
    registry = EndpointHealthRegistry(
        failure_threshold=1,
        cooldown_seconds=0.05,
        max_cooldown_seconds=0.05,
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def long_request() -> None:
        async with registry.slot("endpoint", 1):
            entered.set()
            await release.wait()

    running = asyncio.create_task(long_request())
    await entered.wait()
    registry.record_failure("endpoint", error="断流")
    release.set()
    await running

    start = asyncio.get_running_loop().time()
    async with registry.slot("endpoint", 1):
        pass
    assert asyncio.get_running_loop().time() - start >= 0.045
