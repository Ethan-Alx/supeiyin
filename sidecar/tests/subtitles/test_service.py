from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import threading
from contextlib import suppress
from pathlib import Path

import pytest

from supeiyin.alignment.runner import AlignmentResult
from supeiyin.domain.models import Chunk, Job, JobCreate, OutputFormat, TtsMode, VoiceSettings
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline, TimingMappingError
from supeiyin.subtitles.service import SubtitleGenerationError, SubtitleService


def make_job(tmp_path: Path, *, language: str = "en-US") -> Job:
    source = tmp_path / "story.txt"
    source.write_text("placeholder", encoding="utf-8")
    return Job.new(
        JobCreate(
            display_name="story",
            mode=TtsMode.BATCH,
            language=language,
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name=(
                    "de-DE-KatjaNeural"
                    if language.lower().startswith("de")
                    else "en-US-JennyMultilingualNeural"
                ),
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )


def make_chunk(job: Job, tmp_path: Path, sequence: int, text: str, duration_ms: int) -> Chunk:
    chunk = Chunk.from_text(job.id, sequence, text, "settings")
    chunk.duration_ms = duration_ms
    chunk.output_path = tmp_path / "chunks" / f"{sequence:04d}.mp3"
    chunk.output_path.parent.mkdir(parents=True, exist_ok=True)
    chunk.output_path.write_bytes(b"audio")
    return chunk


@pytest.mark.asyncio
@pytest.mark.parametrize("account_id", ["account", "local-subtitle"])
async def test_low_coverage_automatically_repairs_paired_windows_for_all_job_types(tmp_path, account_id):
    text = "".join(chr(0x4e00+i) for i in range(400))
    job = make_job(tmp_path, language="zh-CN")
    job.account_id = account_id
    chunk = make_chunk(job, tmp_path, 1, text, 100000)
    good = [RawTiming(ch, i*250, (i+1)*250) for i,ch in enumerate(text)]
    missing = set(range(110,135))
    bad = [t for i,t in enumerate(good) if i not in missing]
    calls=[]

    class Aligner:
        async def align_job(self, **request):
            calls.append(request)
            if len(calls)==1:
                return AlignmentResult(timings=tuple(bad), source="local_forced_alignment", message="first")
            assert request.get("repair_windows"), "recovery must have paired local ranges"
            assert not request.get("whole_document"), "must not expand into a full document rerun"
            return AlignmentResult(timings=tuple(good), source="local_forced_alignment", message="repair")

    result = await SubtitleService(alignment_runner=Aligner(), internal_root=tmp_path/"internal").generate(
        job=job, chunks=[chunk], merged_path=chunk.output_path, srt_path=tmp_path/"result.srt")
    assert result.quality["source_coverage"]==1
    assert result.srt_path.is_file()
    assert len(calls)==2


@pytest.mark.asyncio
async def test_manual_repair_refreshes_legacy_low_coverage_before_requesting_whole_audio(tmp_path):
    from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256
    text = "".join(chr(0x4e00+i) for i in range(400))
    job = make_job(tmp_path, language="zh-CN")
    job.subtitle_quality = {"recovery_plan":{"alignment_profile":"repair"},
        "mapping_failure":{"failure_kind":"low_mapping_confidence","mapping_confidence":.9375}}
    chunk = make_chunk(job, tmp_path, 1, text, 100000)
    good = [RawTiming(ch, i*250, (i+1)*250) for i,ch in enumerate(text)]
    missing = set(range(110,135))
    root=tmp_path/"internal"
    TimingCandidateStore(root/job.id/"timing-candidates",{
        "source_sha256":hashlib.sha256(text.encode()).hexdigest(),"audio_sha256":file_sha256(chunk.output_path),
        "language":"zh-CN","audio_duration_ms":100000}).save({
            "provider":"local_forced_alignment","scope":"job",
            "timings":[{"text":t.text,"start_ms":t.start_ms,"end_ms":t.end_ms}
                       for i,t in enumerate(good) if i not in missing]})
    calls=[]
    class Aligner:
        async def align_job(self, **request):
            calls.append(request)
            assert request.get("repair_windows"), "legacy failure must refresh its missing-window evidence"
            assert not request.get("whole_document")
            return AlignmentResult(timings=tuple(good),source="local_forced_alignment",message="repair")
    result=await SubtitleService(alignment_runner=Aligner(),internal_root=root).generate(
        job=job,chunks=[chunk],merged_path=chunk.output_path,srt_path=tmp_path/"result.srt",force_local=True)
    assert result.srt_path.is_file()
    assert len(calls)==1


@pytest.mark.asyncio
@pytest.mark.parametrize("relayout_only", [False, True])
async def test_imported_quote_boundary_publishes_without_alignment(tmp_path, relayout_only):
    from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256

    fixture = json.loads((Path(__file__).parents[1] / "fixtures" /
                          "imported-quote-layout.json").read_text(encoding="utf-8"))
    text = fixture["source"]
    job = make_job(tmp_path)
    job.account_id = "local-subtitle"
    chunk = make_chunk(job, tmp_path, 1, text, fixture["duration_ms"])
    root = tmp_path / "internal"
    TimingCandidateStore(root / job.id / "timing-candidates", {
        "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "audio_sha256": file_sha256(chunk.output_path),
        "language": job.language,
        "audio_duration_ms": fixture["duration_ms"],
    }).save({"provider": "imported_azure_word_boundary", "scope": "job",
             "timings": fixture["timings"]})

    class NeverAlign:
        async def align_job(self, **kwargs):
            raise AssertionError("valid imported timing must not trigger inference")

    result = await SubtitleService(alignment_runner=NeverAlign(), internal_root=root).generate(
        job=job, chunks=[chunk], merged_path=chunk.output_path,
        srt_path=tmp_path / "result.srt", relayout_only=relayout_only,
    )
    assert result.source == "imported_azure_word_boundary"
    assert result.quality["source_coverage"] == 1
    assert result.quality["hard_issue_count"] == 0
    assert result.quality["layout_quality"]["quote_fragment_count"] == 0
    assert result.quality["alignment_runtime"]["inference_executed"] is False
    assert "unavailable" not in result.quality.get("timing_fallback_reason", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_local", [False, True])
@pytest.mark.parametrize("manual_repair", [False, True])
async def test_imported_paragraph_event_repairs_only_its_audio_windows(
    tmp_path, fail_local, manual_repair,
):
    from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256

    words = [f"word{i:02}" for i in range(100)]
    text = " ".join(words) + "."
    good = [RawTiming(w, i * 700, (i + 1) * 700) for i, w in enumerate(words)]
    # Provider erroneously accumulates a paragraph into the final word's event.
    bad = (good[:20] + [RawTiming(" ".join(words[20:31]), 21_600, 21_700)] + good[31:])
    job = make_job(tmp_path)
    job.account_id = "local-subtitle"
    job.subtitle_quality = {"timing_bundle": {"entry_id": "0"}}
    chunk = make_chunk(job, tmp_path, 1, text, 70_000)
    root = tmp_path / "internal"
    TimingCandidateStore(root / job.id / "timing-candidates", {
        "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "audio_sha256": file_sha256(chunk.output_path), "language": job.language,
        "audio_duration_ms": 70_000,
    }).save({"provider": "imported_azure_word_boundary", "scope": "job", "timings": [
        {"text": t.text, "start_ms": t.start_ms, "end_ms": t.end_ms} for t in bad
    ]})
    calls = []

    class WindowAlignment:
        async def align_job(self, **kwargs):
            calls.append(kwargs)
            windows = kwargs.get("repair_windows")
            assert windows and len(windows) == 1, "must never align the complete imported audio"
            window = windows[0]
            assert window["audio_end_ms"] - window["audio_start_ms"] < 15_000
            if fail_local:
                raise RuntimeError("alignment runtime unavailable")
            baseline = kwargs["baseline_timings"]
            start, end = window["audio_start_ms"], window["audio_end_ms"]
            timings = [t for t in baseline if t.end_ms <= start or t.start_ms >= end]
            timings += [t for t in good if t.start_ms >= start and t.end_ms <= end]
            return AlignmentResult(timings=tuple(sorted(timings, key=lambda t: t.start_ms)),
                                   source="local_forced_alignment", message="local correction")

    service = SubtitleService(alignment_runner=WindowAlignment(), internal_root=root)
    options = dict(job=job, chunks=[chunk], merged_path=chunk.output_path,
                   srt_path=tmp_path / "result.srt", relayout_only=True)
    if manual_repair:
        from supeiyin.subtitles.word_boundaries import imported_timing_repair_windows

        windows = imported_timing_repair_windows(text, job.language, bad, 70_000)
        job.subtitle_quality.update({"recovery_plan": {"alignment_profile": "repair"},
                                     "imported_timing_repair_windows": list(windows)})
        options.update(relayout_only=False, force_local=True, repair_windows=windows)
    if fail_local:
        with pytest.raises(SubtitleGenerationError) as error:
            await service.generate(**options)
        assert error.value.diagnostics["imported_timing_repair_windows"]
        assert error.value.diagnostics["repair_execution"]["rounds"] == 1
        assert not (tmp_path / "result.srt").exists()
    else:
        result = await service.generate(**options)
        assert result.quality["source_coverage"] == 1
        assert result.quality["hard_issue_count"] == 0
        assert result.quality["imported_timing_repair"]["window_count"] == 1
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("relayout_only", [False, True])
async def test_layout_failure_keeps_timing_and_reports_cue_location(tmp_path, relayout_only):
    text = "He left the door open ("
    job = make_job(tmp_path)
    chunk = make_chunk(job, tmp_path, 1, text, 6000)
    words = tmp_path / "words.json"
    words.write_text(json.dumps({"WordBoundary": [
        {"Text": word, "AudioOffset": i * 10_000_000, "Duration": 10_000_000}
        for i, word in enumerate(text.split())
    ]}), encoding="utf-8")

    class NeverAlign:
        async def align_job(self, **kwargs):
            raise AssertionError("layout-only corruption cannot be fixed by new acoustic timing")

    with pytest.raises(SubtitleGenerationError) as caught:
        service = SubtitleService(
            alignment_runner=NeverAlign(), internal_root=tmp_path / "internal",
        )
        await service.generate(
            job=job, chunks=[chunk], merged_path=chunk.output_path,
            srt_path=tmp_path / "result.srt", azure_word_paths={1: words},
            relayout_only=relayout_only,
        )
    assert "dangling punctuation or quote" in str(caught.value)
    assert "requires complete trusted timing" not in str(caught.value)
    diagnostics = caught.value.diagnostics
    assert diagnostics["timing_trust"]["level"] == "trusted"
    assert diagnostics["failure_stage"] == "subtitle_layout"
    assert diagnostics["first_failure"]["sequence"] >= 1
    assert diagnostics["first_failure"]["source_end"] == len(text)
    assert "mapping_failure" not in diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_one_repair_call_fixes_newly_detected_mapping_window(tmp_path, automatic):
    job = make_job(tmp_path)
    if automatic:
        job.account_id = "local-subtitle"
    else:
        job.subtitle_quality = {"recovery_plan": {"alignment_profile": "repair"}}
    text = " ".join(f"word{i:02}" for i in range(50)) + "."
    chunk = make_chunk(job, tmp_path, 1, text, 50_000)
    good = [RawTiming(word, i * 1000, (i + 1) * 1000)
            for i, word in enumerate(text.split())]
    bad = [RawTiming(t.text, t.start_ms, 21000 if i == 19 else t.end_ms)
           for i, t in enumerate(good) if i != 20]
    calls = []

    class Alignment:
        async def align_job(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                assert not kwargs.get("repair_windows")
                return AlignmentResult(
                    timings=tuple(bad), source="local_forced_alignment", message="first",
                )
            assert kwargs["repair_windows"]
            return AlignmentResult(
                timings=tuple(good), source="local_forced_alignment", message="fixed",
            )

    service = SubtitleService(alignment_runner=Alignment(), internal_root=tmp_path / "jobs")
    result = await service.generate(
        job=job, chunks=[chunk], merged_path=chunk.output_path, srt_path=tmp_path / "result.srt",
        force_local=True,
    )
    assert result.quality["source_coverage"] == 1
    assert len(calls) == 2
    assert result.quality["repair_execution"]["rounds"] == (1 if automatic else 2)
    assert result.quality["recovery_history"]
    assert result.quality["recovery_history"][0]["first_failure"]


@pytest.mark.asyncio
async def test_progress_and_compute_totals_survive_internal_strategy_restarts(tmp_path):
    job = make_job(tmp_path)
    chunk = make_chunk(job, tmp_path, 1, "The quiet river.", 3000)
    events = []

    class Alignment:
        async def align_job(self, **kwargs):
            callback = kwargs["progress_callback"]
            for event in [
                {"stage": "model_loaded", "model_load_seconds": 1.2},
                {"stage": "chunk_aligning", "progress_percent": 99},
                {"stage": "strategy_completed", "strategy_attempt": {
                    "status": "succeeded", "alignment_seconds": 20}},
                {"stage": "strategy_start", "progress_percent": 0},
                {"stage": "local_repair", "event": "next_window", "round": 2},
                {"stage": "chunk_aligning", "progress_percent": 10},
                {"stage": "strategy_completed", "strategy_attempt": {
                    "status": "succeeded", "alignment_seconds": 2}},
            ]:
                callback(event)
            return AlignmentResult(timings=(RawTiming("The quiet river.", 0, 3000),),
                                   source="local_forced_alignment", message="done")

    service = SubtitleService(alignment_runner=Alignment(), internal_root=tmp_path/'jobs')
    result = await service.generate(
        job=job, chunks=[chunk], merged_path=chunk.output_path, srt_path=tmp_path/'out.srt',
        force_local=True, progress_callback=events.append,
    )
    percents = [e["progress_percent"] for e in events]
    assert percents == sorted(percents)
    assert max(percents) < 100
    assert result.quality["subtitle_execution"]["alignment_seconds"] == 22
    assert result.quality["subtitle_execution"]["model_load_seconds"] == 1.2


@pytest.mark.asyncio
@pytest.mark.parametrize("deterministic", [False, True])
async def test_new_repair_execution_retries_transient_but_retains_failed_mapping(tmp_path, deterministic):
    job = make_job(tmp_path)
    job.subtitle_quality = {"recovery_execution_id": "first"}
    text = " ".join(f"word{i:02}" for i in range(50))
    chunk = make_chunk(job, tmp_path, 1, text, 10000)
    words = tmp_path/'words.json'
    words.write_text(json.dumps([
        {"Text": word, "AudioOffset": i*200, "Duration": 200, "TimeUnit": "ms"}
        for i, word in enumerate(text.split())
    ]), encoding="utf-8")
    calls = []

    class Alignment:
        async def align_job(self, **kwargs):
            calls.append(kwargs["job"].subtitle_quality["recovery_execution_id"])
            if deterministic:
                from supeiyin.subtitles.pipeline import TimingMappingError
                raise TimingMappingError("scoped subtitle repair produced overlapping timing anchors",
                    diagnostics={"failure_kind":"repair_boundary_conflict"})
            if len(calls) == 1:
                raise RuntimeError("temporary inference failure")
            return AlignmentResult(
                timings=tuple(RawTiming(w, i*200, (i+1)*200) for i, w in enumerate(text.split())),
                source="local_forced_alignment", message="fixed")

    service = SubtitleService(alignment_runner=Alignment(), internal_root=tmp_path/'jobs')
    options = dict(job=job, chunks=[chunk], merged_path=chunk.output_path,
                   srt_path=tmp_path/'result.srt', azure_word_paths={1: words}, force_local=True,
                   repair_windows=({"sequence": 1, "source_start": text.index("word24"),
                                    "source_end": text.index("word26")+6,
                                    "audio_start_ms": 4800, "audio_end_ms": 5400},))
    with pytest.raises(SubtitleGenerationError):
        await service.generate(**options)
    previous_calls = list(calls)
    job.subtitle_quality["recovery_execution_id"] = "second"
    if deterministic:
        with pytest.raises(SubtitleGenerationError) as failed_again:
            await service.generate(**options)
        assert calls == previous_calls, "an operation ID is not new acoustic evidence"
        assert "音频" in str(failed_again.value)
        assert failed_again.value.diagnostics["scoped_repair"]["required_action"]
        return
    result = await service.generate(**options)
    assert calls == ["first", "second"]
    assert result.quality["source_coverage"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
async def test_scoped_repair_checkpoint_disk_full_can_resume_without_changing_plan(
    tmp_path, monkeypatch, persistent,
):
    job = make_job(tmp_path)
    text = "The quiet river."
    chunk = make_chunk(job, tmp_path, 1, text, 10_000)
    audio = tmp_path / "merged.mp3"
    audio.write_bytes(b"fixed-audio")
    srt = tmp_path / "story.srt"
    previous_srt = b"1\n00:00:00,000 --> 00:00:05,000\nThe quiet river.\n"
    srt.write_bytes(previous_srt)
    words = tmp_path / "word.json"
    words.write_text(json.dumps([
        {"Text": "wrong", "AudioOffset": 0, "Duration": 5000, "TimeUnit": "ms"},
    ]), encoding="utf-8")
    full = True
    calls = 0
    replace = os.replace

    def disk_full(source, destination):
        if full and Path(destination).name == "scoped-repair.json":
            raise OSError(errno.ENOSPC, "repair checkpoint disk full")
        replace(source, destination)

    class Alignment:
        async def align_job(self, **_kwargs):
            nonlocal calls
            calls += 1
            return AlignmentResult((RawTiming(text, 0, 5000),),
                                   "local_forced_alignment", "aligned")

    async def generate():
        return await SubtitleService(
            alignment_runner=Alignment(), internal_root=tmp_path / "internal",
        ).generate(
            job=job, chunks=[chunk], merged_path=audio, srt_path=srt,
            azure_word_paths={1: words}, force_local=True,
            repair_windows=({"sequence": 1, "source_start": 0, "source_end": len(text),
                             "audio_start_ms": 0, "audio_end_ms": 5000},),
        )

    # A one-shot reservation error must not become a durable rejected candidate.
    def fail_reservation_once(source, destination):
        nonlocal full
        try:
            disk_full(source, destination)
        except OSError:
            if not persistent:
                full = False
            raise

    monkeypatch.setattr(os, "replace", fail_reservation_once)
    with pytest.raises(SubtitleGenerationError, match="disk full") as caught:
        await generate()
    assert caught.value.diagnostics["scoped_repair"]["resumable"] is True
    assert calls == 0
    assert audio.read_bytes() == b"fixed-audio"
    assert srt.read_bytes() == previous_srt
    full = False
    result = await generate()
    assert result.quality["source_coverage"] == 1.0
    assert calls == 1
    assert audio.read_bytes() == b"fixed-audio"


@pytest.mark.asyncio
@pytest.mark.parametrize("write_phase", ["running", "completed"])
async def test_scoped_repair_cancel_during_checkpoint_publish_drains_write_and_resumes(
    tmp_path, monkeypatch, write_phase,
):
    job = make_job(tmp_path)
    text = "The quiet river."
    chunk = make_chunk(job, tmp_path, 1, text, 10_000)
    audio = tmp_path / "merged.mp3"
    audio.write_bytes(b"fixed-audio")
    words = tmp_path / "word.json"
    words.write_text(json.dumps([
        {"Text": "wrong", "AudioOffset": 0, "Duration": 5000, "TimeUnit": "ms"},
    ]), encoding="utf-8")
    writing = threading.Event()
    release = threading.Event()
    armed = True
    calls = 0
    replace = os.replace

    def pause_checkpoint(source, destination):
        nonlocal armed
        if armed and Path(destination).name == "scoped-repair.json":
            payload = json.loads(Path(source).read_text(encoding="utf-8"))
            if payload["state"]["attempts"][-1]["status"] == write_phase:
                armed = False
                writing.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test checkpoint release was not signalled")
        replace(source, destination)

    class Alignment:
        async def align_job(self, **_kwargs):
            nonlocal calls
            calls += 1
            return AlignmentResult((RawTiming(text, 0, 5000),),
                                   "local_forced_alignment", "aligned")

    async def generate():
        return await SubtitleService(
            alignment_runner=Alignment(), internal_root=tmp_path / "internal",
        ).generate(
            job=job, chunks=[chunk], merged_path=audio, srt_path=tmp_path / "story.srt",
            azure_word_paths={1: words}, force_local=True,
            repair_windows=({"sequence": 1, "source_start": 0, "source_end": len(text),
                             "audio_start_ms": 0, "audio_end_ms": 5000},),
        )

    monkeypatch.setattr(os, "replace", pause_checkpoint)
    task = asyncio.create_task(generate())
    try:
        async with asyncio.timeout(5):
            while not writing.is_set():
                await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done(), "cancel abandoned an older checkpoint write"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    result = await generate()
    assert result.quality["source_coverage"] == 1.0
    assert calls == 1  # A completed window is never recomputed; reservation never inferred.
    summary = result.quality["alignment_runtime"]["scoped_repair"]
    assert summary["attempt_count"] == (2 if write_phase == "running" else 1)
    assert summary["consumed_audio_ms"] == (10_000 if write_phase == "running" else 5000)
    assert audio.read_bytes() == b"fixed-audio"


@pytest.mark.asyncio
@pytest.mark.parametrize("final_publish_rejected", [False, True])
@pytest.mark.parametrize("weight_change", ["none", "initial", "later"])
@pytest.mark.parametrize("damaged_checkpoint", [False, True])
async def test_scoped_repair_resumes_after_second_window_cancel_without_repeating_first(
    tmp_path, final_publish_rejected, weight_change, damaged_checkpoint,
):
    job = make_job(tmp_path)
    text = "Alpha first bridge second Omega."
    chunk = make_chunk(job, tmp_path, 1, text, 10_000)
    audio = tmp_path / "merged.mp3"
    audio.write_bytes(b"fixed-audio")
    word_path = tmp_path / "word.json"
    word_path.write_text(json.dumps([
        {"Text": word, "AudioOffset": start, "Duration": 1500, "TimeUnit": "ms"}
        for word, start in [("Alpha", 0), ("wrong", 2000),
                            ("noise" if final_publish_rejected else "bridge", 4000),
                            ("wrong", 6000), ("Omega.", 8000)]
    ]), encoding="utf-8")
    windows = (
        {"sequence": 1, "source_start": 6, "source_end": 11,
         "audio_start_ms": 2000, "audio_end_ms": 3500},
        {"sequence": 1, "source_start": 19, "source_end": 25,
         "audio_start_ms": 6000, "audio_end_ms": 7500},
    )
    calls = []
    cancel_second = True
    weights = "corrupt" if weight_change == "initial" else "verified"

    class Alignment:
        def candidate_identity(self):
            return {"weights_sha256": weights}

        async def align_job(self, *, repair_windows, baseline_timings, **kwargs):
            nonlocal weights
            assert len(repair_windows) == 1
            assert not kwargs["whole_document"]
            window = repair_windows[0]
            calls.append(window["source_start"])
            if cancel_second and window["source_start"] == 19:
                raise asyncio.CancelledError()
            weights = ("replacement" if weight_change == "later" and window["source_start"] == 19
                       else "verified")
            recovered = RawTiming(
                text[window["source_start"]:window["source_end"]],
                window["audio_start_ms"], window["audio_end_ms"],
            )
            kept = [item for item in baseline_timings if not (
                item.end_ms > window["audio_start_ms"]
                and item.start_ms < window["audio_end_ms"]
            )]
            return AlignmentResult(
                timings=tuple(sorted([*kept, recovered], key=lambda item: item.start_ms)),
                source="local_forced_alignment", message="window aligned",
            )

    async def generate():
        # Recreate the service; successful windows must survive outside memory.
        return await SubtitleService(
            alignment_runner=Alignment(), internal_root=tmp_path / "internal",
        ).generate(
            job=job, chunks=[chunk], merged_path=audio,
            srt_path=tmp_path / "output" / "story.srt",
            azure_word_paths={1: word_path}, force_local=True,
            repair_windows=windows, low_confidence_only=True,
        )

    with pytest.raises(asyncio.CancelledError):
        await generate()
    cancel_second = False
    if damaged_checkpoint:
        checkpoint = tmp_path / "internal" / job.id / "scoped-repair.json"
        checkpoint.write_bytes(checkpoint.read_bytes()[:100])
        with pytest.raises(SubtitleGenerationError) as corrupted:
            await generate()
        assert "repair checkpoint is invalid" in str(corrupted.value)
        assert calls == [6, 19]
        assert audio.read_bytes() == b"fixed-audio"
        assert not (tmp_path / "output" / "story.srt").exists()
        return
    if weight_change == "later":
        with pytest.raises(SubtitleGenerationError) as changed_model:
            await generate()
        assert calls == [6, 19, 19]
        assert changed_model.value.diagnostics["scoped_repair"]["completed_windows"] == 1
        assert "alignment identity changed" in str(changed_model.value)
        assert not (tmp_path / "output" / "story.srt").exists()
        return
    if final_publish_rejected:
        with pytest.raises(SubtitleGenerationError) as stopped:
            await generate()
        assert stopped.value.diagnostics["scoped_repair"]["completed_windows"] == 2
        assert calls == [6, 19, 19]
        # Even fully recovered selected windows cannot bypass the whole-source gate.
        with pytest.raises(SubtitleGenerationError):
            await generate()
        assert calls == [6, 19, 19]
        assert not (tmp_path / "output" / "story.srt").exists()
        return
    result = await generate()
    assert calls == [6, 19, 19]
    assert result.srt_path.is_file()
    assert result.quality["source_coverage"] == 1.0
    assert audio.read_bytes() == b"fixed-audio"


@pytest.mark.asyncio
@pytest.mark.parametrize("language,words", [
    ("en-US", ["Alpha", "first", "bridge", "second", "Omega."]),
    ("zh-CN", ["开头", "第一", "中间", "第二", "结尾。"]),
    ("es-ES", ["Inicio", "primero", "puente", "segundo", "Final."]),
    ("ja-JP", ["始まり", "最初", "途中", "二番目", "終わり。"]),
    ("ko-KR", ["시작", "첫째", "중간", "둘째", "끝."]),
])
async def test_scoped_repair_merges_overlapping_windows_without_losing_earlier_source(
    tmp_path, language, words,
):
    job = make_job(tmp_path, language=language)
    text = " ".join(words)
    chunk = make_chunk(job, tmp_path, 1, text, 10_000)
    audio = tmp_path / "merged.mp3"
    audio.write_bytes(b"fixed-audio")
    word_path = tmp_path / "word.json"
    word_path.write_text(json.dumps([
        {"Text": word if index != 1 else "wrong", "AudioOffset": index * 2000,
         "Duration": 1500, "TimeUnit": "ms"} for index, word in enumerate(words)
    ]), encoding="utf-8")
    end = len(" ".join(words[:3]))
    windows = (
        {"sequence": 1, "source_start": len(words[0]) + 1, "source_end": end,
         "audio_start_ms": 0, "audio_end_ms": 5500},
        {"sequence": 1, "source_start": 0, "source_end": len(" ".join(words[:2])),
         "audio_start_ms": 1000, "audio_end_ms": 3500},
    )
    aligned = []

    class Alignment:
        async def align_job(self, *, repair_windows, **_kwargs):
            aligned.extend(repair_windows)
            # The remote boundary returns exactly the text it was asked to align.
            window = repair_windows[0]
            return AlignmentResult(
                timings=(RawTiming(text[window["source_start"]:window["source_end"]], 0, 5500),
                         RawTiming(words[3], 6000, 7500), RawTiming(words[4], 8000, 9500)),
                source="local_forced_alignment", message="window aligned",
            )

    result = await SubtitleService(
        alignment_runner=Alignment(), internal_root=tmp_path / "internal",
    ).generate(
        job=job, chunks=[chunk], merged_path=audio, srt_path=tmp_path / "story.srt",
        azure_word_paths={1: word_path}, force_local=True, repair_windows=windows,
    )
    assert aligned == [{"sequence": 1, "source_start": 0, "source_end": end,
                        "audio_start_ms": 0, "audio_end_ms": 5500}]
    assert result.quality["source_coverage"] == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["recover", "budget", "limit", "runtime", "timeout"])
async def test_scoped_repair_expands_with_paired_source_and_audio_context(
    tmp_path, monkeypatch, outcome,
):
    job = make_job(tmp_path)
    text = "Alpha first bridge second Omega."
    chunk = make_chunk(job, tmp_path, 1, text, 40_000 if outcome == "limit" else 10_000)
    audio = tmp_path / "merged.mp3"
    audio.write_bytes(b"fixed-audio")
    word_path = tmp_path / "word.json"
    word_path.write_text(json.dumps([
        {"Text": word, "AudioOffset": start, "Duration": 1500, "TimeUnit": "ms"}
        for word, start in [("Alpha", 0), ("wrong", 2000), ("bridge", 4000),
                            ("second", 6000), ("Omega.", 8000)]
    ]), encoding="utf-8")
    calls = []
    cancelled = False
    if outcome == "timeout":
        monkeypatch.setattr("supeiyin.subtitles.scoped_repair.MAX_REPAIR_SECONDS", 0.03)

    class Alignment:
        async def align_job(self, *, repair_windows, baseline_timings, **_kwargs):
            nonlocal cancelled
            window = repair_windows[0]
            calls.append(dict(window))
            if outcome == "runtime":
                raise RuntimeError("model unavailable")
            if outcome == "timeout":
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled = True
            # More spoken context is necessary for this synthetic provider.
            keep_bad = window["source_start"] == 6 or outcome != "recover"
            timings = baseline_timings if keep_bad else tuple(
                RawTiming("first" if item.start_ms == 2000 else item.text,
                          item.start_ms, item.end_ms) for item in baseline_timings
            )
            return AlignmentResult(
                timings=tuple(timings), source="local_forced_alignment", message="window aligned",
                runtime={"inference_executed": True, "alignment_device": "cuda",
                         "cuda_usable": True},
            )

    async def generate():
        return await SubtitleService(
            alignment_runner=Alignment(), internal_root=tmp_path / "internal",
        ).generate(
            job=job, chunks=[chunk], merged_path=audio,
            srt_path=tmp_path / "output" / "story.srt", azure_word_paths={1: word_path},
            force_local=True, repair_windows=({"sequence": 1, "source_start": 6, "source_end": 11,
                                              "audio_start_ms": 2000, "audio_end_ms": 3500},),
        )

    if outcome != "recover":
        with pytest.raises(SubtitleGenerationError) as stopped:
            await generate()
        expected = {"budget": 2, "limit": 3, "runtime": 1, "timeout": 1}[outcome]
        assert len(calls) == expected
        evidence = stopped.value.diagnostics["scoped_repair"]
        assert evidence["attempt_count"] == expected
        assert evidence["consumed_audio_ms"] <= evidence["audio_budget_ms"]
        if outcome == "budget":
            assert evidence["stop_reason"] == "repair budget exhausted"
        assert cancelled == (outcome == "timeout")
        with pytest.raises(SubtitleGenerationError):
            await generate()
        assert len(calls) == expected  # Restart cannot reset budgets or a terminal failed plan.
        assert not (tmp_path / "output" / "story.srt").exists()
        if outcome == "timeout":
            monkeypatch.setattr("supeiyin.subtitles.scoped_repair.MAX_REPAIR_SECONDS", 0.06)
            with pytest.raises(SubtitleGenerationError) as new_policy:
                await generate()
            assert len(calls) == expected + 1
            assert new_policy.value.diagnostics["scoped_repair"]["deadline_seconds"] == 0.06
        if outcome == "budget":
            # Different timing evidence is a real changed dimension, unlike
            # restarting an unchanged failed plan.
            updated = json.loads(word_path.read_text(encoding="utf-8"))
            updated[1]["Text"] = "first"
            word_path.write_text(json.dumps(updated), encoding="utf-8")
            recovered = await generate()
            assert recovered.quality["source_coverage"] == 1.0
            assert len(calls) == expected + 1
        return
    result = await generate()
    assert [(item["source_start"], item["source_end"], item["audio_start_ms"],
             item["audio_end_ms"]) for item in calls] == [(6, 11, 2000, 3500), (0, 19, 0, 5500)]
    assert result.quality["source_coverage"] == 1.0
    assert result.quality["alignment_runtime"]["scoped_repair"]["consumed_audio_ms"] == 7000
    assert result.quality["alignment_runtime"]["alignment_device"] == "cuda"
    assert result.quality["alignment_runtime"]["inference_executed"] is True
    resumed = await generate()
    assert len(calls) == 2
    runtime = resumed.quality["alignment_runtime"]
    assert runtime["inference_executed"] is False
    assert "alignment_device" not in runtime  # Historical GPU facts are not this run's work.
    assert runtime["window_runtime_history"][0]["runtime"]["alignment_device"] == "cuda"


def test_source_document_snapshot_is_authoritative_over_chunk_text(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    snapshot = tmp_path / "source" / "input.txt"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text("Raw subtitle source.", encoding="utf-8")
    snapshot.with_name("source-document.json").write_text(
        json.dumps({"subtitle_text": "Original spacing stays."}),
        encoding="utf-8",
    )
    job.input_snapshot_path = snapshot
    chunk = Chunk.from_text(job.id, 1, "Cleanedspacingstays", "settings")

    assert SubtitleService._source_text_for_job(job, [chunk]) == "Original spacing stays."


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["truncated", "missing_text", "hash_mismatch", "unreadable"])
async def test_damaged_source_document_cannot_publish_using_fallback_text(
    tmp_path, monkeypatch, damage,
):
    job = make_job(tmp_path)
    fallback = "Fallback text is not the subtitle."
    snapshot = tmp_path / "snapshot" / "input.txt"
    snapshot.parent.mkdir()
    snapshot.write_text(fallback, encoding="utf-8")
    document = snapshot.with_name("source-document.json")
    payload = {"subtitle_text": fallback,
               "subtitle_sha256": hashlib.sha256(b"The actual original subtitle.").hexdigest()}
    if damage == "missing_text":
        payload.pop("subtitle_text")
    document.write_text("{" if damage == "truncated" else json.dumps(payload), encoding="utf-8")
    job.input_snapshot_path = snapshot
    chunk = make_chunk(job, tmp_path, 1, fallback, 5000)
    words = tmp_path / "word.json"
    words.write_text(json.dumps([
        {"Text": fallback, "AudioOffset": 0, "Duration": 5000, "TimeUnit": "ms"},
    ]), encoding="utf-8")
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fixed audio")
    srt = tmp_path / "existing.srt"
    original_srt = "1\n00:00:00,000 --> 00:00:05,000\nThe actual original subtitle.\n"
    srt.write_text(original_srt, encoding="utf-8")
    if damage == "unreadable":
        read_text = Path.read_text

        def fail_read(path, *args, **kwargs):
            if path == document:
                raise PermissionError("snapshot is locked")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fail_read)

    class NeverAlign:
        async def align_job(self, **_kwargs):
            raise AssertionError("invalid source must be rejected before inference")

    with pytest.raises(ValueError, match="source document snapshot"):
        await SubtitleService(
            alignment_runner=NeverAlign(), internal_root=tmp_path / "internal",
        ).generate(job=job, chunks=[chunk], merged_path=audio, srt_path=srt,
                   azure_word_paths={1: words})
    assert srt.read_text(encoding="utf-8") == original_srt
    assert audio.read_bytes() == b"fixed audio"


@pytest.mark.asyncio
async def test_azure_word_boundaries_and_forced_alignment_share_the_same_renderer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = make_job(tmp_path)
    text = "The receipt stayed inside the pocket."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": word, "AudioOffset": index * 6_000_000, "Duration": 5_000_000}
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )

    alignment_calls = 0

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            nonlocal alignment_calls
            alignment_calls += 1
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 600, (index + 1) * 600)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="local timing",
            )

    service = SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    )
    publisher_calls: list[tuple[int, str]] = []
    original_publish = service.publisher.publish

    def publish_spy(**kwargs):
        publisher_calls.append((id(service.publisher), str(kwargs["source"])))
        return original_publish(**kwargs)

    monkeypatch.setattr(service.publisher, "publish", publish_spy)
    result = await service.generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )
    local_result = await service.generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story-local.srt",
        azure_word_paths={1: word_path},
        force_local=True,
    )

    assert result.source == "azure_word_boundary"
    assert result.srt_path.is_file()

    assert "pocket." in result.srt_path.read_text(encoding="utf-8")
    assert result.quality["source_coverage"] == 1.0
    assert result.quality["subtitle_renderer"] == "fast_reliable"
    assert result.quality["quality_level"] in {"publishable", "review"}
    assert result.quality["timing_trust"]["level"] == "trusted"
    assert result.quality["timing_trust"]["provider"] == "azure_word_boundary"
    assert result.quality["timing_trust"]["anchor_count"] == len(text.split())
    assert result.quality["timing_fallback_reason"] == ""
    assert local_result.source == "local_forced_alignment"
    assert local_result.quality["subtitle_renderer"] == "fast_reliable"
    assert publisher_calls == [
        (id(service.publisher), "azure_word_boundary"),
        (id(service.publisher), "local_forced_alignment"),
    ]
    assert alignment_calls == 1


