from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from pathlib import Path

import pytest

from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.engine.gates import EndpointHealthRegistry, SchedulerGates
from supeiyin.engine.scheduler import JobControl, JobPaused
from supeiyin.media.atomic import file_sha256, write_atomic_json
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline, _layout_quality
from supeiyin.text.source_document import SourceDocument


@pytest.mark.asyncio
async def test_job_control_pause_aborts_registered_barrier_without_deadlock() -> None:
    control = JobControl()
    barrier = asyncio.Barrier(2)
    control.register_barrier(barrier)

    async def waiter() -> None:
        await barrier.wait()

    task = asyncio.create_task(waiter())
    await asyncio.sleep(0.02)
    assert not task.done()

    control.pause()
    with pytest.raises(asyncio.BrokenBarrierError):
        await asyncio.wait_for(task, timeout=1.0)


@pytest.mark.asyncio
async def test_job_control_before_next_chunk_raises_job_paused_when_releasing_slot() -> None:
    control = JobControl()
    control.release_slot_on_pause = True
    control.pause()
    with pytest.raises(JobPaused):
        await control.before_next_chunk()


@pytest.mark.asyncio
async def test_pausing_job_releases_global_slot_for_next_job() -> None:
    gates = SchedulerGates(global_jobs=1, per_key_jobs=1)
    entered_second = asyncio.Event()

    async def first_job() -> None:
        control = JobControl()
        control.release_slot_on_pause = True
        async with gates.job_slot("acct-1"):
            control.pause()
            with pytest.raises(JobPaused):
                await control.before_next_chunk()

    async def second_job() -> None:
        async with gates.job_slot("acct-1"):
            entered_second.set()

    await first_job()
    await asyncio.wait_for(second_job(), timeout=1.0)
    assert entered_second.is_set()


@pytest.mark.asyncio
async def test_endpoint_health_registry_wakes_waiters_immediately_on_success() -> None:
    registry = EndpointHealthRegistry(failure_threshold=1, cooldown_seconds=30.0)
    async with registry.slot("region:eastus", initial_limit=2):
        pass
    registry.record_failure("region:eastus", error="503")

    started = time.monotonic()

    async def recover() -> None:
        await asyncio.sleep(0.05)
        registry.record_success("region:eastus")

    recover_task = asyncio.create_task(recover())

    async def acquire() -> None:
        async with registry.slot("region:eastus", initial_limit=2):
            return

    await asyncio.wait_for(acquire(), timeout=1.0)
    await recover_task
    elapsed = time.monotonic() - started
    assert elapsed < 1.0


def test_batch_capability_cache_handles_concurrent_writes_atomically(tmp_path: Path) -> None:
    cache_path = tmp_path / "batch_capabilities.json"
    cache = BatchCapabilityCache(cache_path)
    errors: list[BaseException] = []

    def writer(worker_id: int) -> None:
        try:
            for idx in range(15):
                voice = f"en-US-Voice{worker_id}_{idx}Neural"
                if idx % 2 == 0:
                    cache.mark_supported("eastus", voice, "mp3", reason="ok")
                else:
                    cache.mark_unsupported("eastus", voice, "mp3", reason="nope")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert cache_path.is_file()
    assert not list(tmp_path.glob("*.part"))
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    assert len(data) == 60


def test_source_document_span_lookup_handles_crlf_and_zero_length_spans() -> None:
    raw = "Alpha\r\n\r\nBeta\r\nGamma"
    doc = SourceDocument.from_text(raw, language="en-US")
    assert doc.canonical_text == "Alpha\n\nBeta\nGamma"
    beta_start = doc.canonical_text.index("Beta")
    beta_end = beta_start + len("Beta")
    raw_start, raw_end = doc.raw_span_for_canonical_span(beta_start, beta_end)
    assert raw[raw_start:raw_end] == "Beta"
    empty_start, empty_end = doc.raw_span_for_canonical_span(beta_start, beta_start)
    assert empty_start == empty_end == raw_start


def test_subtitle_layout_quality_and_paragraph_boundary_scaling() -> None:
    paragraphs = [f"Sentence number {i} is clearly spoken here." for i in range(40)]
    source_text = "\n\n".join(paragraphs)
    words = source_text.split()
    timings = [
        RawTiming(text=word, start_ms=i * 350, end_ms=i * 350 + 300)
        for i, word in enumerate(words)
    ]
    total_ms = len(words) * 350 + 500
    doc = SubtitlePipeline().build(
        source_text=source_text,
        language="en-US",
        timings=timings,
        audio_duration_ms=total_ms,
    )
    assert len(doc.cues) >= 20
    started = time.monotonic()
    quality = _layout_quality(
        source_text=source_text,
        language="en-US",
        cues=list(doc.cues),
        audio_duration_ms=total_ms,
        display_profile=SubtitlePipeline().display_profile,
    )
    assert time.monotonic() - started < 1.0
    assert quality["language_unit_break_count"] == 0


def test_canonical_atomic_json_and_file_sha256(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "payload.json"
    write_atomic_json(target, {"b": 2, "a": "中文"})
    assert target.is_file()
    assert not list(target.parent.glob("*.part"))
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": "中文", "b": 2}
    expected_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    assert file_sha256(target) == expected_sha
