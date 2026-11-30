from __future__ import annotations

import re
from pathlib import Path

import pytest

from supeiyin.subtitles.display_width import grapheme_spans, visual_width
from supeiyin.subtitles.language_units import analyze_language_units
from supeiyin.subtitles.layout_profiles import display_profile_for
from supeiyin.subtitles.pipeline import (
    RawTiming,
    SubtitleCue,
    SubtitleDocument,
    SubtitleLayoutSolver,
    SubtitlePipeline,
    SubtitleQuality,
    TimingMappingError,
    _extend_for_reading_speed,
    _merge_remaining_flash_cues,
    _merge_short_cues,
    _optimize_timeline,
    _repair_problem_cues,
    map_timings,
    normalize_output_text,
    source_atoms,
)


def character_timings(text: str, *, duration_ms: int = 12_000) -> list[RawTiming]:
    return [
        RawTiming(
            text=character,
            start_ms=round(duration_ms * index / max(1, len(text))),
            end_ms=round(duration_ms * (index + 1) / max(1, len(text))),
        )
        for index, character in enumerate(text)
        if not character.isspace()
    ]


def test_pipeline_exposes_one_layout_solver_entry_point() -> None:
    pipeline = SubtitlePipeline()

    assert isinstance(pipeline.layout_solver, SubtitleLayoutSolver)
    assert pipeline.layout_solver.version == "3"


def test_layout_identity_binds_source_timing_display_and_validation():
    source = "The quiet river flows."
    options = dict(source_text=source, language="en-US",
                   timings=[RawTiming(source, 0, 5000)], audio_duration_ms=6000)
    pipeline = SubtitlePipeline()
    original = pipeline.build(**options).layout_identity
    assert original == SubtitlePipeline().build(**options).layout_identity
    assert original["schema"] == 1
    assert original["pipeline_version"] == SubtitlePipeline.version
    assert source not in str(original), "identity must not duplicate the original prose"
    changed = [
        {"source_text": source[:-1] + "!"},
        {"timings": [RawTiming(source, 0, 4500)]},
        {"audio_duration_ms": 6500},
        {"display_profile": "comfortable_two_line"},
        {"minimum_mapping_confidence": 0.95},
        {"maximum_unmatched_run": 64},
        {"warning_unmatched_run": 16},
    ]
    identities = [pipeline.build(**{**options, **change}).layout_identity for change in changed]
    assert len({item["key"] for item in [original, *identities]}) == 8
    assert identities[3]["timing_sha256"] == original["timing_sha256"]
    assert identities[3]["source_sha256"] == original["source_sha256"]

    class NextLayout(SubtitlePipeline):
        version = "next-layout-test"

    assert NextLayout().build(**options).layout_identity["key"] != original["key"]


@pytest.mark.parametrize(
    ("text", "language", "expected"),
    [
        ("Hello\r\nworld\t!", "en-US", 12),
        ("ＡＢC", "en-US", 3),
        ("e\u0301", "es-ES", 1),
        ("👩\u200d💻", "en-US", 1),
        ("中文 AB", "zh-CN", 3.5),
        ("한글 AB", "ko-KR", 3.5),
        ("かな AB", "ja-JP", 3.5),
    ],
)
def test_display_width_preserves_ascii_and_grapheme_rules(text, language, expected):
    assert visual_width(text, language) == expected


def word_timings(text: str, *, duration_ms: int = 12_000) -> list[RawTiming]:
    matches = list(re.finditer(r"[^\s]+", text))
    return [
        RawTiming(
            text=match.group(0),
            start_ms=round(duration_ms * index / max(1, len(matches))),
            end_ms=round(duration_ms * (index + 1) / max(1, len(matches))),
        )
        for index, match in enumerate(matches)
    ]


def assert_no_latin_word_split(source: str, boundaries: list[int]) -> None:
    for boundary in boundaries:
        if boundary <= 0 or boundary >= len(source):
            continue
        assert not (source[boundary - 1].isalnum() and source[boundary].isalnum()), (
            source[max(0, boundary - 12) : boundary],
            source[boundary : boundary + 12],
        )


def assert_no_boundary_inside(source: str, boundaries: list[int], phrase: str) -> None:
    start = source.index(phrase)
    end = start + len(phrase)
    assert all(boundary <= start or boundary >= end for boundary in boundaries), phrase


def short_cue_ratio(document: SubtitleDocument, threshold_ms: int = 1_500) -> float:
    return sum(1 for cue in document.cues if cue.end_ms - cue.start_ms < threshold_ms) / max(
        1, len(document.cues)
    )


def test_character_level_timing_cannot_split_english_words() -> None:
    source = (
        "The receipt was folded into the inside pocket of my husband's charcoal suit. "
        "Just hidden enough for a man who had stopped believing I checked anything."
    )

    document = SubtitlePipeline().build(
        source_text=source,
        language="en-US",
        timings=character_timings(source),
        audio_duration_ms=12_000,
    )

    assert_no_latin_word_split(source, [cue.source_end for cue in document.cues[:-1]])
    assert document.quality.word_split_count == 0
    assert document.quality.overlap_count == 0
    assert document.quality.flash_count == 0
    assert all(len(cue.text) <= 50 for cue in document.cues)
    assert normalize_output_text("".join(cue.text for cue in document.cues), "en-US") == (
        normalize_output_text(source, "en-US")
    )


def test_german_final_flash_repair_does_not_cascade_past_emergency_width() -> None:
    parts = [
        "Er wartete ruhig. ",
        "Dann ",
        "ging ",
        "sie ",
        "langsam ",
        "durch ",
        "die ",
        "lange ",
        "offene Tür.",
    ]
    source = "".join(parts)
    cues: list[SubtitleCue] = []
    source_cursor = 0
    time_cursor = 0
    for index, part in enumerate(parts, start=1):
        duration_ms = 1_000 if index == 1 else 120
        cues.append(
            SubtitleCue(
                index,
                part,
                source_cursor,
                source_cursor + len(part),
                time_cursor,
                time_cursor + duration_ms,
            )
        )
        source_cursor += len(part)
        time_cursor += duration_ms

    repaired = _merge_remaining_flash_cues(
        cues,
        source_text=source,
        language="de-DE",
    )

    assert all(visual_width(cue.text.strip(), "de-DE") <= 56 for cue in repaired)
    assert all(cue.end_ms - cue.start_ms >= 500 for cue in repaired)
    assert normalize_output_text("".join(cue.text for cue in repaired), "de-DE") == (
        normalize_output_text(source, "de-DE")
    )


