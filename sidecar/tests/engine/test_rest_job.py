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
async def test_rest_job_recovers_failed_chunk_by_splitting_text(tmp_path: Path) -> None:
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
async def test_rest_job_retries_recovery_part_after_network_read_error(tmp_path: Path) -> None:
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
            if recovery_attempts == 1:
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
    chunks = repository.list_chunks(job.id)

    assert result.status == JobStatus.COMPLETED
    assert primary_attempts == 3
    assert recovery_attempts == 2
    assert chunks[0].status.value == "completed"