@pytest.mark.asyncio
async def test_german_synthesis_word_boundaries_publish_original_german_srt(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="de-DE")
    text = "Frau Dr. Weber prüft die Überweisung in München."
    chunk = make_chunk(job, tmp_path, 1, text, 8_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": word,
                        "AudioOffset": index * 8_000_000,
                        "Duration": 7_000_000,
                    }
                    for index, word in enumerate(text.split())
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class AlignmentMustNotRun:
        async def align_job(self, **_kwargs):
            raise AssertionError("trusted German Azure timing must not force local alignment")

    result = await SubtitleService(
        alignment_runner=AlignmentMustNotRun(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "german.srt",
        azure_word_paths={1: word_path},
    )

    srt = result.srt_path.read_text(encoding="utf-8")
    assert result.source == "azure_word_boundary"
    assert result.quality["source_coverage"] == 1.0
    assert result.quality["word_split_count"] == 0
    assert result.quality["overlap_count"] == 0
    assert "Dr. Weber" in srt
    assert "Überweisung" in srt
    assert "München" in srt


@pytest.mark.asyncio
async def test_relayout_only_reuses_complete_azure_timing_without_alignment(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The receipt stayed inside the pocket."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": word, "AudioOffset": index * 6_000_000, "Duration": 5_000_000}
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )

    class AlignmentMustNotRun:
        async def align_job(self, **_kwargs):
            raise AssertionError("relayout-only must not run forced alignment")

    result = await SubtitleService(
        alignment_runner=AlignmentMustNotRun(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
        relayout_only=True,
    )

    assert result.source == "azure_word_boundary"
    assert result.srt_path.is_file()

    identity = result.quality["layout_identity"]
    assert identity["display_profile"]["name"] == "short_video_single_line"
    report = json.loads((tmp_path / "internal" / job.id / "subtitle_quality.json").read_text(
        encoding="utf-8",
    ))
    assert report["quality"]["layout_identity"] == identity
    changed = await SubtitleService(
        alignment_runner=AlignmentMustNotRun(),
        pipeline=SubtitlePipeline(display_profile="comfortable_two_line"),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job, chunks=[chunk], merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt", azure_word_paths={1: word_path},
        relayout_only=True,
    )
    assert changed.quality["layout_identity"]["key"] != identity["key"]
    assert changed.quality["layout_identity"]["timing_sha256"] == identity["timing_sha256"]


@pytest.mark.asyncio
async def test_relayout_only_requires_reusable_timing(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The receipt stayed inside the pocket."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)

    class AlignmentMustNotRun:
        async def align_job(self, **_kwargs):
            raise AssertionError("relayout-only must fail before forced alignment")

    with pytest.raises(SubtitleGenerationError, match="relayout requires complete trusted timing"):
        await SubtitleService(
            alignment_runner=AlignmentMustNotRun(),
            internal_root=tmp_path / "internal",
        ).generate(
            job=job,
            chunks=[chunk],
            merged_path=tmp_path / "merged.mp3",
            srt_path=tmp_path / "output" / "story.srt",
            azure_word_paths={},
            relayout_only=True,
        )


@pytest.mark.asyncio
async def test_azure_same_start_punctuation_does_not_force_local_alignment(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "No, Nico said, you will find it."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": "No", "AudioOffset": 0, "Duration": 10_000_000},
                    {"Text": ",", "AudioOffset": 10_000_000},
                    {"Text": "Nico", "AudioOffset": 10_000_000, "Duration": 800_000},
                    {"Text": "said", "AudioOffset": 17_000_000, "Duration": 8_000_000},
                    {"Text": ",", "AudioOffset": 25_000_000},
                    {"Text": "you", "AudioOffset": 25_000_000, "Duration": 900_000},
                    {"Text": "will", "AudioOffset": 31_000_000, "Duration": 8_000_000},
                    {"Text": "find", "AudioOffset": 39_000_000, "Duration": 8_000_000},
                    {"Text": "it", "AudioOffset": 47_000_000, "Duration": 2_000_000},
                    {"Text": ".", "AudioOffset": 49_000_000},
                ]
            }
        ),
        encoding="utf-8",
    )

    class AlignmentMustNotRun:
        async def align_job(self, **_kwargs):
            raise AssertionError("same-start punctuation should not reject Azure timing")

    result = await SubtitleService(
        alignment_runner=AlignmentMustNotRun(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert result.source == "azure_word_boundary"
    assert result.quality["timing_trust"]["level"] == "trusted"
    assert result.quality["timing_trust"]["monotonic_violation_count"] == 0
    assert result.quality["timing_fallback_reason"] == ""


@pytest.mark.asyncio
async def test_force_local_rebuild_skips_valid_azure_word_boundaries(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The local rebuild must use forced alignment."
    chunk = make_chunk(job, tmp_path, 1, text, 12_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": word, "AudioOffset": index * 7_000_000, "Duration": 5_000_000}
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )
    received_options: list[tuple[bool, bool, bool]] = []

    class FakeAlignment:
        async def align_job(
            self,
            *,
            clear_cache: bool = False,
            low_confidence_only: bool = False,
            whole_document: bool = False,
            **_kwargs,
        ):
            received_options.append((clear_cache, low_confidence_only, whole_document))
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 700, (index + 1) * 700)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="aligned",
                details=(
                    {
                        "sequence": 1,
                        "mapping_confidence": 0.991,
                        "longest_unmatched_run": 3,
                        "checkpoint_reused": False,
                    },
                ),
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
        force_local=True,
        clear_cache=True,
        low_confidence_only=True,
    )

    assert received_options == [(True, True, True)]
    assert result.source == "local_forced_alignment"
    assert result.quality["alignment_details"] == [
        {
            "sequence": 1,
            "mapping_confidence": 0.991,
            "longest_unmatched_run": 3,
            "checkpoint_reused": False,
        }
    ]


@pytest.mark.asyncio
async def test_first_failure_stops_and_one_repair_uses_whole_document_source(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="ko-KR")
    original = "박씨 집안의 시아버지는 여러 해 동안 시어머니를 때리고 욕했다."
    source_path = tmp_path / "original.txt"
    source_path.write_text(original, encoding="utf-8")
    job.subtitle_source_path = source_path
    chunk = make_chunk(
        job,
        tmp_path,
        1,
        "박씨집안의시아버지는여러해동안시어머니를때리고욕했다.",
        8_000,
    )
    calls: list[bool] = []

    class FakeAlignment:
        async def align_job(self, *, whole_document: bool = False, **_kwargs):
            calls.append(whole_document)
            if not whole_document:
                return AlignmentResult(
                    timings=(RawTiming("엉뚱한", 0, 500),),
                    source="local_forced_alignment",
                    message="bad chunk alignment",
                )
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 800, (index + 1) * 800)
                    for index, word in enumerate(original.split())
                ),
                source="local_forced_alignment",
                message="whole document alignment",
                details=(
                    {
                        "sequence": 1,
                        "mapping_confidence": 0.995,
                        "longest_unmatched_run": 0,
                        "alignment_seconds": 2.1,
                    },
                ),
            )

    service = SubtitleService(alignment_runner=FakeAlignment(), internal_root=tmp_path / "internal")
    options = dict(job=job, chunks=[chunk], merged_path=tmp_path / "merged.mp3",
                   srt_path=tmp_path / "output" / "story.srt", azure_word_paths={})
    with pytest.raises(SubtitleGenerationError, match="untrusted"):
        await service.generate(**options)
    assert calls == [False]
    options["merged_path"].write_bytes(b"audio identity")
    job.subtitle_quality = {"recovery_plan": {"alignment_profile": "repair"}}
    result = await service.generate(**options)
    assert calls == [False, True]
    assert result.source == "local_forced_alignment"
    assert result.srt_path.is_file()
    assert result.quality["repair_execution"]["rounds"] == 1