def test_german_closing_quotes_do_not_trigger_problem_repair_cascade() -> None:
    parts: list[str] = []
    for index in range(12):
        parts.extend(
            [
                f"Nora wartete {index}. ",
                "„",
                "Feigling.",
                "“ ",
                f"„Dieser Satz {index} bleibt kurz und klar.",
                "“ ",
                "Danach ging sie weiter. ",
            ]
        )
    source = "".join(parts)
    cues: list[SubtitleCue] = []
    source_cursor = 0
    time_cursor = 0
    for sequence, part in enumerate(parts, start=1):
        cues.append(
            SubtitleCue(
                sequence,
                part,
                source_cursor,
                source_cursor + len(part),
                time_cursor,
                time_cursor + 1_000,
            )
        )
        source_cursor += len(part)
        time_cursor += 1_000

    repaired = _repair_problem_cues(
        cues,
        source_text=source,
        language="de-DE",
    )

    assert all(visual_width(cue.text.strip(), "de-DE") <= 56 for cue in repaired)
    assert normalize_output_text("".join(cue.text for cue in repaired), "de-DE") == (
        normalize_output_text(source, "de-DE")
    )


def test_problem_repair_never_merges_unmatched_german_quotes_past_limit() -> None:
    parts = [f"Satz {index} bleibt kurz „" for index in range(12)]
    source = "".join(parts)
    cues: list[SubtitleCue] = []
    source_cursor = 0
    time_cursor = 0
    for sequence, part in enumerate(parts, start=1):
        cues.append(
            SubtitleCue(
                sequence,
                part,
                source_cursor,
                source_cursor + len(part),
                time_cursor,
                time_cursor + 1_000,
            )
        )
        source_cursor += len(part)
        time_cursor += 1_000

    repaired = _repair_problem_cues(
        cues,
        source_text=source,
        language="de-DE",
    )

    assert all(visual_width(cue.text.strip(), "de-DE") <= 56 for cue in repaired)
    assert normalize_output_text("".join(cue.text for cue in repaired), "de-DE") == (
        normalize_output_text(source, "de-DE")
    )


def test_japanese_language_unit_analyzer_protects_natural_units() -> None:
    source = "銀色のポルシェに乗り、口座の資産を信じている父はようやく雲頂閣では笑った。"

    units = analyze_language_units(source, "ja-JP")
    unit_texts = [unit.text for unit in units]

    for phrase in ["ポルシェ", "口座", "資産", "信じている", "ようやく", "雲頂閣では"]:
        assert any(phrase in text for text in unit_texts)


def test_japanese_mixed_latin_prefix_does_not_swallow_following_script() -> None:
    source = "Aエリアで待っていてほしいとの伝言を承っております"

    units = analyze_language_units(source, "ja-JP")

    assert units[0].text == "A"
    assert max(visual_width(unit.text, "ja-JP") for unit in units) <= 16


@pytest.mark.parametrize("source,words", [
    ("把她从A轮到C轮所有做过手脚的账目捋了一遍。", ["A", "C"]),
    ("会把‘QJC_Loves_JL_Forever’悄悄藏进系统底层注释里的。", ["QJC_Loves_JL_Forever"]),
    ("‘O’Connor’和‘José’说café很好。", ["O’Connor", "José", "café"]),
    ("他说don't急，这是cafe\u0301品牌。", ["don't", "cafe\u0301"]),
])
def test_chinese_mixed_words_stop_at_script_and_closing_quote(source, words):
    units = analyze_language_units(source, "zh-CN")
    assert "".join(unit.text for unit in units) == source
    assert [unit.text for unit in units if unit.kind == "word"] == words


@pytest.mark.parametrize("source", [
    "我花了三年时间，把她从A轮到C轮所有做过手脚的账目和融资节点全捋了一遍。温越，你知道她这些年从投资人手里拿了多少钱吗？",
    "“在我心里，你永远是那个，会把‘QJC_Loves_JL_Forever’悄悄藏进系统底层注释里的、有点笨拙又无比认真的少年。”",
])
def test_chinese_mixed_script_paragraph_publishes_without_dangling_punctuation(source):
    duration = len(source) * 240
    document = SubtitlePipeline().build(source_text=source, language="zh-CN",
        timings=character_timings(source, duration_ms=duration), audio_duration_ms=duration)
    assert document.quality.source_coverage == 1
    assert document.quality.hard_issue_count == 0


def test_low_mapping_coverage_reports_paired_local_repair_windows():
    from supeiyin.subtitles.recovery import derive_repair_windows
    source = "".join(chr(0x4e00 + i) for i in range(400))
    missing = {0, 1, *range(110, 123), *range(210, 225), 399}
    timings = [RawTiming(ch, i * 250, (i + 1) * 250)
               for i, ch in enumerate(source) if i not in missing]
    with pytest.raises(TimingMappingError) as error:
        SubtitlePipeline().build(source_text=source, language="zh-CN", timings=timings,
            audio_duration_ms=100000, minimum_mapping_confidence=.95)
    windows = derive_repair_windows({"mapping_failure":error.value.diagnostics},
        audio_duration_ms=100000, source_length=len(source), error_message=str(error.value))
    assert windows
    assert len(windows) <= 16
    assert all(w["audio_end_ms"]-w["audio_start_ms"] <= 60000 for w in windows)
    assert all(any(w["source_start"] <= i < w["source_end"] for w in windows) for i in missing)
    for w in windows:
        inside = [t for t in timings if t.start_ms >= w["audio_start_ms"] and t.end_ms <= w["audio_end_ms"]]
        assert all(t.text in source[w["source_start"]:w["source_end"]] for t in inside)


def test_japanese_single_line_profile_is_a_generation_constraint() -> None:
    source = "彼女は静かな夜の空港で長い知らせを受け取った。"

    document = SubtitlePipeline().build(
        source_text=source,
        language="ja-JP",
        timings=character_timings(source, duration_ms=10_000),
        audio_duration_ms=10_000,
    )

    assert len(document.cues) >= 2
    assert all(visual_width(cue.text, "ja-JP") <= 16 for cue in document.cues)
    assert document.quality.line_width_violation_count == 0


def test_japanese_layout_preserves_language_units_and_reduces_flicker() -> None:
    source = (
        "私は1300万元の資産を手に入れた。翌日、元妻は将来の義理の両親を連れて、"
        "銀色のポルシェに乗って現れた。彼女は口座の残高を信じているようだった。"
        "雲頂閣では美咲が上品に微笑みながら、ようやく下ろした荷物のように息をついた。"
    )

    document = SubtitlePipeline().build(
        source_text=source,
        language="ja-JP",
        timings=character_timings(source, duration_ms=42_000),
        audio_duration_ms=42_000,
    )

    boundaries = [cue.source_end for cue in document.cues[:-1]]
    for phrase in ["両親", "ポルシェ", "口座", "信じている", "ようやく", "雲頂閣では"]:
        assert_no_boundary_inside(source, boundaries, phrase)
    assert short_cue_ratio(document) <= 0.25
    layout_quality = document.quality.as_dict()["layout_quality"]
    assert layout_quality["language_unit_break_count"] == 0
    assert layout_quality["short_cue_ratio"] <= 0.25


