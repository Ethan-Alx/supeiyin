import asyncio
from pathlib import Path

import pytest

from supeiyin.domain.models import (
    Chunk,
    ChunkStatus,
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    TtsMode,
    VoiceSettings,
)
from supeiyin.engine.errors import NetworkReadError
from supeiyin.engine.gates import ConnectionBudget, SchedulerGates
from supeiyin.engine.scheduler import (
    AdaptiveConcurrencyPolicy,
    JobControl,
    run_chunks,
    run_pending_chunks,
)
from supeiyin.persistence.repository import Repository


def create_stored_job(tmp_path: Path) -> tuple[Repository, Job]:
    job = Job.new(
        JobCreate(
            display_name="调度测试",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account-1",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-OnyxTurboMultilingualNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=tmp_path / "story.txt",
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    job.transition(JobStatus.PREPARING)
    job.transition(JobStatus.RUNNING)
    job.total_chunks = 2
    job.completed_chunks = 1
    repository = Repository(tmp_path / "jobs.db")
    repository.create_job(job)
    completed = Chunk.from_text(job.id, 1, "Already done.", "settings")
    completed.status = ChunkStatus.COMPLETED
    pending = Chunk.from_text(job.id, 2, "Needs work.", "settings")
    repository.add_chunks(job.id, [completed, pending])
    return repository, job


def test_adaptive_concurrency_steps_down_instead_of_collapsing_to_one() -> None:
    policy = AdaptiveConcurrencyPolicy(initial_limit=5, error_threshold=2)

    assert policy.on_network_error() == 5
    assert policy.on_network_error() == 4
    assert policy.on_network_error() == 4
    assert policy.on_network_error() == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("skip_sequences", [frozenset({1}), frozenset({1, 2})])
async def test_scheduler_excludes_resumable_parents_before_startup_barrier(
    tmp_path: Path, skip_sequences: frozenset[int],
) -> None:
    repository, job = create_stored_job(tmp_path)
    first = repository.list_chunks(job.id)[0]
    first.status = ChunkStatus.PENDING
    repository.save_chunk(first)
    calls = []

    async def worker(chunk):
        calls.append(chunk.sequence)

    await asyncio.wait_for(run_pending_chunks(
        job.id, repository=repository,
        gates=SchedulerGates(global_jobs=2, per_key_jobs=2, per_key_requests=2),
        key_id="key", worker=worker, control=JobControl(), max_concurrency=5,
        skip_sequences=skip_sequences,
    ), timeout=3)

    assert calls == ([] if 2 in skip_sequences else [2])
    assert repository.list_chunks(job.id)[0].status == ChunkStatus.PENDING
    assert repository.list_chunks(job.id)[0].attempt == 0


def test_adaptive_concurrency_recovers_after_sustained_success() -> None:
    policy = AdaptiveConcurrencyPolicy(initial_limit=5, error_threshold=2)
    policy.on_network_error()
    assert policy.on_network_error() == 4

    assert [policy.on_success() for _ in range(3)] == [4, 4, 4]
    assert policy.on_success() == 5


@pytest.mark.asyncio
async def test_same_key_runs_at_most_five_jobs() -> None:
    gates = SchedulerGates(global_jobs=8, per_key_jobs=5, per_key_requests=5)
    active = 0
    peak = 0

    async def work() -> None:
        nonlocal active, peak
        async with gates.job_slot("shared-key"):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(work() for _ in range(12)))

    assert peak == 5


@pytest.mark.asyncio
async def test_job_gate_reports_waiting_gate_position_and_acquisition() -> None:
    gates = SchedulerGates(global_jobs=1, per_key_jobs=1, per_key_requests=1)
    release_first = asyncio.Event()
    first_started = asyncio.Event()
    observations: list[tuple[str | None, int]] = []

    async def first() -> None:
        async with gates.job_slot("shared-key"):
            first_started.set()
            await release_first.wait()

    async def observe(gate: str | None, position: int) -> None:
        observations.append((gate, position))

    first_task = asyncio.create_task(first())
    await first_started.wait()
    second_task = asyncio.create_task(_enter_observed_job_slot(gates, "shared-key", observe))
    await asyncio.sleep(0)

    assert observations == [("scheduler_job_slot", 1)]
    release_first.set()
    await asyncio.gather(first_task, second_task)
    assert observations[-1] == (None, 0)


async def _enter_observed_job_slot(gates, key_id, observer) -> None:
    async with gates.job_slot(key_id, observer=observer):
        return None


@pytest.mark.asyncio
async def test_rest_requests_share_key_limit_across_jobs() -> None:
    gates = SchedulerGates(global_jobs=10, per_key_jobs=10, per_key_requests=5)
    active = 0
    peak = 0

    async def request() -> None:
        nonlocal active, peak
        async with gates.request_slot("shared-key"):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(request() for _ in range(20)))

    assert peak == 5


@pytest.mark.asyncio
async def test_five_downloads_never_exceed_global_32_connections() -> None:
    budget = ConnectionBudget(32)
    active_connections = 0
    peak_connections = 0

    async def download() -> None:
        nonlocal active_connections, peak_connections
        async with budget.lease(8) as granted:
            active_connections += granted
            peak_connections = max(peak_connections, active_connections)
            await asyncio.sleep(0.01)
            active_connections -= granted

    await asyncio.gather(*(download() for _ in range(5)))

    assert peak_connections == 32