@pytest.mark.asyncio
async def test_scoped_recovery_does_not_expand_to_whole_document(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="ja-JP")
    text = "異常な窓だけを再処理します。"
    chunk = make_chunk(job, tmp_path, 1, text, 8_000)
    calls: list[bool] = []

    class FakeAlignment:
        async def align_job(self, *, whole_document: bool = False, **_kwargs):
            calls.append(whole_document)
            return AlignmentResult(
                timings=(RawTiming("一致しない", 0, 500),),
                source="local_forced_alignment",
                message="scoped alignment remained untrusted",
            )

    with pytest.raises(
        SubtitleGenerationError,
        match="full-document alignment was not started",
    ):
        await SubtitleService(
            alignment_runner=FakeAlignment(),
            internal_root=tmp_path / "internal",
        ).generate(
            job=job,
            chunks=[chunk],
            merged_path=tmp_path / "merged.mp3",
            srt_path=tmp_path / "output" / "story.srt",
            azure_word_paths={},
            low_confidence_only=True,
            retry_sequences={1},
        )

    assert calls == [False]


@pytest.mark.asyncio
async def test_missing_word_json_uses_forced_alignment_instead_of_estimation(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The pocket cannot be split into poc and ket."
    chunk = make_chunk(job, tmp_path, 1, text, 12_000)
    calls = 0

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            nonlocal calls
            calls += 1
            words = text.split()
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 700, (index + 1) * 700)
                    for index, word in enumerate(words)
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    service = SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    )
    result = await service.generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={},
    )

    assert calls == 1
    assert result.source == "local_forced_alignment"
    assert "poc\n\n" not in result.srt_path.read_text(encoding="utf-8")
    assert result.quality["subtitle_renderer"] == "fast_reliable"
    assert result.quality["cache_hit"] is False
    assert (tmp_path / "internal" / job.id / "subtitle_quality.json").is_file()
    assert not list((tmp_path / "output").glob("*.json"))


