from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from supeiyin.text.language_service import BoundaryGraph


class SplitProfile(StrEnum):
    ZH_BATCH = "zh_batch"
    ZH_REST = "zh_rest"
    EN_REST = "en_rest"
    EN_DRAGON_HD_REST = "en_dragon_hd_rest"
    EN_MAI_REST = "en_mai_rest"
    EN_BATCH = "en_batch"
    EN_MAI_BATCH = "en_mai_batch"
    JA_KO_REST = "ja_ko_rest"
    JA_KO_BATCH = "ja_ko_batch"


@dataclass(frozen=True, slots=True)
class SplitLimits:
    target_chars: int
    max_chars: int
    min_ratio: float = 0.65


@dataclass(frozen=True, slots=True)
class TextChunk:
    sequence: int
    text: str
    text_sha256: str


_LIMITS = {
    SplitProfile.ZH_BATCH: SplitLimits(9_500, 10_000),
    SplitProfile.ZH_REST: SplitLimits(2_500, 2_800),
    SplitProfile.EN_REST: SplitLimits(4_200, 4_500),
    SplitProfile.EN_DRAGON_HD_REST: SplitLimits(2_600, 2_800),
    SplitProfile.EN_MAI_REST: SplitLimits(2_800, 3_200),
    SplitProfile.EN_BATCH: SplitLimits(8_000, 10_000),
    SplitProfile.EN_MAI_BATCH: SplitLimits(6_500, 8_000),
    SplitProfile.JA_KO_REST: SplitLimits(2_800, 3_200),
    SplitProfile.JA_KO_BATCH: SplitLimits(9_000, 10_000),
}
_ABBREVIATIONS = (
    "mr.",
    "mrs.",
    "ms.",
    "dr.",
    "prof.",
    "sen.",
    "st.",
    "jr.",
    "sr.",
)


def _boundary_weight(text: str, start: int, position: int) -> int:
    previous = text[position - 1]
    if position < len(text) and unicodedata.combining(text[position]):
        return 0
    if previous == "\n":
        return 6
    if previous in "。！？!?":
        return 5
    if previous == ".":
        tail = text[max(start, position - 16) : position].lower().rstrip()
        if tail.endswith(_ABBREVIATIONS):
            return 0
        return 5
    if previous in "；;：:":
        return 4
    if previous in "，,、":
        return 3
    if previous.isspace():
        return 2
    return 0


def _choose_cut(
    text: str,
    start: int,
    limits: SplitLimits,
    boundary_graph: BoundaryGraph | None = None,
) -> int:
    target = min(start + limits.target_chars, len(text))
    hard_end = min(start + limits.max_chars, len(text))
    min_end = min(start + max(1, int(limits.target_chars * limits.min_ratio)), hard_end)
    best_position = hard_end
    best_score = -1
    for position in range(min_end, hard_end + 1):
        if boundary_graph is not None and not boundary_graph.contains_legal_break(position):
            continue
        weight = _boundary_weight(text, start, position)
        if not weight:
            continue
        score = weight * limits.max_chars - abs(position - target)
        if score > best_score:
            best_score = score
            best_position = position
    if boundary_graph is not None and best_score < 0:
        # A single URL, name, number, eojeol, or other protected token may be
        # longer than the nominal chunk budget. Preserve the token and move to
        # the first legal boundary after the budget instead of cutting it.
        next_boundaries = sorted(
            boundary
            for boundary in boundary_graph.legal_indices
            if boundary > hard_end and boundary <= len(text)
        )
        if next_boundaries:
            return next_boundaries[0]
    return best_position


def split_text(
    text: str,
    profile: SplitProfile,
    *,
    boundary_graph: BoundaryGraph | None = None,
) -> list[TextChunk]:
    if not text:
        return []
    limits = _LIMITS[profile]
    chunks: list[TextChunk] = []
    start = 0
    while start < len(text):
        if len(text) - start <= limits.max_chars:
            end = len(text)
        else:
            end = _choose_cut(text, start, limits, boundary_graph)
        chunk_text = text[start:end]
        chunks.append(
            TextChunk(
                sequence=len(chunks) + 1,
                text=chunk_text,
                text_sha256=hashlib.sha256(chunk_text.encode("utf-8")).hexdigest(),
            )
        )
        start = end
    return chunks