@pytest.mark.asyncio
async def test_pause_finishes_current_chunk_but_starts_no_new_chunk() -> None:
    control = JobControl()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    started: list[int] = []

    async def worker(chunk: int) -> None:
        started.append(chunk)
        if chunk == 1:
            first_started.set()
            await release_first.wait()

    task = asyncio.create_task(run_chunks([1, 2], worker, control))
    await first_started.wait()
    control.pause()
    release_first.set()
    await asyncio.sleep(0.02)

    assert started == [1]
    assert not task.done()

    control.resume()
    await task
    assert started == [1, 2]


@pytest.mark.asyncio
async def test_completed_chunk_is_never_requested_again(tmp_path: Path) -> None:
    repository, job = create_stored_job(tmp_path)
    gates = SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5)
    requested: list[int] = []

    async def worker(chunk: Chunk) -> None:
        requested.append(chunk.sequence)

    await run_pending_chunks(
        job.id,
        repository=repository,
        gates=gates,
        key_id="shared-key",
        worker=worker,
        control=JobControl(),
        retry_delay_seconds=0,
    )

    assert requested == [2]
    assert repository.get_chunk(job.id, 1).status == ChunkStatus.COMPLETED
    assert repository.get_chunk(job.id, 2).status == ChunkStatus.COMPLETED
    assert repository.get_job(job.id).completed_chunks == 2


@pytest.mark.asyncio
async def test_retryable_chunk_error_is_retried_three_times(tmp_path: Path) -> None:
    repository, job = create_stored_job(tmp_path)
    gates = SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5)
    attempts = 0

    async def worker(_chunk: Chunk) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise NetworkReadError()

    await run_pending_chunks(
        job.id,
        repository=repository,
        gates=gates,
        key_id="shared-key",
        worker=worker,
        control=JobControl(),
        retry_delay_seconds=0,
    )

    chunk = repository.get_chunk(job.id, 2)
    assert attempts == 3
    assert chunk.attempt == 3
    assert chunk.status == ChunkStatus.COMPLETED


@pytest.mark.asyncio
async def test_partial_network_read_records_a_possible_charge_attempt(
    tmp_path: Path,
) -> None:
    repository, job = create_stored_job(tmp_path)
    gates = SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5)

    async def worker(chunk: Chunk) -> None:
        chunk.received_bytes = 128
        raise NetworkReadError()

    await run_pending_chunks(
        job.id,
        repository=repository,
        gates=gates,
        key_id="shared-key",
        worker=worker,
        control=JobControl(),
        max_attempts=1,
        retry_delay_seconds=0,
    )

    events = repository.list_account_usage_events(job.account_id, job_id=job.id)
    assert len(events) == 1
    assert events[0].charge_basis == "possibly_charged"
    assert events[0].scope == "rest-attempt-0002-01"

    repository.reset_failed_chunks(job.id)
    await run_pending_chunks(
        job.id,
        repository=repository,
        gates=gates,
        key_id="shared-key",
        worker=worker,
        control=JobControl(),
        max_attempts=1,
        retry_delay_seconds=0,
    )
    events = repository.list_account_usage_events(job.account_id, job_id=job.id)
    assert len(events) == 2
    assert len({event.physical_attempt_id for event in events}) == 2
    attempts = repository.list_stage_attempts(job.id)
    assert len(attempts) == 2
    assert all(item.status == "failed_retryable" for item in attempts)


@pytest.mark.asyncio
async def test_pending_chunks_use_bounded_parallel_workers(tmp_path: Path) -> None:
    repository, job = create_stored_job(tmp_path)
    repository.add_chunks(
        job.id,
        [
            Chunk.from_text(job.id, sequence, f"chunk {sequence}", "settings")
            for sequence in range(3, 12)
        ],
    )
    repository.refresh_job_counts(job.id)
    gates = SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5)
    active = 0
    peak = 0

    async def worker(_chunk: Chunk) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    await run_pending_chunks(
        job.id,
        repository=repository,
        gates=gates,
        key_id="shared-key",
        worker=worker,
        control=JobControl(),
        max_concurrency=5,
        retry_delay_seconds=0,
    )

    assert peak == 5
    assert repository.get_job(job.id).completed_chunks == 11


@pytest.mark.asyncio
async def test_adaptive_rest_concurrency_recovers_all_chunks_after_network_errors(
    tmp_path: Path,
) -> None:
    repository, job = create_stored_job(tmp_path)
    repository.add_chunks(
        job.id,
        [
            Chunk.from_text(job.id, sequence, f"chunk {sequence}", "settings")
            for sequence in range(3, 9)
        ],
    )
    repository.refresh_job_counts(job.id)
    gates = SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5)
    attempts: dict[int, int] = {}
    active = 0
    network_errors = 0

    async def worker(chunk: Chunk) -> None:
        nonlocal active, network_errors
        active += 1
        attempts[chunk.sequence] = attempts.get(chunk.sequence, 0) + 1
        await asyncio.sleep(0.005)
        active -= 1
        if chunk.sequence in {2, 3} and attempts[chunk.sequence] == 1:
            network_errors += 1
            raise NetworkReadError()

    await run_pending_chunks(
        job.id,
        repository=repository,
        gates=gates,
        key_id="shared-key",
        worker=worker,
        control=JobControl(),
        max_concurrency=2,
        network_error_downgrade_after=2,
        retry_delay_seconds=0,
    )

    assert network_errors == 2
    assert repository.get_job(job.id).completed_chunks == 8
    assert attempts[2] == 2
    assert attempts[3] == 2
