from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from docx import Document

from supeiyin.media.atomic import atomic_replace


@dataclass(frozen=True, slots=True)
class SnapshotResult:
    path: Path
    sha256: str
    character_count: int


def read_document(path: Path) -> str:
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".txt":
        text = path.read_text(encoding="utf-8-sig")
    elif suffix == ".docx":
        document = Document(path)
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
