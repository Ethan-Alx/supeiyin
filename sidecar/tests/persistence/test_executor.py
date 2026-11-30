from __future__ import annotations

import asyncio
import threading

import pytest

from supeiyin.persistence.executor import DatabaseExecutor


@pytest.mark.asyncio
async def test_database_executor_is_bounded_and_reports_queue_wait() -> None:
    executor = DatabaseExecutor(max_workers=1, max_queue=1)
    release = threading.Event()
    started = threading.Event()

    def blocking() -> str:
        started.set()
        release.wait(timeout=2)
        return "done"

    first = asyncio.create_task(executor.run(blocking))
    await asyncio.to_thread(started.wait, 1)
    second = asyncio.create_task(executor.run(lambda: "second"))
    # Creating a Task does not mean its coroutine has entered the queue. Under
    # build load the event loop can be descheduled until the sleep timer is
    # already due, making the old 20ms assertion measure almost no queue time.
    async def submitted():
        while executor.snapshot()["submitted"] < 2:
            await asyncio.sleep(0)

    await asyncio.wait_for(submitted(), timeout=1)
    await asyncio.sleep(0.02)
    snapshot = executor.snapshot()
    assert snapshot["active"] == 1
    assert snapshot["max_workers"] == 1
    assert snapshot["max_queue"] == 1

    release.set()
    assert await first == "done"
    assert await second == "second"
    final = executor.snapshot()
    assert final["completed"] == 2
    assert final["execution_max_ms"] >= 20
    assert final["queue_wait_max_ms"] >= 20
    executor.shutdown()


@pytest.mark.asyncio
async def test_cancelled_waiter_keeps_capacity_until_running_work_finishes() -> None:
    executor = DatabaseExecutor(max_workers=1, max_queue=1)
    release = threading.Event()
    started = threading.Event()

    def blocking():
        started.set()
        release.wait(2)

    first = asyncio.create_task(executor.run(blocking))
    await asyncio.to_thread(started.wait, 1)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    second = asyncio.create_task(executor.run(lambda: "second"))
    third = asyncio.create_task(executor.run(lambda: "third"))
    try:
        await asyncio.sleep(0.03)
        assert executor.snapshot()["submitted"] == 2
    finally:
        release.set()
        await asyncio.gather(second, third)
        executor.shutdown()
