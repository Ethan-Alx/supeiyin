"""Synthetic reliability probes at existing subtitle/worker interfaces."""
import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from supeiyin.domain.models import Job, JobCreate, Chunk, VoiceSettings, OutputFormat, TtsMode
from supeiyin.alignment.worker import align_chunk_adaptively, _result_timings
from supeiyin.alignment.runner import LocalAlignmentRunner, AlignmentResult
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
from supeiyin.subtitles.service import SubtitleService
from supeiyin.subtitles.timing_trust import evaluate_timing_trust
from supeiyin.subtitles.scoped_repair import ScopedRepair, ScopedRepairError


async def main():
    report = {}
    with tempfile.TemporaryDirectory(prefix="supeiyin-stability-audit-") as folder:
        root = Path(folder)
        words = [f"word{i:03d}" for i in range(30)]
        source = " ".join(words)
        def model_output(collapsed):
            return SimpleNamespace(segments=[SimpleNamespace(words=[SimpleNamespace(
                word=w, start=0 if collapsed else i,
                end=1 if collapsed else i + 1) for i, w in enumerate(words)])])
        class Model:
            calls = 0
            def align(self, *args, **kwargs):
                self.calls += 1
                return model_output(self.calls == 1)
        model = Model()
        selected, quality, strategy = align_chunk_adaptively(model, audio_path="unused.wav",
            source_text=source, language="en", profile="fast")
        trust = evaluate_timing_trust(provider="local_forced_alignment", source_text=source,
            timings=[RawTiming(**t) for t in _result_timings(selected)], audio_duration_ms=30000)
        good = [RawTiming(**t) for t in _result_timings(model_output(False))]
        usable = SubtitlePipeline().build(source_text=source, language="en", timings=good, audio_duration_ms=30000)
        report["early_strategy_stop"] = {"model_calls": model.calls, "text_confidence": quality.confidence,
            "selected_strategy": strategy, "selected_trusted": trust.trusted, "reasons": trust.reasons,
            "untried_alternative_passes_pipeline": usable.quality.source_coverage == 1}

        for case in ("missing_boundary_file", "malformed_boundary_file"):
            case_root = root / case
            case_root.mkdir()
            text = source + " " + source.replace("word", "next")
            path = case_root / "input.txt"
            path.write_text(text, encoding="utf-8")
            job = Job.new(JobCreate(display_name="audit", mode=TtsMode.BATCH, account_id="account",
                region="local", language="en-US", input_path=path, output_dir=case_root / "output",
                voice=VoiceSettings(short_name="en-US-JennyNeural", output_format=OutputFormat.MP3_24K_160K)))
            chunks = []
            for n, chunk_text in enumerate((source + " ", source.replace("word", "next")), 1):
                chunk = Chunk.from_text(job.id, n, chunk_text, "audit")
                chunk.duration_ms = 30000
                chunk.output_path = case_root / f"{n}.mp3"
                chunk.output_path.write_bytes(b"fixture, never decoded")
                chunks.append(chunk)
            word_path = case_root / "1.word.json"
            word_path.write_text(json.dumps([{"Text":w, "Offset":i * 1000,
                "Duration":1000, "TimeUnit":"ms"} for i,w in enumerate(words)]), encoding="utf-8")
            word_paths = {1:word_path}
            if case == "malformed_boundary_file":
                broken = case_root / "2.word.json"
                broken.write_text("{incomplete", encoding="utf-8")
                word_paths[2] = broken
            class Runner:
                calls = []
                async def align_job(self, **kwargs):
                    self.calls.append([c.sequence for c in kwargs["chunks"]])
                    aligned = []
                    offset = 0
                    for c in kwargs["chunks"]:
                        aligned.extend(RawTiming(w, offset+i*1000, offset+(i+1)*1000)
                                       for i,w in enumerate(c.text.split()))
                        offset += c.duration_ms
                    return AlignmentResult(timings=tuple(aligned), source="local_forced_alignment", message="fixture")
            runner = Runner()
            try:
                result = await SubtitleService(alignment_runner=runner, internal_root=case_root / "internal").generate(
                    job=job, chunks=chunks, merged_path=chunks[0].output_path,
                    azure_word_paths=word_paths, srt_path=case_root / "result.srt")
                report[case] = {"completed":result.srt_path.is_file(), "aligned_sequences":runner.calls}
            except Exception as error:
                report[case] = {"error_type":type(error).__name__, "error":str(error), "aligned_sequences":runner.calls}

        window = {"sequence":1, "audio_start_ms":10000,"audio_end_ms":15000,
                  "source_start": source.index(words[10]), "source_end": source.index(words[15])}
        repair = ScopedRepair(path=root / "repair.json", identity={}, source_text=source,
            language="en-US", audio_duration_ms=30000, windows=[window], baseline=good, pipeline=SubtitlePipeline())
        calls = []
        async def alignment(**kwargs):
            calls.append(kwargs["repair_windows"])
            recovered = AlignmentResult(timings=(RawTiming(" ".join(words[10:15]),10000,16000),),
                                        source="local_forced_alignment", message="fixture boundary overflow")
            return LocalAlignmentRunner._merge_window_result(baseline=kwargs["baseline_timings"],
                recovered=recovered, repair_windows=kwargs["repair_windows"])
        async def save_candidate(*args):
            pass
        try:
            await repair.run(align=alignment, arguments={}, save_candidate=save_candidate, progress=None)
        except ScopedRepairError as error:
            # Inspect expansion availability without modifying the failed state.
            expansion = repair._expand(repair.state["windows"][0])
            report["boundary_merge_stop"] = {"error":str(error), "attempt_count":len(calls),
                "expansion":repair.state["windows"][0]["expansion"],
                "outer_context_available": expansion is not None,
                "expandable":repair.state["windows"][0].get("expandable")}
    assert report["early_strategy_stop"]["model_calls"] == 1
    assert not report["early_strategy_stop"]["selected_trusted"]
    assert report["early_strategy_stop"]["untried_alternative_passes_pipeline"]
    assert report["missing_boundary_file"]["aligned_sequences"] == [[1,2]]
    assert report["malformed_boundary_file"]["error_type"] == "JSONDecodeError"
    assert report["boundary_merge_stop"]["attempt_count"] == 1
    assert report["boundary_merge_stop"]["outer_context_available"]
    assert "scoped subtitle repair produced overlapping timing anchors" in report["boundary_merge_stop"]["error"]
    Path(__file__).with_name("stability-results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


asyncio.run(main())
