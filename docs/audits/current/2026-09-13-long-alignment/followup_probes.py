"""Isolated public-service probes; synthetic input, no models or real jobs."""
import asyncio
import json
import tempfile
import random
from types import SimpleNamespace
from pathlib import Path

from supeiyin.alignment.runner import AlignmentResult
from supeiyin.domain.models import Chunk, Job, JobCreate, OutputFormat, TtsMode, VoiceSettings
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
from supeiyin.subtitles.service import SubtitleService, SubtitleGenerationError
from supeiyin.subtitles.recovery import classify_subtitle_diagnostics
from supeiyin.subtitles import concurrency
from supeiyin.alignment.worker import align_chunk_adaptively


async def main():
    report = {}
    with tempfile.TemporaryDirectory(prefix="supeiyin-subtitle-audit-") as tmp:
        root = Path(tmp)
        words = [f"word{i:03d}" for i in range(100)]
        source = " ".join(words) + "."
        input_path = root / "input.txt"
        input_path.write_text(source, encoding="utf-8")
        job = Job.new(JobCreate(display_name="audit", mode=TtsMode.REST,
            language="en-US", account_id="local-subtitle", region="local",
            voice=VoiceSettings(short_name="en-US-JennyNeural", output_format=OutputFormat.MP3_24K_160K),
            input_path=input_path, output_dir=root / "output"))
        chunk = Chunk.from_text(job.id, 1, source, "audit")
        chunk.duration_ms = 70000
        chunk.output_path = root / "synthetic.mp3"
        chunk.output_path.write_bytes(b"synthetic fixture, never decoded")
        timings = tuple(RawTiming(w, i * 700, (i + 1) * 700)
                        for i, w in enumerate(words) if i not in {20, 40, 60})

        class Runner:
            calls = 0
            async def align_job(self, **kwargs):
                self.calls += 1
                return AlignmentResult(timings=timings, source="local_forced_alignment", message="audit fixture")

        runner = Runner()
        service = SubtitleService(alignment_runner=runner, internal_root=root / "internal")
        options = dict(job=job, chunks=[chunk], merged_path=chunk.output_path,
                       srt_path=root / "initial.srt")
        first = await service.generate(**options, force_local=True)
        report["fresh_local"] = {"completed": first.srt_path.is_file(),
            "mapping_confidence": first.quality.get("mapping_confidence"),
            "source_coverage": first.quality.get("source_coverage"), "align_calls": runner.calls}
        try:
            await service.generate(**{**options, "srt_path": root / "relayout.srt"}, relayout_only=True)
            report["same_candidate_relayout"] = {"completed": True}
        except SubtitleGenerationError as error:
            report["same_candidate_relayout"] = {"completed": False, "error": str(error), "align_calls": runner.calls}
        await service.generate(**{**options, "srt_path": root / "repeat.srt"})
        report["same_candidate_normal_repeat"] = {"completed": True, "align_calls": runner.calls}
        try:
            SubtitlePipeline().build(source_text="Hi.", language="en-US",
                timings=[RawTiming("Hi", 0, 300)], audio_duration_ms=300)
        except ValueError as error:
            report["short_cue"] = {"error": str(error), "diagnostics": getattr(error, "diagnostics", {}),
                "failure_class": classify_subtitle_diagnostics({}, message=str(error))}

        events = []
        started = asyncio.Event()
        async def quick_layout():
            async with concurrency.subtitle_worker_slot(events.append):
                started.set()
        async with concurrency.subtitle_worker_slot():
            pending = asyncio.create_task(quick_layout())
            await asyncio.sleep(0.02)
            report["queue"] = {"quick_job_started_while_slot_held": started.is_set(),
                                "stage": events[-1]["stage"]}
        await pending
        report["queue"]["quick_job_started_after_release"] = started.is_set()
        report["asr_relocation"] = []
        for count in (1000, 1200):
            vocabulary = [f"term{i:02d}" for i in range(50)]
            tokens = vocabulary * (count // 50)
            random.Random(17).shuffle(tokens)
            transcript = ["replacement", *tokens[1:]]
            output = SimpleNamespace(segments=[SimpleNamespace(words=[
                SimpleNamespace(word=w, start=i * .3, end=i * .3 + .25)
                for i, w in enumerate(tokens)])])
            class Model:
                calls = []
                def transcribe(self, *args, **kwargs):
                    self.calls.append("transcribe")
                    return SimpleNamespace(segments=[SimpleNamespace(
                        start=i * .3, end=min(i + 30, count) * .3,
                        text=" ".join(transcript[i:i+30])) for i in range(0, count, 30)])
                def align_words(self, *args, **kwargs):
                    self.calls.append("align_words")
                    return output
                def align(self, *args, **kwargs):
                    self.calls.append("align")
                    return output
            attempts = []
            model = Model()
            _, quality, strategy = align_chunk_adaptively(model, audio_path="unused.wav",
                source_text=" ".join(tokens), language="en", profile="repair",
                attempt_callback=attempts.append)
            report["asr_relocation"].append({"tokens":count,
                "transcript_token_accuracy": (count - 1) / count,
                "selected_strategy": strategy, "model_calls": model.calls,
                "first_strategy_status": next(a["status"] for a in attempts if a["status"] != "started")})
    assert report["fresh_local"]["completed"]
    assert not report["same_candidate_relayout"]["completed"]
    assert report["same_candidate_normal_repeat"]["align_calls"] == 2
    assert report["short_cue"]["failure_class"] == "unknown"
    assert not report["queue"]["quick_job_started_while_slot_held"]
    assert report["asr_relocation"][0]["selected_strategy"] == "coarse_word_alignment"
    assert report["asr_relocation"][1]["first_strategy_status"] == "failed"
    Path(__file__).with_name("followup-results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


asyncio.run(main())
