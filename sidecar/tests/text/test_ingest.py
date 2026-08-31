import hashlib
from pathlib import Path

from docx import Document

from supeiyin.text.ingest import read_document, snapshot_document


def test_txt_supports_utf8_bom_and_preserves_newlines(tmp_path: Path) -> None:
    source = tmp_path / "中文原稿.txt"
    source.write_text("第一段\r\n第二段", encoding="utf-8-sig", newline="")

    text = read_document(source)

    assert text == "第一段\n第二段"


def test_docx_extracts_nonempty_paragraphs_in_order(tmp_path: Path) -> None:
    source = tmp_path / "story.docx"
    document = Document()
    document.add_paragraph("First paragraph.")
    document.add_paragraph("")
    document.add_paragraph("Second paragraph.")
    document.save(source)

    assert read_document(source) == "First paragraph.\n\nSecond paragraph."


def test_snapshot_is_atomic_and_returns_sha256(tmp_path: Path) -> None:
    source = tmp_path / "story.txt"
    source.write_text("Stable content", encoding="utf-8")
    destination = tmp_path / "job" / "input.txt"

    result = snapshot_document(source, destination)

    assert destination.read_text(encoding="utf-8") == "Stable content"
    assert result.sha256 == hashlib.sha256(b"Stable content").hexdigest()
    assert result.character_count == len("Stable content")
    assert not (destination.parent / "input.txt.part").exists()