def test_japanese_full_script_regression_does_not_physically_split_words() -> None:
    source = (
        "私は1300万元の資産を手に入れた。翌日、元妻は将来の義理の両親を連れて、"
        "銀色のポルシェに乗って現れた。"
        "「悠人、お互い大人だから、きれいに終わりにしましょう」。"
        "俺の資産一億三千万円は、彼女たちが口座を見て信じている金額だった。"
        "今ごろ、雲頂閣では美咲が上品に微笑みながら、"
        "まるで重い荷物をようやく下ろしたかのように息をついた。"
    )

    document = SubtitlePipeline().build(
        source_text=source,
        language="ja-JP",
        timings=character_timings(source, duration_ms=42_000),
        audio_duration_ms=42_000,
    )

    boundaries = [cue.source_end for cue in document.cues[:-1]]
    for phrase in [
        "両親",
        "ポルシェ",
        "口座",
        "信じている",
        "雲頂閣では",
        "ようやく",
        "一億三千万円",
    ]:
        assert_no_boundary_inside(source, boundaries, phrase)
    assert document.quality.language_unit_break_count == 0


def test_chinese_layout_preserves_amounts_titles_and_named_units() -> None:
    source = (
        "我三十七岁当上省委秘书长，去首都参会时，一位白发将军盯着我看了半天。"
        "他说你爷爷当年跟我一起过江，光荣之家这块牌子不能被人砸掉。"
        "后来，一亿三千万的项目资金终于回到账上。"
    )

    document = SubtitlePipeline().build(
        source_text=source,
        language="zh-CN",
        timings=character_timings(source, duration_ms=36_000),
        audio_duration_ms=36_000,
    )

    boundaries = [cue.source_end for cue in document.cues[:-1]]
    for phrase in ["省委秘书长", "白发将军", "光荣之家", "一亿三千万"]:
        assert_no_boundary_inside(source, boundaries, phrase)
    assert short_cue_ratio(document) <= 0.25


def test_display_profile_supports_two_line_subtitle_layout() -> None:
    profile = display_profile_for("comfortable_two_line")
    source = "彼女はプライベートプロジェクトを静かに見つめた。"

    document = SubtitlePipeline(display_profile=profile).build(
        source_text=source,
        language="ja-JP",
        timings=character_timings(source, duration_ms=5_000),
        audio_duration_ms=5_000,
    )

    assert any("\n" in cue.text for cue in document.cues)
    for cue in document.cues:
        for line in cue.text.splitlines():
            assert len(line) <= profile.line_width("ja")


def test_english_abbreviation_and_short_paragraph_remain_readable() -> None:
    source = 'None of that helped him now. Mr. Cross waited.\n\n"I am sorry, Em."\n\nEm.'

    document = SubtitlePipeline().build(
        source_text=source,
        language="en-US",
        timings=word_timings(source),
        audio_duration_ms=12_000,
    )

    texts = [cue.text.strip() for cue in document.cues]
    assert "Mr." not in texts
    assert any("Mr. Cross" in text for text in texts)
    assert any(text == "Em." for text in texts)
    assert all(cue.end_ms - cue.start_ms >= 500 for cue in document.cues)
    assert all(
        left.end_ms <= right.start_ms
        for left, right in zip(document.cues, document.cues[1:], strict=False)
    )


def test_span_text_preserves_case_punctuation_dashes_and_asterisks() -> None:
    source = 'CHAPTER ONE --- "Do NOT touch *that*," Dr. Cole said.'

    document = SubtitlePipeline().build(
        source_text=source,
        language="en-US",
        timings=word_timings(source),
        audio_duration_ms=8_000,
    )

    assert normalize_output_text("".join(cue.text for cue in document.cues), "en-US") == source
    assert "---" in "".join(cue.text for cue in document.cues)
    assert "*that*" in "".join(cue.text for cue in document.cues)


def test_spanish_protects_inverted_punctuation_quotes_and_abbreviations() -> None:
    source = "¿El Sr. Álvarez habló con la Dra. Ruiz? ¡Sí, habló con ella! «Volveré mañana», dijo."

    document = SubtitlePipeline().build(
        source_text=source,
        language="es-MX",
        timings=word_timings(source),
        audio_duration_ms=12_000,
    )

    texts = [cue.text.strip() for cue in document.cues]
    assert "Sr." not in texts
    assert "Dra." not in texts
    assert any("Sr. Álvarez" in text for text in texts)
    assert any("Dra. Ruiz" in text for text in texts)
    assert all(not text.startswith(("?", "!", "»")) for text in texts)
    assert all(not text.endswith(("¿", "¡", "«")) for text in texts)
    assert_no_latin_word_split(source, [cue.source_end for cue in document.cues[:-1]])


def test_german_protects_titles_abbreviations_umlauts_and_quotes() -> None:
    source = (
        "Frau Dr. Weber sagte: „Die Überweisung erfolgt z. B. morgen.“ "
        "Danach prüft Prof. Müller die Größe der Änderung."
    )

    document = SubtitlePipeline().build(
        source_text=source,
        language="de-DE",
        timings=word_timings(source),
        audio_duration_ms=18_000,
    )

    texts = [cue.text.strip() for cue in document.cues]
    boundaries = [cue.source_end for cue in document.cues[:-1]]
    assert "Dr." not in texts
    assert "Prof." not in texts
    assert "z." not in texts
    assert any("Dr. Weber" in text for text in texts)
    assert any("Prof. Müller" in text for text in texts)
    assert_no_boundary_inside(source, boundaries, "Dr. Weber")
    assert_no_boundary_inside(source, boundaries, "Prof. Müller")
    assert_no_boundary_inside(source, boundaries, "z. B.")
    assert all(not text.startswith(("“", "”", ".", ",", ";", ":")) for text in texts)
    assert all(not text.endswith(("„", "(", "[", "{")) for text in texts)
    assert_no_latin_word_split(source, boundaries)
    assert document.quality.word_split_count == 0
    assert document.quality.overlap_count == 0
    assert document.quality.hard_issue_count == 0
    assert normalize_output_text("".join(cue.text for cue in document.cues), "de-DE") == (
        normalize_output_text(source, "de-DE")
    )


