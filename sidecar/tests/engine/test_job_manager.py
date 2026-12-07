import asyncio
import errno
import json
import os
import threading
import wave
from pathlib import Path

import pytest

from supeiyin.alignment.runner import AlignmentResult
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
from supeiyin.subtitles.pipeline import RawTiming
from supeiyin.subtitles.service import SubtitleGenerationError, SubtitleResult, SubtitleService


def stored_job(
    repository: Repository, tmp_path: Path, mode: TtsMode, *, account_id: str = "account-1",
) -> Job:
    job = Job.new(
        JobCreate(
            display_name="后台任务",
            mode=mode,
            language="zh-CN",
            account_id=account_id,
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
async def test_repair_button_keeps_low_coverage_evidence_for_local_recovery(tmp_path):
    import hashlib
    from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256

    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    text = "".join(chr(0x4e00+i) for i in range(400))
    job.input_path.write_text(text, encoding="utf-8")
    job.input_snapshot_path = job.input_path
    job.merged_path = tmp_path / "audio.wav"
    write_wav(job.merged_path, 100)
    job.status = JobStatus.COMPLETED
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.total_chunks = job.completed_chunks = 1
    job.error_message = "timing mapping confidence 0.9375 below required 0.9500"
    job.subtitle_quality = {"mapping_failure": {"failure_kind":"low_mapping_confidence"}}
    repository.save_job(job)
    chunk = Chunk.from_text(job.id, 1, text, "fixture")
    chunk.output_path = job.merged_path
    chunk.duration_ms = 100000
    chunk.status = ChunkStatus.COMPLETED
    repository.add_chunks(job.id, [chunk])
    good = [RawTiming(ch, i*250, (i+1)*250) for i,ch in enumerate(text)]
    TimingCandidateStore(tmp_path/"jobs"/job.id/"timing-candidates", {
        "source_sha256":hashlib.sha256(text.encode()).hexdigest(),
        "audio_sha256":file_sha256(job.merged_path), "language":"zh-CN",
        "audio_duration_ms":100000,
    }).save({"provider":"local_forced_alignment", "scope":"job", "timings":[
        {"text":t.text, "start_ms":t.start_ms, "end_ms":t.end_ms}
        for i,t in enumerate(good) if not 110 <= i < 135]})
    calls = []

    class Alignment:
        async def align_job(self, **request):
            calls.append(request)
            assert request.get("repair_windows"), "repair button lost previous mapping evidence"
            assert not request.get("whole_document")
            return AlignmentResult(timings=tuple(good),source="local_forced_alignment",message="repaired")

    manager = JobManager(repository, rest_runner=None, batch_runner=None,
        subtitle_service=SubtitleService(alignment_runner=Alignment(), internal_root=tmp_path/"jobs"))
    await manager.rebuild_subtitles_async(job.id)
    result = await manager.wait(job.id)
    assert result.subtitle_status == SubtitleStatus.COMPLETED, result.error_message
    assert len(calls) == 1
    assert result.srt_path.is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("clear_cache", [False, True])
@pytest.mark.parametrize("interruption", ["cancel", "disk_full"])
async def test_manager_resumes_validated_windows_after_interruption_with_real_subtitle_service(
    tmp_path, monkeypatch, clear_cache, interruption,
):
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    text = "开头第一中间第二结尾。"
    source = tmp_path / "source.txt"
    source.write_text(text, encoding="utf-8")
    audio = tmp_path / "audio.wav"
    write_wav(audio, 10)
    job.status = JobStatus.COMPLETED
    job.merged_path = audio
    job.input_snapshot_path = source
    job.input_characters = len(text)
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.error_message = "timing mapping failed"
    job.subtitle_quality = {"large_gap_examples": [
        {"source_start": start, "source_end": start + 2, "chunk_sequence": 1,
         "start_ms": time_ms, "end_ms": time_ms + 1500,
         "context_start_ms": time_ms, "context_end_ms": time_ms + 1500}
        for start, time_ms in [(2, 2000), (6, 6000)]
    ]}
    repository.save_job(job)
    chunk = Chunk.from_text(job.id, 1, text, "settings")
    chunk.status = ChunkStatus.COMPLETED
    chunk.output_path = audio
    chunk.duration_ms = 10_000
    repository.add_chunks(job.id, [chunk])
    root = tmp_path / "jobs"
    word_path = root / job.id / "chunks" / "0001.word.json"
    word_path.parent.mkdir(parents=True)
    word_path.write_text(json.dumps([
        {"Text": word, "AudioOffset": start, "Duration": 1500, "TimeUnit": "ms"}
        for word, start in [("开头", 0), ("错字", 2000), ("中间", 4000),
                            ("错字", 6000), ("结尾。", 8000)]
    ]), encoding="utf-8")
    calls = []
    cancel_second = True
    replace = os.replace
    disk_failure_pending = interruption == "disk_full"

    def fail_second_reservation(source, destination):
        nonlocal disk_failure_pending
        if disk_failure_pending and Path(destination).name == "scoped-repair.json":
            attempt = json.loads(Path(source).read_text(encoding="utf-8"))["state"]["attempts"][-1]
            if attempt["number"] == 2 and attempt["status"] == "running":
                disk_failure_pending = False
                raise OSError(errno.ENOSPC, "repair checkpoint disk full")
        replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_second_reservation)

    class Alignment:
        async def align_job(self, *, repair_windows, baseline_timings, **_kwargs):
            window = repair_windows[0]
            calls.append(window["source_start"])
            if interruption == "cancel" and cancel_second and window["source_start"] == 6:
                raise asyncio.CancelledError()
            timings = [RawTiming(text[window["source_start"]:window["source_end"]],
                                 window["audio_start_ms"], window["audio_end_ms"])]
            timings.extend(item for item in baseline_timings if
                           item.end_ms <= window["audio_start_ms"] or
                           item.start_ms >= window["audio_end_ms"])
            return AlignmentResult(tuple(sorted(timings, key=lambda item: item.start_ms)),
                                   "local_forced_alignment", "repaired")

    class NeverTts:
        async def run(self, *_args):
            raise AssertionError("subtitle recovery must not synthesize audio")

    def make_manager(repo):
        return JobManager(
            repo, rest_runner=NeverTts(), batch_runner=NeverTts(), jobs_root=root,
            subtitle_service=SubtitleService(alignment_runner=Alignment(), internal_root=root),
        )

    manager = make_manager(repository)
    manager.rebuild_subtitles(job.id, force_local=True, low_confidence_only=True,
                              clear_cache=clear_cache)
    cancelled = await manager.wait(job.id)
    assert cancelled.error_code == (
        "SUBTITLE_INTERRUPTED" if interruption == "cancel" else "SUBTITLE_STORAGE_UNAVAILABLE"
    )
    report = json.loads((root / job.id / "subtitle_recovery.json").read_text(encoding="utf-8"))
    assert report["outcome"] == "interrupted"
    cancel_second = False
    repository = Repository(tmp_path / "jobs.db")
    manager = make_manager(repository)
    manager.rebuild_subtitles(job.id, force_local=True, low_confidence_only=True,
                              clear_cache=clear_cache)
    result = await manager.wait(job.id)
    assert result.subtitle_status == SubtitleStatus.COMPLETED, result.error_message
    assert calls == ([2, 6, 6] if interruption == "cancel" else [2, 6])
    assert repository.get_audio_artifact(job.id).status == AudioArtifactStatus.COMPLETED
    assert repository.list_account_usage_events(job.account_id, job_id=job.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"relayout_only": True},
        {"force_local": True, "clear_cache": True, "low_confidence_only": True},
    ],
)
async def test_rebuild_restores_persisted_options_after_process_loss(
    tmp_path, monkeypatch, options
):
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    audio = tmp_path / "audio.wav"
    write_wav(audio)
    job.status = JobStatus.COMPLETED
    job.merged_path = audio
    job.subtitle_requested = True
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    repository.save_job(job)
    observed = []

    class NeverTts:
        async def run(self, *_args):
            raise AssertionError("completed audio must not be synthesized")

    class Recorder:
        async def generate(self, **kwargs):
            observed.append({key: kwargs[key] for key in options})
            raise RuntimeError("stop after observing recovery options")

    manager = JobManager(
        repository,
        rest_runner=NeverTts(),
        batch_runner=NeverTts(),
        subtitle_service=Recorder(),
        jobs_root=tmp_path / "jobs",
    )

    def lose_scheduled_work(coroutine, **_kwargs):
        coroutine.close()
        future = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    with monkeypatch.context() as context:
        context.setattr("supeiyin.engine.job_manager.asyncio.create_task", lose_scheduled_work)
        manager.rebuild_subtitles(job.id, **options)
    restarted = JobManager(
        repository,
        rest_runner=NeverTts(),
        batch_runner=NeverTts(),
        subtitle_service=Recorder(),
        jobs_root=tmp_path / "jobs",
    )
    restarted.start()
    await restarted.wait(job.id)
    await restarted.stop(grace_period_seconds=0.1)
    assert observed == [options]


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
    assert candidates[0].rejected_reason == ("one timing anchor contains 180 canonical characters")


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
                    "coverage_diff": {"edit_counts": {"missing": 0, "added": 1, "replaced": 0}},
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
@pytest.mark.parametrize("external_change", ["changed", "deleted"])
async def test_subtitle_import_is_prepared_after_acceptance_and_then_aligned(
    tmp_path: Path,
    external_change: str,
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

    # Recovery must use the accepted snapshot even if the external input changes.
    accepted_hash = result.input_sha256
    if external_change == "changed":
        source.write_text("A different manuscript.", encoding="utf-8")
    else:
        source.unlink()
    result.subtitle_status = SubtitleStatus.GENERATING
    repository.save_job(result)
    restarted = JobManager(
        repository,
        rest_runner=NeverTts(),
        batch_runner=NeverTts(),
        subtitle_service=SubtitleService(),
        jobs_root=tmp_path / "jobs",
    )
    restarted.start()
    recovered = await restarted.wait(job.id)
    await restarted.stop(grace_period_seconds=0.1)
    assert recovered.subtitle_status == SubtitleStatus.COMPLETED
    assert recovered.input_sha256 == accepted_hash
    assert recovered.subtitle_source_path == recovered.input_snapshot_path
    assert (
        recovered.input_snapshot_path.read_text(encoding="utf-8")
        == "Imported subtitle source text."
    )
    assert repository.list_chunks(job.id)[0].text == "Imported subtitle source text."
    assert repository.get_source_document_metadata(job.id)["raw_sha256"] == accepted_hash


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
                (chunk.status, chunk.attempt) for chunk in repository.list_chunks(job_id)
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
        "large_gap_examples": [{"chunk_sequence": 2, "start_ms": 1_000, "end_ms": 4_000}]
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
        "large_gap_examples": [{"chunk_sequence": 7, "start_ms": 1_000, "end_ms": 4_000}]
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


@pytest.mark.parametrize("paired", [True, False])
def test_mapping_failure_preview_targets_the_persisted_repair_window(
    tmp_path: Path, paired: bool,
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
                **({"context_source_start": 2950, "context_source_end": 4020,
                    "context_audio_start_ms": 38_000, "context_audio_end_ms": 42_000}
                   if paired else {}),
            },
        }
    }
    repository.save_job(job)
    chunk = Chunk.from_text(job.id, 1, "mapping window source", "settings")
    chunk.duration_ms = 90_000
    repository.add_chunks(job.id, [chunk])
    manager = JobManager(repository, rest_runner=None, batch_runner=None)

    plan = manager.preview_subtitle_recovery(job.id, low_confidence_only=not paired)

    assert plan["failure_class"] == "mapping_ambiguous"
    if not paired:
        assert plan["executable"] is False
        assert plan["required_action"] == "refresh_timing_evidence"
        assert plan["repair_windows"] == []
        return
    assert plan["retry_sequences"] == [1]
    assert plan["repair_windows"] == [
        {
            "sequence": 1,
            "audio_start_ms": 38_000,
            "audio_end_ms": 42_000,
            "source_start": 2950,
            "source_end": 4020,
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


def test_low_confidence_mismatch_preview_allows_distinct_repair(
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
    job.error_message = ("source/audio mismatch likely: timing mapping confidence 0.2732 "
                         "below required 0.9500; first unmatched canonical source offset 0")
    repository.save_job(job)
    manager = JobManager(repository, rest_runner=None, batch_runner=None)

    plan = manager.preview_subtitle_recovery(job.id)

    assert plan["executable"] is True
    assert plan["required_action"] == ""
    assert plan["force_local"] is True
    assert plan["alignment_profile"] == "repair"


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "interrupted", "completed"])
@pytest.mark.parametrize("history_source", ["database", "checkpoint"])
def test_recovery_preview_matches_execution_after_prior_attempt(tmp_path, outcome, history_source):
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "recovery.wav"
    write_wav(merged)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.error_code = "SUBTITLE_ALIGN_FAILED"
    job.subtitle_quality = {"timing_trust": {"level": "unknown"}, "scoped_repair": {
        "required_action": "请核对音频 00:27:29.360–00:28:28.670 与对应原稿；原音频和已验证的时间数据已保留。"
    }}
    repository.save_job(job)
    manager = JobManager(repository, rest_runner=None, batch_runner=None)
    first = manager.preview_subtitle_recovery(job.id)
    if history_source == "database":
        repository.record_subtitle_recovery_plan(
            job_id=job.id, fingerprint=first["fingerprint"],
            failure_class=first["failure_class"], changed_dimensions=first["changed_dimensions"],
            plan=first, status=outcome,
        )
    else:
        history = manager.jobs_root / job.id / "subtitle_recovery.json"
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_text(json.dumps({"plan_fingerprint": first["fingerprint"],
                                       "outcome": outcome}), encoding="utf-8")
    before = repository.get_job(job.id).revision
    second = manager.preview_subtitle_recovery(job.id)
    assert second["executable"] is (outcome != "failed")
    assert repository.get_job(job.id).revision == before
    if outcome == "failed":
        assert "27:29.360" in second["estimated_scope"]
        assert "文稿与音频不一致" not in second["estimated_scope"]
        with pytest.raises(InvalidTransition, match="27:29.360"):
            manager.rebuild_subtitles(job.id)
        assert not manager._subtitle_tasks
        assert repository.get_job(job.id).revision == before
        # New timing evidence must remain eligible for a different attempt.
        manager._subtitle_recovery_identities = lambda _job: ("new-evidence", "runtime")
        assert manager.preview_subtitle_recovery(job.id)["executable"] is True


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
@pytest.mark.parametrize("repair_fails", [False, True])
async def test_imported_repair_preserves_bundle_and_bounded_failure_context(
    tmp_path: Path, repair_fails: bool,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    merged = tmp_path / "output" / "imported.wav"
    write_wav(merged, 1)
    job = repository.get_job(job.id)
    job.account_id = "local-subtitle"
    job.status = JobStatus.COMPLETED
    job.merged_path = merged
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.error_message = "imported timing mapping requires bounded audio correction"
    job.input_path.write_text("Existing text", encoding="utf-8")
    job.input_characters = len("Existing text")
    bundle = {"entry_id": "0", "source_origin": "summary_ssml"}
    windows = [{"sequence": 1, "source_start": 0, "source_end": 5,
                "audio_start_ms": 0, "audio_end_ms": 500}]
    job.subtitle_quality = {"timing_bundle": bundle, "imported_timing_repair_windows": windows}
    repository.save_job(job)
    chunk = Chunk.from_text(job.id, 1, "Existing text", "settings")
    chunk.status = ChunkStatus.COMPLETED
    chunk.output_path = merged
    chunk.duration_ms = 1000
    repository.add_chunks(job.id, [chunk])
    observed = []

    class FakeSubtitleService:
        async def generate(self, *, job: Job, srt_path: Path, repair_windows, **_kwargs):
            observed.append((job.subtitle_quality["timing_bundle"],
                             job.subtitle_quality["imported_timing_repair_windows"],
                             list(repair_windows)))
            if repair_fails:
                raise SubtitleGenerationError(
                    "runtime unavailable",
                    diagnostics={"imported_timing_repair_windows": windows},
                )
            srt_path.parent.mkdir(parents=True, exist_ok=True)
            srt_path.write_text(
                "1\n00:00:00,000 --> 00:00:00,500\nExisting text\n", encoding="utf-8",
            )
            return SubtitleResult(srt_path=srt_path, source="local_forced_alignment",
                                  quality={"source_coverage": 1.0}, message="repaired")

    manager = JobManager(repository, rest_runner=None, batch_runner=None,
                         subtitle_service=FakeSubtitleService())
    manager.rebuild_subtitles(job.id)
    completed = await manager.wait(job.id)

    assert observed == [(bundle, windows, windows)]
    if repair_fails:
        assert completed.subtitle_status == SubtitleStatus.NEEDS_REPAIR
        assert completed.subtitle_quality["timing_bundle"] == bundle
        assert completed.subtitle_quality["imported_timing_repair_windows"] == windows
    else:
        assert completed.subtitle_status == SubtitleStatus.COMPLETED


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
            from supeiyin.subtitles.concurrency import subtitle_worker_slot
            # The model-bound service now owns reservation; lightweight
            # imported layout is allowed to bypass it at the manager seam.
            async with subtitle_worker_slot(_kwargs.get("progress_callback")):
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
    assert all(repository.get_job(job.id).subtitle_status == SubtitleStatus.COMPLETED for job in jobs)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["shutdown", "user", "unexpected"])
async def test_subtitle_cancel_during_initial_database_read_preserves_audio(
    tmp_path, trigger, monkeypatch,
):
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    audio = tmp_path / "output" / "audio.wav"
    write_wav(audio)
    job.status = JobStatus.COMPLETED
    job.merged_path = audio
    repository.save_job(job)

    class NoWork:
        async def run(self, *_args):
            raise AssertionError("completed audio must not be synthesized again")

        async def generate(self, **_kwargs):
            raise AssertionError("cancelled work must not begin alignment")

    manager = JobManager(repository, rest_runner=NoWork(), batch_runner=NoWork(),
                         subtitle_service=NoWork())
    original_run = manager.database_executor.run
    reading = asyncio.Event()

    async def block_initial_read(callback, *args, **kwargs):
        if callback == repository.get_job and not reading.is_set():
            reading.set()
            await asyncio.Event().wait()
        return await original_run(callback, *args, **kwargs)

    monkeypatch.setattr(manager.database_executor, "run", block_initial_read)
    manager.rebuild_subtitles(job.id, force_local=True)
    await asyncio.wait_for(reading.wait(), 3)
    task = manager._subtitle_tasks[job.id]
    if trigger == "shutdown":
        await manager.stop(grace_period_seconds=0)
    elif trigger == "user":
        manager.cancel(job.id)
    else:
        task.cancel()
    await task

    result = repository.get_job(job.id)
    assert result.status == JobStatus.COMPLETED
    assert result.merged_path == audio and audio.is_file()
    assert not result.srt_path
    assert result.error_code == (
        "SUBTITLE_CANCELLED" if trigger == "user" else "SUBTITLE_INTERRUPTED"
    )
    assert result.subtitle_status == (
        SubtitleStatus.PENDING if trigger == "shutdown" else SubtitleStatus.NEEDS_REPAIR
    )
    assert result.subtitle_quality["subtitle_execution"]["elapsed_seconds"] >= 0
    assert (len(repository.list_recovery_jobs_page()["items"]) == 1) == (trigger == "shutdown")


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["shutdown", "user", "unexpected"])
@pytest.mark.parametrize("subtitle_only", [False, True])
async def test_subtitle_batch_interruption_preserves_reason_and_restart_intent(
    tmp_path, trigger, subtitle_only, monkeypatch,
):
    from supeiyin.subtitles import concurrency
    monkeypatch.setattr(concurrency, "_GATE", None)
    repository = Repository(tmp_path / "jobs.db")
    jobs = []
    for index in range(3):
        folder = tmp_path / str(index)
        folder.mkdir()
        job = stored_job(repository, folder, TtsMode.REST,
                         account_id="local-subtitle" if subtitle_only else "account-1")
        if subtitle_only:
            job.input_path.write_text("Hello world.", encoding="utf-8")
        audio = folder / "output" / "audio.wav"
        write_wav(audio)
        job.status = JobStatus.COMPLETED
        job.merged_path = audio
        repository.save_job(job)
        jobs.append(job)
    started = asyncio.Event()
    class NoTts:
        async def run(self, *_args):
            raise AssertionError("completed audio must not be synthesized again")
    class Hold:
        async def generate(self, **kwargs):
            async with concurrency.subtitle_worker_slot(kwargs["progress_callback"]):
                kwargs["progress_callback"]({"stage": "chunk_aligning", "progress_percent": 39})
                started.set()
                await asyncio.Event().wait()
    manager = JobManager(repository, rest_runner=NoTts(), batch_runner=NoTts(),
                         subtitle_service=Hold())
    for job in jobs:
        manager.rebuild_subtitles(job.id, force_local=True)
    await asyncio.wait_for(started.wait(), 3)
    for _ in range(100):
        if all((repository.get_job(j.id).subtitle_quality or {}).get("alignment_progress")
               for j in jobs):
            break
        await asyncio.sleep(.01)
    if trigger == "shutdown":
        await manager.stop(grace_period_seconds=0)
    else:
        tasks = list(manager._subtitle_tasks.values())
        for job in jobs:
            if trigger == "user":
                manager.cancel(job.id)
            else:
                manager._subtitle_tasks[job.id].cancel()
        await asyncio.gather(*tasks)
    states = [repository.get_job(j.id) for j in jobs]
    for state in states:
        quality = state.subtitle_quality
        assert state.status == JobStatus.COMPLETED
        assert state.merged_path.is_file()
        assert not state.srt_path
        assert quality["quality_level"] == ("cancelled" if trigger == "user" else "interrupted")
        assert quality["alignment_progress"]["stage"] == quality["quality_level"]
        assert quality["subtitle_execution"]["elapsed_seconds"] >= 0
        assert ("by the user" in state.error_message) == (trigger == "user")
        assert (state.subtitle_status == SubtitleStatus.PENDING) == (trigger == "shutdown")
    assert sum(s.subtitle_quality["alignment_progress"].get("progress_percent") == 39
               for s in states) == 1
    assert (len(repository.list_recovery_jobs_page()["items"]) == 3) == (trigger == "shutdown")
    completed = []
    class Finish:
        async def generate(self, **kwargs):
            completed.append(kwargs["job"].id)
            kwargs["srt_path"].write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
            return SubtitleResult(srt_path=kwargs["srt_path"], source="local_forced_alignment",
                                  quality={"source_coverage": 1}, message="completed")
    restarted = JobManager(repository, rest_runner=NoTts(), batch_runner=NoTts(),
                           subtitle_service=Finish())
    restarted.start()
    await restarted._recovery_task
    for job in jobs:
        await restarted.wait(job.id)
    assert sorted(completed) == (sorted(j.id for j in jobs) if trigger == "shutdown" else [])
    await restarted.stop(grace_period_seconds=0)


