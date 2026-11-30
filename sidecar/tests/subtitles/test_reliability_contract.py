from pathlib import Path
import json
import asyncio
import hashlib
import threading

import pytest

from supeiyin.alignment.runner import AlignmentResult, LocalAlignmentRunner
from supeiyin.domain.models import Chunk, Job, JobCreate, OutputFormat, TtsMode, VoiceSettings
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
from supeiyin.subtitles.pipeline import SubtitleLayoutError
from supeiyin.subtitles.recovery import classify_subtitle_diagnostics
from supeiyin.subtitles.scoped_repair import ScopedRepair
from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256
from supeiyin.subtitles.service import SubtitleService


@pytest.mark.asyncio
async def test_successful_local_candidate_relayouts_and_repeats_without_alignment(tmp_path: Path):
    words = [f"word{i:03d}" for i in range(100)]
    source = " ".join(words) + "."
    path = tmp_path / "input.txt"
    path.write_text(source, encoding="utf-8")
    job = Job.new(JobCreate(
        display_name="policy regression", mode=TtsMode.REST, language="en-US",
        account_id="local-subtitle", region="local", input_path=path,
        output_dir=tmp_path / "output", voice=VoiceSettings(
            short_name="en-US-JennyNeural", output_format=OutputFormat.MP3_24K_160K),
    ))
    chunk = Chunk.from_text(job.id, 1, source, "settings")
    chunk.duration_ms = 70_000
    chunk.output_path = tmp_path / "fixture.mp3"
    chunk.output_path.write_bytes(b"audio identity fixture; no model decoding")
    timings = tuple(RawTiming(word, i * 700, (i + 1) * 700)
                    for i, word in enumerate(words) if i not in {20, 40, 60})

    class Runner:
        calls = 0
        current_timings = timings

        async def align_job(self, **_kwargs):
            self.calls += 1
            return AlignmentResult(timings=self.current_timings, source="local_forced_alignment", message="fixture")

    runner = Runner()
    service = SubtitleService(alignment_runner=runner, internal_root=tmp_path / "internal")
    options = dict(job=job, chunks=[chunk], merged_path=chunk.output_path)
    first = await service.generate(**options, force_local=True, srt_path=tmp_path / "first.srt")
    assert first.quality["mapping_confidence"] == .97
    assert first.quality["publication_passed"] is True
    # A later failed attempt must not hide an earlier usable candidate simply
    # because it was saved more recently. Both have valid structural timings.
    candidate_root = tmp_path / "internal" / job.id / "timing-candidates"
    index = json.loads((candidate_root / "index.json").read_text(encoding="utf-8"))
    saved = json.loads((candidate_root / f"{index['entries'][-1]}.json").read_text(encoding="utf-8"))
    TimingCandidateStore(candidate_root, saved["identity"]).save({
        **saved, "timings": saved["timings"][::2],
    })
    for index, relayout in enumerate((True, False)):
        result = await service.generate(**options, relayout_only=relayout, srt_path=tmp_path / f"again{index}.srt")
        assert result.srt_path.is_file()
        assert result.quality["source_coverage"] == 1
        assert result.quality["mapping_confidence"] == .97
    assert runner.calls == 1
    runner.current_timings = timings[::2]
    retained = await service.generate(**options, force_local=True, srt_path=tmp_path / "fallback.srt")
    assert retained.quality["mapping_confidence"] == .97
    assert retained.quality["candidate_selection"][0]["action"] == "retained_stronger_candidate"
    assert runner.calls == 2