def test_977_character_unmatched_run_exposes_structured_recovery_evidence() -> None:
    left = "alpha " * 500
    missing = "x" * 977
    right = " omega" * 500
    source = left + missing + right

    with pytest.raises(TimingMappingError) as captured:
        map_timings(
            source_atoms(source, "en-US"),
            [
                RawTiming(left, 0, 10_000),
                RawTiming(right, 10_000, 20_000),
            ],
            audio_duration_ms=20_000,
            minimum_confidence=0.8,
            maximum_unmatched_run=256,
        )

    evidence = captured.value.diagnostics
    assert evidence["failure_kind"] == "continuous_unmatched_run"
    assert evidence["first_unmatched_canonical_offset"] == 2_500
    assert evidence["longest_unmatched_run"] == 977
    assert evidence["maximum_unmatched_run"] == 256
    assert evidence["mapping_confidence"] == pytest.approx(5_000 / 5_977)
    assert evidence["requires_audio_verification"] is True
    assert evidence["cause_candidates"] == [
        "localized_timing_gap_or_normalization",
        "source_audio_mismatch",
    ]
    assert evidence["repair_window"] == {
        "sequence": 1,
        "source_start": len(left),
        "source_end": len(left) + len(missing) + 1,
        "left_anchor_end_ms": 10_000,
        "right_anchor_start_ms": 10_000,
        "context_source_start": 0,
        "context_source_end": len(source),
        "context_audio_start_ms": 0,
        "context_audio_end_ms": 20_000,
    }


@pytest.mark.parametrize(
    ("language", "source", "preferred_max", "emergency_max"),
    [
        ("zh-CN", "他压低声音问道：“你真的决定今天晚上一个人离开这里吗？”然后转身走了。", 18, 22),
        (
            "ja-JP",
            "彼は静かに扉を開けた。しかし、部屋の中には誰もいなかった。もう一度名前を呼んだ。",
            16,
            18,
        ),
        (
            "ko-KR",
            "그는 조용히 문을 열었다. 하지만 방 안에는 아무도 없었다. 다시 한번 이름을 불렀다.",
            20,
            24,
        ),
    ],
)
def test_compact_languages_use_readable_single_line_cues(
    language: str,
    source: str,
    preferred_max: int,
    emergency_max: int,
) -> None:
    document = SubtitlePipeline().build(
        source_text=source,
        language=language,
        timings=character_timings(source),
        audio_duration_ms=14_000,
    )

    assert all("\n" not in cue.text and "\r" not in cue.text for cue in document.cues)
    assert all(len(cue.text.strip()) <= emergency_max for cue in document.cues)
    assert sum(len(cue.text.strip()) > preferred_max for cue in document.cues) <= 1
    assert normalize_output_text("".join(cue.text for cue in document.cues), language) == (
        normalize_output_text(source, language)
    )


def test_japanese_kinshoku_characters_never_start_or_end_a_cue() -> None:
    source = "彼は言った。「これは、とても大切な話です。」そして、ゆっくり歩き出した。"

    document = SubtitlePipeline().build(
        source_text=source,
        language="ja-JP",
        timings=character_timings(source),
        audio_duration_ms=12_000,
    )

    forbidden_start = tuple("、。，．？！ーっゃゅょァィゥェォッャュョ」』）］】")
    forbidden_end = tuple("「『（［【")
    assert all(not cue.text.lstrip().startswith(forbidden_start) for cue in document.cues)
    assert all(not cue.text.rstrip().endswith(forbidden_end) for cue in document.cues)


def test_korean_never_splits_an_eojeol() -> None:
    source = "그녀는 오래된 서류봉투를 조심스럽게 열었고 아무도 예상하지 못한 이름을 발견했다."

    document = SubtitlePipeline().build(
        source_text=source,
        language="ko-KR",
        timings=character_timings(source),
        audio_duration_ms=11_000,
    )

    assert_no_latin_word_split(source, [cue.source_end for cue in document.cues[:-1]])
    assert " ".join(" ".join(cue.text.split()) for cue in document.cues).replace("  ", " ")


def test_korean_single_line_profile_is_a_generation_constraint() -> None:
    source = "그녀는 오래된 서류를 조심스럽게 열고 숨겨진 이름을 발견했다."

    document = SubtitlePipeline().build(
        source_text=source,
        language="ko-KR",
        timings=character_timings(source, duration_ms=12_000),
        audio_duration_ms=12_000,
    )

    assert len(document.cues) >= 2
    assert all(visual_width(cue.text, "ko-KR") <= 16 for cue in document.cues)
    assert document.quality.line_width_violation_count == 0


def test_korean_overlong_eojeol_uses_grapheme_safe_emergency_break() -> None:
    long_eojeol = "가나다라마바사아자차카타파하가나다라마바사"
    source = f"{long_eojeol} 끝났다."

    document = SubtitlePipeline().build(
        source_text=source,
        language="ko-KR",
        timings=character_timings(source, duration_ms=12_000),
        audio_duration_ms=12_000,
    )

    boundaries = {cue.source_end for cue in document.cues[:-1]}
    valid_boundaries = {end for _start, end in grapheme_spans(source)}
    assert boundaries <= valid_boundaries
    assert any(0 < boundary < len(long_eojeol) for boundary in boundaries)
    assert all(visual_width(cue.text, "ko-KR") <= 16 for cue in document.cues)
    assert document.quality.language_unit_break_count == 0
    assert document.quality.hard_issue_count == 0


def test_low_confidence_timing_is_rejected_instead_of_publishing_bad_srt() -> None:
    with pytest.raises(TimingMappingError, match="confidence"):
        SubtitlePipeline().build(
            source_text="The original narration must remain intact.",
            language="en-US",
            timings=[RawTiming("unrelated", 0, 1_000)],
            audio_duration_ms=5_000,
        )


def test_long_contiguous_unmatched_source_run_is_rejected() -> None:
    atoms = source_atoms("abcdefghijklmnopqrstuvwxyz", "en-US")

    with pytest.raises(TimingMappingError, match="continuous unmatched"):
        map_timings(
            atoms,
            [RawTiming("abcdefghijqrstuvwxyz", 0, 5_000)],
            audio_duration_ms=5_000,
            minimum_confidence=0.5,
            maximum_unmatched_run=3,
        )


def test_omitted_repeated_paragraph_does_not_receive_fabricated_time() -> None:
    repeated = "The door was locked and the room was silent."
    source = (
        f"Opening context. {repeated} This first copy was not spoken. "
        f"Unique middle bridge. {repeated} Final unique ending."
    )
    spoken = (
        "Opening context. This first copy was not spoken. "
        f"Unique middle bridge. {repeated} Final unique ending."
    )
    timings = word_timings(spoken, duration_ms=18_000)
    # The old test accepted invented millisecond timings for the omitted copy.
    # Preserve the exact input, but require an explicit local gap failure now.
    with pytest.raises(TimingMappingError, match="no available time") as caught:
        map_timings(
            source_atoms(source, "en-US"),
            timings,
            audio_duration_ms=18_000,
            minimum_confidence=0.65,
            maximum_unmatched_run=len(repeated) + 5,
        )
    assert caught.value.diagnostics["mapping_confidence"] >= 0.65
    assert caught.value.diagnostics["repair_window"]["source_end"] < source.index("Unique middle")


def test_mapping_error_reports_first_unmatched_source_offset() -> None:
    with pytest.raises(TimingMappingError, match="first unmatched canonical source offset"):
        map_timings(
            source_atoms("prefix missing-block suffix", "en-US"),
            [RawTiming("prefix suffix", 0, 2_000)],
            audio_duration_ms=2_000,
            minimum_confidence=0.95,
        )


