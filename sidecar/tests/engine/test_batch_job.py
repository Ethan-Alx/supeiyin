import asyncio
import io
import json
import re
import time
import wave
import zipfile
from pathlib import Path

import pytest

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.alignment.runner import AlignmentResult
from supeiyin.domain.models import (
    AzureAccount,
    Chunk,
    ChunkStatus,
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    SubtitleStatus,
    TtsMode,
    VoiceSettings,
)
from supeiyin.engine.batch import BatchResult
from supeiyin.engine.batch_job import BatchJobRunner, validate_batch_zip_members
from supeiyin.engine.errors import BatchSynthesisError, NetworkConnectError
from supeiyin.engine.gates import ConnectionBudget, SchedulerGates
from supeiyin.engine.scheduler import JobControl
from supeiyin.media.audio import AudioInfo, MergeResult
from supeiyin.media.downloader import DownloadResult
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.pipeline import RawTiming
from supeiyin.subtitles.service import SubtitleService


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
async def test_batch_job_slow_credential_read_does_not_block_service_loop(
    tmp_path: Path,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("First sentence.", encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")

    class SlowKeyring(MemoryKeyring):
        def get_password(self, service: str, username: str) -> str | None:
            time.sleep(0.3)
            return super().get_password(service, username)

    backend = SlowKeyring()
    credential_id = "slow-credential"
    backend.values[("SuPeiYin-Test", credential_id)] = "azure-secret"
    credentials = CredentialStore(service="SuPeiYin-Test", backend=backend)
    account = AzureAccount.new(
        display_name="account",
        region="southeastasia",
        credential_id=credential_id,
    )
    repository.create_account(account)
    job = Job.new(
        JobCreate(
            display_name="slow credential read",
            mode=TtsMode.BATCH,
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

    class StopAfterCredentialRead:
        async def submit(self, _synthesis_id: str, _payload: dict[str, object]) -> None:
            raise RuntimeError("stop after credential read")

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: StopAfterCredentialRead(),
        defer_subtitles=True,
    )

    started = time.perf_counter()
    task = asyncio.create_task(runner.run(job.id, JobControl()))
    await asyncio.sleep(0.05)
    service_loop_delay = time.perf_counter() - started
    with pytest.raises(RuntimeError, match="stop after credential read"):
        await task

    assert service_loop_delay < 0.15


def make_zip(names: list[str]) -> zipfile.ZipFile:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name in names:
            archive.writestr(name, b"payload")
    stream.seek(0)
    return zipfile.ZipFile(stream)


def wav_bytes(duration_seconds: float = 0.8) -> bytes:
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24_000)
        audio.writeframes(b"\0\0" * int(24_000 * duration_seconds))
    return stream.getvalue()


def forced_subtitle_service(tmp_path: Path) -> SubtitleService:
    class FakeAlignment:
        async def align_job(self, *, chunks, **_kwargs):
            timings: list[RawTiming] = []
            offset_ms = 0
            for chunk in chunks:
                words = re.findall(r"\S+", chunk.text)
                duration_ms = int(chunk.duration_ms or 0)
                for index, word in enumerate(words):
                    timings.append(
                        RawTiming(
                            word,
                            offset_ms + round(duration_ms * index / max(1, len(words))),
                            offset_ms + round(duration_ms * (index + 1) / max(1, len(words))),
                        )
                    )
                offset_ms += duration_ms
            return AlignmentResult(tuple(timings), "local_forced_alignment", "aligned")

    return SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "job-data",
    )


@pytest.mark.asyncio
async def test_batch_job_runs_to_completed_with_azure_word_subtitles(tmp_path: Path) -> None:
    text = "第一句。第二句。"
    source = tmp_path / "story.txt"
    source.write_text(text, encoding="utf-8")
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
            display_name="完整 Batch 测试",
            mode=TtsMode.BATCH,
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
    submit_calls = 0

    class FakeBatch:
        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            nonlocal submit_calls
            submit_calls += 1
            assert synthesis_id.startswith("supeiyin-")
            assert payload["properties"]["wordBoundaryEnabled"] is True

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            return BatchResult(synthesis_id, "https://download.example/result.zip", 0.01)

    class FakeDownloader:
        download_calls = 0

        async def download(
            self,
            _url: str,
            output_path: Path,
            *,
            max_connections: int | None = None,
        ) -> DownloadResult:
            assert max_connections == 8
            entries = [
                {
                    "Text": char,
                    "AudioOffset": index * 2_500_000,
                    "Duration": 2_500_000,
                }
                for index, char in enumerate(text)
            ]
            with zipfile.ZipFile(output_path, "w") as archive:
                archive.writestr("0001.wav", wav_bytes(2.0))
                archive.writestr("0001.word.json", json.dumps({"WordBoundary": entries}))
            return DownloadResult(
                output_path,
                output_path.stat().st_size,
                4,
                0.01,
                "range",
                etag='"result-v1"',
            )

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FakeBatch(),
        downloader=FakeDownloader(),
        defer_subtitles=True,
    )

    first = await runner.run(job.id, JobControl())
    second = await runner.run(job.id, JobControl())

    assert first.status == JobStatus.COMPLETED
    assert second.status == JobStatus.COMPLETED
    assert submit_calls == 1
    assert first.subtitle_source is None
    assert first.subtitle_status == SubtitleStatus.PENDING
    assert first.merged_path and first.merged_path.is_file()
    assert first.srt_path is None
    assert first.zip_path is None
    publications = repository.list_artifact_publications(job.id)
    assert [item["artifact_kind"] for item in publications] == [
        "batch_audio_member",
        "batch_timing_member",
        "audio",
    ]
    assert all(item["state"] == "completed" for item in publications)
    remote = repository.get_batch_remote_operation(job.id, first.batch_synthesis_id)
    assert remote is not None
    assert remote["state"] == "validated"
    assert remote["result_etag"] == '"result-v1"'
    assert remote["result_content_length"] > 0
    assert len(str(remote["result_sha256"])) == 64
    members = json.loads(str(remote["verified_members_json"]))
    assert [(item["name"], item["source_sequence"]) for item in members] == [
        ("0001.wav", 1),
        ("0001.word.json", 1),
    ]
    assert all(len(item["sha256"]) == 64 for item in members)


