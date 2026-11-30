"""Read-only fixed sample build benchmark; do not run alongside other CPU work."""
import argparse
import hashlib
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
import xml.etree.ElementTree as ET
from dataclasses import asdict
from pathlib import Path

from supeiyin.alignment.worker import assess_alignment
from supeiyin.subtitles.service import parse_azure_timings
from supeiyin.subtitles.pipeline import SubtitlePipeline


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    inputs = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
              for p in args.bundle.iterdir() if p.is_file()}
    summary = json.loads((args.bundle / "summary.json").read_text(encoding="utf-8-sig"))
    item = summary["results"][0]
    tree = ET.fromstring(item["contents"][0])
    assert all(node.tag.rsplit("}", 1)[-1] in {"speak", "voice"} for node in tree.iter())
    source = "".join(tree.itertext())
    duration = int(item["properties"]["durationInMilliseconds"])
    timings = parse_azure_timings(args.bundle / "0001.word.json")
    before = json.loads((Path(__file__).parent / "layout-before.json").read_text())
    assert hashlib.sha256(source.encode()).hexdigest() == before["source_sha256"]
    assert len(timings) == before["timing_count"] and duration == before["duration_ms"]
    runs = []
    with tempfile.TemporaryDirectory(prefix="supeiyin-layout-final-") as temporary:
        for measure_memory in (False, False, False, True):
            pipeline = SubtitlePipeline()
            if measure_memory:
                tracemalloc.start()
            started = time.perf_counter()
            document = pipeline.build(source_text=source, language="en-US", timings=timings,
                                      audio_duration_ms=duration)
            elapsed = time.perf_counter() - started
            peak = tracemalloc.get_traced_memory()[1] if measure_memory else None
            if measure_memory:
                tracemalloc.stop()
            srt = Path(temporary) / "sample.srt"
            pipeline.write_srt(document, srt)
            assert document.quality.source_coverage == 1 and document.quality.hard_issue_count == 0
            runs.append({"seconds": elapsed, "memory_instrumented": measure_memory,
                         "python_peak_bytes": peak, "cue_count": len(document.cues),
                         "srt_sha256": hashlib.sha256(srt.read_bytes()).hexdigest(),
                         "cue_fields_sha256": hashlib.sha256(json.dumps(
                             [asdict(cue) for cue in document.cues], ensure_ascii=False,
                             sort_keys=True).encode()).hexdigest()})
    previous_bundle = json.loads((Path(__file__).parent / "bundle-final-3.1.0.json").read_text())
    assert {r["srt_sha256"] for r in runs} == {previous_bundle["runs"][0]["srt_sha256"]}
    assert len({r["cue_fields_sha256"] for r in runs}) == 1
    equal_runs = []
    for _ in range(3):
        start = time.perf_counter()
        score = assess_alignment("a" * 100_000, ["a" * 100_000])
        elapsed = time.perf_counter() - start
        assert score.confidence == 1 and score.longest_unmatched_run == 0
        equal_runs.append(elapsed)
    # This is a bounded observation of the retained legacy unequal scorer,
    # not a passing performance assertion or a replacement algorithm.
    code = ("from supeiyin.alignment.worker import assess_alignment; "
            "assess_alignment('a'*100000, ['a'*50000+'b'+'a'*49999])")
    try:
        subprocess.run([sys.executable, "-B", "-c", code], timeout=3, check=True,
                       capture_output=True)
        unequal = "finished within 3 second process deadline"
    except subprocess.TimeoutExpired:
        unequal = "exceeded 3 second process deadline; child terminated and reaped"
    assert inputs == {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in args.bundle.iterdir() if p.is_file()}
    median = statistics.median(r["seconds"] for r in runs[:3])
    report = {"pipeline": SubtitlePipeline.version, "python": platform.python_version(),
              "platform": platform.platform(), "scope": "build only; warm filesystem",
              "runs": runs, "median_seconds": median,
              "historical_functional_baseline_seconds": before["median_seconds"],
              "reduction_fraction": 1 - median / before["median_seconds"],
              "equal_100k_seconds": equal_runs, "unequal_repetitive_100k": unequal,
              "unequal_scorer_status": "legacy retained under T06b experimental clause",
              "inputs_unchanged": True, "input_hashes": inputs}
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items()
                      if key not in {"input_hashes", "runs"}}))


if __name__ == "__main__":
    main()