@pytest.mark.parametrize("right_start", [1000, 900])
def test_mapping_rejects_missing_words_with_no_available_time(right_start):
    with pytest.raises(TimingMappingError, match="no available time") as caught:
        map_timings(
            source_atoms("alpha ZZZ omega", "en-US"),
            [RawTiming("alpha", 0, 1000), RawTiming("omega", right_start, 2000)],
            audio_duration_ms=2000,
            minimum_confidence=0.7,
        )
    detail = caught.value.diagnostics
    assert detail["failure_kind"] == "unavailable_timing_gap"
    assert detail["available_duration_ms"] == right_start - 1000
    assert detail["repair_window"]["source_start"] == 6
    assert detail["repair_window"]["source_end"] == 10  # source atom includes its space


def test_mapping_positive_gap_preserves_trusted_neighbors():
    mapped, confidence = map_timings(
        source_atoms("alpha ZZZ omega", "en-US"),
        [RawTiming("alpha", 0, 1000), RawTiming("omega", 3000, 4000)],
        audio_duration_ms=4000,
        minimum_confidence=0.7,
    )
    assert (mapped[0].start_ms, mapped[0].end_ms) == (0, 1000)
    assert (mapped[-1].start_ms, mapped[-1].end_ms) == (3000, 4000)
    assert 1000 <= mapped[1].start_ms < mapped[1].end_ms <= 3000
    assert confidence >= 0.7


def test_mapping_rejects_positive_gap_that_rounds_missing_words_to_zero_time():
    with pytest.raises(TimingMappingError, match="no available time") as caught:
        map_timings(
            source_atoms("alpha ZZ ZZ omega", "en-US"),
            [RawTiming("alpha", 0, 1000), RawTiming("omega", 1001, 2000)],
            audio_duration_ms=2000,
            minimum_confidence=0.7,
        )
    assert caught.value.diagnostics["available_duration_ms"] == 1


def test_gross_japanese_mapping_failure_requires_source_or_audio_verification() -> None:
    source = "区役所の正面玄関を出たところで、十年前に捨てた男と再会した。"

    with pytest.raises(TimingMappingError, match="timing mapping confidence") as captured:
        map_timings(
            source_atoms(source, "ja-JP"),
            [RawTiming("空港で別の物語が始まった", 0, 5_000)],
            audio_duration_ms=5_000,
            minimum_confidence=0.95,
        )

    evidence = captured.value.diagnostics
    assert evidence["failure_kind"] == "low_mapping_confidence"
    assert evidence["first_unmatched_canonical_offset"] == 0
    assert evidence["retry_same_input"] is True
    assert evidence["required_action"] == ""


@pytest.mark.parametrize("source,boundary,expected", [
    ("这是前面的句子。温越，你知道吗？", 7, 8),
    ("他说：“QJC_Loves_JL_Forever永远保留。”", 4, 3),
])
def test_pipeline_recovers_punctuation_boundary_without_retiming(source, boundary, expected):
    from supeiyin.subtitles.pipeline import SubtitleCue

    pipeline = SubtitlePipeline()

    class InitialLayout:
        version = "fixture"
        def solve(self, **options):
            return [SubtitleCue(1, source[:boundary], 0, boundary, 0, 3000),
                    SubtitleCue(2, source[boundary:], boundary, len(source), 3000, 6000)]

    pipeline.layout_solver = InitialLayout()
    document = pipeline.build(source_text=source, language="zh-CN",
        timings=[RawTiming(source, 0, 6000)], audio_duration_ms=6000)
    assert document.cues[0].source_end == expected
    assert document.cues[1].source_start == expected
    assert [(cue.start_ms, cue.end_ms) for cue in document.cues] == [(0, 3000), (3000, 6000)]
    assert document.quality.layout_quality["punctuation_boundary_repairs"] == 1


def test_long_form_document_with_catastrophic_cue_density_is_rejected() -> None:
    source = " ".join(f"word{index}" for index in range(200))

    with pytest.raises(ValueError, match="catastrophic cue density"):
        SubtitlePipeline().build(
            source_text=source,
            language="en-US",
            timings=[RawTiming(source, 0, 600_000)],
            audio_duration_ms=600_000,
        )


def test_catastrophic_latin_cue_span_is_rejected_instead_of_published_as_warning() -> None:
    source = "Donaudampfschifffahrtsgesellschaftskapitän" * 4

    with pytest.raises(ValueError, match="catastrophic cue span"):
        SubtitlePipeline().build(
            source_text=source,
            language="de-DE",
            timings=[RawTiming(source, 0, 30_000)],
            audio_duration_ms=30_000,
            minimum_mapping_confidence=1.0,
        )


def test_two_hour_korean_timeline_passes_language_and_srt_publication_gates(
    tmp_path: Path,
) -> None:
    # 1,201 six-second windows produce 7,206 seconds (> 2 hours).  Numbered
    # sentences keep the captured timing monotonic while exercising repeated
    # Korean eojeol, punctuation, layout density and full SRT readback at scale.
    sentences = [
        f"박씨 가족은 {index}번째 이야기를 차분하게 들려주었습니다. " for index in range(1_201)
    ]
    source = "".join(sentences)
    timings = [
        RawTiming(sentence.strip(), index * 6_000, (index + 1) * 6_000 - 100)
        for index, sentence in enumerate(sentences)
    ]
    duration_ms = len(sentences) * 6_000

    pipeline = SubtitlePipeline()
    document = pipeline.build(
        source_text=source,
        language="ko-KR",
        timings=timings,
        audio_duration_ms=duration_ms,
    )
    output = pipeline.write_srt(document, tmp_path / "ko-two-hours.srt")

    assert duration_ms > 2 * 60 * 60 * 1_000
    assert document.quality.source_coverage == 1.0
    assert document.quality.word_split_count == 0
    assert document.quality.overlap_count == 0
    assert document.quality.hard_issue_count == 0
    assert output.is_file()
    assert output.read_text(encoding="utf-8").count(" --> ") == len(document.cues)


def test_local_alignment_can_interpolate_medium_unmatched_source_run() -> None:
    prefix = [f"alpha{i:03d}" for i in range(70)]
    missing = [f"missing{i:03d}" for i in range(12)]
    suffix = [f"omega{i:03d}" for i in range(70)]
    source = " ".join([*prefix, *missing, *suffix])
    anchored = [*prefix, *suffix]
    timings = [
        RawTiming(word, index * 500, index * 500 + 420) for index, word in enumerate(anchored)
    ]

    document = SubtitlePipeline().build(
        source_text=source,
        language="en-US",
        timings=timings,
        audio_duration_ms=len(anchored) * 500 + 1_000,
        minimum_mapping_confidence=0.8,
        maximum_unmatched_run=256,
        warning_unmatched_run=64,
    )

    assert normalize_output_text("".join(cue.text for cue in document.cues), "en-US") == (
        normalize_output_text(source, "en-US")
    )
    assert any("interpolated unmatched source text" in item for item in document.quality.warnings)


