from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TypeVar

from supeiyin.domain.models import Chunk, ChunkStatus
from supeiyin.engine.errors import NetworkReadError, TtsError
from supeiyin.engine.gates import EndpointHealthRegistry, SchedulerGates
from supeiyin.persistence.executor import DatabaseExecutor, shared_database_executor
from supeiyin.persistence.repository import Repository

ChunkT = TypeVar("ChunkT")


@dataclass(slots=True)
class AdaptiveConcurrencyPolicy:
    initial_limit: int
    error_threshold: int
    current_limit: int = field(init=False)
    _network_errors: int = field(init=False, default=0)
    _successes: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        if self.initial_limit < 1:
            raise ValueError("initial concurrency limit must be positive")
        if self.error_threshold < 1:
            raise ValueError("network error threshold must be positive")
        self.current_limit = self.initial_limit

    def on_network_error(self) -> int:
        self._network_errors += 1
        self._successes = 0
        if (
            self._network_errors % self.error_threshold == 0
            and self.current_limit > 1
        ):
            self.current_limit -= 1
        return self.current_limit

    def on_success(self) -> int:
        self._successes += 1
        recovery_threshold = max(4, self.current_limit)
        if (
            self.current_limit < self.initial_limit
            and self._successes >= recovery_threshold
        ):
            self.current_limit += 1
            self._successes = 0
            self._network_errors = max(
                0,
                self._network_errors - self.error_threshold,
            )
        return self.current_limit


class JobCancelled(asyncio.CancelledError):
    """Raised at a safe chunk boundary after cancellation is requested."""


class JobControl:
    def __init__(self) -> None:
        self._run_event = asyncio.Event()
        self._run_event.set()
        self._cancelled = False
        self._active_chunks = 0
        self._idle_event = asyncio.Event()
        self._idle_event.set()

    def pause(self) -> None:
        self._run_event.clear()

    def resume(self) -> None:
        self._run_event.set()

    def cancel(self) -> None:
        self._cancelled = True
        self._run_event.set()

    async def before_next_chunk(self) -> None:
        await self._run_event.wait()
        if self._cancelled:
            raise JobCancelled()

    @asynccontextmanager
    async def active_chunk(self):
        self._active_chunks += 1
        self._idle_event.clear()
        try:
            yield
        finally:
            self._active_chunks -= 1
            if self._active_chunks == 0:
                self._idle_event.set()

    async def wait_until_idle(self) -> None:
        await self._idle_event.wait()


