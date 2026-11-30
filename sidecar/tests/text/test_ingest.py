import hashlib
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from lxml import etree

from supeiyin.text.ingest import read_document, snapshot_document


def _docx_with_relationship(
    tmp_path, target, kind="image", *, root=False, part=False, missing_header=False,
):
    stream = BytesIO()
    document = Document()
    for text in ("初恋一句怕打雷。", "", "English / Español / 日本語 / 한국어\t原文\n换行"):
        document.add_paragraph(text)
    document.save(stream)
    expected = "\n".join(p.text for p in document.paragraphs)
    path = tmp_path / "source.docx"
    rels_name = "_rels/.rels" if root else "word/_rels/document.xml.rels"
    with ZipFile(stream) as source, ZipFile(path, "w", ZIP_DEFLATED) as output:
        for entry in source.infolist():
            data = source.read(entry.filename)
            if entry.filename == rels_name:
                rels = etree.fromstring(data)
                etree.SubElement(
                    rels,
                    "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship",
                    Id="rIdBroken",
                    Type=RT.THUMBNAIL if kind == "thumbnail" else (
                        f"http://schemas.openxmlformats.org/officeDocument/2006/relationships/{kind}"
                    ),
                    Target=target,
                )
                if missing_header:
                    etree.SubElement(
                        rels,
                        "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship",
                        Id="rIdMissingHeader", Type=RT.HEADER, Target="missing-header.xml",
                    )
                data = etree.tostring(rels)
            elif entry.filename == "[Content_Types].xml" and part:
                types = etree.fromstring(data)
                etree.SubElement(
                    types,
                    "{http://schemas.openxmlformats.org/package/2006/content-types}Override",
                    PartName="/NULL", ContentType="image/png",
                )
                data = etree.tostring(types)
            output.writestr(entry, data)
        if part:
            output.writestr("NULL", b"opaque image data")
    return path, expected


@pytest.mark.parametrize("target,kind,root", [
    ("../NULL", "image", False),
    ("NULL", "image", False),
    ("NULL", "thumbnail", True),
])
def test_docx_missing_null_image_preserves_text_and_original(tmp_path, target, kind, root):
    source, expected = _docx_with_relationship(tmp_path, target, kind, root=root)
    original = source.read_bytes()
    assert read_document(source) == expected
    snapshot = snapshot_document(source, tmp_path / "job" / "input.txt")
    assert snapshot.path.read_text(encoding="utf-8") == expected
    assert snapshot.character_count == len(expected)
    assert snapshot.sha256 == hashlib.sha256(expected.encode("utf-8")).hexdigest()
    assert source.read_bytes() == original


@pytest.mark.parametrize("target,kind", [
    ("../NULL", "header"),
    ("../NULL", "officeDocument"),
    ("media/missing.png", "image"),
])
def test_docx_does_not_hide_other_missing_parts(tmp_path, target, kind):
    source, _ = _docx_with_relationship(tmp_path, target, kind)
    with pytest.raises(KeyError, match="There is no item named"):
        read_document(source)


def test_docx_existing_null_image_remains_readable(tmp_path):
    source, expected = _docx_with_relationship(tmp_path, "../NULL", part=True)
    original = source.read_bytes()
    assert read_document(source) == expected
    assert source.read_bytes() == original


def test_docx_null_image_recovery_still_rejects_missing_text_part(tmp_path):
    source, _ = _docx_with_relationship(tmp_path, "../NULL", missing_header=True)
    destination = tmp_path / "job" / "input.txt"
    with pytest.raises(KeyError, match="missing-header.xml"):
        snapshot_document(source, destination)
    assert not destination.exists()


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
