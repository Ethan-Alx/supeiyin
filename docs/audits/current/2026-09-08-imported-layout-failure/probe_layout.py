"""Isolated diagnosis of the 3.5.3 layout gate; never opens the live job DB.

Run from repository root with PYTHONPATH=sidecar. This demonstrates the gate
and deterministic retry, not the unidentified field input's exact trigger.
"""

import json
import re

from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline


def probe(source):
    words = list(re.finditer(r"\S+", source))
    timings = [
        RawTiming(word.group(), index * 700, (index + 1) * 700)
        for index, word in enumerate(words)
    ]
    outcomes = []
    for _ in range(3):
        try:
            document = SubtitlePipeline().build(
                source_text=source,
                language="en-US",
                timings=timings,
                audio_duration_ms=len(words) * 700,
            )
            outcomes.append({"status": "completed", "coverage": document.quality.source_coverage})
        except ValueError as error:
            outcomes.append({"status": "failed", "error": str(error)})
    return {"source": source, "attempts": outcomes}


if __name__ == "__main__":
    print(json.dumps({
        "pipeline_version": SubtitlePipeline.version,
        "evidence_scope": "synthetic public-pipeline reproduction, not field-input replay",
        "cases": [probe(source) for source in (
            "...Then she left.",
            "Then she left.",
            "He left the door open (",
        )],
    }, ensure_ascii=False, indent=2))
