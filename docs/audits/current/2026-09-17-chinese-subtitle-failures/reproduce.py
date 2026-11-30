"""Read-only replay of the two colleague captures; no model or network calls.

Run from the repository with PYTHONPATH=sidecar. The optional lexical probe
changes an in-process function only, never product code or supplied artifacts.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

from supeiyin.subtitles import language_units as units
from supeiyin.subtitles import pipeline as pipeline
from supeiyin.subtitles.recovery import derive_repair_windows


def inspect(suffix: str, number: str) -> dict:
    folder = Path.home() / "Desktop" / ("job_request_" + suffix)
    archive = folder / (number + ".zip")
    with ZipFile(archive) as z:
        source = json.loads(z.read(number + "/source-document.json"))
        text = source["subtitle_text"]
        candidates = [json.loads(z.read(n)) for n in z.namelist()
                      if "/timing-candidates/" in n and n.endswith(".json")
                      and not n.endswith("index.json")]
        candidate = next(c for c in candidates if c["scope"] == "job")
        recovery = json.loads(z.read(number + "/subtitle_recovery.json"))
        execution = (json.loads(z.read(number + "/repair-execution.json"))
                     if number == "001" else None)
    with ZipFile(next(folder.glob("supeiyin-diagnostic-*.zip"))) as z:
        job = next(j for j in json.loads(z.read("jobs.json"))
                   if j["id"] == "job_request_" + suffix)
        build = json.loads(z.read("settings.json")).get("build_identity")
    timings = [pipeline.RawTiming(**t) for t in candidate["timings"]]
    options = dict(source_text=text, language="zh-CN", timings=timings,
                   audio_duration_ms=candidate["identity"]["audio_duration_ms"])
    if number == "001":
        options.update(minimum_mapping_confidence=.95, maximum_unmatched_run=256)
    errors = []
    for _ in range(2):
        try:
            pipeline.SubtitlePipeline().build(**options)
        except ValueError as exc:
            errors.append({"type": type(exc).__name__, "message": str(exc),
                           "diagnostics": getattr(exc, "diagnostics", {})})
        else:
            raise AssertionError("Original failure no longer reproduces; re-audit")
    assert errors[0] == errors[1]
    assert errors[0]["message"] in job["error_message"]
    canonical = pipeline._canonical_characters(text)
    timed = "".join(pipeline._canonical_characters(t.text) for t in timings)
    pairs = pipeline._windowed_monotonic_matching_pairs(canonical, timed)
    matched = {a for a, _ in pairs}
    runs = []
    for i in range(len(canonical)):
        if i in matched:
            continue
        if runs and runs[-1][-1] + 1 == i:
            runs[-1].append(i)
        else:
            runs.append([i])
    result = {
        "job_id": job["id"], "build": build,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "source_characters": len(text),
        "source_representations_equal": len({source[k] for k in
            ["raw_text", "subtitle_text", "speech_text", "alignment_text"]}) == 1,
        "replay_twice": errors,
        "canonical_characters": len(canonical), "timing_characters": len(timed),
        "matched_characters": len(matched), "missing_characters": len(canonical)-len(matched),
        "missing_run_count": len(runs), "missing_run_lengths": dict(Counter(map(len, runs))),
        "prior_repair": {k: recovery.get(k) for k in
                         ["started_at", "finished_at", "outcome", "recovery_plan", "usage_delta"]},
    }
    if number == "002":
        assert len(matched) == len(canonical) == 34038
        result["original_excerpt"] = text[37644:37710]
        result["bad_unit"] = [dataclasses.asdict(a) for a in pipeline.source_atoms(text, "zh-CN")
                              if a.source_start == 37660]
        original = units._consume_chinese

        def lexical_probe(value, index):
            if value[index].isascii() and value[index].isalpha():
                return units._consume_ascii(value, index), "word"
            return original(value, index)

        try:
            units._consume_chinese = lexical_probe
            document = pipeline.SubtitlePipeline().build(**options)
            quality = dataclasses.asdict(document.quality)
            result["in_memory_lexical_probe"] = {
                "passed": True,
                "quality": {k: v for k, v in quality.items() if k in
                            ["mapping_confidence", "source_coverage", "hard_issue_count", "quote_fragment_count"]},
                "cues": [dataclasses.asdict(c) for c in document.cues
                         if c.source_start < 37710 and c.source_end > 37644],
                "limitation": "Diagnostic ablation only; not a multilingual production fix or published SRT",
            }
        finally:
            units._consume_chinese = original
    else:
        assert len(canonical) == 17753 and len(matched) == 16827
        result["missing_examples"] = [canonical[max(0,r[0]-8):r[0]] + "[" +
            canonical[r[0]:r[-1]+1] + "]" + canonical[r[-1]+1:r[-1]+9] for r in runs[:20]]
        result["derived_windows"] = derive_repair_windows(job["subtitle_quality"],
            audio_duration_ms=4847352, source_length=len(text), error_message=job["error_message"])
        assert result["derived_windows"] == ()
        result["repair_execution"] = execution
        result["per_chunk"] = [{k:d.get(k) for k in
            ["sequence","duration_ms","mapping_confidence","word_count","longest_unmatched_run"]}
            | {"attempts":d.get("attempts", [])} for d in candidate["details"]]
        # Quantify sentence starts without making an acoustic correctness claim.
        owner = []
        for i, ch in enumerate(text):
            owner.extend([i] * len(pipeline._canonical_characters(ch)))
        if len(owner) == len(canonical):
            starts = []
            for run in runs:
                before = text[:owner[run[0]]].rstrip(" \r\n\t“‘\"「『")
                if not before or before[-1] in "。！？；，：!?;,:.":
                    starts.append(run)
            result["missing_runs_at_punctuation_boundary"] = len(starts)
    return result


if __name__ == "__main__":
    results = [inspect("b6cbf1db0f08c573a36f4494", "002"),
               inspect("d7acdb80c5fb9105ad48713f", "001")]
    output = Path(__file__).with_name("replay-evidence.json")
    output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for item in results:
        print(json.dumps({k: item[k] for k in ["job_id", "canonical_characters", "matched_characters",
            "missing_characters", "missing_run_count"]} | {"reproducible": True,
            "lexical_probe_passed": item.get("in_memory_lexical_probe", {}).get("passed"),
            "missing_runs_at_punctuation_boundary": item.get("missing_runs_at_punctuation_boundary")}, ensure_ascii=False))
    print(output)
