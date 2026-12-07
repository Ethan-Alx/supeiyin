from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from supeiyin.text.ingest import read_document
from supeiyin.usage.billing import estimate_billable_characters


def read_saved_subtitle_source(
    snapshot_path: Path | None, subtitle_source_path: Path | None,
) -> str | None:
    """Resolve the text whose offsets subtitle mapping and repair windows use.

    A saved SourceDocument owns the subtitle representation independently of
    speech/alignment text. Legacy snapshots precede mutable external files.
    None means the caller must use its existing legacy fallback.
    """
    if snapshot_path:
        document_path = Path(snapshot_path).with_name("source-document.json")
        if document_path.is_file():
            try:
                payload = json.loads(document_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise ValueError("source document snapshot cannot be read") from error
            if not isinstance(payload, dict) or not isinstance(payload.get("subtitle_text"), str):
                raise ValueError("source document snapshot has no valid subtitle text")
            for representation in ("raw", "speech", "subtitle", "alignment"):
                expected = payload.get(f"{representation}_sha256")
                if expected is None:
                    continue  # Older snapshots did not record every representation hash.
                text = payload.get(f"{representation}_text")
                if not isinstance(text, str) or hashlib.sha256(
                    text.encode("utf-8")
                ).hexdigest() != expected:
                    raise ValueError(
                        f"source document snapshot {representation} identity mismatch"
                    )
            return payload["subtitle_text"]
    for path in (snapshot_path, subtitle_source_path):
        if path and Path(path).is_file():
            return read_document(Path(path))
    return None


@dataclass(frozen=True, slots=True)
class SpanMapEntry:
    normalized_start: int
    normalized_end: int
    raw_start: int
    raw_end: int


@dataclass(frozen=True, slots=True)
class SourceDocument:
    id: str
    language: str
    raw_text: str
    speech_text: str
    subtitle_text: str
    alignment_text: str
    canonical_text: str
    raw_sha256: str
    canonical_sha256: str
    speech_sha256: str
    subtitle_sha256: str
    alignment_sha256: str
    text_characters: int
    azure_billable_chars: int
    span_map: tuple[SpanMapEntry, ...]

    @classmethod
    def from_text(
        cls,
        raw_text: str,
        *,
        language: str,
        speech_text: str | None = None,
        subtitle_text: str | None = None,
        alignment_text: str | None = None,
        document_id: str | None = None,
    ) -> SourceDocument:
        canonical_text, span_map = normalize_line_endings_with_spans(raw_text)
        subtitle_text = raw_text if subtitle_text is None else subtitle_text
        alignment_text = subtitle_text if alignment_text is None else alignment_text
        speech_text = raw_text if speech_text is None else speech_text
        return cls(
            id=document_id or f"source_{uuid4().hex}",
            language=language,
            raw_text=raw_text,
            speech_text=speech_text,
            subtitle_text=subtitle_text,
            alignment_text=alignment_text,
            canonical_text=canonical_text,
            raw_sha256=_sha256_text(raw_text),
            canonical_sha256=_sha256_text(canonical_text),
            speech_sha256=_sha256_text(speech_text),
            subtitle_sha256=_sha256_text(subtitle_text),
            alignment_sha256=_sha256_text(alignment_text),
            text_characters=len(raw_text),
            azure_billable_chars=estimate_billable_characters(raw_text),
            span_map=tuple(span_map),
        )

    def raw_span_for_canonical_span(self, start: int, end: int) -> tuple[int, int]:
        if start < 0 or end < start or end > len(self.canonical_text):
            raise ValueError("canonical span is outside the source document")
        if start == end:
            if not self.span_map:
                return (0, 0)
            if start >= len(self.span_map):
                return (len(self.raw_text), len(self.raw_text))
            raw_pos = self.span_map[start].raw_start
            return (raw_pos, raw_pos)
        if end <= len(self.span_map):
            return (self.span_map[start].raw_start, self.span_map[end - 1].raw_end)
        entries = [
            item
            for item in self.span_map
            if item.normalized_end > start and item.normalized_start < end
        ]
        if not entries:
            return (start, end)
        return (entries[0].raw_start, entries[-1].raw_end)


def normalize_line_endings_with_spans(text: str) -> tuple[str, list[SpanMapEntry]]:
    normalized: list[str] = []
    spans: list[SpanMapEntry] = []
    index = 0
    normalized_index = 0
    while index < len(text):
        char = text[index]
        if char == "\r":
            raw_end = index + 1
            if raw_end < len(text) and text[raw_end] == "\n":
                raw_end += 1
            normalized.append("\n")
            spans.append(
                SpanMapEntry(
                    normalized_start=normalized_index,
                    normalized_end=normalized_index + 1,
                    raw_start=index,
                    raw_end=raw_end,
                )
            )
            normalized_index += 1
            index = raw_end
            continue
        normalized.append(char)
        spans.append(
            SpanMapEntry(
                normalized_start=normalized_index,
                normalized_end=normalized_index + 1,
                raw_start=index,
                raw_end=index + 1,
            )
        )
        normalized_index += 1
        index += 1
    return "".join(normalized), spans


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