@pytest.mark.asyncio
async def test_subtitle_source_path_preserves_readable_original_spacing(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="en-US")
    original = "Title: The Family\n\nCouncil forced the mafia boss to step down."
    source_path = tmp_path / "subtitle-source.txt"
    source_path.write_text(original, encoding="utf-8")
    job.subtitle_source_path = source_path
    chunk = make_chunk(
        job,
        tmp_path,
        1,
        "Title:TheFamily Councilforcedthemafiabosstostepdown.",
        8_000,
    )

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=(
                    RawTiming("Title:TheFamily", 0, 1_400),
                    RawTiming("Councilforcedthemafiabosstostepdown.", 1_400, 8_000),
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={},
    )

    srt = result.srt_path.read_text(encoding="utf-8")
    text_lines = [
        line
        for line in srt.splitlines()
        if line.strip() and "-->" not in line and not line.strip().isdigit()
    ]
    flattened = " ".join(text_lines)
    assert "Title: The Family" in srt
    assert "Council forced the mafia boss" in flattened
    assert "Title:TheFamily" not in srt


def test_input_snapshot_is_authoritative_when_chunk_text_was_transformed(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="en-US")
    original = "Title: The Family\n\nCouncil forced the mafia boss to step down."
    snapshot_path = tmp_path / "jobs" / "story" / "input.txt"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(original, encoding="utf-8")
    job.input_snapshot_path = snapshot_path
    chunk = make_chunk(
        job,
        tmp_path,
        1,
        "Title:TheFamily Councilforcedthemafiabosstostepdown.",
        8_000,
    )

    assert SubtitleService._source_text_for_job(job, [chunk]) == original


