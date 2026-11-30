"""Identity of a computed layout, independent of acoustic timing reuse."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict

from supeiyin.subtitles.profiles import profile_for

LAYOUT_IDENTITY_SCHEMA = 1


def layout_identity(
    *, source_text, language, timings, audio_duration_ms, display_profile,
    pipeline_version, solver_version, minimum_mapping_confidence,
    maximum_unmatched_run, warning_unmatched_run,
):
    def encoded(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")

    # Hash one anchor at a time; do not materialize a second long timing list.
    digest = hashlib.sha256()
    for timing in timings:
        digest.update(encoded([timing.text, timing.start_ms, timing.end_ms]))
        digest.update(b"\n")
    identity = {
        "schema": LAYOUT_IDENTITY_SCHEMA,
        "source_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
        "timing_sha256": digest.hexdigest(),
        "language": language,
        "audio_duration_ms": audio_duration_ms,
        "display_profile": asdict(display_profile),
        "language_profile": asdict(profile_for(language)),
        "pipeline_version": pipeline_version,
        "solver_version": solver_version,
        "mapping_limits": {
            "minimum_confidence": minimum_mapping_confidence,
            "maximum_unmatched_run": maximum_unmatched_run,
            "warning_unmatched_run": warning_unmatched_run,
        },
    }
    return {**identity, "key": hashlib.sha256(encoded(identity)).hexdigest()}
