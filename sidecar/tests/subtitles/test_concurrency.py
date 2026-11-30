import asyncio

import pytest

from supeiyin.subtitles import concurrency


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancel", "callback"])
async def test_abandoned_waiter_does_not_inflate_next_queue_position(monkeypatch, failure):
    monkeypatch.setattr(concurrency, "_GATE", None)
    monkeypatch.setenv("SUPEIYIN_SUBTITLE_WORKERS", "1")
    queued = asyncio.Event()
    positions = []

    def observe(event):
        if event["event"] == "queued":
            queued.set()
            if failure == "callback":
                raise RuntimeError("observer failed")

    async def abandoned():
        async with concurrency.subtitle_worker_slot(observe):
            pytest.fail("first worker is still occupied")

    async def successor():
        async with concurrency.subtitle_worker_slot(positions.append):
            pass

    async with concurrency.subtitle_worker_slot():
        task = asyncio.create_task(abandoned())
        await queued.wait()
        if failure == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
            await task
        next_task = asyncio.create_task(successor())
        await asyncio.sleep(0)
    await next_task
    assert positions[0]["queue_position"] == 1
    assert positions[1]["active_workers"] == 1
    assert positions[1]["queue_position"] == 0