@pytest.mark.asyncio
async def test_invalid_azure_mapping_falls_back_to_forced_alignment(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    text = "Original source text must remain unchanged."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)
    word_path = tmp_path / "bad.word.json"
    word_path.write_text(
        '{"WordBoundary":[{"Text":"unrelated","AudioOffset":0,"Duration":1000}]}',
        encoding="utf-8",
    )

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 700, (index + 1) * 700)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert result.source == "local_forced_alignment"


@pytest.mark.asyncio
async def test_invalid_azure_timeline_falls_back_to_forced_alignment(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    text = "Every word remains.\n\nOriginal text stays.\n\nNothing is omitted."
    chunk = make_chunk(job, tmp_path, 1, text, 6_000)
    word_path = tmp_path / "flash.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": word, "AudioOffset": 59_000_000, "Duration": 100_000}
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )
    calls = 0

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            nonlocal calls
            calls += 1
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 700, (index + 1) * 700)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert calls == 1
    assert result.source == "local_forced_alignment"


@pytest.mark.asyncio
async def test_sparse_long_form_azure_anchor_falls_back_to_forced_alignment(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    words = [f"word{index}" for index in range(200)]
    text = " ".join(words)
    duration_ms = 600_000
    chunk = make_chunk(job, tmp_path, 1, text, duration_ms)
    word_path = tmp_path / "sparse.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": text,
                        "AudioOffset": 0,
                        "Duration": duration_ms * 10_000,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    calls = 0

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            nonlocal calls
            calls += 1
            step_ms = duration_ms // len(words)
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * step_ms, (index + 1) * step_ms)
                    for index, word in enumerate(words)
                ),
                source="local_forced_alignment",
                message="aligned after Azure timing trust rejection",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert calls == 1
    assert result.source == "local_forced_alignment"
    assert result.quality["timing_fallback_reason"]
    trust = result.quality["timing_trust"]
    assert trust["level"] == "trusted"
    assert trust["provider"] == "local_forced_alignment"
    rejected = result.quality["timing_candidates"][0]
    assert rejected["level"] == "untrusted"
    assert rejected["anchor_count"] == 1
    assert rejected["anchors_per_minute"] < 1