@pytest.mark.asyncio
async def test_batch_submit_lost_response_is_reconciled_and_adopted_immediately(
    tmp_path: Path,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("A single recoverable Batch input.", encoding="utf-8")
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
            display_name="lost Batch PUT response",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-KaiNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
            subtitle_requested=False,
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)

    class LostResponseBatch:
        submit_calls = 0
        reconcile_calls = 0
        description = ""

        async def reconcile(self, _synthesis_id: str):
            self.reconcile_calls += 1
            if self.reconcile_calls == 1:
                return None
            return {"description": self.description, "status": "Running"}

        async def submit(self, _synthesis_id: str, payload: dict[str, object]) -> None:
            self.submit_calls += 1
            self.description = str(payload["description"])
            raise NetworkConnectError("response lost after Azure accepted PUT")

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            return BatchResult(synthesis_id, "https://download.example/result.zip", 0.01)

    batch = LostResponseBatch()

    class FakeDownloader:
        async def download(self, _url: str, output_path: Path, **_kwargs) -> DownloadResult:
            with zipfile.ZipFile(output_path, "w") as archive:
                archive.writestr("0001.wav", wav_bytes(2.0))
                archive.writestr("0001.word.json", '{"WordBoundary": []}')
            return DownloadResult(output_path, output_path.stat().st_size, 1, 0.01, "range")

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: batch,
        downloader=FakeDownloader(),
        defer_subtitles=True,
    )

    result = await runner.run(job.id, JobControl())

    assert result.status == JobStatus.COMPLETED
    assert batch.submit_calls == 1
    assert batch.reconcile_calls == 2
    attempts = repository.list_batch_remote_operation_attempts(job.id)
    assert "submit_unconfirmed" in [item["state"] for item in attempts]
    assert "adopted_after_submit_timeout" in [item["state"] for item in attempts]


