from __future__ import annotations

import hashlib
import os
import posixpath
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from lxml import etree

from supeiyin.media.atomic import atomic_replace


@dataclass(frozen=True, slots=True)
class SnapshotResult:
    path: Path
    sha256: str
    character_count: int


def _without_missing_null_images(path: Path) -> BytesIO | None:
    """Repair only absent NULL image targets in an in-memory package copy.

    Some Word files retain image relationships pointing to ../NULL. python-docx
    traverses these before reading any paragraphs, even when the text is intact.
    Never discard relationships to text parts or change the source document.
    """
    replacements: dict[str, bytes] = {}
    with ZipFile(path) as source:
        names = set(source.namelist())
        for name in names:
            if not name.endswith(".rels"):
                continue
            root = etree.fromstring(
                source.read(name),
                parser=etree.XMLParser(resolve_entities=False, no_network=True),
            )
            base = posixpath.dirname(posixpath.dirname(name))
            changed = False
            for rel in list(root):
                if (
                    rel.get("Type") not in {RT.IMAGE, RT.THUMBNAIL}
                    or rel.get("TargetMode") == "External"
                ):
                    continue
                target = posixpath.normpath(posixpath.join(base, rel.get("Target", "")))
                member = target.lstrip("/")
                if posixpath.basename(member) == "NULL" and member not in names:
                    root.remove(rel)
                    changed = True
            if changed:
                replacements[name] = etree.tostring(root, xml_declaration=True, encoding="UTF-8")
        if not replacements:
            return None
        stream = BytesIO()
        with ZipFile(stream, "w", ZIP_DEFLATED) as output:
            for entry in source.infolist():
                data = replacements.get(entry.filename)
                output.writestr(entry, data if data is not None else source.read(entry.filename))
    stream.seek(0)
    return stream


def read_document(path: Path) -> str:
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".txt":
        text = path.read_text(encoding="utf-8-sig")
    elif suffix == ".docx":
        try:
            document = Document(path)
        except KeyError:
            repaired = _without_missing_null_images(path)
            if repaired is None:
                raise
            # Still use the same paragraph parser. Other package damage must fail,
            # rather than falling back to extraction that might omit source text.
            document = Document(repaired)
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    else:
        raise ValueError(f"unsupported document type: {suffix}")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def snapshot_document(source_path: Path, destination_path: Path) -> SnapshotResult:
    text = read_document(source_path)
    destination_path = Path(destination_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = destination_path.with_suffix(f"{destination_path.suffix}.part")
    encoded = text.encode("utf-8")
    try:
        with part_path.open("wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(part_path, destination_path)
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise
    return SnapshotResult(
        path=destination_path,
        sha256=hashlib.sha256(encoded).hexdigest(),
        character_count=len(text),
    )