@pytest.mark.asyncio
async def test_layout_does_not_block_backend_heartbeat(tmp_path):
    path = tmp_path / "input.txt"
    path.write_text("The quiet river.", encoding="utf-8")
    job = Job.new(JobCreate(display_name="heartbeat", mode=TtsMode.REST,
        account_id="local-subtitle", region="local", language="en-US", input_path=path,
        output_dir=tmp_path, voice=VoiceSettings(short_name="en-US-JennyNeural",
            output_format=OutputFormat.MP3_24K_160K)))
    chunk = Chunk.from_text(job.id, 1, "The quiet river.", "fixture")
    chunk.duration_ms = 3000
    chunk.output_path = tmp_path / "audio.mp3"
    chunk.output_path.write_bytes(b"fixture")
    started, heartbeat = threading.Event(), threading.Event()
    responsive = []

    class Pipeline(SubtitlePipeline):
        def build(self, **options):
            started.set()
            responsive.append(heartbeat.wait(.5))
            return super().build(**options)

    class Runner:
        async def align_job(self, **_options):
            return AlignmentResult(timings=(RawTiming("The quiet river.", 0, 3000),),
                source="local_forced_alignment", message="fixture")

    service = SubtitleService(alignment_runner=Runner(), internal_root=tmp_path / "internal")
    service.pipeline = Pipeline()
    async def backend_heartbeat():
        while not started.is_set():
            await asyncio.sleep(.001)
        heartbeat.set()

    result, _ = await asyncio.gather(service.generate(job=job, chunks=[chunk],
        merged_path=chunk.output_path, srt_path=tmp_path / "out.srt"), backend_heartbeat())
    assert result.srt_path.is_file()
    assert responsive == [True], "layout blocked backend heartbeats"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_partial_boundary_files_realign_only_unavailable_chunk(tmp_path, missing):
    pieces = [" ".join(f"{prefix}{i:03d}" for i in range(30)) + " "
              for prefix in ("word", "next")]
    path = tmp_path / "source.txt"
    path.write_text("".join(pieces), encoding="utf-8")
    job = Job.new(JobCreate(display_name="partial timings", mode=TtsMode.BATCH,
        account_id="account", region="local", language="en-US", input_path=path,
        output_dir=tmp_path / "output", voice=VoiceSettings(
            short_name="en-US-JennyNeural", output_format=OutputFormat.MP3_24K_160K)))
    chunks = []
    for sequence, text in enumerate(pieces, 1):
        chunk = Chunk.from_text(job.id, sequence, text, "settings")
        chunk.duration_ms = 30_000
        chunk.output_path = tmp_path / f"{sequence}.mp3"
        chunk.output_path.write_bytes(b"fixture")
        chunks.append(chunk)
    good_path = tmp_path / "1.word.json"
    good_path.write_text(json.dumps([{"Text":word, "Offset":i * 1000,
        "Duration":1000, "TimeUnit":"ms"} for i, word in enumerate(pieces[0].split())]), encoding="utf-8")
    paths = {1:good_path}
    if not missing:
        broken = tmp_path / "2.word.json"
        broken.write_text("{truncated", encoding="utf-8")
        paths[2] = broken
    calls = []

    class Runner:
        async def align_job(self, **kwargs):
            calls.append([c.sequence for c in kwargs["chunks"]])
            assert calls[-1] == [2], "valid Azure timing must survive another file's failure"
            return AlignmentResult(timings=tuple(
                RawTiming(word, i * 1000, (i + 1) * 1000)
                for i, word in enumerate(pieces[1].split())
            ), source="local_forced_alignment", message="recovered missing chunk")

    result = await SubtitleService(alignment_runner=Runner(), internal_root=tmp_path / "internal").generate(
        job=job, chunks=chunks, merged_path=chunks[0].output_path, azure_word_paths=paths,
        srt_path=tmp_path / "result.srt")
    assert calls == [[2]]
    assert result.quality["source_coverage"] == 1
    assert result.source == "hybrid_azure_local_alignment"
    assert result.quality["boundary_file_errors"][0]["sequence"] == 2


@pytest.mark.asyncio
async def test_merge_boundary_conflict_expands_then_preserves_outside_timing(tmp_path):
    words = [f"word{i:03d}" for i in range(30)]
    source = " ".join(words)
    baseline = tuple(RawTiming(word, i*1000, (i+1)*1000) for i, word in enumerate(words))
    window = dict(sequence=1, audio_start_ms=10_000, audio_end_ms=15_000,
                  source_start=source.index(words[10]), source_end=source.index(words[15]))
    repair = ScopedRepair(path=tmp_path / "repair.json", identity={}, source_text=source,
        language="en-US", audio_duration_ms=30_000, windows=[window], baseline=baseline,
        pipeline=SubtitlePipeline())
    calls = []

    async def align(**kwargs):
        active = kwargs["repair_windows"][0]
        calls.append(active)
        if len(calls) == 1:
            timings = (RawTiming(" ".join(words[10:15]), 10_000, 16_000),)
        else:
            timings = tuple(t for t in baseline if t.start_ms >= active["audio_start_ms"]
                            and t.end_ms <= active["audio_end_ms"])
        return LocalAlignmentRunner._merge_window_result(baseline=kwargs["baseline_timings"],
            recovered=AlignmentResult(timings=timings, source="local_forced_alignment", message="fixture"),
            repair_windows=kwargs["repair_windows"])

    async def save_candidate(*_args):
        pass

    result = await repair.run(align=align, arguments={}, save_candidate=save_candidate, progress=None)
    assert len(calls) == 2
    assert calls[1]["audio_start_ms"] < 10_000
    assert calls[1]["audio_end_ms"] > 15_000
    assert result.timings == baseline