@pytest.mark.asyncio
async def test_batch_job_skips_subtitle_service_when_subtitles_disabled(tmp_path: Path) -> None:
    source = tmp_path / "story.txt"
    source.write_text("第一句。第二句。", encoding="utf-8")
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
            display_name="无字幕 Batch",
            mode=TtsMode.BATCH,
            language="zh-CN",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="zh-CN-XiaoqiuNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
            subtitle_requested=False,
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)

    class FakeBatch:
        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            assert synthesis_id.startswith("supeiyin-")
            assert payload["properties"]["wordBoundaryEnabled"] is True

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            return BatchResult(synthesis_id, "https://download.example/result.zip", 0.01)

    class FakeDownloader:
        async def download(
            self,
            _url: str,
            output_path: Path,
            *,
            max_connections: int | None = None,
        ) -> DownloadResult:
            with zipfile.ZipFile(output_path, "w") as archive:
                archive.writestr("0001.wav", wav_bytes(2.0))
                archive.writestr(
                    "0001.word.json",
                    json.dumps(
                        {
                            "WordBoundary": [
                                {"Text": "第", "AudioOffset": 0, "Duration": 2_500_000},
                            ]
                        }
                    ),
                )
            return DownloadResult(output_path, output_path.stat().st_size, 4, 0.01, "range")

    class FailingSubtitleService:
        async def generate(self, **_kwargs):
            raise AssertionError("subtitle service should not run")

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FakeBatch(),
        downloader=FakeDownloader(),
        subtitle_service=FailingSubtitleService(),
    )

    result = await runner.run(job.id, JobControl())

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_requested is False
    assert result.subtitle_status == SubtitleStatus.SKIPPED
    assert result.subtitle_source is None
    assert result.srt_path is None
    assert result.merged_path and result.merged_path.is_file()


def test_batch_zip_rejects_unsafe_or_unexpected_members() -> None:
    with make_zip(
        [
            "0001.wav",
            "0001.word.json",
            "0001.sentence.json",
            "0001.debug.json",
            "summary.json",
        ]
    ) as archive:
        audio_members, word_members = validate_batch_zip_members(
            archive,
            ".wav",
            expected_count=1,
        )
        assert audio_members == ["0001.wav"]
        assert word_members == ["0001.word.json"]

    with (
        make_zip(["../0001.wav", "0001.word.json"]) as archive,
        pytest.raises(ValueError, match="unsafe"),
    ):
        validate_batch_zip_members(archive, ".wav", expected_count=1)

    with (
        make_zip(["0001.wav", "0001.word.json", "debug.log"]) as archive,
        pytest.raises(ValueError, match="unexpected"),
    ):
        validate_batch_zip_members(archive, ".wav", expected_count=1)


@pytest.mark.asyncio
async def test_batch_job_falls_back_to_forced_alignment_when_word_json_missing(
    tmp_path: Path,
) -> None:
    text = "A long narration without batch word boundary events."
    source = tmp_path / "story.txt"
    source.write_text(text, encoding="utf-8")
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
            display_name="batch without word json",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-Iris:MAI-Voice-2",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)

    class FakeBatch:
        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            assert synthesis_id.startswith("supeiyin-")
            assert payload["properties"]["wordBoundaryEnabled"] is True

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            return BatchResult(synthesis_id, "https://download.example/result.zip", 0.01)

    class FakeDownloader:
        async def download(
            self,
            _url: str,
            output_path: Path,
            *,
            max_connections: int | None = None,
        ) -> DownloadResult:
            assert max_connections == 8
            with zipfile.ZipFile(output_path, "w") as archive:
                archive.writestr("0001.wav", wav_bytes(6.0))
                archive.writestr("0001.debug.json", "{}")
                archive.writestr("summary.json", "{}")
            return DownloadResult(output_path, output_path.stat().st_size, 4, 0.01, "range")

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FakeBatch(),
        downloader=FakeDownloader(),
        subtitle_service=forced_subtitle_service(tmp_path),
    )

    result = await runner.run(job.id, JobControl())

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_source == "local_forced_alignment"
    assert result.merged_path and result.merged_path.is_file()
    assert result.srt_path and result.srt_path.is_file()
    assert result.zip_path is None