def test_unanchored_trailing_punctuation_stays_inside_audio_timeline() -> None:
    source = "One final sentence —"
    atoms = source_atoms(source, "en-US")
    timings = word_timings("One final sentence", duration_ms=4_000)

    mapped, confidence = map_timings(
        atoms,
        timings,
        audio_duration_ms=4_500,
        minimum_confidence=0.98,
    )

    assert confidence == pytest.approx(1.0)
    assert mapped[-1].atom.text.strip() == "—"
    assert 0 <= mapped[-1].start_ms < mapped[-1].end_ms <= 4_500


def test_writer_is_atomic_and_keeps_only_single_line_cues(tmp_path: Path) -> None:
    source = "First sentence.\n\nSecond sentence."
    output = tmp_path / "story.srt"
    pipeline = SubtitlePipeline()
    document = pipeline.build(
        source_text=source,
        language="en-US",
        timings=word_timings(source, duration_ms=5_000),
        audio_duration_ms=5_000,
    )

    pipeline.write_srt(document, output)

    content = output.read_text(encoding="utf-8")
    assert output.is_file()
    assert not output.with_suffix(".srt.part").exists()
    assert "First sentence." in content
    assert "Second sentence." in content
    assert "First sentence.\n\nSecond sentence." not in content


def test_writer_readback_accepts_japanese_fullwidth_spaces_at_cue_edges(
    tmp_path: Path,
) -> None:
    source = "あの人？　まあ、普通。来週？　いいよ。"
    segments = ["あの人？", "　まあ、普通。", "来週？", "　いいよ。"]
    cues: list[SubtitleCue] = []
    cursor = 0
    for index, segment in enumerate(segments, start=1):
        start = cursor
        cursor += len(segment)
        cues.append(
            SubtitleCue(
                index,
                segment,
                start,
                cursor,
                (index - 1) * 1_000,
                index * 1_000,
            )
        )
    quality = SubtitleQuality(
        mapping_confidence=1.0,
        source_coverage=1.0,
        cue_count=len(cues),
        word_split_count=0,
        overlap_count=0,
        flash_count=0,
        max_chars=max(len(cue.text) for cue in cues),
        min_duration_ms=1_000,
        max_duration_ms=1_000,
        large_gap_count=0,
        max_gap_ms=0,
        large_gap_examples=(),
        max_cps=0.0,
        warnings=(),
        quality_level="publishable",
        hard_issue_count=0,
        hard_issues=(),
        quality_issues=(),
    )
    document = SubtitleDocument(
        source_text=source,
        language="ja-JP",
        audio_duration_ms=4_000,
        cues=tuple(cues),
        quality=quality,
    )
    output = tmp_path / "japanese.srt"

    SubtitlePipeline().write_srt(document, output)

    assert output.is_file()
    assert not output.with_suffix(".srt.part").exists()


def test_writer_roundtrip_preserves_attached_closing_quote_across_cues(
    tmp_path: Path,
) -> None:
    source = '"Is everyone okay?" asked Mr. Feld.'
    closing_quote = source.index('"', 1)
    cues = (
        SubtitleCue(1, source[:closing_quote], 0, closing_quote, 0, 1_000),
        SubtitleCue(
            2,
            source[closing_quote:],
            closing_quote,
            len(source),
            1_000,
            2_000,
        ),
    )
    quality = SubtitleQuality(
        mapping_confidence=1.0,
        source_coverage=1.0,
        cue_count=len(cues),
        word_split_count=0,
        overlap_count=0,
        flash_count=0,
        max_chars=max(len(cue.text) for cue in cues),
        min_duration_ms=1_000,
        max_duration_ms=1_000,
        large_gap_count=0,
        max_gap_ms=0,
        large_gap_examples=(),
        max_cps=0.0,
        warnings=(),
        quality_level="publishable",
        hard_issue_count=0,
        hard_issues=(),
        quality_issues=(),
    )
    document = SubtitleDocument(
        source_text=source,
        language="en-US",
        audio_duration_ms=2_000,
        cues=cues,
        quality=quality,
    )
    output = tmp_path / "quoted-dialogue.srt"

    SubtitlePipeline().write_srt(document, output)

    assert output.is_file()
    assert not output.with_suffix(".srt.part").exists()


def test_short_cue_extension_never_overlaps_the_next_anchor() -> None:
    cues = [
        SubtitleCue(1, "Before.", 0, 7, 190_000, 191_500),
        SubtitleCue(2, "Em.", 7, 10, 191_700, 191_920),
        SubtitleCue(3, "He called me Emily.", 10, 29, 191_960, 194_110),
    ]

    optimized = _optimize_timeline(cues, 195_000)

    assert all(cue.end_ms - cue.start_ms >= 500 for cue in optimized)
    assert all(
        left.end_ms <= right.start_ms for left, right in zip(optimized, optimized[1:], strict=False)
    )


def test_unanchored_short_cue_merges_with_readable_same_paragraph_neighbor() -> None:
    source = '"I did not know," she whispered. I studied her.'
    first_end = source.index(" whispered.")
    second_end = source.index(" I studied")
    cues = [
        SubtitleCue(1, source[:first_end], 0, first_end, 0, 3_000),
        SubtitleCue(2, source[first_end:second_end], first_end, second_end, 3_000, 3_001),
        SubtitleCue(3, source[second_end:], second_end, len(source), 3_001, 3_500),
    ]

    merged = _merge_short_cues(cues, source_text=source, language="en-US")

    assert len(merged) == 2
    assert all(cue.text.strip() != "whispered." for cue in merged)
    assert "".join(cue.text for cue in merged) == source


def test_remaining_flash_cues_merge_even_when_text_gets_longer() -> None:
    source = "Before. Missing words that have no stable timing anchor. After."
    cues = [
        SubtitleCue(1, "Before.", 0, 7, 1_000, 2_000),
        SubtitleCue(2, "Missing words that", 7, 26, 2_000, 2_001),
        SubtitleCue(3, "have no stable timing anchor.", 26, 56, 2_001, 2_002),
        SubtitleCue(4, "After.", 56, 63, 2_002, 3_202),
    ]

    merged = _merge_remaining_flash_cues(cues, source_text=source, language="en-US")

    assert all(cue.end_ms - cue.start_ms >= 500 for cue in merged)
    assert normalize_output_text("".join(cue.text for cue in merged), "en-US") == (
        normalize_output_text(source, "en-US")
    )