@pytest.mark.parametrize("text,language", [("Hi.", "en"), ("好。", "zh"), ("Hola.", "es"),
                                         ("はい。", "ja"), ("네.", "ko")])
def test_short_cue_failure_identifies_layout_and_source_range(text, language):
    with pytest.raises(SubtitleLayoutError) as rejected:
        SubtitlePipeline().build(source_text=text, language=language,
            timings=[RawTiming(text, 0, 300)], audio_duration_ms=300)
    assert rejected.value.diagnostics == {
        "failure_kind": "short_cue", "sequence": 1, "source_start": 0,
        "source_end": len(text), "start_ms": 0, "end_ms": 300,
    }
    assert classify_subtitle_diagnostics({}, message=str(rejected.value)) == "layout_boundary"


@pytest.mark.asyncio
async def test_implausibly_short_seed_window_expands_before_model_execution(tmp_path):
    words = [f"word{i:03d}" for i in range(30)]
    source = " ".join(words)
    baseline = tuple(RawTiming(word, i*1000, (i+1)*1000) for i, word in enumerate(words))
    window = dict(sequence=1, audio_start_ms=12_000, audio_end_ms=12_160,
                  source_start=source.index(words[12]), source_end=source.index(words[15]))
    repair = ScopedRepair(path=tmp_path / "repair.json", identity={}, source_text=source,
        language="en-US", audio_duration_ms=30_000, windows=[window], baseline=baseline,
        pipeline=SubtitlePipeline())
    calls = []

    async def align(**kwargs):
        active = kwargs["repair_windows"][0]
        assert active["audio_end_ms"] - active["audio_start_ms"] >= 3000
        calls.append(active)
        return AlignmentResult(timings=baseline, source="local_forced_alignment", message="fixture")

    async def save_candidate(*_args):
        pass

    result = await repair.run(align=align, arguments={}, save_candidate=save_candidate, progress=None)
    assert len(calls) == 1
    assert result.timings == baseline


@pytest.mark.asyncio
async def test_imported_layout_bypasses_busy_model_and_model_jobs_remain_serial(tmp_path, monkeypatch):
    from supeiyin.subtitles import concurrency
    monkeypatch.setattr(concurrency, "_GATE", None)
    monkeypatch.setenv("SUPEIYIN_SUBTITLE_WORKERS", "1")
    words = [f"word{i:03d}" for i in range(20)]
    source = " ".join(words)
    timings = tuple(RawTiming(word, i * 1000, (i + 1) * 1000) for i, word in enumerate(words))
    jobs = []
    for i in range(3):
        root = tmp_path / str(i)
        root.mkdir()
        path = root / "input.txt"
        path.write_text(source, encoding="utf-8")
        job = Job.new(JobCreate(display_name=str(i), mode=TtsMode.REST, language="en-US",
            account_id="local-subtitle", region="local", input_path=path, output_dir=root / "output",
            voice=VoiceSettings(short_name="en-US-JennyNeural", output_format=OutputFormat.MP3_24K_160K)))
        chunk = Chunk.from_text(job.id, 1, source, "fixture")
        chunk.duration_ms = 20_000
        chunk.output_path = root / "audio.mp3"
        chunk.output_path.write_bytes(b"fixture")
        jobs.append(dict(job=job, chunks=[chunk], merged_path=chunk.output_path, srt_path=root / "result.srt"))
    release, started = asyncio.Event(), asyncio.Event()

    class Runner:
        calls = 0

        async def align_job(self, **_kwargs):
            self.calls += 1
            started.set()
            await release.wait()
            return AlignmentResult(timings=timings, source="local_forced_alignment", message="fixture")

    runner = Runner()
    service = SubtitleService(alignment_runner=runner, internal_root=tmp_path / "internal")
    imported = jobs[2]
    TimingCandidateStore(tmp_path / "internal" / imported["job"].id / "timing-candidates", {
        "source_sha256":hashlib.sha256(source.encode()).hexdigest(),
        "audio_sha256":file_sha256(imported["merged_path"]), "language":"en-US", "audio_duration_ms":20_000,
    }).save({"provider":"imported_azure_word_boundary", "scope":"job", "timings":[
        {"text":t.text,"start_ms":t.start_ms,"end_ms":t.end_ms} for t in timings]})
    first = asyncio.create_task(service.generate(**jobs[0]))
    second = None
    try:
        await asyncio.wait_for(started.wait(), 3)
        second = asyncio.create_task(service.generate(**jobs[1]))
        fast = await asyncio.wait_for(service.generate(**imported, relayout_only=True), 3)
        assert fast.srt_path.is_file()
        await asyncio.sleep(.02)
        assert runner.calls == 1, "waiting jobs must not start another model"
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second else []))
    assert runner.calls == 2