@pytest.mark.asyncio
async def test_batch_job_falls_back_when_word_json_exists_but_has_no_boundaries(
    tmp_path: Path,
) -> None:
    text = "The source text must remain visible even when Azure returns an empty word file."
    source = tmp_path / "story.txt"
    source.write_text(text, encoding="utf-8")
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
            display_name="batch empty word json",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-Iris:MAI-Voice-2",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)

    class FakeBatch:
        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            assert synthesis_id.startswith("supeiyin-")

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            return BatchResult(synthesis_id, "https://download.example/result.zip", 0.01)

    class FakeDownloader:
        async def download(
            self,
            _url: str,
            output_path: Path,
            *,
            max_connections: int | None = None,
        ) -> DownloadResult:
            with zipfile.ZipFile(output_path, "w") as archive:
                archive.writestr("0001.wav", wav_bytes(6.0))
                archive.writestr("0001.word.json", '{"WordBoundary": []}')
            return DownloadResult(output_path, output_path.stat().st_size, 1, 0.01, "range")

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FakeBatch(),
        downloader=FakeDownloader(),
        subtitle_service=forced_subtitle_service(tmp_path),
    )

    result = await runner.run(job.id, JobControl())

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_source == "local_forced_alignment"
    assert result.srt_path
    subtitle_text = " ".join(
        line
        for line in result.srt_path.read_text(encoding="utf-8").splitlines()
        if line and not line.isdigit() and "-->" not in line
    )
    assert re.sub(r"\s+", " ", subtitle_text).strip() == text


@pytest.mark.asyncio
async def test_batch_job_keeps_partial_audio_results_recoverable_without_misalignment(
    tmp_path: Path,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("Chunk one. Chunk two. Chunk three.", encoding="utf-8")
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
            display_name="partial batch results",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-Harper:MAI-Voice-2",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    job.total_chunks = 3
    repository.create_job(job)
    repository.add_chunks(
        job.id,
        [
            Chunk.from_text(job.id, 1, "Chunk one. ", "settings"),
            Chunk.from_text(job.id, 2, "Chunk two. ", "settings"),
            Chunk.from_text(job.id, 3, "Chunk three.", "settings"),
        ],
    )

    class FakeBatch:
        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            assert synthesis_id.startswith("supeiyin-")

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            return BatchResult(synthesis_id, "https://download.example/result.zip", 0.01)

    class PartialThenReplacementDownloader:
        def __init__(self) -> None:
            self.download_calls = 0

        async def download(
            self,
            _url: str,
            output_path: Path,
            *,
            max_connections: int | None = None,
        ) -> DownloadResult:
            self.download_calls += 1
            with zipfile.ZipFile(output_path, "w") as archive:
                if self.download_calls == 1:
                    archive.writestr("0001.wav", wav_bytes(2.0))
                    archive.writestr("0001.word.json", '{"WordBoundary": []}')
                    archive.writestr("0003.wav", wav_bytes(2.0))
                    archive.writestr("0003.word.json", '{"WordBoundary": []}')
                    archive.writestr(
                        "summary.json",
                        json.dumps(
                            {
                                "results": [
                                    {"status": "Succeeded", "audioFileName": "0001.wav"},
                                    {
                                        "status": "Failed",
                                        "error": {
                                            "code": "BadRequest",
                                            "message": "missing_speaker_a",
                                        },
                                    },
                                    {"status": "Succeeded", "audioFileName": "0003.wav"},
                                ]
                            }
                        ),
                    )
                else:
                    archive.writestr("0001.wav", wav_bytes(2.0))
                    archive.writestr("0001.word.json", '{"WordBoundary": []}')
            return DownloadResult(output_path, output_path.stat().st_size, 1, 0.01, "range")

    downloader = PartialThenReplacementDownloader()
    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FakeBatch(),
        downloader=downloader,
        subtitle_service=forced_subtitle_service(tmp_path),
    )

    result = await runner.run(job.id, JobControl())
    chunks = {chunk.sequence: chunk for chunk in repository.list_chunks(job.id)}

    assert result.status == JobStatus.RECOVERABLE_FAILED
    assert result.error_code == "INCOMPLETE_BATCH_RESULTS"
    assert "missing audio sequences: 2" in (result.error_message or "")
    assert chunks[1].status == ChunkStatus.COMPLETED
    assert chunks[1].output_path and chunks[1].output_path.name == "0001.wav"
    assert chunks[2].status == ChunkStatus.FAILED_RETRYABLE
    assert chunks[2].output_path is None
    assert chunks[2].error_code == "BATCH_INPUT_FAILED"
    assert "missing_speaker_a" in (chunks[2].error_message or "")
    assert chunks[3].status == ChunkStatus.COMPLETED
    assert chunks[3].output_path and chunks[3].output_path.name == "0003.wav"
    assert result.merged_path is None
    reopened = Repository(tmp_path / "jobs.db")
    remote = reopened.get_batch_remote_operation(job.id, result.batch_synthesis_id)
    assert remote is not None
    assert remote["state"] == "results_incomplete"
    assert remote["result_content_length"] > 0
    assert len(str(remote["result_sha256"])) == 64
    members = json.loads(str(remote["verified_members_json"]))
    assert [(item["remote_sequence"], item["source_sequence"]) for item in members] == [
        (0, 0),
        (1, 1),
        (1, 1),
        (3, 3),
        (3, 3),
    ]

    first_synthesis_id = result.batch_synthesis_id
    repository.reset_failed_chunks(job.id)
    recovery = repository.get_job(job.id)
    recovery.batch_synthesis_id = None
    recovery.batch_submitted = False
    recovery.batch_result_url = None
    recovery.status = JobStatus.QUEUED
    repository.save_job(recovery)

    completed = await runner.run(job.id, JobControl())

    assert completed.status == JobStatus.COMPLETED
    assert completed.batch_synthesis_id != first_synthesis_id
    replacement = repository.get_batch_remote_operation(
        job.id,
        completed.batch_synthesis_id,
    )
    assert replacement is not None
    assert json.loads(str(replacement["sequence_map_json"])) == [2]
    replacement_members = json.loads(str(replacement["verified_members_json"]))
    assert {(item["remote_sequence"], item["source_sequence"]) for item in replacement_members} == {
        (1, 2)
    }
    usage = repository.list_account_usage_events(account.id, job_id=job.id, limit=10)
    assert len(usage) == 2
    assert {event.logical_operation_id for event in usage} == {
        f"{job.id}:batch:{first_synthesis_id}",
        f"{job.id}:batch:{completed.batch_synthesis_id}",
    }