@pytest.mark.asyncio
async def test_only_untrusted_azure_chunks_use_local_alignment(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    first_text = " ".join(f"first{index}" for index in range(120))
    second_words = [f"second{index}" for index in range(120)]
    second_text = " ".join(second_words)
    first = make_chunk(job, tmp_path, 1, first_text, 120_000)
    second = make_chunk(job, tmp_path, 2, second_text, 120_000)
    first_word_path = tmp_path / "0001.word.json"
    first_word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": word,
                        "AudioOffset": index * 10_000_000,
                        "Duration": 8_000_000,
                    }
                    for index, word in enumerate(first_text.split())
                ]
            }
        ),
        encoding="utf-8",
    )
    second_word_path = tmp_path / "0002.word.json"
    second_word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": second_text,
                        "AudioOffset": 0,
                        "Duration": 120_000 * 10_000,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    received_sequences: list[list[int]] = []

    class FakeAlignment:
        async def align_job(self, *, chunks: list[Chunk], **_kwargs):
            received_sequences.append([chunk.sequence for chunk in chunks])
            step_ms = 120_000 // len(second_words)
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * step_ms, (index + 1) * step_ms)
                    for index, word in enumerate(second_words)
                ),
                source="local_forced_alignment",
                message="aligned only the rejected chunk",
                details=(
                    {
                        "sequence": 2,
                        "duration_ms": 120_000,
                        "mapping_confidence": 1.0,
                        "longest_unmatched_run": 0,
                    },
                ),
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[first, second],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: first_word_path, 2: second_word_path},
    )

    assert received_sequences == [[2]]
    assert result.source == "hybrid_azure_local_alignment"
    assert result.quality["timing_trust"]["level"] == "trusted"
    assert result.quality["timing_trust"]["provider"] == "hybrid_azure_local_alignment"
    assert result.quality["timing_fallback_reason"]


