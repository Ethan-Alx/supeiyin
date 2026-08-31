import asyncio
import json
import threading
import wave
from pathlib import Path

import pytest

from supeiyin.domain.models import (
    AudioArtifactStatus,
    Chunk,
    ChunkStatus,
    InvalidTransition,
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    SubtitleStatus,
    TtsMode,
    VoiceSettings,
)
from supeiyin.engine.job_manager import JobManager
from supeiyin.engine.scheduler import run_chunks
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.service import SubtitleGenerationError, SubtitleResult


def stored_job(repository: Repository, tmp_path: Path, mode: TtsMode) -> Job:
    job = Job.new(
        JobCreate(
            display_name="后台任务",
            mode=mode,
            language="zh-CN",
            account_id="account-1",
            region="southeastasia",
            voice=VoiceSettings(
                short_name="zh-CN-XiaoqiuNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=tmp_path / "story.txt",
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    return repository.create_job(job)


def write_wav(path: Path, duration_seconds: float = 0.1) -> None:
    sample_rate = 24_000
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(sample_rate)
        stream.writeframes(b"\0\0" * int(sample_rate * duration_seconds))


@pytest.mark.asyncio
async def test_subtitle_import_submitted_from_pipe_loop_runs_on_manager_owner_loop(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")

    class NeverRunner:
        async def run(self, *_args):
            raise AssertionError("runner must not be called")

    manager = JobManager(
        repository,
        rest_runner=NeverRunner(),
        batch_runner=NeverRunner(),
    )
    manager.start()
    owner_loop = asyncio.get_running_loop()
    executed = threading.Event()
    observed_loops: list[asyncio.AbstractEventLoop] = []

    async def fake_prepare(_job_id: str):
        observed_loops.append(asyncio.get_running_loop())
        executed.set()

    manager._prepare_subtitle_import_and_run = fake_prepare  # type: ignore[method-assign]

    def submit_from_transient_pipe_loop() -> None:
        async def invoke() -> None:
            manager.prepare_subtitle_import("pipe-subtitle-job")
            await asyncio.sleep(0.02)

        asyncio.run(invoke())

    await asyncio.to_thread(submit_from_transient_pipe_loop)
    assert await asyncio.to_thread(executed.wait, 1)
    assert observed_loops == [owner_loop]

    await manager.stop()


@pytest.mark.asyncio
async def test_manager_deduplicates_submission_and_selects_runner(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    called: list[str] = []

    class FakeRunner:
        async def run(self, job_id, _control):
            called.append(job_id)
            await asyncio.sleep(0.01)
            completed = repository.get_job(job_id)
            completed.status = JobStatus.COMPLETED
            repository.save_job(completed)
            return completed

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())

    manager.submit(job.id)
    manager.submit(job.id)
    result = await manager.wait(job.id)

    assert called == [job.id]
    assert result.status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_manager_releases_completed_task_bookkeeping(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    jobs = [stored_job(repository, tmp_path, TtsMode.REST) for _ in range(12)]

    class FakeRunner:
        async def run(self, job_id, _control):
            completed = repository.get_job(job_id)
            completed.status = JobStatus.COMPLETED
            repository.save_job(completed)
            return completed

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())

    for job in jobs:
        manager.submit(job.id)
    await asyncio.gather(*(manager.wait(job.id) for job in jobs))
    await asyncio.sleep(0)

    assert manager.activity_snapshot() == {
        "active_jobs": 0,
        "active_subtitles": 0,
        "active_pauses": 0,
        "retained_job_tasks": 0,
        "retained_subtitle_tasks": 0,
        "retained_pause_tasks": 0,
        "retained_controls": 0,
    }


@pytest.mark.asyncio
async def test_manager_schedules_subtitles_after_audio_runner_releases(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "story_full.wav"
    write_wav(merged)
    audio_returned = asyncio.Event()
    subtitle_started = asyncio.Event()

    class AudioOnlyRunner:
        async def run(self, job_id, _control):
            current = repository.get_job(job_id)
            current.status = JobStatus.COMPLETED
            current.merged_path = merged
            current.subtitle_status = SubtitleStatus.PENDING
            repository.save_job(current)
            audio_returned.set()
            return current

    class SubtitleService:
        async def generate(self, *, srt_path: Path, **_kwargs):
            assert audio_returned.is_set()
            subtitle_started.set()
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\nExisting text\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={
                    "source_coverage": 1.0,
                    "timing_candidates": [
                        {
                            "provider": "local_forced_alignment",
                            "level": "trusted",
                            "anchor_count": 42,
                            "max_anchor_chars": 13,
                            "max_anchor_duration_ms": 2_500,
                            "reasons": [],
                        }
                    ],
                },
                message="generated",
            )

    manager = JobManager(
        repository,
        rest_runner=AudioOnlyRunner(),
        batch_runner=AudioOnlyRunner(),
        subtitle_service=SubtitleService(),
    )

    manager.submit(job.id)
    result = await manager.wait(job.id)

    assert subtitle_started.is_set()
    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_status == SubtitleStatus.COMPLETED
    candidates = repository.list_timing_candidates(job.id)
    assert len(candidates) == 1
    assert candidates[0].provider == "local_forced_alignment"
    assert candidates[0].anchor_count == 42


@pytest.mark.asyncio
async def test_manager_records_rejected_timing_candidates_on_subtitle_failure(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "story_full.wav"
    write_wav(merged)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    repository.save_job(job)

    class FakeTtsRunner:
        async def run(self, *_args):
            raise AssertionError("subtitle-only recovery must not call the TTS runner")

    class FailingSubtitleService:
        async def generate(self, **_kwargs):
            raise SubtitleGenerationError(
                "timing source is untrusted",
                diagnostics={
                    "timing_candidates": [
                        {
                            "provider": "azure_word_boundary",
                            "level": "untrusted",
                            "anchor_count": 12,
                            "max_anchor_chars": 180,
                            "max_anchor_duration_ms": 31_000,
                            "reasons": ["one timing anchor contains 180 canonical characters"],
                        }
                    ],
                    "timing_fallback_reason": "azure candidate rejected",
                },
            )

    manager = JobManager(
        repository,
        rest_runner=FakeTtsRunner(),
        batch_runner=FakeTtsRunner(),
        subtitle_service=FailingSubtitleService(),
    )

    manager.rebuild_subtitles(job.id, force_local=True)
    result = await manager.wait(job.id)

    assert result.subtitle_status == SubtitleStatus.NEEDS_REPAIR
    candidates = repository.list_timing_candidates(job.id)
    assert len(candidates) == 1
    assert candidates[0].provider == "azure_word_boundary"
    assert candidates[0].rejected_reason == (
        "one timing anchor contains 180 canonical characters"
    )


@pytest.mark.asyncio
async def test_manager_persists_publisher_failure_stage_and_timing_source(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.BATCH)
    merged = tmp_path / "output" / "story_full.wav"
    write_wav(merged)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    repository.save_job(job)
    diagnostic_path = tmp_path / "internal" / job.id / "subtitle_failure.json"
    part_path = tmp_path / "output" / "story.srt.part"

    class FakeTtsRunner:
        async def run(self, *_args):
            raise AssertionError("publisher recovery must not call TTS")

    class FailingPublisherService:
        async def generate(self, **_kwargs):
            raise SubtitleGenerationError(
                "subtitle SRT readback failed: source text coverage changed",
                diagnostics={
                    "quality_level": "needs_repair",
                    "subtitle_source": "source_document",
                    "timing_source": "azure_word_boundary",
                    "timing_provider": "azure_word_boundary",
                    "subtitle_renderer": "fast_reliable",
                    "failure_stage": "srt_readback_coverage",
                    "diagnostic_path": str(diagnostic_path),
                    "part_srt_path": str(part_path),
                    "coverage_diff": {
                        "edit_counts": {"missing": 0, "added": 1, "replaced": 0}
                    },
                },
            )

        @staticmethod
        def diagnostics_for(error: BaseException):
            return getattr(error, "diagnostics", None)

    manager = JobManager(
        repository,
        rest_runner=FakeTtsRunner(),
        batch_runner=FakeTtsRunner(),
        subtitle_service=FailingPublisherService(),
    )

    manager.rebuild_subtitles(job.id)
    result = await manager.wait(job.id)

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_status == SubtitleStatus.NEEDS_REPAIR
    assert result.subtitle_source == "source_document"
    assert result.subtitle_timing_source == "azure_word_boundary"
    assert result.subtitle_quality is not None
    assert result.subtitle_quality["failure_stage"] == "srt_readback_coverage"
    artifact = repository.get_subtitle_artifact(job.id)
    assert artifact.status.value == "needs_repair"
    assert artifact.source == "source_document"
    assert artifact.timing_source == "azure_word_boundary"
    assert artifact.quality is not None
    assert artifact.quality["diagnostic_path"] == str(diagnostic_path)


@pytest.mark.asyncio
async def test_subtitle_destination_lock_is_classified_for_publish_only_recovery(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "story_full.wav"
    write_wav(merged)
    current = repository.get_job(job.id)
    current.status = JobStatus.COMPLETED
    current.merged_path = merged
    repository.save_job(current)

    class NeverRunner:
        async def run(self, *_args):
            raise AssertionError("subtitle publication recovery must not call TTS")

    class LockedSubtitleService:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            destination = Path(kwargs["srt_path"])
            prepared = ArtifactPublisher.staging_path(destination)
            prepared.parent.mkdir(parents=True, exist_ok=True)
            prepared.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nHello\n",
                encoding="utf-8",
            )
            repository.create_artifact_publication(
                publication_id="publication-locked-subtitle",
                job_id=job.id,
                artifact_kind="subtitle",
                prepared_path=prepared,
                destination_path=destination,
                state="destination_locked",
                byte_size=prepared.stat().st_size,
                sha256=ArtifactPublisher.sha256(prepared),
            )
            raise PermissionError("subtitle target is open in another process")

    subtitle_service = LockedSubtitleService()
    manager = JobManager(
        repository,
        rest_runner=NeverRunner(),
        batch_runner=NeverRunner(),
        subtitle_service=subtitle_service,
    )

    manager.rebuild_subtitles(job.id)
    result = await manager.wait(job.id)

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_status == SubtitleStatus.NEEDS_REPAIR
    assert result.error_code == "ARTIFACT_DESTINATION_LOCKED"
    assert result.subtitle_quality is not None
    assert result.subtitle_quality["failure_class"] == "publication_locked"

    recovered = manager.rebuild_subtitles(job.id)

    assert recovered.subtitle_status == SubtitleStatus.COMPLETED
    assert recovered.srt_path and recovered.srt_path.is_file()
    assert subtitle_service.calls == 1


def test_retry_destination_lock_only_publishes_verified_audio(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    target = tmp_path / "output" / "后台任务_full.wav"
    part = target.with_suffix(".wav.part")
    write_wav(part)
    job = repository.get_job(job.id)
    job.status = JobStatus.RECOVERABLE_FAILED
    job.error_code = "ARTIFACT_DESTINATION_LOCKED"
    job.error_message = f"artifact publish blocked: {part} -> {target}"
    repository.save_job(job)

    class NeverRunner:
        async def run(self, *_args):
            raise AssertionError("publish-only retry must not invoke Azure or TTS")

    manager = JobManager(
        repository,
        rest_runner=NeverRunner(),
        batch_runner=NeverRunner(),
    )

    result = manager.retry(job.id)

    assert result.status == JobStatus.COMPLETED
    assert result.merged_path == target
    assert target.is_file()
    assert not part.exists()
    publications = repository.list_artifact_publications(job.id)
    assert publications[-1]["state"] == "completed"
    assert publications[-1]["sha256"]


@pytest.mark.asyncio
async def test_manager_start_recovers_a_pending_audio_publication_without_tts(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    target = tmp_path / "output" / "后台任务_full.wav"
    prepared = ArtifactPublisher.staging_path(target)
    write_wav(prepared)
    current = repository.get_job(job.id)
    current.status = JobStatus.RECOVERABLE_FAILED
    current.error_code = "ARTIFACT_DESTINATION_LOCKED"
    current.error_message = "publish interrupted before final rename"
    repository.save_job(current)
    repository.create_artifact_publication(
        publication_id="publication-startup-recovery",
        job_id=job.id,
        artifact_kind="audio",
        prepared_path=prepared,
        destination_path=target,
        state="destination_locked",
        byte_size=prepared.stat().st_size,
        sha256=ArtifactPublisher.sha256(prepared),
    )

    class NeverRunner:
        async def run(self, *_args):
            raise AssertionError("publication recovery must not invoke Azure or TTS")

    manager = JobManager(
        repository,
        rest_runner=NeverRunner(),
        batch_runner=NeverRunner(),
    )
    manager.start()
    for _ in range(100):
        if manager.lifecycle_snapshot()["state"] != "recovering":
            break
        await asyncio.sleep(0.01)

    recovered = repository.get_job(job.id)
    assert manager.lifecycle_snapshot()["state"] == "ready"
    assert recovered.status == JobStatus.COMPLETED
    assert recovered.merged_path == target
    assert recovered.error_code is None
    assert target.is_file()
    assert repository.list_artifact_publications(job.id)[0]["state"] == "completed"
    await manager.stop()


@pytest.mark.asyncio
async def test_manager_start_recovers_subtitle_publication_without_alignment(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "story_full.wav"
    write_wav(merged)
    target = tmp_path / "output" / "story.srt"
    prepared = ArtifactPublisher.staging_path(target)
    prepared.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nRecovered subtitle\n",
        encoding="utf-8",
    )
    current = repository.get_job(job.id)
    current.status = JobStatus.COMPLETED
    current.merged_path = merged
    current.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    current.error_code = "ARTIFACT_DESTINATION_LOCKED"
    repository.save_job(current)
    repository.create_artifact_publication(
        publication_id="publication-subtitle-recovery",
        job_id=job.id,
        artifact_kind="subtitle",
        prepared_path=prepared,
        destination_path=target,
        state="destination_locked",
        byte_size=prepared.stat().st_size,
        sha256=ArtifactPublisher.sha256(prepared),
    )

    class NeverRunner:
        async def run(self, *_args):
            raise AssertionError("publication recovery must not invoke synthesis")

    class NeverSubtitleService:
        async def generate(self, **_kwargs):
            raise AssertionError("publication recovery must not invoke alignment")

    manager = JobManager(
        repository,
        rest_runner=NeverRunner(),
        batch_runner=NeverRunner(),
        subtitle_service=NeverSubtitleService(),
    )
    manager.start()
    for _ in range(100):
        if manager.lifecycle_snapshot()["state"] != "recovering":
            break
        await asyncio.sleep(0.01)

    recovered = repository.get_job(job.id)
    assert recovered.status == JobStatus.COMPLETED
    assert recovered.subtitle_status == SubtitleStatus.COMPLETED
    assert recovered.srt_path == target
    assert target.is_file()
    await manager.stop()


@pytest.mark.asyncio
async def test_manager_restart_resumes_only_pending_subtitle_for_completed_audio(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "story_full.wav"
    write_wav(merged)
    current = repository.get_job(job.id)
    current.status = JobStatus.COMPLETED
    current.merged_path = merged
    current.subtitle_status = SubtitleStatus.GENERATING
    repository.save_job(current)
    subtitle_started = asyncio.Event()

    class TtsRunner:
        async def run(self, *_args):
            raise AssertionError("restart must not synthesize completed audio again")

    class SubtitleService:
        async def generate(self, *, srt_path: Path, **_kwargs):
            subtitle_started.set()
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\nExisting text\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={"source_coverage": 1.0},
                message="generated",
            )

    manager = JobManager(
        repository,
        rest_runner=TtsRunner(),
        batch_runner=TtsRunner(),
        subtitle_service=SubtitleService(),
    )

    manager.start()
    await asyncio.wait_for(subtitle_started.wait(), timeout=1)
    result = await manager.wait(job.id)

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_status == SubtitleStatus.COMPLETED


@pytest.mark.asyncio
async def test_manager_recovers_queued_jobs_on_start(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.BATCH)
    called = asyncio.Event()

    class FakeRunner:
        async def run(self, job_id, _control):
            called.set()
            completed = repository.get_job(job_id)
            completed.status = JobStatus.COMPLETED
            repository.save_job(completed)
            return completed

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())

    manager.start()
    await asyncio.wait_for(called.wait(), timeout=1)
    await manager.wait(job.id)

    assert repository.get_job(job.id).status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_subtitle_import_is_prepared_after_acceptance_and_then_aligned(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    source = tmp_path / "story.txt"
    audio = tmp_path / "story.wav"
    source.write_text("Imported subtitle source text.", encoding="utf-8")
    write_wav(audio)
    job = Job.new(
        JobCreate(
            display_name="subtitle import",
            mode=TtsMode.REST,
            language="en-US",
            account_id="local-subtitle",
            region="local",
            voice=VoiceSettings(
                short_name="local-subtitle-only",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
            subtitle_source_path=source,
            subtitle_requested=True,
        )
    )
    job.status = JobStatus.COMPLETED
    job.merged_path = audio
    job.subtitle_status = SubtitleStatus.PENDING
    repository.create_job(job)

    class NeverTts:
        async def run(self, *_args):
            raise AssertionError("subtitle import must not invoke TTS")

    class SubtitleService:
        async def generate(self, *, srt_path: Path, **_kwargs):
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,100\nImported subtitle source text.\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={"source_coverage": 1.0},
                message="generated",
            )

    manager = JobManager(
        repository,
        rest_runner=NeverTts(),
        batch_runner=NeverTts(),
        subtitle_service=SubtitleService(),
        jobs_root=tmp_path / "jobs",
    )

    manager.prepare_subtitle_import(job.id)
    result = await manager.wait(job.id)

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_status == SubtitleStatus.COMPLETED
    assert result.input_sha256
    assert result.input_characters == len("Imported subtitle source text.")
    chunks = repository.list_chunks(job.id)
    assert len(chunks) == 1
    assert chunks[0].status == ChunkStatus.COMPLETED
    assert chunks[0].duration_ms == 100
    source_metadata = repository.get_source_document_metadata(job.id)
    assert source_metadata["text_characters"] == result.input_characters


@pytest.mark.asyncio
async def test_subtitle_import_preflight_failure_preserves_imported_audio(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    source = tmp_path / "story.txt"
    audio = tmp_path / "broken.wav"
    source.write_text("Imported subtitle source text.", encoding="utf-8")
    audio.write_bytes(b"not-a-wave")
    job = Job.new(
        JobCreate(
            display_name="broken subtitle import",
            mode=TtsMode.REST,
            language="en-US",
            account_id="local-subtitle",
            region="local",
            voice=VoiceSettings(
                short_name="local-subtitle-only",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
            subtitle_source_path=source,
            subtitle_requested=True,
        )
    )
    job.status = JobStatus.COMPLETED
    job.merged_path = audio
    job.subtitle_status = SubtitleStatus.PENDING
    repository.create_job(job)

    class NeverRunner:
        async def run(self, *_args):
            raise AssertionError("invalid import must not invoke synthesis")

    manager = JobManager(
        repository,
        rest_runner=NeverRunner(),
        batch_runner=NeverRunner(),
        jobs_root=tmp_path / "jobs",
    )

    manager.prepare_subtitle_import(job.id)
    result = await manager.wait(job.id)

    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_status == SubtitleStatus.NEEDS_REPAIR
    assert result.error_code == "SUBTITLE_IMPORT_PREFLIGHT_FAILED"
    assert result.merged_path == audio
    assert audio.read_bytes() == b"not-a-wave"


@pytest.mark.asyncio
async def test_manager_recovers_unprepared_subtitle_import_on_start(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    source = tmp_path / "story.txt"
    audio = tmp_path / "story.wav"
    source.write_text("Recovered subtitle import.", encoding="utf-8")
    write_wav(audio)
    job = Job.new(
        JobCreate(
            display_name="recovered subtitle import",
            mode=TtsMode.REST,
            language="en-US",
            account_id="local-subtitle",
            region="local",
            voice=VoiceSettings(
                short_name="local-subtitle-only",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
            subtitle_source_path=source,
            subtitle_requested=True,
        )
    )
    job.status = JobStatus.COMPLETED
    job.merged_path = audio
    job.subtitle_status = SubtitleStatus.PENDING
    repository.create_job(job)

    class NeverRunner:
        async def run(self, *_args):
            raise AssertionError("recovery must not invoke synthesis")

    class SubtitleService:
        async def generate(self, *, srt_path: Path, **_kwargs):
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,100\nRecovered subtitle import.\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={"source_coverage": 1.0},
                message="generated",
            )

    manager = JobManager(
        repository,
        rest_runner=NeverRunner(),
        batch_runner=NeverRunner(),
        subtitle_service=SubtitleService(),
        jobs_root=tmp_path / "jobs",
    )

    manager.start()
    for _ in range(100):
        if manager.lifecycle_snapshot()["state"] == "ready":
            break
        await asyncio.sleep(0.01)
    result = await manager.wait(job.id)

    assert result.subtitle_status == SubtitleStatus.COMPLETED
    assert result.input_sha256
    assert len(repository.list_chunks(job.id)) == 1


@pytest.mark.asyncio
async def test_manager_recovers_every_job_across_multiple_keyset_pages(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    jobs = [stored_job(repository, tmp_path, TtsMode.BATCH) for _ in range(205)]
    called: set[str] = set()

    class FakeRunner:
        async def run(self, job_id, _control):
            called.add(job_id)
            completed = repository.get_job(job_id)
            completed.status = JobStatus.COMPLETED
            repository.save_job(completed)
            return completed

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())

    manager.start()
    for _ in range(500):
        if manager.lifecycle_snapshot()["state"] == "ready":
            break
        await asyncio.sleep(0.01)
    await asyncio.gather(*(manager.wait(job.id) for job in jobs))

    snapshot = manager.lifecycle_snapshot()
    assert called == {job.id for job in jobs}
    assert snapshot["state"] == "ready"
    assert snapshot["recovery_total"] == len(jobs)
    assert snapshot["recovery_processed"] == len(jobs)


@pytest.mark.asyncio
async def test_manager_pauses_active_job_at_chunk_boundary_and_resumes(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    started: list[int] = []

    class FakeRunner:
        async def run(self, job_id, control):
            running = repository.get_job(job_id)
            running.status = JobStatus.RUNNING
            repository.save_job(running)

            async def worker(chunk: int) -> None:
                started.append(chunk)
                if chunk == 1:
                    first_started.set()
                    await release_first.wait()

            await run_chunks([1, 2], worker, control)
            completed = repository.get_job(job_id)
            completed.status = JobStatus.COMPLETED
            repository.save_job(completed)
            return completed

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())
    manager.submit(job.id)
    await first_started.wait()

    pause_requested = manager.pause(job.id)
    assert pause_requested.status == JobStatus.PAUSING
    release_first.set()
    for _ in range(100):
        if repository.get_job(job.id).status == JobStatus.PAUSED:
            break
        await asyncio.sleep(0.01)

    assert started == [1]
    assert repository.get_job(job.id).status == JobStatus.PAUSED

    manager.resume(job.id)
    result = await manager.wait(job.id)
    assert started == [1, 2]
    assert result.status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_manager_cancels_at_safe_chunk_boundary(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    started: list[int] = []

    class FakeRunner:
        async def run(self, job_id, control):
            running = repository.get_job(job_id)
            running.status = JobStatus.RUNNING
            repository.save_job(running)

            async def worker(chunk: int) -> None:
                started.append(chunk)
                if chunk == 1:
                    first_started.set()
                    await release_first.wait()

            await run_chunks([1, 2], worker, control)
            return repository.get_job(job_id)

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())
    manager.submit(job.id)
    await first_started.wait()

    manager.cancel(job.id)
    release_first.set()
    result = await manager.wait(job.id)

    assert started == [1]
    assert result.status == JobStatus.CANCELLED


def test_batch_job_cannot_pause_after_azure_submission(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.BATCH)
    job.transition(JobStatus.PREPARING)
    job.transition(JobStatus.RUNNING)
    job.batch_submitted = True
    repository.save_job(job)

    class FakeRunner:
        async def run(self, job_id, _control):
            return repository.get_job(job_id)

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())

    with pytest.raises(InvalidTransition, match="Azure Batch"):
        manager.pause(job.id)

    with pytest.raises(InvalidTransition, match="Azure Batch"):
        manager.cancel(job.id)


def test_running_batch_job_cannot_claim_local_pause_before_submit_race(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.BATCH)
    job.transition(JobStatus.PREPARING)
    job.transition(JobStatus.RUNNING)
    repository.save_job(job)

    class FakeRunner:
        async def run(self, job_id, _control):
            return repository.get_job(job_id)

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())

    with pytest.raises(InvalidTransition, match="Azure Batch"):
        manager.pause(job.id)
    with pytest.raises(InvalidTransition, match="Azure Batch"):
        manager.cancel(job.id)


@pytest.mark.asyncio
async def test_retry_resets_only_failed_chunks(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    completed = Chunk.from_text(job.id, 1, "done", "settings")
    completed.status = ChunkStatus.COMPLETED
    failed = Chunk.from_text(job.id, 2, "retry", "settings")
    failed.status = ChunkStatus.FAILED_RETRYABLE
    failed.attempt = 3
    repository.add_chunks(job.id, [completed, failed])
    job = repository.get_job(job.id)
    job.status = JobStatus.FAILED
    repository.save_job(job)
    observed: list[tuple[ChunkStatus, int]] = []

    class FakeRunner:
        async def run(self, job_id, _control):
            observed.extend(
                (chunk.status, chunk.attempt)
                for chunk in repository.list_chunks(job_id)
            )
            result = repository.get_job(job_id)
            result.status = JobStatus.COMPLETED
            repository.save_job(result)
            return result

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())

    manager.retry(job.id)
    result = await manager.wait(job.id)

    assert observed == [(ChunkStatus.COMPLETED, 0), (ChunkStatus.PENDING, 0)]
    assert result.status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_recover_missing_resets_invalid_completed_chunks_before_submit(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    valid_path = tmp_path / "chunks" / "001.wav"
    write_wav(valid_path)
    valid = Chunk.from_text(job.id, 1, "done", "settings")
    valid.status = ChunkStatus.COMPLETED
    valid.output_path = valid_path
    valid.byte_size = valid_path.stat().st_size
    valid.duration_ms = 100
    invalid = Chunk.from_text(job.id, 2, "missing", "settings")
    invalid.status = ChunkStatus.COMPLETED
    invalid.output_path = tmp_path / "chunks" / "002.wav"
    failed = Chunk.from_text(job.id, 3, "failed", "settings")
    failed.status = ChunkStatus.FAILED_RETRYABLE
    failed.attempt = 3
    repository.add_chunks(job.id, [valid, invalid, failed])
    job = repository.get_job(job.id)
    job.status = JobStatus.FAILED
    repository.save_job(job)
    observed: list[tuple[int, ChunkStatus, int]] = []

    class FakeRunner:
        async def run(self, job_id, _control):
            observed.extend(
                (chunk.sequence, chunk.status, chunk.attempt)
                for chunk in repository.list_chunks(job_id)
            )
            result = repository.get_job(job_id)
            result.status = JobStatus.COMPLETED
            repository.save_job(result)
            return result

    manager = JobManager(repository, rest_runner=FakeRunner(), batch_runner=FakeRunner())

    manager.recover_missing(job.id)
    result = await manager.wait(job.id)

    assert observed == [
        (1, ChunkStatus.COMPLETED, 0),
        (2, ChunkStatus.PENDING, 0),
        (3, ChunkStatus.PENDING, 0),
    ]
    assert result.status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_rebuild_subtitles_uses_existing_merged_audio_without_tts(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    source = tmp_path / "story.txt"
    source.write_text("Existing text", encoding="utf-8")
    merged = tmp_path / "output" / "story_full.wav"
    write_wav(merged)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.input_snapshot_path = source
    job.merged_path = merged
    known_bad_srt = tmp_path / "output" / "后台任务.srt"
    known_bad_srt.write_text("KNOWN BAD FINAL SRT", encoding="utf-8")
    job.srt_path = known_bad_srt
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.subtitle_source = "azure_word_boundary"
    job.subtitle_timing_source = "azure_word_boundary"
    job.error_code = "SUBTITLE_ALIGN_FAILED"
    job.error_message = "subtitle SRT readback failed: source text coverage changed"
    job.subtitle_quality = {
        "large_gap_examples": [
            {"chunk_sequence": 2, "start_ms": 1_000, "end_ms": 4_000}
        ]
    }
    repository.save_job(job)
    called: list[tuple[Path, bool, bool, bool, frozenset[int]]] = []

    class FakeTtsRunner:
        async def run(self, *_args):
            raise AssertionError("subtitle-only recovery must not call the TTS runner")

    class FakeSubtitleService:
        async def generate(
            self,
            *,
            job,
            chunks,
            merged_path: Path,
            srt_path: Path,
            force_local: bool = False,
            clear_cache: bool = False,
            low_confidence_only: bool = False,
            retry_sequences: set[int] | None = None,
            **_kwargs,
        ):
            called.append(
                (
                    merged_path,
                    force_local,
                    clear_cache,
                    low_confidence_only,
                    frozenset(retry_sequences or set()),
                )
            )
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\nExisting text\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={"source_coverage": 1.0},
                message="rebuilt",
            )

    manager = JobManager(
        repository,
        rest_runner=FakeTtsRunner(),
        batch_runner=FakeTtsRunner(),
        subtitle_service=FakeSubtitleService(),
    )

    manager.rebuild_subtitles(
        job.id,
        force_local=True,
        clear_cache=True,
        low_confidence_only=True,
    )
    result = await manager.wait(job.id)

    assert called == [(merged, True, True, True, frozenset({2}))]
    assert result.status == JobStatus.COMPLETED
    assert result.srt_path and result.srt_path.read_text(encoding="utf-8")
    assert "KNOWN BAD" not in result.srt_path.read_text(encoding="utf-8")
    assert result.subtitle_source == "local_forced_alignment"
    recovery_path = tmp_path / "jobs" / job.id / "subtitle_recovery.json"
    recovery = json.loads(recovery_path.read_text(encoding="utf-8"))
    assert recovery["old_failure"]["error_code"] == "SUBTITLE_ALIGN_FAILED"
    assert "coverage changed" in recovery["old_failure"]["error_message"]
    assert recovery["new_validation"]["source_coverage"] == 1.0
    assert recovery["existing_audio_reused"] is True
    assert recovery["tts_invoked"] is False
    assert recovery["usage_delta"]["event_count"] == 0
    assert recovery["usage_delta"]["azure_billable_characters"] == 0


def test_subtitle_recovery_preview_explains_failure_change_and_scope(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "story.wav"
    write_wav(merged)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    job.error_code = "SUBTITLE_ALIGN_FAILED"
    job.error_message = "timing mapping confidence below required"
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.subtitle_quality = {
        "large_gap_examples": [
            {"chunk_sequence": 7, "start_ms": 1_000, "end_ms": 4_000}
        ]
    }
    repository.save_job(job)
    manager = JobManager(repository, rest_runner=None, batch_runner=None)

    plan = manager.preview_subtitle_recovery(
        job.id,
        force_local=True,
        low_confidence_only=True,
    )

    assert plan["failure_class"] == "mapping_ambiguous"
    assert plan["retry_sequences"] == [7]
    assert plan["estimated_scope"] == "仅重做异常分段：#7"
    assert "provider" in plan["changed_dimensions"]


def test_mapping_failure_preview_targets_the_persisted_repair_window(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "mapping-window.wav"
    write_wav(merged, duration_seconds=90)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    job.input_characters = 12_000
    job.error_code = "SUBTITLE_ALIGN_FAILED"
    job.error_message = "continuous unmatched source run of 977 characters"
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.subtitle_quality = {
        "mapping_failure": {
            "failure_kind": "continuous_unmatched_run",
            "repair_window": {
                "sequence": 1,
                "source_start": 3000,
                "source_end": 3978,
                "left_anchor_end_ms": 40_000,
                "right_anchor_start_ms": 40_000,
            },
        }
    }
    repository.save_job(job)
    chunk = Chunk.from_text(job.id, 1, "mapping window source", "settings")
    chunk.duration_ms = 90_000
    repository.add_chunks(job.id, [chunk])
    manager = JobManager(repository, rest_runner=None, batch_runner=None)

    plan = manager.preview_subtitle_recovery(job.id)

    assert plan["failure_class"] == "mapping_ambiguous"
    assert plan["retry_sequences"] == [1]
    assert plan["repair_windows"] == [
        {
            "sequence": 1,
            "audio_start_ms": 30_000,
            "audio_end_ms": 50_000,
            "source_start": 3000,
            "source_end": 3978,
        }
    ]
    assert plan["estimated_scope"] == "仅重做异常分段：#1"


def test_subtitle_recovery_fingerprint_tracks_persisted_timing_file_bytes(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "timing-identity.wav"
    write_wav(merged)
    timing_path = tmp_path / "jobs" / job.id / "candidate.timings.json"
    timing_path.parent.mkdir(parents=True, exist_ok=True)
    timing_path.write_text('[{"text":"first","start_ms":0,"end_ms":500}]', encoding="utf-8")
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    job.error_code = "SUBTITLE_ALIGN_FAILED"
    job.error_message = "timing mapping confidence below required"
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.subtitle_quality = {"timing_trust": {"level": "untrusted"}}
    repository.save_job(job)
    repository.record_timing_candidate(
        job_id=job.id,
        provider="local_forced_alignment",
        language="en-US",
        confidence=0.8,
        anchor_count=1,
        artifact_path=timing_path,
        candidate_id="timing-content-identity",
    )
    manager = JobManager(repository, rest_runner=None, batch_runner=None)

    first = manager.preview_subtitle_recovery(job.id)
    timing_path.write_text(
        '[{"text":"changed","start_ms":0,"end_ms":500}]',
        encoding="utf-8",
    )
    second = manager.preview_subtitle_recovery(job.id)

    assert first["fingerprint"] != second["fingerprint"]
    assert first["timing_identity"] != second["timing_identity"]


def test_source_audio_mismatch_preview_blocks_unchanged_rebuild(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "mismatch.wav"
    write_wav(merged)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.error_message = "source/audio mismatch at source offset 977"
    repository.save_job(job)
    manager = JobManager(repository, rest_runner=None, batch_runner=None)

    plan = manager.preview_subtitle_recovery(job.id)

    assert plan["executable"] is False
    assert plan["required_action"] == "replace_source_or_audio"
    assert plan["estimated_scope"] == "必须更正文稿或音频；不会重复执行相同对齐"
    with pytest.raises(InvalidTransition, match="更正文稿或音频"):
        manager.rebuild_subtitles(job.id)


@pytest.mark.asyncio
async def test_smart_recovery_automatically_relayouts_trusted_timing_failure(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "layout.wav"
    write_wav(merged)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.subtitle_timing_source = "azure_word_boundary"
    job.error_message = "subtitle validation failed: dangling punctuation or quote"
    job.subtitle_quality = {"timing_trust": {"level": "trusted"}}
    repository.save_job(job)
    observed: list[bool] = []

    class FakeSubtitleService:
        async def generate(self, *, srt_path: Path, relayout_only: bool, **_kwargs):
            observed.append(relayout_only)
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\nExisting text\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="azure_word_boundary",
                quality={"source_coverage": 1.0},
                message="relayout complete",
            )

    manager = JobManager(
        repository,
        rest_runner=None,
        batch_runner=None,
        subtitle_service=FakeSubtitleService(),
    )

    preview = manager.preview_subtitle_recovery(job.id)
    manager.rebuild_subtitles(job.id)
    await manager.wait(job.id)

    assert preview["relayout_only"] is True
    assert preview["estimated_scope"] == "复用可信 timing，仅重做断句与排版"
    assert observed == [True]


@pytest.mark.asyncio
async def test_rebuild_subtitles_is_serialized_and_pending_is_not_a_failure(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    jobs: list[Job] = []
    for index in range(2):
        job = stored_job(repository, tmp_path, TtsMode.REST)
        merged = tmp_path / "output" / f"story_{index}_full.wav"
        write_wav(merged)
        job = repository.get_job(job.id)
        job.display_name = f"story-{index}"
        job.status = JobStatus.COMPLETED
        job.merged_path = merged
        repository.save_job(job)
        jobs.append(job)
    active = 0
    max_active = 0

    class FakeTtsRunner:
        async def run(self, *_args):
            raise AssertionError("subtitle-only recovery must not call the TTS runner")

    class SlowSubtitleService:
        async def generate(self, *, srt_path: Path, **_kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            active -= 1
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\nExisting text\n",
                encoding="utf-8",
            )
            return SubtitleResult(
                srt_path=srt_path,
                source="local_forced_alignment",
                quality={"source_coverage": 1.0},
                message="rebuilt",
            )

    manager = JobManager(
        repository,
        rest_runner=FakeTtsRunner(),
        batch_runner=FakeTtsRunner(),
        subtitle_service=SlowSubtitleService(),
    )

    manager.rebuild_subtitles(jobs[0].id, force_local=True)
    manager.rebuild_subtitles(jobs[1].id, force_local=True)
    pending_quality = repository.get_job(jobs[1].id).subtitle_quality or {}

    await asyncio.gather(manager.wait(jobs[0].id), manager.wait(jobs[1].id))

    assert pending_quality["quality_level"] == "pending"
    assert max_active == 1


@pytest.mark.asyncio
async def test_cancel_during_subtitling_preserves_completed_audio_artifact(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "story_full.wav"
    write_wav(merged)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    repository.save_job(job)
    started = asyncio.Event()

    class FakeTtsRunner:
        async def run(self, *_args):
            raise AssertionError("subtitle cancellation must not call the TTS runner")

    class SlowSubtitleService:
        async def generate(self, **_kwargs):
            started.set()
            await asyncio.sleep(10)
            raise AssertionError("cancel should stop subtitle generation")

    manager = JobManager(
        repository,
        rest_runner=FakeTtsRunner(),
        batch_runner=FakeTtsRunner(),
        subtitle_service=SlowSubtitleService(),
    )

    manager.rebuild_subtitles(job.id, force_local=True)
    await asyncio.wait_for(started.wait(), timeout=1)
    cancelling = manager.cancel(job.id)
    result = await manager.wait(job.id)

    assert cancelling.status == JobStatus.COMPLETED
    assert cancelling.subtitle_status == SubtitleStatus.NEEDS_REPAIR
    assert cancelling.error_code == "SUBTITLE_CANCELLED"
    assert result.status == JobStatus.COMPLETED
    assert result.subtitle_status == SubtitleStatus.NEEDS_REPAIR
    assert result.error_code == "SUBTITLE_CANCELLED"
    assert repository.get_audio_artifact(job.id).status == AudioArtifactStatus.COMPLETED


def test_delete_removes_terminal_job_and_chunks(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    chunk = Chunk.from_text(job.id, 1, "done", "settings")
    chunk.status = ChunkStatus.COMPLETED
    repository.add_chunks(job.id, [chunk])
    completed = repository.get_job(job.id)
    completed.status = JobStatus.COMPLETED
    repository.save_job(completed)
    job_dir = tmp_path / "jobs" / job.id
    job_dir.mkdir(parents=True)
    (job_dir / "temp.txt").write_text("temporary", encoding="utf-8")

    manager = JobManager(
        repository,
        rest_runner=object(),
        batch_runner=object(),
        jobs_root=tmp_path / "jobs",
    )

    manager.delete(job.id)

    with pytest.raises(KeyError):
        repository.get_job(job.id)
    assert not job_dir.exists()


def test_delete_rejects_active_job(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    running = repository.get_job(job.id)
    running.status = JobStatus.RUNNING
    repository.save_job(running)
    manager = JobManager(
        repository,
        rest_runner=object(),
        batch_runner=object(),
        jobs_root=tmp_path / "jobs",
    )

    with pytest.raises(InvalidTransition, match="cannot delete active job"):
        manager.delete(job.id)

    assert repository.get_job(job.id).status == JobStatus.RUNNING
