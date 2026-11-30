"""Explicit, offline field rescue; never updates a SuPeiYin job or audio file.

Estimated local timing is exported separately and recorded for audio review.
Low-coverage candidates still fail the production mapping gate.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sidecar"))
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline

DURATIONS = {
    "37c6": 5945500,
    "5b56": 5926700,
    "605b": 5924200,
    "99e4": 5924200,
    "c667": 5957300,
}


def spread_flash_windows(cues):
    """Estimate only bounded local windows; preserve text and outside timings."""
    result = list(cues)
    changes = []
    for index in range(len(result)):
        if result[index].end_ms - result[index].start_ms >= 500:
            continue
        left = right = index
        while True:
            duration = result[right].end_ms - result[left].start_ms
            desired = [
                max(500, math.ceil(len(c.text.strip()) * 1000 / 25))
                for c in result[left : right + 1]
            ]
            if duration >= sum(desired):
                break
            choices = []
            if left > 0:
                choices.append(
                    (result[right].end_ms - result[left - 1].start_ms, left - 1, right)
                )
            if right + 1 < len(result):
                choices.append(
                    (result[right + 1].end_ms - result[left].start_ms, left, right + 1)
                )
            choices = [v for v in choices if v[0] <= 120_000]
            if not choices:
                raise ValueError("Cannot estimate this flash window within 120 seconds")
            _, left, right = min(choices)
        before = result[left : right + 1]
        start, end = before[0].start_ms, before[-1].end_ms
        budget = end - start - sum(desired)
        cursor = start
        total = sum(desired)
        consumed = 0
        for offset, cue in enumerate(before):
            consumed += desired[offset]
            boundary = start + consumed + round(budget * consumed / total)
            result[left + offset] = replace(cue, start_ms=cursor, end_ms=boundary)
            cursor = boundary
        changes.append(
            {
                "start_ms": start,
                "end_ms": end,
                "first_cue": before[0].sequence,
                "last_cue": before[-1].sequence,
                "reason": "estimated local timing; audio review required",
                "original_durations_ms": [c.end_ms - c.start_ms for c in before],
            }
        )
    return result, changes


class RescuePipeline(SubtitlePipeline):
    def __init__(self):
        super().__init__()
        self.changes = []

    def _validate(self, **kwargs):
        cues, self.changes = spread_flash_windows(kwargs["cues"])
        # Mutate the build-local list so serialization uses the validated result.
        kwargs["cues"][:] = cues
        if self.changes:
            kwargs["mapping_warnings"] = [
                *(kwargs.get("mapping_warnings") or []),
                "EMERGENCY ESTIMATED TIMING: review repair-report.json windows against audio",
            ]
        return super()._validate(**kwargs)


def load_jobs(archive):
    with zipfile.ZipFile(archive) as z:
        names = {n.replace("\\", "/"): n for n in z.namelist()}
        for name in sorted(names):
            if not name.endswith("/job/source-document.json"):
                continue
            prefix = name.rsplit("/job/", 1)[0]
            jid = prefix.rsplit("/", 1)[-1]

            def read(suffix):
                key = prefix + "/" + suffix
                return (
                    json.loads(z.read(names[key]).decode("utf-8-sig"))
                    if key in names
                    else None
                )

            yield (
                jid,
                read("job/source-document.json"),
                read(f"results/{jid}.timings.json"),
                read(f"manifests/{jid}.chunks.json"),
            )


def configure_runtime():
    runtime = Path(
        os.environ.get("SUPEIYIN_ALIGNMENT_RUNTIME_DIR")
        or Path(os.environ["LOCALAPPDATA"]) / "InkForgeSubtitleAligner/runtime"
    )
    candidates = [runtime / "bin", runtime.parent / "bin"]
    configured = os.environ.get("SUPEIYIN_FFMPEG_PATH")
    if configured:
        candidates.insert(0, Path(configured).parent)
    os.environ["PATH"] = os.pathsep.join(
        [*(str(p) for p in candidates), os.environ.get("PATH", "")]
    )
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is missing from the installed alignment runtime")
    return runtime


def realign(source, manifest, output, runtime, model):
    if not manifest or len(manifest) != 1:
        raise ValueError("Expected one original audio path in the job manifest")
    audio = Path(manifest[0]["audio"])
    if not audio.is_file():
        raise FileNotFoundError(f"Original audio is unavailable: {audio}")
    probe = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(audio)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr)
    if not match:
        raise ValueError("Unable to read the actual audio duration")
    duration = round(
        (int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])) * 1000
    )
    last = [0.0]

    def progress(current, total):
        if time.monotonic() - last[0] >= 10:
            print(f"  aligned {current:.0f}/{total:.0f}s", flush=True)
            last[0] = time.monotonic()

    # A distinct strategy: no paragraph-preserving split, silence skipping,
    # silence timestamp suppression, or previous-result/checkpoint reuse.
    result = model.align(
        str(audio),
        source["alignment_text"],
        source["language"].split("-")[0],
        token_step=100,
        original_split=False,
        fast_mode=False,
        nonspeech_skip=None,
        suppress_silence=False,
        presplit=False,
        stream=True,
        verbose=None,
        progress_callback=progress,
    )
    if result is None:
        raise ValueError("The alternative alignment strategy returned no result")
    all_words = [
        {
            "text": w.word,
            "start_ms": round(w.start * 1000),
            "end_ms": round(w.end * 1000),
        }
        for segment in result.segments
        for w in (segment.words or [])
    ]
    timings = [
        w for w in all_words if w["text"].strip() and w["end_ms"] > w["start_ms"]
    ]
    evidence = {
        "strategy": "token100_no_silence_no_paragraph",
        "audio_duration_ms": duration,
        "zero_duration_words": sum(w["end_ms"] <= w["start_ms"] for w in all_words),
        "raw_words": all_words,
        "timings": timings,
    }
    (output / "new-alignment.json").write_text(
        json.dumps(evidence, ensure_ascii=False), encoding="utf-8"
    )
    return timings, duration


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--realign", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    jobs = list(load_jobs(args.archive))
    if not jobs:
        raise ValueError("No source documents found in the diagnostic archive")
    model = None
    runtime = None
    reports = []
    for jid, source, cached, manifest in jobs:
        # These two IDs represent the identical source and timing candidate.
        if jid[12:16] == "605b":
            continue
        print(jid, flush=True)
        out = args.output / jid
        out.mkdir()
        report = {"job_id": jid, "audio_verified": False}
        try:
            timings = cached["timings"]
            duration = DURATIONS[jid[12:16]]
            if args.realign:
                runtime = runtime or configure_runtime()
                if model is None:
                    import stable_whisper
                    import torch

                    paths = [
                        runtime / "models/base.pt",
                        Path.home() / ".cache/whisper/base.pt",
                    ]
                    xdg = os.environ.get("XDG_CACHE_HOME")
                    if xdg:
                        paths.append(Path(xdg) / "whisper/base.pt")
                    model_path = next((p for p in paths if p.is_file()), None)
                    if model_path is None:
                        raise FileNotFoundError(
                            "Installed base.pt model was not found; no download was started"
                        )
                    print("Loading installed model...", flush=True)
                    model = stable_whisper.load_model(
                        str(model_path),
                        device="cuda" if torch.cuda.is_available() else "cpu",
                    )
                timings, duration = realign(source, manifest, out, runtime, model)
            pipeline = RescuePipeline()
            document = pipeline.build(
                source_text=source["subtitle_text"],
                language=source["language"],
                timings=[RawTiming(**v) for v in timings],
                audio_duration_ms=duration,
                minimum_mapping_confidence=0.95,
                maximum_unmatched_run=256,
                warning_unmatched_run=64,
            )
            name = "REVIEW-estimated.srt" if pipeline.changes else "REVIEW-aligned.srt"
            pipeline.write_srt(document, out / name)
            report.update(
                status="exported_for_review",
                srt=name,
                windows=pipeline.changes,
                mapping_confidence=document.quality.mapping_confidence,
                source_coverage=document.quality.source_coverage,
                cue_count=len(document.cues),
                min_duration_ms=document.quality.min_duration_ms,
                overlap_count=document.quality.overlap_count,
                warnings=list(document.quality.warnings),
            )
            print(
                f"  Exported {len(document.cues)} cues; estimated windows: {len(pipeline.changes)}",
                flush=True,
            )
        except Exception as exc:
            report.update(
                status="needs_audio_repair", error=f"{type(exc).__name__}: {exc}"
            )
            print(f"  {report['error']}", flush=True)
        reports.append(report)
        (out / "repair-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    (args.output / "summary.json").write_text(
        json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Finished. Results: {args.output}", flush=True)


if __name__ == "__main__":
    main()