@pytest.mark.asyncio
async def test_azure_publish_gate_rejection_records_reason_and_uses_local_alignment(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="ko-KR")
    text = "나는 옆에서 젓가락으로 갈비 한 점을 건드리며 맞은편을 보았다."
    chunk = make_chunk(job, tmp_path, 1, text, 12_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": word,
                        "AudioOffset": index * 10_000_000,
                        "Duration": 8_000_000,
                    }
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )

    class RejectFirstBuildPipeline(SubtitlePipeline):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def build(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ValueError(
                    "subtitle validation failed: cue quality hard gate: "
                    "#1 extreme_reading_speed cps=106.8"
                )
            return super().build(**kwargs)

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 1_500, (index + 1) * 1_500)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="aligned after publish gate rejection",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
        pipeline=RejectFirstBuildPipeline(),
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert result.source == "local_forced_alignment"
    assert "cue quality hard gate" in result.quality["timing_fallback_reason"]


@pytest.mark.asyncio
async def test_alignment_failure_does_not_leave_partial_srt(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    chunk = make_chunk(job, tmp_path, 1, "Audio remains available.", 4_000)
    srt_path = tmp_path / "output" / "story.srt"

    class BrokenAlignment:
        async def align_job(self, **_kwargs):
            raise RuntimeError("alignment runtime unavailable")

    service = SubtitleService(
        alignment_runner=BrokenAlignment(),
        internal_root=tmp_path / "internal",
    )
    with pytest.raises(RuntimeError, match="runtime unavailable") as caught:
        await service.generate(
            job=job,
            chunks=[chunk],
            merged_path=tmp_path / "merged.mp3",
            srt_path=srt_path,
            azure_word_paths={},
        )

    diagnostics = getattr(caught.value, "diagnostics", None)
    assert diagnostics
    assert diagnostics["timing_fallback_reason"] == "Azure word boundary files are unavailable"
    assert diagnostics["timing_candidates"] == []
    assert not srt_path.exists()
    assert not srt_path.with_suffix(".srt.part").exists()


@pytest.mark.asyncio
async def test_mapping_failure_diagnostics_survive_service_recovery_wrapping(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The repeated paragraph requires a bounded recovery window."
    chunk = make_chunk(job, tmp_path, 1, text, 8_000)
    mapping_evidence = {
        "failure_kind": "continuous_unmatched_run",
        "first_unmatched_canonical_offset": 2500,
        "longest_unmatched_run": 977,
        "maximum_unmatched_run": 256,
        "requires_audio_verification": True,
    }

    class MappingFailurePipeline(SubtitlePipeline):
        def build(self, **_kwargs):
            raise TimingMappingError(
                "timing mapping contains a continuous unmatched source run of 977 characters",
                diagnostics=mapping_evidence,
            )

    class ValidAlignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 1_000, (index + 1) * 1_000)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="valid timing candidate",
            )

    with pytest.raises(SubtitleGenerationError) as captured:
        await SubtitleService(
            alignment_runner=ValidAlignment(),
            internal_root=tmp_path / "internal",
            pipeline=MappingFailurePipeline(),
        ).generate(
            job=job,
            chunks=[chunk],
            merged_path=tmp_path / "merged.mp3",
            srt_path=tmp_path / "output" / "story.srt",
            azure_word_paths={},
        )

    assert captured.value.diagnostics["mapping_failure"] == mapping_evidence
    assert captured.value.diagnostics["first_failure"] == {
        "failure_kind": "continuous_unmatched_run",
        "source_canonical_offset": 2500,
        "unmatched_canonical_characters": 977,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["layout", "publication"])
async def test_failed_layout_preserves_alignment_runtime_and_attempts(tmp_path, failure_stage):
    job = make_job(tmp_path)
    chunk = make_chunk(job, tmp_path, 1, "First useful words.", 3000)
    runtime = {"alignment_device": "cuda", "device_name": "test GPU", "inference_executed": True}
    details = ({"sequence": 1, "alignment_seconds": 1.25, "strategy": "fast"},)

    class Alignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=(
                    RawTiming("First", 0, 1000),
                    RawTiming("useful", 1000, 2000),
                    RawTiming("words.", 2000, 3000),
                ),
                source="local_forced_alignment",
                message="completed inference",
                runtime=runtime,
                details=details,
            )

    class FailedLayout(SubtitlePipeline):
        def build(self, **kwargs):
            if failure_stage == "layout":
                raise ValueError("subtitle validation failed: flash cue below 500ms")
            return super().build(**kwargs)

        def write_srt(self, *_args, **_kwargs):
            raise PermissionError("destination locked")

    service = SubtitleService(
        alignment_runner=Alignment(), pipeline=FailedLayout(), internal_root=tmp_path / "internal"
    )
    with pytest.raises(SubtitleGenerationError) as caught:
        await service.generate(
            job=job,
            chunks=[chunk],
            merged_path=chunk.output_path,
            srt_path=tmp_path / "result.srt",
            force_local=True,
        )
    diagnostics = caught.value.diagnostics
    assert diagnostics["alignment_runtime"] == runtime
    assert diagnostics["alignment_details"] == list(details)
    assert diagnostics["timing_source"] == "local_forced_alignment"
    assert diagnostics["timing_trust"]["provider"] == "local_forced_alignment"
    assert diagnostics["publication_passed"] is False
    if failure_stage == "publication":
        assert diagnostics["failure_stage"] == "artifact_publication"
    assert not (tmp_path / "result.srt").exists()

    class NeverAlign:
        async def align_job(self, **_kwargs):
            raise AssertionError("relayout must reuse the candidate saved before failure")

    restarted = SubtitleService(alignment_runner=NeverAlign(), internal_root=tmp_path / "internal")
    result = await restarted.generate(
        job=job,
        chunks=[chunk],
        merged_path=chunk.output_path,
        srt_path=tmp_path / "recovered.srt",
        relayout_only=True,
    )
    assert result.srt_path.is_file()
    assert result.quality["source_coverage"] == 1.0
    assert result.quality["alignment_runtime"]["inference_executed"] is False
    assert result.quality["cache_hit"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["audio", "source", "candidate", "algorithm", "diagnostics_only"])
