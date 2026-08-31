from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from supeiyin.subtitles.pipeline import (
    RawTiming,
    SubtitlePipeline,
    TimingMappingError,
    map_timings,
    normalize_output_text,
    source_atoms,
)
from supeiyin.subtitles.timing_trust import evaluate_timing_trust

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "historical-subtitle"
    / "cases.json"
)


def _cases() -> dict[str, dict[str, object]]:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return {str(item["case_id"]): item for item in payload["cases"]}


def _word_timings(text: str, duration_ms: int = 18_000) -> list[RawTiming]:
    words = re.findall(r"\S+", text)
    return [
        RawTiming(
            word,
            round(duration_ms * index / len(words)),
            round(duration_ms * (index + 1) / len(words)),
        )
        for index, word in enumerate(words)
    ]


def _character_timings(text: str, duration_ms: int = 18_000) -> list[RawTiming]:
    characters = [character for character in text if not character.isspace()]
    return [
        RawTiming(
            character,
            round(duration_ms * index / len(characters)),
            round(duration_ms * (index + 1) / len(characters)),
        )
        for index, character in enumerate(characters)
    ]


def test_repeated_english_paragraph_uses_unique_context_and_second_occurrence() -> None:
    case = _cases()["en-repeated-paragraph-context"]
    source = str(case["source"])
    timing_text = str(case["timing_text"])
    timings = _word_timings(timing_text, 13_000)

    mapped, confidence = map_timings(
        source_atoms(source, str(case["language"])),
        timings,
        audio_duration_ms=13_000,
        minimum_confidence=0.5,
        maximum_unmatched_run=100,
    )

    timed_the = next(item for item in mapped if item.start_ms == timings[3].start_ms)
    assert timed_the.atom.text.strip() == "The"
    assert timed_the.atom.source_start == source.rfind("The package")
    assert confidence > 0.55


def test_977_unmatched_run_is_localized_without_claiming_audio_matches() -> None:
    case = _cases()["en-continuous-unmatched-977"]
    left = str(case["left_token"]) * int(case["left_repetitions"])
    missing = str(case["missing_token"]) * int(case["missing_repetitions"])
    right = str(case["right_token"]) * int(case["right_repetitions"])

    with pytest.raises(TimingMappingError) as captured:
        map_timings(
            source_atoms(left + missing + right, str(case["language"])),
            [RawTiming(left, 0, 10_000), RawTiming(right, 10_000, 20_000)],
            audio_duration_ms=20_000,
            minimum_confidence=0.8,
            maximum_unmatched_run=int(case["maximum_unmatched_run"]),
        )

    evidence = captured.value.diagnostics
    assert evidence["first_unmatched_canonical_offset"] == 2_500
    assert evidence["longest_unmatched_run"] == len(missing)
    assert evidence["repair_window"]["source_start"] == len(left)
    assert evidence["requires_audio_verification"] is True
    assert "source_audio_mismatch" in evidence["cause_candidates"]


def test_160_character_japanese_anchor_is_rejected_with_exact_evidence() -> None:
    case = _cases()["ja-oversized-anchor-160"]
    source = str(case["source_token"]) * int(case["source_repetitions"])
    duration = int(case["audio_duration_ms"])
    report = evaluate_timing_trust(
        provider="local_forced_alignment",
        source_text=source,
        timings=[RawTiming(source, 0, duration)],
        audio_duration_ms=duration,
    )

    assert report.trusted is False
    assert report.max_anchor_chars == 160
    assert "one timing anchor contains 160 canonical characters" in report.reasons
    assert report.oversized_anchor_examples[0]["anchor_index"] == 1


def test_long_japanese_quote_has_no_dangling_boundary() -> None:
    case = _cases()["ja-dangling-opening-quote"]
    source = str(case["source"])
    document = SubtitlePipeline().build(
        source_text=source,
        language=str(case["language"]),
        timings=_character_timings(source),
        audio_duration_ms=18_000,
    )

    assert all(
        not cue.text.rstrip().endswith(("「", "『", "（", "［", "【"))
        for cue in document.cues
    )
    assert all(
        not cue.text.lstrip().startswith(("」", "』", "）", "］", "】"))
        for cue in document.cues
    )
    assert document.quality.hard_issue_count == 0
    assert normalize_output_text(
        "".join(cue.text for cue in document.cues),
        "ja-JP",
    ) == normalize_output_text(source, "ja-JP")


def test_german_compounds_and_abbreviations_are_not_split() -> None:
    case = _cases()["de-compound-abbreviation-boundaries"]
    source = str(case["source"])
    document = SubtitlePipeline().build(
        source_text=source,
        language=str(case["language"]),
        timings=_word_timings(source),
        audio_duration_ms=18_000,
    )
    boundaries = [cue.source_end for cue in document.cues[:-1]]

    for phrase in case["protected_phrases"]:
        start = source.index(str(phrase))
        end = start + len(str(phrase))
        assert all(not start < boundary < end for boundary in boundaries), phrase
    assert document.quality.word_split_count == 0
    assert document.quality.hard_issue_count == 0
