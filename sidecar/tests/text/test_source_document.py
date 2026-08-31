from supeiyin.text.source_document import (
    SourceDocument,
    normalize_line_endings_with_spans,
)


def test_source_document_separates_speech_subtitle_and_alignment_text() -> None:
    raw = "The family council forced Dante to kneel.\nMr. Cross refused."
    speech = "The family council forced Dante to kneel. Mr. Cross refused."

    document = SourceDocument.from_text(
        raw,
        language="en-US",
        speech_text=speech,
    )

    assert document.raw_text == raw
    assert document.speech_text == speech
    assert document.subtitle_text == raw
    assert document.alignment_text == raw
    assert document.speech_sha256 != document.subtitle_sha256


def test_source_document_preserves_korean_spaces_for_subtitle_text() -> None:
    raw = "박씨 집안의 시아버지는 여러 해 동안 시어머니를 때리고 욕했다."

    document = SourceDocument.from_text(raw, language="ko-KR")

    assert document.subtitle_text == raw
    assert " " in document.subtitle_text
    assert document.alignment_text == raw


def test_normalized_spans_map_windows_newlines_back_to_raw_offsets() -> None:
    text = "第一段\r\nSecond line\rThird"

    normalized, spans = normalize_line_endings_with_spans(text)

    assert normalized == "第一段\nSecond line\nThird"
    first_newline = normalized.index("\n")
    second_newline = normalized.rindex("\n")
    assert spans[first_newline].raw_start == text.index("\r\n")
    assert spans[first_newline].raw_end == text.index("\r\n") + 2
    assert spans[second_newline].raw_start == text.rindex("\r")
    assert spans[second_newline].raw_end == text.rindex("\r") + 1


def test_raw_span_for_canonical_span_handles_crlf_compaction() -> None:
    raw = "A\r\nB"
    document = SourceDocument.from_text(raw, language="en-US")

    assert document.canonical_text == "A\nB"
    assert document.raw_span_for_canonical_span(1, 2) == (1, 3)