@pytest.mark.asyncio
async def test_batch_job_keeps_generated_batch_recoverable_after_download_failure(
    tmp_path: Path,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text(
        "The download should fail after Azure has produced a result.",
        encoding="utf-8",
    )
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
            display_name="batch download connect timeout",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-Jenny:DragonHDLatestNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)

    submit_calls = 0
    download_calls = 0

    class FakeBatch:
        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            nonlocal submit_calls
            submit_calls += 1
            assert synthesis_id.startswith("supeiyin-")

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            return BatchResult(synthesis_id, "https://download.example/result.zip", 5.5)

    class FlakyDownloader:
        async def download(
            self,
            _url: str,
            output_path: Path,
            *,
            max_connections: int | None = None,
        ) -> DownloadResult:
            nonlocal download_calls
            download_calls += 1
            if download_calls == 1:
                raise NetworkConnectError("planned blob connect timeout")
            with zipfile.ZipFile(output_path, "w") as archive:
                archive.writestr("0001.wav", wav_bytes(6.0))
                archive.writestr("0001.debug.json", "{}")
            return DownloadResult(output_path, output_path.stat().st_size, 1, 0.01, "single")

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FakeBatch(),
        downloader=FlakyDownloader(),
        subtitle_service=forced_subtitle_service(tmp_path),
    )

    first = await runner.run(job.id, JobControl())
    retry = repository.get_job(job.id)
    retry.transition(JobStatus.QUEUED)
    repository.save_job(retry)
    second = await runner.run(job.id, JobControl())

    assert first.status == JobStatus.RECOVERABLE_FAILED
    assert first.error_code == "BATCH_RESULT_DOWNLOAD_FAILED"
    assert "NetworkConnectError" in (first.error_message or "")
    assert first.batch_result_url == "https://download.example/result.zip"
    assert first.batch_generation_seconds == 5.5
    assert second.status == JobStatus.COMPLETED
    assert second.error_code is None
    assert submit_calls == 1
    assert download_calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("recover_lost_submit", [False, True])
