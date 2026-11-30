"""Read-only replay of preserved timing candidates; does not publish subtitles."""
import hashlib
import json
import time
from pathlib import Path

from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
from supeiyin.subtitles.recovery import derive_repair_windows

ROOT = Path(r"C:\Users\30869\AppData\Local\com.inkforge.supeiyin\sidecar\jobs\job_request_674c9fdb0216fbc7bd91dfc8")
OUT = Path(__file__).parent
source = (ROOT / "input.txt").read_text(encoding="utf-8-sig")
names = [
    "caf6476644c3362d9444abf68175c5f8895c7d63f19206787f2219142d8884ce",
    "4c0983e42353caf454c833c7a6ea4a2d213df2e42c31b7ea61812ffa901f62c4",
    "6a8b85ab7114c78366c27d7f01fa2e82d755c82ca11dc45eb6d31525f64700d1",
]
results = []
for name in names:
    payload = (ROOT / "timing-candidates" / f"{name}.json").read_bytes()
    data = json.loads(payload)
    timings = [RawTiming(**entry) for entry in data["timings"]]
    started = time.perf_counter()
    result = {"candidate": name, "hash_valid": hashlib.sha256(payload).hexdigest() == name,
              "scope": data["scope"], "anchors": len(timings)}
    try:
        document = SubtitlePipeline().build(source_text=source, language="en-US", timings=timings, audio_duration_ms=6251200, minimum_mapping_confidence=0.95, maximum_unmatched_run=256)
        result.update(outcome="passed", quality=document.quality)
    except ValueError as error:
        result.update(outcome="failed", error=str(error), diagnostics=getattr(error, "diagnostics", {}))
        result["derived_repair_windows"] = derive_repair_windows(
            {"mapping_failure": result["diagnostics"]},
            source_length=len(source), audio_duration_ms=6251200, error_message=str(error))
    result["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    results.append(result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
(OUT / "replay-results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
assert results[0]["diagnostics"]["mapping_confidence"] == 0.4161625224301461
assert results[0]["diagnostics"]["first_unmatched_canonical_offset"] == 103
assert results[1]["diagnostics"]["failure_kind"] == "unavailable_timing_gap"
assert results[1]["derived_repair_windows"][0] == {
    "sequence": 1, "source_start": 30419, "source_end": 30444,
    "audio_start_ms": 1670000, "audio_end_ms": 1670160,
}
# Diagnostic assertions above pin the reported symptom; the product acceptance
# signal remains red until this actual input has a validated subtitle document.
print("PRODUCT ACCEPTANCE: FAIL (preserved candidates still rejected)", flush=True)
