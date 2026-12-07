from __future__ import annotations

import re
from dataclasses import dataclass, field

from supeiyin.subtitles.language_units import LanguageUnit, analyze_language_units
from supeiyin.subtitles.profiles import LanguageProfile, language_root, profile_for

_SENTENCE_PUNCTUATION = frozenset("。！？!?")
_CLAUSE_PUNCTUATION = frozenset("；;：:")
_COMMA_PUNCTUATION = frozenset("，,、")
_EN_ABBREVIATIONS = (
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
_EN_TITLE_PATTERN = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sen|St|Jr|Sr)\.\s+\S+",
    re.IGNORECASE,
)
_ES_TITLE_PATTERN = re.compile(
    r"\b(?:Sr|Sra|Srta|Dr|Dra|Ud|Uds)\.\s+\S+",
    re.IGNORECASE,
)
_DE_TITLE_PATTERN = re.compile(
    r"\b(?:Dr|Prof)\.\s+\S+",
    re.IGNORECASE,
)
_DE_ABBREVIATION_PATTERN = re.compile(
    r"\b(?:z\.\s*B\.|d\.\s*h\.|u\.\s*a\.|bzw\.|ca\.|etc\.|Nr\.)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class BoundaryPoint:
    index: int
    strength: int
    reason: str


@dataclass(frozen=True, slots=True)
class ProtectedSpan:
    start: int
    end: int
    reason: str


@dataclass(frozen=True, slots=True)
class BoundaryGraph:
    language: str
    profile: LanguageProfile
    text_length: int
    units: tuple[LanguageUnit, ...]
    boundaries: tuple[BoundaryPoint, ...]
    protected_spans: tuple[ProtectedSpan, ...] = ()
    _legal_indices: frozenset[int] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "_legal_indices",
            frozenset(boundary.index for boundary in self.boundaries),
        )

    @property
    def legal_indices(self) -> frozenset[int]:
        return self._legal_indices

    def contains_legal_break(self, index: int) -> bool:
        return index in self._legal_indices


class LanguageService:
    def analyze(self, text: str, language: str) -> BoundaryGraph:
        root = language_root(language)
        units = (
            tuple(_analyze_korean_units(text))
            if root == "ko"
            else tuple(analyze_language_units(text, language))
        )
        unit_boundaries: list[BoundaryPoint] = []
        for unit in units:
            if unit.paragraph_before and unit.source_start > 0:
                unit_boundaries.append(
                    BoundaryPoint(index=unit.source_start, strength=90, reason="paragraph")
                )
            unit_boundaries.append(_boundary_after_unit(text, unit))
        boundaries = _merge_boundaries(unit_boundaries + _punctuation_boundaries(text))
        protected_spans = _protected_spans(text, root)
        boundaries = _remove_boundaries_inside_spans(
            boundaries,
            protected_spans,
        )
        return BoundaryGraph(
            language=language,
            profile=profile_for(language),
            text_length=len(text),
            units=units,
            boundaries=tuple(boundaries),
            protected_spans=tuple(protected_spans),
        )


def _boundary_after_unit(text: str, unit: LanguageUnit) -> BoundaryPoint:
    index = unit.source_end
    if index >= len(text):
        return BoundaryPoint(index=index, strength=100, reason="end")
    previous = text[index - 1] if index > 0 else ""
    if previous in _SENTENCE_PUNCTUATION:
        return BoundaryPoint(index=index, strength=80, reason="sentence")
    if previous in _CLAUSE_PUNCTUATION:
        return BoundaryPoint(index=index, strength=70, reason="clause")
    if previous in _COMMA_PUNCTUATION:
        return BoundaryPoint(index=index, strength=60, reason="comma")
    if previous.isspace():
        return BoundaryPoint(index=index, strength=50, reason="space")
    return BoundaryPoint(index=index, strength=40, reason=f"unit:{unit.kind}")


def _analyze_korean_units(text: str) -> list[LanguageUnit]:
    units: list[LanguageUnit] = []
    index = 0
    pending_paragraph = False
    while index < len(text):
        if text[index].isspace():
            start = index
            while index < len(text) and text[index].isspace():
                index += 1
            pending_paragraph = pending_paragraph or "\n\n" in text[start:index]
            if units:
                last = units[-1]
                units[-1] = LanguageUnit(
                    text=text[last.source_start:index],
                    source_start=last.source_start,
                    source_end=index,
                    kind=last.kind,
                    paragraph_before=last.paragraph_before,
                )
            continue
        start = index
        if _is_korean_punctuation(text[index]):
            index += 1
            kind = "punctuation"
        else:
            while index < len(text) and not text[index].isspace() and not _is_korean_punctuation(
                text[index]
            ):
                index += 1
            kind = "eojeol"
        units.append(
            LanguageUnit(
                text=text[start:index],
                source_start=start,
                source_end=index,
                kind=kind,
                paragraph_before=pending_paragraph,
            )
        )
        pending_paragraph = False
    return units


def _is_korean_punctuation(character: str) -> bool:
    return character in "。！？!?；;：:，,、.()[]{}「」『』“”\"'"


def _punctuation_boundaries(text: str) -> list[BoundaryPoint]:
    boundaries: list[BoundaryPoint] = []
    for index, character in enumerate(text):
        boundary_index = index + 1
        if character == ".":
            tail = text[max(0, boundary_index - 16) : boundary_index].lower().rstrip()
            if tail.endswith(_EN_ABBREVIATIONS):
                continue
            boundaries.append(BoundaryPoint(boundary_index, 80, "sentence"))
        elif character in _SENTENCE_PUNCTUATION:
            boundaries.append(BoundaryPoint(boundary_index, 80, "sentence"))
        elif character in _CLAUSE_PUNCTUATION:
            boundaries.append(BoundaryPoint(boundary_index, 70, "clause"))
        elif character in _COMMA_PUNCTUATION:
            boundaries.append(BoundaryPoint(boundary_index, 60, "comma"))
    return boundaries


def _protected_spans(text: str, root: str) -> list[ProtectedSpan]:
    patterns: tuple[re.Pattern[str], ...]
    if root == "en":
        patterns = (_EN_TITLE_PATTERN,)
    elif root == "es":
        patterns = (_ES_TITLE_PATTERN,)
    elif root == "de":
        patterns = (_DE_TITLE_PATTERN, _DE_ABBREVIATION_PATTERN)
    else:
        patterns = ()
    return [
        ProtectedSpan(
            match.start(),
            match.end(),
            "title_name" if pattern is not _DE_ABBREVIATION_PATTERN else "abbreviation",
        )
        for pattern in patterns
        for match in pattern.finditer(text)
    ]


def _remove_boundaries_inside_spans(
    boundaries: list[BoundaryPoint],
    spans: list[ProtectedSpan],
) -> list[BoundaryPoint]:
    if not spans:
        return boundaries
    return [
        boundary
        for boundary in boundaries
        if not any(span.start < boundary.index < span.end for span in spans)
    ]


def _merge_boundaries(boundaries: list[BoundaryPoint]) -> list[BoundaryPoint]:
    by_index: dict[int, BoundaryPoint] = {}
    for boundary in boundaries:
        current = by_index.get(boundary.index)
        if current is None or boundary.strength > current.strength:
            by_index[boundary.index] = boundary
    return [by_index[index] for index in sorted(by_index)]


default_language_service = LanguageService()
