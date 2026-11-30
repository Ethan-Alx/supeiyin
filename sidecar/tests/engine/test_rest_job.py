import asyncio
import hashlib
import time
import wave
from pathlib import Path

import pytest

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.domain.models import (
    AzureAccount,
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    SubtitleStatus,
    TtsMode,
    VoiceSettings,
)
from supeiyin.engine.errors import NetworkReadError
from supeiyin.engine.gates import SchedulerGates
from supeiyin.engine.rest import RestResult
from supeiyin.engine.rest_job import RestJobRunner, rest_concurrency_for_voice
from supeiyin.engine.scheduler import JobControl
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.service import SubtitleResult


class MemoryKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


@pytest.mark.asyncio
async def test_rest_job_slow_credential_read_does_not_block_service_loop(
    tmp_path: Path,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("First sentence.", encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")

    class SlowMissingKeyring(MemoryKeyring):
        def get_password(self, service: str, username: str) -> str | None:
            time.sleep(0.3)
            return None

    credentials = CredentialStore(
        service="SuPeiYin-Test",
        backend=SlowMissingKeyring(),
    )
    account = AzureAccount.new(
        display_name="account",
        region="southeastasia",
        credential_id="slow-missing-credential",
    )
    repository.create_account(account)
    job = Job.new(
        JobCreate(
            display_name="slow credential read",
            mode=TtsMode.REST,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-KaiNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)
    runner = RestJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        synthesizer_factory=lambda _key, _region: None,
        defer_subtitles=True,
    )

    started = time.perf_counter()
    task = asyncio.create_task(runner.run(job.id, JobControl()))
    await asyncio.sleep(0.05)
    service_loop_delay = time.perf_counter() - started
    with pytest.raises(RuntimeError, match="credential is missing"):
        await task

    assert service_loop_delay < 0.15


def write_wav(path: Path, duration_seconds: float = 0.2) -> None:
    sample_rate = 24_000
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(sample_rate)
        stream.writeframes(b"\0\0" * int(sample_rate * duration_seconds))


@pytest.mark.asyncio
async def test_rest_job_runs_to_completed_and_is_idempotent(tmp_path: Path) -> None:
    source = tmp_path / "story.txt"
    source.write_text("第一句。第二句。" * 100, encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    backend = MemoryKeyring()
    credentials = CredentialStore(service="SuPeiYin-Test", backend=backend)
    credential_id = credentials.put("azure-secret")
    account = AzureAccount.new(
        display_name="账号",
        region="southeastasia",
        credential_id=credential_id,
    )
    repository.create_account(account)
    job = Job.new(
        JobCreate(
            display_name="完整 REST 测试",
            mode=TtsMode.REST,
            language="zh-CN",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="zh-CN-XiaoqiuNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)
    calls: list[str] = []

    class FakeSynthesizer:
        async def synthesize(
            self,
            *,
            ssml: str,
            output_path: Path,
            output_format,
            progress_callback=None,
        ):
            calls.append(ssml)
            write_wav(output_path)
            if progress_callback is not None:
                progress_callback(output_path.stat().st_size)
            return RestResult(output_path, output_path.stat().st_size, "request-1", 0.01)

    def factory(api_key: str, region: str):
        assert (api_key, region) == ("azure-secret", "southeastasia")
        return FakeSynthesizer()

    class FakeSubtitleService:
        def __init__(self) -> None:
            self.calls: list[tuple[Path, list[str]]] = []

        async def generate(self, *, job, chunks, merged_path: Path, srt_path: Path, **_kwargs):
            self.calls.append((merged_path, [chunk.text for chunk in chunks]))
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\n第一句。\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={"source_coverage": 1.0},
                message="fake alignment completed",
            )

    subtitles = FakeSubtitleService()
    runner = RestJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        synthesizer_factory=factory,
        subtitle_service=subtitles,
        defer_subtitles=True,
    )

    first = await runner.run(job.id, JobControl())
    call_count = len(calls)
    second = await runner.run(job.id, JobControl())

    assert first.status == JobStatus.COMPLETED
    assert second.status == JobStatus.COMPLETED
    assert len(calls) == call_count
    assert first.merged_path and first.merged_path.is_file()
    assert first.srt_path is None
    assert first.zip_path is None
    assert first.subtitle_source is None
    assert first.subtitle_status == SubtitleStatus.PENDING
    assert subtitles.calls == []
    assert [chunk.ssml_sha256 for chunk in repository.list_chunks(job.id)] == [
        hashlib.sha256(ssml.encode("utf-8")).hexdigest() for ssml in calls
    ]
    publications = repository.list_artifact_publications(job.id)
    assert len(publications) == 1
    assert publications[0]["artifact_kind"] == "audio"
    assert publications[0]["state"] == "completed"
    assert Path(str(publications[0]["destination_path"])) == first.merged_path


@pytest.mark.asyncio
async def test_rest_job_skips_subtitle_service_when_subtitles_disabled(tmp_path: Path) -> None:
    source = tmp_path / "story.txt"
    source.write_text("First sentence. Second sentence.", encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    backend = MemoryKeyring()
    credentials = CredentialStore(service="SuPeiYin-Test", backend=backend)
    credential_id = credentials.put("azure-secret")
    account = AzureAccount.new(
        display_name="account",
        region="southeastasia",
        credential_id=credential_id,
    )
    repository.create_account(account)
    job = Job.new(
        JobCreate(
            display_name="no subtitles",
            mode=TtsMode.REST,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
            subtitle_requested=False,
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)

    class FakeSynthesizer:
        async def synthesize(
            self,
            *,
            output_path: Path,
            progress_callback=None,
            **_kwargs,
        ):
            write_wav(output_path)
            if progress_callback is not None:
                progress_callback(output_path.stat().st_size)
            return RestResult(output_path, output_path.stat().st_size, "request-1", 0.01)

    class FailingSubtitleService:
        async def generate(self, **_kwargs):
            raise AssertionError("subtitle service should not run")

    runner = RestJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        synthesizer_factory=lambda _api_key, _region: FakeSynthesizer(),
        subtitle_service=FailingSubtitleService(),
    )

    result = await runner.run(job.id, JobControl())

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_requested is False
    assert result.subtitle_status == SubtitleStatus.SKIPPED
    assert result.subtitle_source is None
    assert result.srt_path is None
    assert result.merged_path and result.merged_path.is_file()


def test_rest_concurrency_is_voice_aware() -> None:
    assert rest_concurrency_for_voice("zh-CN-XiaoqiuNeural") == (2, 1)
    assert rest_concurrency_for_voice("en-US-JennyNeural") == (5, 2)
    assert rest_concurrency_for_voice("en-US-Jenny:DragonHDLatestNeural") == (2, 2)
    assert rest_concurrency_for_voice("en-US-Iris:MAI-Voice-2") == (3, 2)
    assert rest_concurrency_for_voice("en-US-Jasper:MAI-Voice-1") == (3, 2)


@pytest.mark.asyncio
async def test_exhausted_rest_chunks_end_in_recoverable_failed_state(tmp_path: Path) -> None:
    source = tmp_path / "story.txt"
    source.write_text("A retryable request must not crash the worker.", encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    backend = MemoryKeyring()
    credentials = CredentialStore(service="SuPeiYin-Test", backend=backend)
    credential_id = credentials.put("azure-secret")
    account = AzureAccount.new(
        display_name="account",
        region="southeastasia",
        credential_id=credential_id,
    )
    repository.create_account(account)
    job = Job.new(
        JobCreate(
            display_name="recoverable REST",
            mode=TtsMode.REST,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)
    attempts = 0

    class FailingSynthesizer:
        async def synthesize(self, **_kwargs):
            nonlocal attempts
            attempts += 1
            raise NetworkReadError("incomplete chunked read")

    runner = RestJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        synthesizer_factory=lambda _api_key, _region: FailingSynthesizer(),
    )

    result = await runner.run(job.id, JobControl())

    assert attempts >= 3
    assert result.status == JobStatus.RECOVERABLE_FAILED
    assert result.error_code == "INCOMPLETE_CHUNKS"


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["wav", "html", "unexpected_error"])
async def test_rest_job_recovers_failed_chunk_by_splitting_text(
    tmp_path: Path, response: str,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("First sentence. " * 260, encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    backend = MemoryKeyring()
    credentials = CredentialStore(service="SuPeiYin-Test", backend=backend)
    credential_id = credentials.put("azure-secret")
    account = AzureAccount.new(
        display_name="account",
        region="southeastasia",
        credential_id=credential_id,
    )
    repository.create_account(account)
    job = Job.new(
        JobCreate(
            display_name="split recovery",
            mode=TtsMode.REST,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)
    primary_attempts = 0
    recovery_attempts = 0
    recovery_states: list[tuple[str, str | None]] = []

    class SplitRecoverySynthesizer:
        async def synthesize(self, *, output_path: Path, **_kwargs):
            nonlocal primary_attempts, recovery_attempts
            if ".recovery-" not in output_path.name:
                primary_attempts += 1
                raise NetworkReadError("incomplete chunked read")
            recovery_attempts += 1
            current = repository.list_chunks(job.id)[0]
            recovery_states.append((current.status.value, current.request_id))
            if response == "unexpected_error":
                _kwargs["progress_callback"](128)
                raise RuntimeError("transport unexpectedly stopped")
            write_wav(output_path, duration_seconds=0.05)
            if response == "html":
                output_path.write_bytes(b"<html>not audio</html>")
            return RestResult(
                output_path,
                output_path.stat().st_size,
                f"recovery-{recovery_attempts}",
                0.01,
            )

    class FakeSubtitleService:
        async def generate(self, *, srt_path: Path, **_kwargs):
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\nFirst sentence.\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={"source_coverage": 1.0},
                message="fake alignment completed",
            )

    runner = RestJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        synthesizer_factory=lambda _api_key, _region: SplitRecoverySynthesizer(),
        subtitle_service=FakeSubtitleService(),
    )

    result = await runner.run(job.id, JobControl())
    chunks = repository.list_chunks(job.id)

    if response != "wav":
        assert result.status == JobStatus.RECOVERABLE_FAILED
        attempts = repository.list_stage_attempts(job.id, stage="rest_recovery_part")
        assert len(attempts) == 1
        assert attempts[0].status == "failed_terminal"
        assert attempts[0].error_code == (
            "REST_RECOVERY_FAILED" if response == "unexpected_error"
            else "REST_RECOVERY_AUDIO_INVALID"
        )
        events = repository.list_account_usage_events(account.id, job_id=job.id)
        assert len(events) == 1
        assert events[0].charge_basis == "possibly_charged"
        return

    assert result.status == JobStatus.COMPLETED
    assert primary_attempts == 3
    assert recovery_attempts > 1
    assert recovery_states
    assert all(status == "running" for status, _request in recovery_states)
    assert all(
        request and request.startswith("rest_recovery_part:")
        for _status, request in recovery_states
    )
    assert len(chunks) == 1
    assert chunks[0].status.value == "completed"
    assert chunks[0].request_id.startswith("rest_recovery_split:")


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_after_exhaustion", [False, True])
async def test_rest_job_retries_recovery_part_after_network_read_error(
    tmp_path: Path,
    resume_after_exhaustion: bool,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("A short sentence for recovery.", encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    backend = MemoryKeyring()
    credentials = CredentialStore(service="SuPeiYin-Test", backend=backend)
    credential_id = credentials.put("azure-secret")
    account = AzureAccount.new(
        display_name="账号",
        region="southeastasia",
        credential_id=credential_id,
    )
    repository.create_account(account)
    job = Job.new(
        JobCreate(
            display_name="recovery retry",
            mode=TtsMode.REST,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)
    primary_attempts = 0
    recovery_attempts = 0

    class RecoveryRetrySynthesizer:
        async def synthesize(self, *, output_path: Path, **_kwargs):
            nonlocal primary_attempts, recovery_attempts
            if ".recovery-" not in output_path.name:
                primary_attempts += 1
                raise NetworkReadError("primary failed")
            recovery_attempts += 1
            if recovery_attempts <= (3 if resume_after_exhaustion else 1):
                _kwargs["progress_callback"](128)
                raise NetworkReadError("recovery transient failure")
            write_wav(output_path, duration_seconds=0.05)
            return RestResult(
                output_path,
                output_path.stat().st_size,
                f"recovery-{recovery_attempts}",
                0.01,
            )

    class FakeSubtitleService:
        async def generate(self, *, srt_path: Path, **_kwargs):
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\nA short sentence for recovery.\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={"source_coverage": 1.0},
                message="fake alignment completed",
            )

    runner = RestJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        synthesizer_factory=lambda _api_key, _region: RecoveryRetrySynthesizer(),
        subtitle_service=FakeSubtitleService(),
    )

    result = await runner.run(job.id, JobControl())
    if resume_after_exhaustion:
        assert result.status == JobStatus.RECOVERABLE_FAILED
        repository.reset_failed_chunks(job.id)
        result = repository.get_job(job.id)
        result.transition(JobStatus.QUEUED)
        repository.save_job(result)
        result = await runner.run(job.id, JobControl())
    chunks = repository.list_chunks(job.id)

    assert result.status == JobStatus.COMPLETED
    assert primary_attempts == (6 if resume_after_exhaustion else 3)
    assert recovery_attempts == (4 if resume_after_exhaustion else 2)
    assert chunks[0].status.value == "completed"
    attempts = [
        item
        for item in repository.list_stage_attempts(job.id)
        if item.stage == "rest_recovery_part"
    ]
    assert len(attempts) == recovery_attempts
    assert sum(item.status == "completed" for item in attempts) == 1
    assert all(item.safe_details["source_span"] == {"start": 0, "end": 30} for item in attempts)
    events = [
        item
        for item in repository.list_account_usage_events(account.id, job_id=job.id)
        if item.mode == "recovery"
    ]
    assert len(events) == recovery_attempts
    assert sum(item.charge_basis == "possibly_charged" for item in events) == recovery_attempts - 1
    assert {item.physical_attempt_id for item in events} == {item.id for item in attempts}


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", [
    "later_failure", "before_usage", "before_parent_commit", "cancel_second_part",
    "changed_audio", "changed_ssml_receipt", "external_source", "changed_receipt", "long_history",
])
async def test_rest_job_resume_reuses_completed_recovery_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str,
) -> None:
    monkeypatch.setattr("supeiyin.engine.rest_job.REST_RECOVERY_ATTEMPTS", 1)
    source = tmp_path / "story.txt"
    source.write_text("First sentence. " * 260, encoding="utf-8")
    class ProcessExit(BaseException):
        pass

    class InterruptedRepository(Repository):
        def record_usage_event(self, **kwargs):
            if interruption == "before_usage" and kwargs["scope"] == "rest-recovery-0001-01":
                raise ProcessExit()
            return super().record_usage_event(**kwargs)

        def save_chunk(self, chunk):
            if interruption == "before_parent_commit" and chunk.status.value == "completed":
                raise ProcessExit()
            return super().save_chunk(chunk)

    repository = InterruptedRepository(tmp_path / "jobs.db")
    credentials = CredentialStore(service="SuPeiYin-Test", backend=MemoryKeyring())
    account = AzureAccount.new(
        display_name="account", region="southeastasia",
        credential_id=credentials.put("test-secret"),
    )
    repository.create_account(account)
    job = Job.new(JobCreate(
        display_name="resume partial recovery", mode=TtsMode.REST,
        language="en-US", account_id=account.id, region=account.region,
        voice=VoiceSettings(
            short_name="en-US-JennyNeural",
            output_format=OutputFormat.WAV_24K_16BIT_MONO,
        ),
        input_path=source, output_dir=tmp_path / "output",
        subtitle_requested=False,
    ))
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)
    if interruption == "long_history":
        for index in range(205):
            repository.record_stage_attempt(
                job_id=job.id, stage="earlier_stage", status="completed", attempt=index + 1,
            )
    calls: list[str] = []
    fail_second_part = True

    class Synthesizer:
        async def synthesize(self, *, output_path: Path, **_kwargs):
            calls.append(output_path.name)
            if ".recovery-" not in output_path.name:
                raise NetworkReadError("primary failed")
            running = repository.list_stage_attempts(
                job.id, stage="rest_recovery_part", status="running",
            )
            assert len(running) == 1  # Identity is durable before the network request.
            assert running[0].id
            if "recovery-02" in output_path.name and fail_second_part:
                if interruption not in {
                    "before_usage", "before_parent_commit", "cancel_second_part",
                }:
                    raise NetworkReadError("second recovery part failed")
                if interruption == "cancel_second_part":
                    _kwargs["progress_callback"](128)
                    raise asyncio.CancelledError()
            write_wav(output_path, duration_seconds=0.05)
            return RestResult(output_path, output_path.stat().st_size,
                              f"request-{len(calls)}", 0.01)

    def new_runner(repo):
        return RestJobRunner(
            repository=repo, credentials=credentials, jobs_root=tmp_path / "job-data",
            gates=SchedulerGates(global_jobs=2, per_key_jobs=2, per_key_requests=2),
            synthesizer_factory=lambda _key, _region: Synthesizer(),
        )

    if interruption not in {"before_usage", "before_parent_commit", "cancel_second_part"}:
        first = await new_runner(repository).run(job.id, JobControl())
        assert first.status == JobStatus.RECOVERABLE_FAILED
    else:
        expected = asyncio.CancelledError if interruption == "cancel_second_part" else ProcessExit
        with pytest.raises(expected):
            await new_runner(repository).run(job.id, JobControl())
    if interruption == "cancel_second_part":
        cancelled = [item for item in repository.list_stage_attempts(job.id)
                     if item.stage == "rest_recovery_part" and item.status == "interrupted"]
        assert len(cancelled) == 1
        assert cancelled[0].safe_details["received_bytes"] == 128
    first_part = tmp_path / "job-data" / job.id / "chunks" / "0001.recovery-01.wav"
    first_hash = hashlib.sha256(first_part.read_bytes()).hexdigest()
    first_receipt = repository.list_stage_attempts(
        job.id, stage="rest_recovery_part", status="completed",
    )[0]
    previous_calls = len(calls)
    fail_second_part = False
    # Recreate the repository and runner: reuse must be durable, not in-memory.
    repository = Repository(tmp_path / "jobs.db")
    repository.recover_after_process_start()
    repository.reset_failed_chunks(job.id)
    resumed = repository.get_job(job.id)
    invalidated = interruption.startswith("changed_")
    if interruption == "changed_audio":
        data = bytearray(first_part.read_bytes())
        data[-1] = 1  # Valid WAV, identical duration/size, different PCM content.
        first_part.write_bytes(data)
    elif interruption == "external_source":
        source.write_text("This is a different manuscript.", encoding="utf-8")
    elif interruption in {"changed_receipt", "changed_ssml_receipt"}:
        altered = dict(first_receipt.safe_details)
        if interruption == "changed_receipt":
            altered["source_span"] = {"start": 99, "end": 100}
        else:
            altered["ssml_sha256"] = "0" * 64
        repository.record_stage_attempt(
            job_id=job.id, stage="rest_recovery_part", status="completed",
            attempt_id=first_receipt.id, safe_details=altered,
        )
    if resumed.status != JobStatus.QUEUED:
        resumed.transition(JobStatus.QUEUED)
    repository.save_job(resumed)
    result = await new_runner(repository).run(job.id, JobControl())

    assert result.status == JobStatus.COMPLETED
    assert calls[previous_calls:] == (
        ["0001.wav"] * 3 + [f"0001.recovery-{index:02d}.wav" for index in (1, 2, 3)]
        if invalidated else [] if interruption == "before_parent_commit"
        else ["0001.recovery-02.wav", "0001.recovery-03.wav"]
    )
    assert hashlib.sha256(first_part.read_bytes()).hexdigest() == first_hash
    events = repository.list_account_usage_events(account.id, job_id=job.id)
    assert sum(event.physical_attempt_id == first_receipt.id for event in events) == 1
    completed = repository.list_stage_attempts(
        job.id, stage="rest_recovery_part", status="completed",
    )
    assert len(completed) == (4 if invalidated else 3)