async def test_batch_job_marks_polling_timeout_as_retryable_query_state(
    tmp_path: Path,
    recover_lost_submit: bool,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("Long batch input.", encoding="utf-8")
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
            display_name="slow batch",
            mode=TtsMode.BATCH,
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

    class SlowBatch:
        submit_calls = 0
        reconcile_calls = 0
        description = ""

        async def reconcile(self, synthesis_id: str):
            self.reconcile_calls += 1
            if self.reconcile_calls == 1:
                return None
            if recover_lost_submit and self.reconcile_calls == 2:
                raise NetworkConnectError("cannot yet confirm remote creation")
            return {"description": self.description, "status": "Running"}

        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            self.submit_calls += 1
            assert synthesis_id.startswith("supeiyin-")
            assert payload["inputs"]
            self.description = str(payload["description"])
            if recover_lost_submit:
                raise NetworkConnectError("remote created but response lost")

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            raise TimeoutError(f"Azure Batch 仍在处理中，可稍后继续查询: {synthesis_id}")

    batch = SlowBatch()
    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: batch,
    )

    result = await runner.run(job.id, JobControl())

    if recover_lost_submit:
        assert result.status == JobStatus.RECOVERABLE_FAILED
        assert result.batch_submitted is False
        result.transition(JobStatus.QUEUED)
        repository.save_job(result)
        result = await runner.run(job.id, JobControl())

    assert result.status == JobStatus.RECOVERABLE_FAILED
    assert result.batch_submitted is True
    assert result.error_code == "BATCH_POLL_TIMEOUT"
    assert "继续查询" in (result.error_message or "")
    assert len(repository.list_account_usage_events(job.account_id, job_id=job.id)) == 1
    result.transition(JobStatus.QUEUED)
    repository.save_job(result)
    await runner.run(job.id, JobControl())
    assert batch.submit_calls == 1
    assert len(repository.list_account_usage_events(job.account_id, job_id=job.id)) == 1


@pytest.mark.asyncio
async def test_batch_job_preserves_terminal_provider_failure_and_retires_remote_id(
    tmp_path: Path,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("A provider failure must be actionable.", encoding="utf-8")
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
            display_name="provider failure",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-Iris:MAI-Voice-1",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)

    class FailedBatch:
        async def submit(self, _synthesis_id: str, _payload: dict[str, object]) -> None:
            return None

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            raise BatchSynthesisError(
                "Azure Batch synthesis failed",
                synthesis_id=synthesis_id,
                provider_code="BadRequest",
                provider_message="missing_speaker_a USP state: TurnStarted",
                request_id="request-123",
                response_excerpt='{"error":{"code":"BadRequest"}}',
            )

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FailedBatch(),
        defer_subtitles=True,
    )

    result = await runner.run(job.id, JobControl())

    assert result.status == JobStatus.RECOVERABLE_FAILED
    assert result.error_code == "BATCH_REMOTE_FAILED"
    assert "missing_speaker_a" in (result.error_message or "")
    assert result.batch_submitted is False
    assert result.batch_synthesis_id is None
    attempts = repository.list_stage_attempts(job.id)
    assert any(
        attempt.error_code == "BATCH_REMOTE_FAILED"
        and attempt.safe_details.get("provider_code") == "BadRequest"
        for attempt in attempts
    )