def test_standalone_punctuation_cue_is_repaired_before_validation() -> None:
    source = 'She stared at him. "No," she said.'
    cues = [
        SubtitleCue(1, "She stared at him", 0, 17, 0, 2_000),
        SubtitleCue(2, ".", 17, 18, 2_000, 2_650),
        SubtitleCue(3, ' "No," she said.', 18, len(source), 2_650, 5_500),
    ]

    repaired = _repair_problem_cues(cues, source_text=source, language="en-US")

    assert len(repaired) == 2
    assert repaired[0].text == "She stared at him."
    assert repaired[1].text == ' "No," she said.'
    quality = SubtitlePipeline()._validate(
        source_text=source,
        language="en-US",
        cues=repaired,
        audio_duration_ms=5_500,
        mapping_confidence=1.0,
    )
    assert quality.source_coverage == 1.0


def test_standalone_punctuation_crosses_paragraph_boundary_before_validation() -> None:
    source = "She stared at him\n\n.\n\nThen she left."
    cues = [
        SubtitleCue(1, "She stared at him", 0, 17, 0, 2_000),
        SubtitleCue(2, "\n\n.\n\n", 17, 22, 2_000, 2_650),
        SubtitleCue(3, "Then she left.", 22, len(source), 2_650, 5_500),
    ]

    repaired = _repair_problem_cues(cues, source_text=source, language="en-US")

    assert len(repaired) == 2
    assert repaired[0].text == "She stared at him . "
    assert repaired[1].text == "Then she left."
    quality = SubtitlePipeline()._validate(
        source_text=source,
        language="en-US",
        cues=repaired,
        audio_duration_ms=5_500,
        mapping_confidence=1.0,
    )
    assert quality.source_coverage == 1.0


def test_dangling_quote_cue_is_repaired_before_validation() -> None:
    source = 'She whispered, "come back." Then she closed the door.'
    cues = [
        SubtitleCue(1, 'She whispered, "', 0, 16, 0, 1_900),
        SubtitleCue(2, 'come back."', 16, 27, 1_900, 3_200),
        SubtitleCue(3, " Then she closed the door.", 27, len(source), 3_200, 6_000),
    ]

    repaired = _repair_problem_cues(cues, source_text=source, language="en-US")

    assert repaired[0].text == 'She whispered, "come back."'
    assert normalize_output_text("".join(cue.text for cue in repaired), "en-US") == source


def test_short_cue_merge_does_not_cascade_past_emergency_limit() -> None:
    previous = "This preceding subtitle has ordinary words here."
    short = " whispered."
    following = " I studied her."
    source = previous + short + following
    first_end = len(previous)
    second_end = first_end + len(short)
    cues = [
        SubtitleCue(1, previous, 0, first_end, 0, 3_000),
        SubtitleCue(2, short, first_end, second_end, 3_000, 3_001),
        SubtitleCue(3, following, second_end, len(source), 3_001, 3_380),
    ]

    merged = _merge_short_cues(cues, source_text=source, language="en-US")

    assert len(merged) == 2
    assert max(len(cue.text.strip()) for cue in merged) <= 50


def test_short_attribution_rebalances_previous_cue_without_crossing_paragraph() -> None:
    previous = '"I did not know it was your anniversary," she'
    short = " whispered."
    following = "\n\nI studied her."
    source = previous + short + following
    first_end = len(previous)
    second_end = first_end + len(short)
    cues = [
        SubtitleCue(1, previous, 0, first_end, 0, 3_300),
        SubtitleCue(2, short, first_end, second_end, 3_300, 3_301),
        SubtitleCue(3, following, second_end, len(source), 3_500, 4_500),
    ]

    merged = _merge_short_cues(cues, source_text=source, language="en-US")

    assert len(merged) == 3
    assert all(len(cue.text.strip()) <= 50 for cue in merged)
    assert all(cue.end_ms - cue.start_ms >= 500 for cue in merged[:2])
    assert normalize_output_text("".join(cue.text for cue in merged), "en-US") == (
        normalize_output_text(source, "en-US")
    )


def test_flash_paragraph_cue_can_merge_as_final_validation_repair() -> None:
    source = "Before.\n\nEm.\n\nGo."
    cues = [
        SubtitleCue(1, "Before.", 0, 7, 0, 500),
        SubtitleCue(2, "\n\nEm.", 7, 12, 500, 530),
        SubtitleCue(3, "\n\nGo.", 12, len(source), 530, 1_030),
    ]

    merged = _merge_short_cues(
        cues,
        source_text=source,
        language="en-US",
        allow_cross_paragraph=True,
    )

    assert len(merged) == 2
    assert all(cue.end_ms - cue.start_ms >= 500 for cue in merged)
    assert normalize_output_text("".join(cue.text for cue in merged), "en-US") == (
        normalize_output_text(source, "en-US")
    )
    quality = SubtitlePipeline()._validate(
        source_text=source,
        language="en-US",
        cues=merged,
        audio_duration_ms=1_030,
        mapping_confidence=1.0,
    )
    assert quality.flash_count == 0


def test_pipeline_repairs_flash_paragraph_cue_before_final_validation() -> None:
    source = (
        "This is a fully long first caption that stays separate.\n\n"
        "Em.\n\n"
        "Go now with enough text to form a caption."
    )
    words = [
        "This",
        "is",
        "a",
        "fully",
        "long",
        "first",
        "caption",
        "that",
        "stays",
        "separate.",
        "Em.",
        "Go",
        "now",
        "with",
        "enough",
        "text",
        "to",
        "form",
        "a",
        "caption.",
    ]
    times = [(0, 1_500)] * 5 + [(1_500, 3_000)] * 5 + [(3_000, 3_030)] + [(3_030, 4_000)] * 9
    timings = [
        RawTiming(word, start_ms, end_ms)
        for word, (start_ms, end_ms) in zip(words, times, strict=True)
    ]

    document = SubtitlePipeline().build(
        source_text=source,
        language="en-US",
        timings=timings,
        audio_duration_ms=4_000,
    )

    assert all(cue.end_ms - cue.start_ms >= 500 for cue in document.cues)
    assert normalize_output_text("".join(cue.text for cue in document.cues), "en-US") == (
        normalize_output_text(source, "en-US")
    )


@pytest.mark.parametrize(
    ("language", "source", "middle_start", "middle_end"),
    [
        ("zh-CN", "前一句。\n\n嗯。\n\n下一句。", 4, 8),
        ("ja-JP", "前の文。\n\nはい。\n\n次の文。", 4, 9),
        ("ko-KR", "이전 문장.\n\n네.\n\n다음 문장.", 6, 11),
    ],
)
def test_compact_language_flash_paragraph_cue_repair_keeps_text_valid(
    language: str,
    source: str,
    middle_start: int,
    middle_end: int,
) -> None:
    cues = [
        SubtitleCue(1, source[:middle_start], 0, middle_start, 0, 500),
        SubtitleCue(2, source[middle_start:middle_end], middle_start, middle_end, 500, 530),
        SubtitleCue(3, source[middle_end:], middle_end, len(source), 530, 1_030),
    ]

    merged = _merge_short_cues(
        cues,
        source_text=source,
        language=language,
        allow_cross_paragraph=True,
    )

    assert all(cue.end_ms - cue.start_ms >= 500 for cue in merged)
    assert normalize_output_text("".join(cue.text for cue in merged), language) == (
        normalize_output_text(source, language)
    )
    quality = SubtitlePipeline()._validate(
        source_text=source,
        language=language,
        cues=merged,
        audio_duration_ms=1_030,
        mapping_confidence=1.0,
    )
    assert quality.flash_count == 0