@pytest.mark.asyncio
async def test_import_thread_finishing_after_cancel_cannot_revive_subtitle(tmp_path, monkeypatch):
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST, account_id="local-subtitle")
    job.input_path.write_text("Hello world.", encoding="utf-8")
    audio = tmp_path / "audio.wav"
    write_wav(audio)
    job.merged_path = audio
    job.status = JobStatus.COMPLETED
    repository.save_job(job)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    from supeiyin.engine import job_manager as module
    original_validate = module.validate_audio
    def delayed_validate(path):
        started.set()
        assert release.wait(5)
        return original_validate(path)
    monkeypatch.setattr(module, "validate_audio", delayed_validate)
    class NeverRun:
        async def run(self, *_args):
            raise AssertionError("TTS must not run")
        async def generate(self, **_kwargs):
            raise AssertionError("cancelled import must not align")
    manager = JobManager(repository, rest_runner=NeverRun(), batch_runner=NeverRun(),
                         subtitle_service=NeverRun())
    prepare = manager._prepare_subtitle_import
    def tracked_prepare(job_id):
        try:
            return prepare(job_id)
        finally:
            finished.set()
    monkeypatch.setattr(manager, "_prepare_subtitle_import", tracked_prepare)
    manager.prepare_subtitle_import(job.id)
    try:
        assert await asyncio.to_thread(started.wait, 3), repository.get_job(job.id).error_message
        manager.cancel(job.id)
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 3)
    await asyncio.sleep(0)
    result = repository.get_job(job.id)
    assert result.subtitle_status == SubtitleStatus.NEEDS_REPAIR
    assert result.error_code == "SUBTITLE_CANCELLED"
    assert result.subtitle_quality["quality_level"] == "cancelled"
    assert repository.list_recovery_jobs_page()["items"] == []
    await manager.stop(grace_period_seconds=0)