@pytest.mark.asyncio
async def test_batch_job_refreshes_ffmpeg_path_before_mp3_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "story.txt"
    source.write_text("A batch MP3 job needs ffmpeg at merge time.", encoding="utf-8")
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
            display_name="batch mp3 ffmpeg refresh",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-Iris:MAI-Voice-2",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository.create_job(job)
    stale_ffmpeg = tmp_path / "resources" / "ffmpeg" / "ffmpeg.exe"
    fresh_ffmpeg = tmp_path / "resources" / "bin" / "ffmpeg.exe"
    stale_ffmpeg.parent.mkdir(parents=True)
    stale_ffmpeg.write_bytes(b"old ffmpeg")
    merge_paths: list[Path | None] = []

    class FakeBatch:
        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            assert synthesis_id.startswith("supeiyin-")

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            return BatchResult(synthesis_id, "https://download.example/result.zip", 0.01)

    class FakeDownloader:
        async def download(
            self,
            _url: str,
            output_path: Path,
            *,
            max_connections: int | None = None,
        ) -> DownloadResult:
            with zipfile.ZipFile(output_path, "w") as archive:
                archive.writestr("0001.mp3", b"fake mp3")
                archive.writestr("0001.debug.json", "{}")
            stale_ffmpeg.unlink()
            return DownloadResult(output_path, output_path.stat().st_size, 1, 0.01, "range")

    def fake_validate_audio(path: Path) -> AudioInfo:
        return AudioInfo(path, "mp3", path.stat().st_size if path.exists() else 1, 1.0)

    def fake_merge_audio(audio_parts, output_path: Path, *, ffmpeg_path: Path | None = None):
        merge_paths.append(ffmpeg_path)
        assert ffmpeg_path == fresh_ffmpeg
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"merged mp3")
        return MergeResult(output_path, len(audio_parts), 1.0)

    def fake_ffmpeg_resolver() -> Path:
        fresh_ffmpeg.parent.mkdir(parents=True, exist_ok=True)
        fresh_ffmpeg.write_bytes(b"fresh ffmpeg")
        return fresh_ffmpeg

    monkeypatch.setattr("supeiyin.engine.batch_job.validate_audio", fake_validate_audio)
    monkeypatch.setattr("supeiyin.engine.batch_job.merge_audio", fake_merge_audio)

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FakeBatch(),
        downloader=FakeDownloader(),
        ffmpeg_path=stale_ffmpeg,
        ffmpeg_resolver=fake_ffmpeg_resolver,
    )

    result = await runner.run(job.id, JobControl())

    assert result.status == JobStatus.COMPLETED
    assert merge_paths == [fresh_ffmpeg]


@pytest.mark.asyncio
async def test_batch_job_resumes_queued_job_with_existing_chunks(tmp_path: Path) -> None:
    source = tmp_path / "story.txt"
    source.write_text(
        "Retrying after a merge failure should reuse existing chunks.",
        encoding="utf-8",
    )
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
            display_name="batch retry existing chunks",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id=account.id,
            region=account.region,
            voice=VoiceSettings(
                short_name="en-US-Iris:MAI-Voice-2",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    job.batch_synthesis_id = "supeiyin-existing"
    job.batch_submitted = True
    job.total_chunks = 1
    repository.create_job(job)
    repository.add_chunks(
        job.id,
        [Chunk.from_text(job.id, 1, "Retrying after a merge failure.", "settings")],
    )

    class FakeBatch:
        async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
            raise AssertionError("existing batch jobs must not be resubmitted")

        async def wait_for_result(self, synthesis_id: str, **_kwargs) -> BatchResult:
            assert synthesis_id == "supeiyin-existing"
            return BatchResult(synthesis_id, "https://download.example/result.zip", 0.01)

    class FakeDownloader:
        async def download(
            self,
            _url: str,
            output_path: Path,
            *,
            max_connections: int | None = None,
        ) -> DownloadResult:
            with zipfile.ZipFile(output_path, "w") as archive:
                archive.writestr("0001.wav", wav_bytes(6.0))
                archive.writestr("0001.debug.json", "{}")
            return DownloadResult(output_path, output_path.stat().st_size, 1, 0.01, "range")

    runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=tmp_path / "job-data",
        gates=SchedulerGates(global_jobs=5, per_key_jobs=5, per_key_requests=5),
        connection_budget=ConnectionBudget(32),
        batch_factory=lambda _key, _region: FakeBatch(),
        downloader=FakeDownloader(),
        subtitle_service=forced_subtitle_service(tmp_path),
    )

    result = await runner.run(job.id, JobControl())

    assert result.error_code is None, result.error_message
    assert result.status == JobStatus.COMPLETED
    assert result.batch_submitted is True