async def test_saved_candidate_is_not_reused_after_identity_change(tmp_path, change):
    job = make_job(tmp_path)
    chunk = make_chunk(job, tmp_path, 1, "First useful words.", 3000)

    class Alignment:
        revision = "one"
        calls = 0

        def candidate_identity(self):
            if change == "diagnostics_only":
                return {"schema": 4, "model": "base", "model_weights": {"weights_sha256": "weights"},
                    "dependency_lock_sha256": "lock", "worker_sha256": (
                        "1c91624a1efa088d043009003be0a751732a9fa179ebc7c94cf4ccf35d1952e7"
                        if self.revision == "one" else
                        "cb8344b810e59112c4401041846bbad8d2dc6e490091ae60f89f361c9e3c92b2")}
            return {"algorithm": self.revision}

        async def align_job(self, **_kwargs):
            self.calls += 1
            return AlignmentResult(
                timings=(
                    RawTiming("First", 0, 1000),
                    RawTiming("useful", 1000, 2000),
                    RawTiming("words.", 2000, 3000),
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    alignment = Alignment()
    service = SubtitleService(alignment_runner=alignment, internal_root=tmp_path / "internal")
    options = dict(
        job=job, chunks=[chunk], merged_path=chunk.output_path, srt_path=tmp_path / "result.srt"
    )
    await service.generate(**options)
    original_srt = options["srt_path"].read_bytes()
    if change == "audio":
        chunk.output_path.write_bytes(b"different audio")
    elif change == "source":
        chunk.text = "A different source."
    elif change in {"algorithm", "diagnostics_only"}:
        alignment.revision = "two"
    else:
        candidate = next(
            path
            for path in (tmp_path / "internal" / job.id / "timing-candidates").glob("*.json")
            if path.name != "index.json"
        )
        payload = json.loads(candidate.read_text(encoding="utf-8"))
        payload["timings"][0]["end_ms"] = 900
        candidate.write_text(json.dumps(payload), encoding="utf-8")
    if change == "diagnostics_only":
        result = await service.generate(**options, relayout_only=True)
        assert result.quality["alignment_runtime"]["timing_candidate_reused"] is True
        assert alignment.calls == 1
        return
    with pytest.raises(SubtitleGenerationError, match="relayout requires"):
        await service.generate(**options, relayout_only=True)
    assert alignment.calls == 1
    assert options["srt_path"].read_bytes() == original_srt


@pytest.mark.parametrize("offsets", [[0, 0], [0, 1000]])
def test_word_file_with_only_instant_words_cannot_invent_spans(tmp_path, offsets):
    from supeiyin.subtitles.service import parse_azure_timings
    path = tmp_path / "instant.word.json"
    path.write_text(json.dumps([
        {"Text": word, "AudioOffset": offset, "Duration": 0, "TimeUnit": "ms"}
        for word, offset in zip(["Hello", "world"], offsets, strict=True)
    ]), encoding="utf-8")
    with pytest.raises(ValueError, match="有效范围"):
        parse_azure_timings(path, offset_ms=0)

@pytest.mark.asyncio
@pytest.mark.parametrize("sparse", [False, True])
async def test_dense_timing_repair_expands_seconds_of_context_not_one_neighbor(tmp_path, sparse):
    job = make_job(tmp_path)
    words = [f"word{i:02}" for i in range(50)]
    text = " ".join(words)
    gap = 10000 if sparse else 0
    chunk = make_chunk(job, tmp_path, 1, text, 10000 + gap)
    path = tmp_path / "word.json"
    path.write_text(json.dumps([
        {"Text": word if i != 25 else "wrong", "AudioOffset": i * 200 + (gap if i >= 25 else 0),
         "Duration": 200, "TimeUnit": "ms"} for i, word in enumerate(words)
    ]), encoding="utf-8")
    calls = []
    good = tuple(RawTiming(word, i * 200 + (gap if i >= 25 else 0),
                           (i + 1) * 200 + (gap if i >= 25 else 0)) for i, word in enumerate(words))

    class Alignment:
        async def align_job(self, *, repair_windows, baseline_timings, **kwargs):
            window = repair_windows[0]
            calls.append(dict(window))
            enough = (window["audio_start_ms"] <= 4800 if sparse else
                      window["audio_end_ms"] - window["audio_start_ms"] >= 4000)
            return AlignmentResult(
                timings=good if enough else tuple(baseline_timings),
                source="local_forced_alignment", message="window result",
            )

    result = await SubtitleService(
        alignment_runner=Alignment(), internal_root=tmp_path / "internal",
    ).generate(
        job=job, chunks=[chunk], merged_path=chunk.output_path,
        srt_path=tmp_path / "result.srt", azure_word_paths={1: path}, force_local=True,
        repair_windows=({"sequence": 1, "source_start": text.index("word25"),
                         "source_end": text.index("word25") + 6,
                         "audio_start_ms": 5000 + gap, "audio_end_ms": 5200 + gap},),
    )
    assert result.quality["source_coverage"] == 1
    assert len(calls) == 2
    assert calls[1]["audio_end_ms"] - calls[1]["audio_start_ms"] >= 4000


@pytest.mark.asyncio
@pytest.mark.parametrize("robust_has_gap", [False, True])
async def test_repair_full_fallback_changes_profile_instead_of_reusing_failed_candidate(
    tmp_path, robust_has_gap,
):
    job = make_job(tmp_path)
    job.subtitle_quality = {"recovery_plan": {"alignment_profile": "repair"}}
    text = " ".join(f"word{i:02}" for i in range(50)) + "."
    chunk = make_chunk(job, tmp_path, 1, text, 50000)
    good = [RawTiming(word, i * 1000, (i + 1) * 1000)
            for i, word in enumerate(text.split())]
    bad = [RawTiming(t.text, t.start_ms, 21000 if i == 19 else t.end_ms)
           for i, t in enumerate(good) if i != 20]
    profiles = []

    class Alignment:
        async def align_job(self, **kwargs):
            profile = kwargs["job"].subtitle_quality["recovery_plan"]["alignment_profile"]
            profiles.append(profile)
            if kwargs.get("repair_windows") and profile != "repair_robust":
                raise RuntimeError("window algorithm did not return useful timing")
            return AlignmentResult(
                timings=tuple(good if profile == "repair_robust" and (
                    not robust_has_gap or kwargs.get("repair_windows")
                ) else bad),
                source="local_forced_alignment", message="aligned",
            )

    result = await SubtitleService(
        alignment_runner=Alignment(), internal_root=tmp_path / "internal",
    ).generate(job=job, chunks=[chunk], merged_path=chunk.output_path,
               srt_path=tmp_path / "result.srt", force_local=True)
    assert profiles == ["repair", "repair", "repair_robust"] + (
        ["repair_robust"] if robust_has_gap else []
    )
    assert result.quality["source_coverage"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["complete", "early_stop", "transient", "partial", "retained"])
async def test_repair_does_not_repeat_exhausted_full_context_strategies(tmp_path, evidence):
    job = make_job(tmp_path)
    job.subtitle_quality = {"recovery_plan": {"alignment_profile": "repair"}}
    text = " ".join(f"word{i:02}" for i in range(50)) + "."
    chunk = make_chunk(job, tmp_path, 1, text, 50000)
    good = [RawTiming(word, i*1000, (i+1)*1000) for i, word in enumerate(text.split())]
    bad = [RawTiming(t.text, t.start_ms, 21000 if i == 19 else t.end_ms)
           for i, t in enumerate(good) if i != 20]
    calls = []
    attempts = [{"strategy": name, "status": "succeeded",
                 "attempt_index": i, "strategy_count": 3}
                for i, name in enumerate(("coarse_word_alignment", "resegmented_full_context",
                                         "paragraph_token100_robust"), 1)]
    if evidence == "early_stop":
        attempts = attempts[:1]
    elif evidence == "transient":
        attempts[1]["status"] = "failed"
    if evidence == "retained":
        from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256
        TimingCandidateStore(tmp_path/'internal'/job.id/'timing-candidates', {
            "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "audio_sha256": file_sha256(chunk.output_path), "language": job.language,
            "audio_duration_ms": 50000,
        }).save({"provider": "local_forced_alignment", "scope": "job", "alignment_identity": None,
                 "timings": [{"text": t.text, "start_ms": t.start_ms, "end_ms": t.end_ms}
                             for t in bad]})

    class Alignment:
        async def align_job(self, **kwargs):
            profile = kwargs["job"].subtitle_quality["recovery_plan"]["alignment_profile"]
            calls.append(profile)
            if kwargs.get("repair_windows"):
                raise RuntimeError("window algorithm did not return useful timing")
            output = good if profile == "repair_robust" else bad
            if evidence == "retained" and profile == "repair":
                output = bad[3:]
            return AlignmentResult(timings=tuple(output),
                source="local_forced_alignment", message="aligned", details=({
                    "sequence": 1, "duration_ms": 10000 if evidence == "partial" else 50000,
                    "attempts": attempts,
                },))

    service = SubtitleService(alignment_runner=Alignment(), internal_root=tmp_path/'internal')
    if evidence not in {"complete", "retained"}:
        result = await service.generate(job=job, chunks=[chunk], merged_path=chunk.output_path,
                                        srt_path=tmp_path/'result.srt', force_local=True)
        assert "repair_robust" in calls
        assert result.quality["source_coverage"] == 1
        return
    with pytest.raises(SubtitleGenerationError) as caught:
        await service.generate(job=job, chunks=[chunk], merged_path=chunk.output_path,
                               srt_path=tmp_path/'result.srt', force_local=True)
    assert "repair_robust" not in calls
    assert caught.value.diagnostics["repair_execution"]["full_fallback_already_evaluated"] is True
    assert not (tmp_path/'result.srt').exists()


@pytest.mark.asyncio
async def test_repair_escapes_drifted_context_with_bounded_final_expansion(tmp_path):
    """The real long-audio failure used boundaries about ten seconds too early."""
    job = make_job(tmp_path)
    words = [f"word{i:03}" for i in range(240)]
    text = " ".join(words)
    chunk = make_chunk(job, tmp_path, 1, text, 240000)
    good = tuple(RawTiming(word, i * 1000, (i + 1) * 1000)
                 for i, word in enumerate(words))
    path = tmp_path / "word.json"
    path.write_text(json.dumps([
        {"Text": word if i != 120 else "wrong", "AudioOffset": i * 1000,
         "Duration": 1000, "TimeUnit": "ms"} for i, word in enumerate(words)
    ]), encoding="utf-8")
    calls = []

    class Alignment:
        async def align_job(self, *, repair_windows, baseline_timings, **kwargs):
            window = dict(repair_windows[0])
            calls.append(window)
            # Speech needed to locate this passage lies outside both of the
            # old 2.5s/5s expansion radii. Narrow realignment repeats failure.
            enough = window["audio_start_ms"] <= 110000 and window["audio_end_ms"] >= 132000
            partial = tuple(t for t in baseline_timings if
                            t.end_ms <= window["audio_start_ms"] or
                            t.start_ms >= window["audio_end_ms"] or
                            t.start_ms == window["audio_start_ms"])
            return AlignmentResult(timings=good if enough else partial,
                                   source="local_forced_alignment", message="window result")

    result = await SubtitleService(
        alignment_runner=Alignment(), internal_root=tmp_path / "internal",
    ).generate(job=job, chunks=[chunk], merged_path=chunk.output_path,
               srt_path=tmp_path / "result.srt", azure_word_paths={1: path}, force_local=True,
               repair_windows=({"sequence": 1, "source_start": text.index("word120"),
                                "source_end": text.index("word120") + 7,
                                "audio_start_ms": 120000, "audio_end_ms": 121000},))
    assert result.quality["source_coverage"] == 1
    assert len(calls) == 3
    assert all(w["audio_end_ms"] - w["audio_start_ms"] <= 60000 for w in calls)
    assert calls[-1]["audio_start_ms"] > 0 and calls[-1]["audio_end_ms"] < 240000
