from __future__ import annotations

import json

import pytest

from supeiyin.subtitles.canonical import (
    build_coverage_diff,
    canonicalize_srt_readback,
    canonicalize_subtitle_text,
)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("First line.\r\n\r\nSecond line.", "First line. Second line."),
        ("First line.\n\nSecond line.", "First line. Second line."),
        ("One   two\t\tthree.", "One two three."),
        (
            'Straight "quote", curly “quote”, it’s — complete…',
            'Straight "quote", curly “quote”, it’s — complete…',
        ),
    ],
)
def test_coverage_canonicalizer_preserves_text_and_legal_spaces(
    source: str,
    expected: str,
) -> None:
    assert canonicalize_subtitle_text(source, "en-US") == expected


def test_readback_uses_source_space_at_word_cue_boundary() -> None:
    source = "First\t\tsecond."

    actual = canonicalize_srt_readback(
        source_text=source,
        language="en-US",
        cue_spans=((0, 5), (5, len(source))),
        parsed_texts=("First", "second."),
    )

    assert actual == "First second."
    assert actual == canonicalize_subtitle_text(source, "en-US")


def test_readback_does_not_invent_space_before_attached_quote() -> None:
    source = '"Is everyone okay?" asked.'
    closing_quote = source.index('"', 1)

    actual = canonicalize_srt_readback(
        source_text=source,
        language="en-US",
        cue_spans=((0, closing_quote), (closing_quote, len(source))),
        parsed_texts=(source[:closing_quote], source[closing_quote:]),
    )

    assert actual == source


def test_coverage_diff_reports_first_code_points_and_edit_totals() -> None:
    report = build_coverage_diff("He said “wait”—now…", 'He said "wait"-now...')

    assert report["first_mismatch"]["expected"]["code_point"] == "U+201C"
    assert report["first_mismatch"]["actual"]["code_point"] == "U+0022"
    assert report["edit_counts"] == {"missing": 0, "added": 2, "replaced": 4}
    punctuation = report["cause_checks"]["punctuation_counts"]
    assert punctuation["quotes"] == {"expected": 2, "actual": 2}
    assert punctuation["dashes"] == {"expected": 1, "actual": 1}
    assert punctuation["ellipses"] == {"expected": 1, "actual": 3}


def test_large_coverage_failure_has_bounded_text_and_explicit_count_precision() -> None:
    # Entirely different input produces one huge replacement with the old
    # diagnostic. Its size must stay bounded independently of manuscript size.
    report = build_coverage_diff("a" * 100_000, "b" * 100_000)
    assert len(json.dumps(report, ensure_ascii=False)) < 12_000
    assert report["expected_characters"] == report["actual_characters"] == 100_000
    assert report["first_mismatch"]["index"] == 0
    assert report["edit_counts_exact"] is False
    assert report["edit_counts"] is None
    assert report["operations"][0]["expected_span"] == [0, 100_000]


def test_long_shared_prefix_preserves_exact_single_edit_location() -> None:
    prefix = "hello " * 10_000
    report = build_coverage_diff(prefix + "a" + prefix, prefix + "b" + prefix)
    assert len(json.dumps(report, ensure_ascii=False)) < 12_000
    assert report["first_mismatch"]["index"] == 60_000
    assert report["edit_counts_exact"] is True
    assert report["edit_counts"] == {"missing": 0, "added": 0, "replaced": 1}
    assert report["operations"][0]["expected_span"] == [60_000, 60_001]