@pytest.mark.asyncio
async def test_async_rebuild_from_transient_loop_owns_work_on_manager_loop(tmp_path):
    repository = Repository(tmp_path / "jobs.db")
    job = stored_job(repository, tmp_path, TtsMode.REST)
    source = tmp_path / "story.txt"
    source.write_text("Hello world.", encoding="utf-8")
    audio = tmp_path / "audio.wav"
    write_wav(audio)
    job = repository.get_job(job.id)
    job.status = JobStatus.COMPLETED
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.merged_path = audio
    job.input_snapshot_path = source
    repository.save_job(job)
    release = asyncio.Event()
    observed_loops = []

    class Service:
        async def generate(self, **_kwargs):
            observed_loops.append(asyncio.get_running_loop())
            await release.wait()
            raise SubtitleGenerationError("test finished")

    manager = JobManager(
        repository, rest_runner=object(), batch_runner=object(), subtitle_service=Service()
    )
    manager.start()
    await manager.wait(job.id)
    owner_loop = asyncio.get_running_loop()
    try:
        await asyncio.to_thread(lambda: asyncio.run(manager.rebuild_subtitles_async(job.id)))
        for _ in range(100):
            if observed_loops:
                break
            await asyncio.sleep(0.01)
        assert observed_loops == [owner_loop]
    finally:
        release.set()
        await manager.stop(grace_period_seconds=0)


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