def test_real_silence_gap_is_shared_to_reduce_reading_speed() -> None:
    cues = [
        SubtitleCue(1, "A" * 40, 0, 40, 0, 1_000),
        SubtitleCue(2, "B" * 40, 40, 80, 3_000, 4_000),
    ]

    extended = _extend_for_reading_speed(cues, language="en-US", audio_duration_ms=4_000)

    assert extended[0].end_ms <= extended[1].start_ms
    assert len(extended[0].text) / ((extended[0].end_ms - extended[0].start_ms) / 1_000) <= 20
    assert len(extended[1].text) / ((extended[1].end_ms - extended[1].start_ms) / 1_000) <= 20


def test_overlong_cue_is_warning_not_total_failure() -> None:
    source = "SupercalifragilisticexpialidociousSupercalifragilisticexpialidocious."

    document = SubtitlePipeline().build(
        source_text=source,
        language="en-US",
        timings=word_timings(source, duration_ms=5_000),
        audio_duration_ms=5_000,
    )

    assert normalize_output_text("".join(cue.text for cue in document.cues), "en-US") == source
    assert document.quality.source_coverage == 1.0
    assert any("emergency" in warning for warning in document.quality.warnings)


def test_duration_over_guidance_is_warning_not_total_failure() -> None:
    source = "Eventually."

    document = SubtitlePipeline().build(
        source_text=source,
        language="en-US",
        timings=[RawTiming("Eventually.", 0, 7_000)],
        audio_duration_ms=7_500,
    )

    assert normalize_output_text("".join(cue.text for cue in document.cues), "en-US") == (
        normalize_output_text(source, "en-US")
    )
    assert document.quality.source_coverage == 1.0
    assert document.quality.overlap_count == 0
    assert any("duration guidance" in warning for warning in document.quality.warnings)


def test_large_contiguous_timing_gap_is_reported_for_review() -> None:
    source = "Do you have a coat I can borrow? Clive blinked. Arthur did too."
    gap_start = source.index(" Clive")
    cues = [
        SubtitleCue(1, source[:gap_start], 0, gap_start, 548_436, 551_256),
        SubtitleCue(2, source[gap_start:], gap_start, len(source), 557_416, 559_396),
    ]

    quality = SubtitlePipeline()._validate(
        source_text=source,
        language="en-US",
        cues=cues,
        audio_duration_ms=560_000,
        mapping_confidence=0.9773,
        mapping_warnings=[
            "timing source has interpolated unmatched source text (97 canonical characters)"
        ],
    )

    assert quality.large_gap_count == 1
    assert quality.max_gap_ms == 6_160
    assert quality.large_gap_examples == (
        {
            "start_ms": 551_256,
            "end_ms": 557_416,
            "gap_ms": 6_160,
            "context_start_ms": 548_436,
            "context_end_ms": 559_396,
            "source_start": 0,
            "source_end": len(source),
            "before": "Do you have a coat I can borrow?",
            "after": "Clive blinked. Arthur did too.",
        },
    )
    assert any("large subtitle timing gap" in warning for warning in quality.warnings)


def test_extreme_korean_timeline_skew_is_blocked_when_layout_is_not_deliverable() -> None:
    source = (
        "나는 옆에서 젓가락으로 갈비 한 점을 건드리며 맞은편 두 사람 사이의 "
        "공기가 더 이상 끈적하게 굳어 있지 않다는 걸 보았다."
    )
    first_end = source.index(" 있지")
    second_end = source.index(" 보았다")
    cues = [
        SubtitleCue(1, source[:first_end], 0, first_end, 3_897_864, 3_898_379),
        SubtitleCue(2, source[first_end:second_end], first_end, second_end, 3_898_379, 3_898_881),
        SubtitleCue(3, source[second_end:], second_end, len(source), 3_898_881, 3_905_588),
    ]

    with pytest.raises(ValueError, match="cjk_line_width_exceeded"):
        SubtitlePipeline()._validate(
            source_text=source,
            language="ko-KR",
            cues=cues,
            audio_duration_ms=3_906_000,
            mapping_confidence=1.0,
        )


@pytest.mark.parametrize(
    ("language", "source"),
    [
        ("en-US", "This cue contains far too many English words for half a second."),
        ("es-MX", "Este subtítulo contiene demasiadas palabras para medio segundo."),
        ("zh-CN", "这条字幕包含太多中文字符不应该只显示半秒钟。"),
    ],
)
def test_extreme_reading_speed_is_quality_warning(language: str, source: str) -> None:
    cues = [SubtitleCue(1, source, 0, len(source), 0, 500)]

    quality = SubtitlePipeline()._validate(
        source_text=source,
        language=language,
        cues=cues,
        audio_duration_ms=2_000,
        mapping_confidence=1.0,
    )

    assert quality.quality_level == "review"
    assert quality.hard_issue_count == 0
    assert any(
        issue["code"] in {"extreme_reading_speed", "long_text_at_minimum_duration"}
        for issue in quality.quality_issues
    )


def test_extreme_korean_overwidth_cue_cannot_be_marked_publishable() -> None:
    source = "이 자막에는 너무 많은 한국어 글자가 들어 있어 반초만 보여서는 안 된다."

    with pytest.raises(ValueError, match="cjk_line_width_exceeded"):
        SubtitlePipeline()._validate(
            source_text=source,
            language="ko-KR",
            cues=[SubtitleCue(1, source, 0, len(source), 0, 500)],
            audio_duration_ms=2_000,
            mapping_confidence=1.0,
        )


def test_flash_cue_is_merged_before_validation() -> None:
    source = "No. This answer should not flash alone."
    timings = [
        RawTiming("No.", 0, 220),
        RawTiming("This", 220, 800),
        RawTiming("answer", 800, 1_300),
        RawTiming("should", 1_300, 1_800),
        RawTiming("not", 1_800, 2_200),
        RawTiming("flash", 2_200, 2_600),
        RawTiming("alone.", 2_600, 3_400),
    ]

    document = SubtitlePipeline().build(
        source_text=source,
        language="en-US",
        timings=timings,
        audio_duration_ms=3_400,
    )

    assert document.quality.flash_count == 0
    assert all(cue.end_ms - cue.start_ms >= 500 for cue in document.cues)