class _AdaptiveConcurrencyLimiter:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._active = 0
        self._condition = asyncio.Condition()

    async def set_limit(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("concurrency limit must be positive")
        async with self._condition:
            self._limit = limit
            self._condition.notify_all()

    @asynccontextmanager
    async def slot(self):
        async with self._condition:
            await self._condition.wait_for(lambda: self._active < self._limit)
            self._active += 1
        try:
            yield
        finally:
            async with self._condition:
                self._active -= 1
                self._condition.notify_all()


async def run_chunks(
    chunks: Iterable[ChunkT],
    worker: Callable[[ChunkT], Awaitable[None]],
    control: JobControl,
) -> None:
    for chunk in chunks:
        await control.before_next_chunk()
        async with control.active_chunk():
            await worker(chunk)


async def run_pending_chunks(
    job_id: str,
    *,
    repository: Repository,
    gates: SchedulerGates,
    key_id: str,
    worker: Callable[[Chunk], Awaitable[None]],
    control: JobControl,
    max_attempts: int = 3,
    max_concurrency: int = 1,
    network_error_downgrade_after: int | None = None,
    retry_delay_seconds: float = 1,
    endpoint_health: EndpointHealthRegistry | None = None,
    endpoint_key: str | None = None,
    database_executor: DatabaseExecutor | None = None,
) -> None:
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    if max_concurrency < 1:
        raise ValueError("max_concurrency must be positive")
    if network_error_downgrade_after is not None and network_error_downgrade_after < 1:
        raise ValueError("network_error_downgrade_after must be positive")
    database_executor = database_executor or shared_database_executor()
    stored_chunks = await database_executor.run(repository.list_chunks, job_id)
    pending = [
        chunk
        for chunk in stored_chunks
        if chunk.status != ChunkStatus.COMPLETED
    ]
    eligible_for_attempt = [
        chunk for chunk in pending if chunk.attempt < max_attempts
    ]
    initial_wave_size = min(max_concurrency, len(eligible_for_attempt))
    initial_wave_sequences = {
        chunk.sequence for chunk in eligible_for_attempt[:initial_wave_size]
    }
    initial_wave_barrier = (
        asyncio.Barrier(initial_wave_size) if initial_wave_size > 1 else None
    )
    ordered_chunks = sorted(stored_chunks, key=lambda item: item.sequence)
    source_spans: dict[int, tuple[int, int]] = {}
    source_cursor = 0
    for ordered_chunk in ordered_chunks:
        source_spans[ordered_chunk.sequence] = (
            source_cursor,
            source_cursor + len(ordered_chunk.text),
        )
        source_cursor += len(ordered_chunk.text)
    job = await database_executor.run(repository.get_job, job_id)
    next_index = 0
    index_lock = asyncio.Lock()
    policy_lock = asyncio.Lock()
    limiter = _AdaptiveConcurrencyLimiter(max_concurrency)
    concurrency_policy = (
        AdaptiveConcurrencyPolicy(
            initial_limit=max_concurrency,
            error_threshold=network_error_downgrade_after,
        )
        if network_error_downgrade_after is not None
        else None
    )

    async def next_chunk() -> Chunk | None:
        nonlocal next_index
        await control.before_next_chunk()
        async with index_lock:
            if next_index >= len(pending):
                return None
            chunk = pending[next_index]
            next_index += 1
            return chunk

    async def process_chunk(chunk: Chunk) -> None:
        while chunk.attempt < max_attempts:
            chunk.attempt += 1
            attempt_number = chunk.attempt
            attempt_started_at = datetime.now(UTC)
            chunk.status = ChunkStatus.RUNNING
            chunk.error_code = None
            chunk.error_message = None
            await database_executor.run(repository.save_chunk, chunk)
            if (
                initial_wave_barrier is not None
                and chunk.sequence in initial_wave_sequences
            ):
                # Persist the whole first wave before any provider request is
                # allowed to dominate the very short scheduling window.  This
                # preserves durable RUNNING state and also makes the configured
                # request concurrency real instead of serialising starts behind
                # SQLite executor latency.
                initial_wave_sequences.remove(chunk.sequence)
                await initial_wave_barrier.wait()
            request_started = asyncio.get_running_loop().time()
            try:
                health_slot = (
                    endpoint_health.slot(endpoint_key, max_concurrency)
                    if endpoint_health is not None and endpoint_key
                    else _null_async_context()
                )
                async with limiter.slot(), gates.request_slot(key_id), health_slot:
                    await worker(chunk)
            except TtsError as error:
                # A response that delivered bytes may already have reached Azure.
                # Keep this physical attempt separate from the eventual retry so
                # local usage cannot silently under-report provider-side billing.
                if isinstance(error, NetworkReadError) and chunk.received_bytes > 0:
                    await database_executor.run(
                        repository.record_usage_event,
                        account_id=job.account_id,
                        job_id=job.id,
                        scope=(
                            f"rest-attempt-{chunk.sequence:04d}-"
                            f"{chunk.attempt:02d}"
                        ),
                        text=chunk.text,
                        mode="rest",
                        region=job.region,
                        voice_name=job.voice.short_name,
                        charge_basis="possibly_charged",
                        logical_operation_id=(
                            f"{job.id}:rest-chunk-{chunk.sequence:04d}"
                        ),
                        physical_attempt_id=(
                            f"{job.id}:rest-attempt-{chunk.sequence:04d}-"
                            f"{chunk.attempt:02d}"
                        ),
                    )
                chunk.error_code = error.code
                chunk.error_message = str(error)
                chunk.status = (
                    ChunkStatus.FAILED_RETRYABLE
                    if error.retryable
                    else ChunkStatus.FAILED_TERMINAL
                )
                await database_executor.run(repository.save_chunk, chunk)
                await database_executor.run(repository.refresh_job_counts, job_id)
                await database_executor.run(
                    repository.record_stage_attempt,
                    job_id=job.id,
                    stage="rest_chunk",
                    status="failed_retryable" if error.retryable else "failed_terminal",
                    attempt=attempt_number,
                    provider="azure-rest",
                    started_at=attempt_started_at,
                    finished_at=datetime.now(UTC),
                    elapsed_ms=round(
                        (asyncio.get_running_loop().time() - request_started) * 1000
                    ),
                    safe_details={
                        "chunk_sequence": chunk.sequence,
                        "chunk_id": chunk.chunk_id,
                        "source_text_sha256": chunk.text_sha256,
                        "source_characters": len(chunk.text),
                        "source_span": {
                            "start": source_spans[chunk.sequence][0],
                            "end": source_spans[chunk.sequence][1],
                        },
                        "ssml_sha256": chunk.ssml_sha256,
                        "received_bytes": chunk.received_bytes,
                        "request_id": getattr(error, "request_id", None),
                        "first_byte_ms": (
                            round(
                                (chunk.first_byte_at - chunk.request_started_at).total_seconds()
                                * 1000
                            )
                            if chunk.first_byte_at is not None
                            and chunk.request_started_at is not None
                            else None
                        ),
                        "endpoint_health": (
                            endpoint_health.snapshot(endpoint_key)
                            if endpoint_health is not None and endpoint_key
                            else None
                        ),
                    },
                    error_code=error.code,
                    error_message=str(error),
                    attempt_id=(
                        f"{job.id}:rest_chunk:{chunk.sequence:04d}:{attempt_number:02d}"
                    ),
                )
                if isinstance(error, NetworkReadError) and concurrency_policy is not None:
                    async with policy_lock:
                        await limiter.set_limit(
                            concurrency_policy.on_network_error()
                        )
                if (
                    endpoint_health is not None
                    and endpoint_key
                    and error.retryable
                ):
                    endpoint_health.record_failure(
                        endpoint_key,
                        error=str(error),
                        retry_after_seconds=getattr(error, "retry_after_seconds", None),
                    )
                if not error.retryable or chunk.attempt >= max_attempts:
                    break
                await asyncio.sleep(retry_delay_seconds * (2 ** (chunk.attempt - 1)))
            else:
                if endpoint_health is not None and endpoint_key:
                    endpoint_health.record_success(
                        endpoint_key,
                        duration_seconds=(
                            asyncio.get_running_loop().time() - request_started
                        ),
                        first_byte_seconds=(
                            max(
                                0.0,
                                (
                                    chunk.first_byte_at - chunk.request_started_at
                                ).total_seconds(),
                            )
                            if chunk.first_byte_at is not None
                            and chunk.request_started_at is not None
                            else None
                        ),
                    )
                if concurrency_policy is not None:
                    async with policy_lock:
                        await limiter.set_limit(concurrency_policy.on_success())
                chunk.status = ChunkStatus.COMPLETED
                chunk.error_code = None
                chunk.error_message = None
                await database_executor.run(repository.save_chunk, chunk)
                await database_executor.run(repository.refresh_job_counts, job_id)
                await database_executor.run(
                    repository.record_stage_attempt,
                    job_id=job.id,
                    stage="rest_chunk",
                    status="completed",
                    attempt=attempt_number,
                    provider="azure-rest",
                    started_at=attempt_started_at,
                    finished_at=datetime.now(UTC),
                    elapsed_ms=round(
                        (asyncio.get_running_loop().time() - request_started) * 1000
                    ),
                    safe_details={
                        "chunk_sequence": chunk.sequence,
                        "chunk_id": chunk.chunk_id,
                        "source_text_sha256": chunk.text_sha256,
                        "source_characters": len(chunk.text),
                        "source_span": {
                            "start": source_spans[chunk.sequence][0],
                            "end": source_spans[chunk.sequence][1],
                        },
                        "ssml_sha256": chunk.ssml_sha256,
                        "received_bytes": chunk.received_bytes,
                        "request_id": chunk.request_id,
                        "first_byte_ms": (
                            round(
                                (chunk.first_byte_at - chunk.request_started_at).total_seconds()
                                * 1000
                            )
                            if chunk.first_byte_at is not None
                            and chunk.request_started_at is not None
                            else None
                        ),
                        "endpoint_health": (
                            endpoint_health.snapshot(endpoint_key)
                            if endpoint_health is not None and endpoint_key
                            else None
                        ),
                    },
                    attempt_id=(
                        f"{job.id}:rest_chunk:{chunk.sequence:04d}:{attempt_number:02d}"
                    ),
                )
                break

    async def parallel_worker() -> None:
        while True:
            chunk = await next_chunk()
            if chunk is None:
                return
            async with control.active_chunk():
                await process_chunk(chunk)

    tasks = [
        asyncio.create_task(parallel_worker(), name=f"tts-chunks-{job_id}-{index}")
        for index in range(min(max_concurrency, max(1, len(pending))))
    ]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


@asynccontextmanager
async def _null_async_context():
    yield
