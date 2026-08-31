import json
from pathlib import Path

import pytest

from supeiyin.text.language_service import LanguageService

PROJECT_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    ("language", "text", "protected_phrase"),
    [
        ("en-US", "Mr. Cross kept the pocket watch.", "pocket"),
        ("de-DE", "Dr. Weber prüfte die Überweisung.", "Überweisung"),
        ("es-ES", "¿Por qué la Sra. Valeria abrió la puerta?", "Valeria"),
        ("ko-KR", "박씨 집안의 시아버지는 조용히 문을 닫았다.", "시아버지는"),
        ("ja-JP", "彼はポルシェの鍵を口座の横に置いた。", "ポルシェ"),
        ("zh-CN", "他把一亿三千万项目资金交了出去。", "一亿三千万"),
    ],
)
def test_boundary_graph_does_not_break_inside_language_units(
    language: str,
    text: str,
    protected_phrase: str,
) -> None:
    graph = LanguageService().analyze(text, language)
    start = text.index(protected_phrase)
    end = start + len(protected_phrase)

    internal_boundaries = [
        boundary
        for boundary in graph.boundaries
        if start < boundary.index < end
    ]

    assert internal_boundaries == []
    assert graph.text_length == len(text)
    assert graph.profile.code == language.lower().split("-", 1)[0]


def test_boundary_graph_scores_stronger_punctuation_boundaries() -> None:
    text = "First sentence. Second clause, final words."
    graph = LanguageService().analyze(text, "en-US")
    by_index = {boundary.index: boundary for boundary in graph.boundaries}
    sentence_index = text.index(".") + 1
    comma_index = text.index(",") + 1

    assert by_index[sentence_index].reason == "sentence"
    assert by_index[comma_index].reason == "comma"
    assert by_index[sentence_index].strength > by_index[comma_index].strength


@pytest.mark.parametrize(
    ("language", "text", "expected_span"),
    [
        ("en-US", "Mr. Cross kept the pocket watch.", "Mr. Cross"),
        ("de-DE", "Frau Dr. Weber öffnete die Tür.", "Dr. Weber"),
        ("es-ES", "La Dra. Valeria abrió la puerta.", "Dra. Valeria"),
    ],
)
def test_boundary_graph_exposes_protected_spans(
    language: str,
    text: str,
    expected_span: str,
) -> None:
    graph = LanguageService().analyze(text, language)
    start = text.index(expected_span)
    end = start + len(expected_span)

    assert (start, end, "title_name") in [
        (span.start, span.end, span.reason) for span in graph.protected_spans
    ]


def test_golden_fixture_forbidden_splits_are_protected() -> None:
    fixtures_root = PROJECT_ROOT / "sidecar" / "tests" / "fixtures" / "golden"
    service = LanguageService()
    checked = 0

    for manifest_path in sorted(fixtures_root.glob("*/manifest.json")):
        fixture_root = manifest_path.parent
        source = (fixture_root / "source.txt").read_text(encoding="utf-8-sig")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        invariants = json.loads(
            (fixture_root / "expected_invariants.json").read_text(encoding="utf-8")
        )
        graph = service.analyze(source, str(manifest["language"]))
        forbidden_splits = invariants.get("forbidden_splits", [])
        for protected_phrase in forbidden_splits:
            if protected_phrase in {"¿", "¡"}:
                continue
            start = source.index(protected_phrase)
            end = start + len(protected_phrase)
            assert [
                boundary
                for boundary in graph.boundaries
                if start < boundary.index < end
            ] == [], f"{manifest['case_id']} split {protected_phrase!r}"
            checked += 1

    assert checked >= 10
