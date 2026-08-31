from __future__ import annotations

import bisect
import difflib
import os
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

from supeiyin.media.atomic import atomic_replace
from supeiyin.subtitles.canonical import (
    build_coverage_diff,
    canonicalize_srt_readback,
    canonicalize_subtitle_text,
    canonicalize_timing_text,
)
from supeiyin.subtitles.display_width import (
    grapheme_spans,
    visual_half_units,
    visual_width,
)
from supeiyin.subtitles.language_units import LanguageUnit
from supeiyin.subtitles.layout_profiles import (
    DEFAULT_DISPLAY_PROFILE,
    SubtitleDisplayProfile,
    display_profile_for,
)
from supeiyin.subtitles.profiles import (
    DEFAULT_PROFILE,
    PROFILES,
    LanguageProfile,
    language_root,
)
from supeiyin.subtitles.quality import score_cue_quality


class TimingMappingError(ValueError):
    """Raised when timing text cannot be mapped safely to the original script."""

    def __init__(
        self,
        message: str,
        *,
        diagnostics: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics or {"failure_kind": "mapping_unusable"}


class SubtitlePublicationError(ValueError):
    """Raised when an SRT cannot pass atomic write/readback publication gates."""

    def __init__(self, message: str, *, diagnostics: dict[str, object]) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics


@dataclass(frozen=True, slots=True)
class RawTiming:
    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class SourceAtom:
    text: str
    source_start: int
    source_end: int
    paragraph_before: bool = False


@dataclass(frozen=True, slots=True)
class TimedAtom:
    atom: SourceAtom
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class TimingMapping:
    timed_atoms: tuple[TimedAtom, ...]
    confidence: float
    longest_unmatched_run: int


@dataclass(frozen=True, slots=True)
class SubtitleCue:
    sequence: int
    text: str
    source_start: int
    source_end: int
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class TimingSourceSpan:
    text: str
    source_start: int
    source_end: int
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class SubtitleQuality:
    mapping_confidence: float
    source_coverage: float
    cue_count: int
    word_split_count: int
    overlap_count: int
    flash_count: int
    max_chars: int
    min_duration_ms: int
    max_duration_ms: int
    large_gap_count: int
    max_gap_ms: int
    large_gap_examples: tuple[dict[str, object], ...]
    max_cps: float
    warnings: tuple[str, ...]
    quality_level: str
    hard_issue_count: int
    hard_issues: tuple[dict[str, object], ...]
    quality_issues: tuple[dict[str, object], ...]
    layout_quality: dict[str, object] = field(default_factory=dict)
    language_unit_break_count: int = 0
    line_width_violation_count: int = 0
    flicker_cue_count: int = 0
    short_cue_ratio: float = 0.0
    cue_density_per_minute: float = 0.0

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SubtitleDocument:
    source_text: str
    language: str
    audio_duration_ms: int
    cues: tuple[SubtitleCue, ...]
    quality: SubtitleQuality
    timing_source_spans: tuple[TimingSourceSpan, ...] = ()


CueProfile = LanguageProfile
_PROFILES = PROFILES
_DEFAULT_PROFILE = DEFAULT_PROFILE
_EN_ABBREVIATIONS = {
    "mr.",
    "mrs.",
    "ms.",
    "dr.",
    "prof.",
    "sen.",
    "st.",
    "jr.",
    "sr.",
}
_ES_ABBREVIATIONS = {
    "sr.",
    "sra.",
    "srta.",
    "dr.",
    "dra.",
    "ud.",
    "uds.",
}
_DE_ABBREVIATIONS = {
    "dr.",
    "prof.",
    "bzw.",
    "ca.",
    "etc.",
    "nr.",
    "z.",
    "b.",
    "d.",
    "h.",
    "u.",
    "a.",
}
_WEAK_ENDINGS = {
    "en": {
        "a",
        "an",
        "and",
        "as",
        "at",
        "but",
        "by",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "that",
        "the",
        "to",
        "with",
    },
    "es": {
        "a",
        "al",
        "con",
        "de",
        "del",
        "el",
        "en",
        "la",
        "las",
        "los",
        "o",
        "para",
        "por",
        "que",
        "un",
        "una",
        "y",
    },
    "de": {
        "aber",
        "als",
        "am",
        "an",
        "auf",
        "bei",
        "der",
        "die",
        "das",
        "ein",
        "eine",
        "für",
        "im",
        "in",
        "mit",
        "oder",
        "und",
        "von",
        "zu",
    },
}
_BAD_NEXT = {
    "en": {"and", "but", "of", "or", "than", "that", "to", "who", "which"},
    "es": {"de", "del", "la", "las", "los", "o", "para", "por", "que", "y"},
    "de": {"aber", "als", "der", "die", "das", "oder", "und", "von", "zu"},
}
_OPENING = frozenset('“‘「『«¿¡([{【［')
_CLOSING = frozenset('”’」』»?!.,;:，。！？；：、)]}】］')
_GERMAN_OPENING = frozenset("„‚«")
_GERMAN_CLOSING = frozenset("“‘»")
_JAPANESE_FORBIDDEN_START = frozenset(
    "、。，．？！ーっゃゅょぁぃぅぇぉァィゥェォッャュョ」』）］】"
)
_JAPANESE_FORBIDDEN_END = frozenset("「『（［【")
_MIN_CUE_MS = 500
_MAX_CUE_MS = 6_000
_LARGE_GAP_WARNING_MS = 2_500
_WHITESPACE_RE = re.compile(r"\s+", flags=re.UNICODE)


def _language_root(language: str) -> str:
    return language_root(language)


def _abbreviations_for(root: str) -> set[str]:
    if root == "es":
        return _ES_ABBREVIATIONS
    if root == "de":
        return _DE_ABBREVIATIONS
    return _EN_ABBREVIATIONS


def _opening_for(root: str) -> frozenset[str]:
    return _OPENING | _GERMAN_OPENING if root == "de" else _OPENING


def _closing_for(root: str) -> frozenset[str]:
    return _CLOSING | _GERMAN_CLOSING if root == "de" else _CLOSING


def normalize_output_text(text: str, language: str) -> str:
    return canonicalize_subtitle_text(text, language)


def _normalize_fragment(text: str, language: str) -> str:
    normalized = _WHITESPACE_RE.sub(" ", str(text or ""))
    if _language_root(language) in {"zh", "ja"}:
        return normalized.replace(" ", "")
    return normalized


def _canonical_characters(text: str) -> str:
    return canonicalize_timing_text(text)


def _is_variation_or_combining(character: str) -> bool:
    return bool(
        unicodedata.combining(character)
        or "VARIATION SELECTOR" in unicodedata.name(character, "")
    )


def _tokenize_spaced(text: str) -> list[SourceAtom]:
    matches = list(re.finditer(r"\S+", text, flags=re.UNICODE))
    if not matches:
        return []
    atoms: list[SourceAtom] = []
    cursor = 0
    for match in matches:
        end = match.end()
        fragment = text[cursor:end]
        atoms.append(
            SourceAtom(
                text=fragment,
                source_start=cursor,
                source_end=end,
                paragraph_before=bool(
                    re.search(
                        r"(?:\r?\n)\s*(?:\r?\n)",
                        fragment[: match.start() - cursor],
                    )
                ),
            )
        )
        cursor = end
    if cursor < len(text):
        last = atoms[-1]
        atoms[-1] = SourceAtom(
            text=text[last.source_start :],
            source_start=last.source_start,
            source_end=len(text),
            paragraph_before=last.paragraph_before,
        )
    return atoms


def _tokenize_compact(text: str, language: str) -> list[SourceAtom]:
    from supeiyin.text.language_service import default_language_service

    return [
        SourceAtom(
            text=unit.text,
            source_start=unit.source_start,
            source_end=unit.source_end,
            paragraph_before=unit.paragraph_before,
        )
        for unit in default_language_service.analyze(text, language).units
    ]


def _shared_language_units(text: str, language: str) -> tuple[LanguageUnit, ...]:
    """Return the same language units used by TTS chunk preparation."""
    from supeiyin.text.language_service import default_language_service

    return default_language_service.analyze(text, language).units


def source_atoms(text: str, language: str) -> list[SourceAtom]:
    # The same span-aware units now drive chunk boundaries, mapping, line
    # layout, and QA for every supported language. Provider words are still
    # matched by canonical text, so punctuation/whitespace granularity does
    # not require a second tokenizer with different source offsets.
    return _tokenize_compact(text, language)


def _canonical_with_owner(values: list[str]) -> tuple[str, list[int]]:
    characters: list[str] = []
    owners: list[int] = []
    for index, value in enumerate(values):
        canonical = _canonical_characters(value)
        characters.extend(canonical)
        owners.extend([index] * len(canonical))
    return "".join(characters), owners


def map_timings(
    atoms: list[SourceAtom],
    timings: list[RawTiming],
    *,
    audio_duration_ms: int,
    minimum_confidence: float,
    maximum_unmatched_run: int = 32,
) -> tuple[list[TimedAtom], float]:
    mapping = _map_timings(
        atoms,
        timings,
        audio_duration_ms=audio_duration_ms,
        minimum_confidence=minimum_confidence,
        maximum_unmatched_run=maximum_unmatched_run,
    )
    return list(mapping.timed_atoms), mapping.confidence


def _map_timings(
    atoms: list[SourceAtom],
    timings: list[RawTiming],
    *,
    audio_duration_ms: int,
    minimum_confidence: float,
    maximum_unmatched_run: int = 32,
) -> TimingMapping:
    source_canonical, source_owners = _canonical_with_owner([atom.text for atom in atoms])
    timing_canonical, timing_owners = _canonical_with_owner([timing.text for timing in timings])
    if not source_canonical or not timing_canonical:
        raise TimingMappingError(
            "timing mapping confidence 0.0000 below required threshold",
            diagnostics={
                "failure_kind": "empty_canonical_input",
                "mapping_confidence": 0.0,
                "source_canonical_characters": len(source_canonical),
                "timing_canonical_characters": len(timing_canonical),
                "requires_audio_verification": True,
            },
        )
    atom_anchor_indexes: list[set[int]] = [set() for _ in atoms]
    matched_pairs = _windowed_monotonic_matching_pairs(
        source_canonical,
        timing_canonical,
    )
    matched_source_positions: set[int] = set()
    for source_position, timing_position in matched_pairs:
        atom_anchor_indexes[source_owners[source_position]].add(
            timing_owners[timing_position]
        )
        matched_source_positions.add(source_position)
    confidence = len(matched_source_positions) / len(source_canonical)
    unmatched_positions = [
        position
        for position in range(len(source_canonical))
        if position not in matched_source_positions
    ]
    first_unmatched = unmatched_positions[0] if unmatched_positions else None
    if confidence < minimum_confidence:
        raise TimingMappingError(
            f"timing mapping confidence {confidence:.4f} below required "
            f"{minimum_confidence:.4f}; first unmatched canonical source offset "
            f"{first_unmatched if first_unmatched is not None else '-'}",
            diagnostics={
                "failure_kind": "low_mapping_confidence",
                "mapping_confidence": confidence,
                "minimum_confidence": minimum_confidence,
                "first_unmatched_canonical_offset": first_unmatched,
                "source_canonical_characters": len(source_canonical),
                "timing_canonical_characters": len(timing_canonical),
                "requires_audio_verification": True,
                "cause_candidates": [
                    "algorithmic_alignment_ambiguity",
                    "normalization_difference",
                    "source_audio_mismatch",
                ],
            },
        )
    longest_unmatched_run = 0
    longest_unmatched_start: int | None = None
    current_unmatched_run = 0
    current_unmatched_start: int | None = None
    for position in range(len(source_canonical)):
        if position in matched_source_positions:
            current_unmatched_run = 0
            current_unmatched_start = None
            continue
        if current_unmatched_run == 0:
            current_unmatched_start = position
        current_unmatched_run += 1
        if current_unmatched_run > longest_unmatched_run:
            longest_unmatched_run = current_unmatched_run
            longest_unmatched_start = current_unmatched_start
    if longest_unmatched_run > maximum_unmatched_run:
        run_start = longest_unmatched_start if longest_unmatched_start is not None else 0
        run_end = min(len(source_canonical), run_start + longest_unmatched_run)
        left_pair = next(
            (
                pair
                for pair in reversed(matched_pairs)
                if pair[0] < run_start
            ),
            None,
        )
        right_pair = next(
            (pair for pair in matched_pairs if pair[0] >= run_end),
            None,
        )
        first_atom = atoms[source_owners[run_start]]
        last_atom = atoms[source_owners[max(run_start, run_end - 1)]]
        repair_window = {
            "sequence": 1,
            "source_start": first_atom.source_start,
            "source_end": last_atom.source_end,
            "left_anchor_end_ms": (
                timings[timing_owners[left_pair[1]]].end_ms if left_pair else 0
            ),
            "right_anchor_start_ms": (
                timings[timing_owners[right_pair[1]]].start_ms
                if right_pair
                else audio_duration_ms
            ),
        }
        raise TimingMappingError(
            "timing mapping contains a continuous unmatched source run "
            f"of {longest_unmatched_run} characters (maximum {maximum_unmatched_run}); "
            f"first unmatched canonical source offset "
            f"{first_unmatched if first_unmatched is not None else '-'}",
            diagnostics={
                "failure_kind": "continuous_unmatched_run",
                "mapping_confidence": confidence,
                "first_unmatched_canonical_offset": first_unmatched,
                "longest_unmatched_run": longest_unmatched_run,
                "maximum_unmatched_run": maximum_unmatched_run,
                "source_canonical_characters": len(source_canonical),
                "timing_canonical_characters": len(timing_canonical),
                "requires_audio_verification": True,
                "repair_window": repair_window,
                "cause_candidates": [
                    "localized_timing_gap_or_normalization",
                    "source_audio_mismatch",
                ],
            },
        )

    starts: list[int | None] = []
    ends: list[int | None] = []
    for indexes in atom_anchor_indexes:
        if indexes:
            starts.append(min(timings[index].start_ms for index in indexes))
            ends.append(max(timings[index].end_ms for index in indexes))
        else:
            starts.append(None)
            ends.append(None)

    timed_indexes = [index for index, start in enumerate(starts) if start is not None]
    if not timed_indexes:
        raise TimingMappingError(
            "timing mapping confidence is unusable: no timed source atoms",
            diagnostics={
                "failure_kind": "no_timed_source_atoms",
                "mapping_confidence": confidence,
                "requires_audio_verification": True,
            },
        )
    for index in range(len(atoms)):
        if starts[index] is not None:
            continue
        left = next((item for item in range(index - 1, -1, -1) if ends[item] is not None), None)
        right = next(
            (item for item in range(index + 1, len(atoms)) if starts[item] is not None),
            None,
        )
        left_time = int(ends[left]) if left is not None else 0
        right_time = int(starts[right]) if right is not None else audio_duration_ms
        left_position = atoms[left].source_end if left is not None else 0
        right_position = (
            atoms[right].source_start if right is not None else atoms[-1].source_end
        )
        span = max(1, right_position - left_position)
        start_ratio = max(0, atoms[index].source_start - left_position) / span
        end_ratio = max(0, atoms[index].source_end - left_position) / span
        starts[index] = left_time + round((right_time - left_time) * start_ratio)
        ends[index] = left_time + round((right_time - left_time) * end_ratio)

    result: list[TimedAtom] = []
    previous_start = 0
    for atom, start_value, end_value in zip(atoms, starts, ends, strict=True):
        start_ms = min(audio_duration_ms, max(previous_start, int(start_value or 0)))
        end_ms = min(audio_duration_ms, max(start_ms + 1, int(end_value or start_ms + 1)))
        result.append(TimedAtom(atom, start_ms, end_ms))
        previous_start = start_ms
    return TimingMapping(
        timed_atoms=tuple(result),
        confidence=confidence,
        longest_unmatched_run=longest_unmatched_run,
    )


def _windowed_monotonic_matching_pairs(
    source: str,
    timing: str,
) -> list[tuple[int, int]]:
    """Map canonical text through unique monotonic anchors and bounded gaps.

    Whole-document ``SequenceMatcher`` can attach a repeated paragraph to the
    wrong occurrence and has poor worst-case behavior on long scripts.  This
    routine first finds context-unique anchors, chooses their longest
    time-monotonic chain, and only runs character matching inside the bounded
    gaps between anchors.
    """
    if source == timing:
        return [(index, index) for index in range(len(source))]
    if not source or not timing:
        return []

    anchor_size = min(16, max(6, min(len(source), len(timing)) // 200))
    source_grams = _unique_gram_positions(source, anchor_size)
    timing_grams = _unique_gram_positions(timing, anchor_size)
    candidates = sorted(
        (source_position, timing_grams[gram])
        for gram, source_position in source_grams.items()
        if gram in timing_grams
    )
    chain = _longest_increasing_anchor_chain(candidates)
    spaced: list[tuple[int, int]] = []
    for source_position, timing_position in chain:
        if spaced and (
            source_position < spaced[-1][0] + anchor_size
            or timing_position < spaced[-1][1] + anchor_size
        ):
            continue
        spaced.append((source_position, timing_position))

    pairs: set[tuple[int, int]] = set()
    source_cursor = 0
    timing_cursor = 0
    for source_anchor, timing_anchor in spaced:
        pairs.update(
            _bounded_gap_matches(
                source,
                timing,
                source_cursor,
                source_anchor,
                timing_cursor,
                timing_anchor,
            )
        )
        for offset in range(anchor_size):
            pairs.add((source_anchor + offset, timing_anchor + offset))
        source_cursor = source_anchor + anchor_size
        timing_cursor = timing_anchor + anchor_size
    pairs.update(
        _bounded_gap_matches(
            source,
            timing,
            source_cursor,
            len(source),
            timing_cursor,
            len(timing),
        )
    )
    return sorted(pairs)


def _unique_gram_positions(text: str, size: int) -> dict[str, int]:
    positions: dict[str, int] = {}
    duplicates: set[str] = set()
    for index in range(max(0, len(text) - size + 1)):
        gram = text[index : index + size]
        if gram in positions:
            duplicates.add(gram)
        else:
            positions[gram] = index
    for gram in duplicates:
        positions.pop(gram, None)
    return positions


def _longest_increasing_anchor_chain(
    candidates: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    if not candidates:
        return []
    tails: list[int] = []
    tail_indexes: list[int] = []
    previous = [-1] * len(candidates)
    for index, (_source_position, timing_position) in enumerate(candidates):
        slot = bisect.bisect_left(tails, timing_position)
        if slot == len(tails):
            tails.append(timing_position)
            tail_indexes.append(index)
        else:
            tails[slot] = timing_position
            tail_indexes[slot] = index
        if slot:
            previous[index] = tail_indexes[slot - 1]
    cursor = tail_indexes[-1]
    chain: list[tuple[int, int]] = []
    while cursor >= 0:
        chain.append(candidates[cursor])
        cursor = previous[cursor]
    chain.reverse()
    return chain


def _bounded_gap_matches(
    source: str,
    timing: str,
    source_start: int,
    source_end: int,
    timing_start: int,
    timing_end: int,
) -> set[tuple[int, int]]:
    source_length = max(0, source_end - source_start)
    timing_length = max(0, timing_end - timing_start)
    if not source_length or not timing_length:
        return set()
    maximum_window = 4096
    if max(source_length, timing_length) > maximum_window:
        # Long anchorless gaps are divided by monotonic position. This bounds
        # memory/time while preserving the direction of the audio timeline.
        windows = max(1, (max(source_length, timing_length) + maximum_window - 1) // maximum_window)
        result: set[tuple[int, int]] = set()
        for window in range(windows):
            local_source_start = source_start + round(source_length * window / windows)
            local_source_end = source_start + round(source_length * (window + 1) / windows)
            local_timing_start = timing_start + round(timing_length * window / windows)
            local_timing_end = timing_start + round(timing_length * (window + 1) / windows)
            result.update(
                _bounded_gap_matches(
                    source,
                    timing,
                    local_source_start,
                    local_source_end,
                    local_timing_start,
                    local_timing_end,
                )
            )
        return result
    matcher = difflib.SequenceMatcher(
        None,
        source[source_start:source_end],
        timing[timing_start:timing_end],
        autojunk=False,
    )
    result: set[tuple[int, int]] = set()
    for block in matcher.get_matching_blocks():
        for offset in range(block.size):
            result.add(
                (
                    source_start + block.a + offset,
                    timing_start + block.b + offset,
                )
            )
    return result


def _display_text(text: str, language: str) -> str:
    value = str(text or "")
    if "\n" in value or "\r" in value:
        lines = [
            _normalize_fragment(line, language).strip()
            for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            if _normalize_fragment(line, language).strip()
        ]
        return "\n".join(lines)
    return _normalize_fragment(value, language).strip()


def _display_width(text: str, language: str) -> float:
    return visual_width(_display_text(text, language), language)


def _split_overlong_cjk_atoms(
    atoms: list[TimedAtom],
    *,
    source_text: str,
    language: str,
    display_profile: SubtitleDisplayProfile,
) -> list[TimedAtom]:
    root = _language_root(language)
    if root not in {"ja", "ko"}:
        return atoms
    line_limit = display_profile.line_width(language)
    half_unit_limit = line_limit * 2
    split_atoms: list[TimedAtom] = []
    for timed in atoms:
        fragment = source_text[timed.atom.source_start : timed.atom.source_end]
        if visual_half_units(_display_text(fragment, language), language) <= half_unit_limit:
            split_atoms.append(timed)
            continue
        spans = grapheme_spans(fragment)
        groups: list[tuple[int, int]] = []
        group_start = 0
        group_half_units = 0
        for cluster_start, cluster_end in spans:
            cluster = fragment[cluster_start:cluster_end]
            cluster_half_units = visual_half_units(cluster, language)
            if group_half_units and group_half_units + cluster_half_units > half_unit_limit:
                boundary = cluster_start
                if root == "ja":
                    while (
                        boundary > group_start
                        and (
                            fragment[group_start:boundary].rstrip().endswith(
                                tuple(_JAPANESE_FORBIDDEN_END)
                            )
                            or fragment[boundary:].lstrip().startswith(
                                tuple(_JAPANESE_FORBIDDEN_START)
                            )
                        )
                    ):
                        previous = next(
                            (
                                start
                                for start, end in reversed(spans)
                                if end <= boundary and start > group_start
                            ),
                            group_start,
                        )
                        if previous == group_start:
                            break
                        boundary = previous
                if boundary > group_start:
                    groups.append((group_start, boundary))
                    group_start = boundary
                    group_half_units = visual_half_units(
                        fragment[group_start:cluster_start],
                        language,
                    )
            group_half_units += cluster_half_units
        if group_start < len(fragment):
            groups.append((group_start, len(fragment)))
        if len(groups) <= 1:
            split_atoms.append(timed)
            continue
        total_units = max(1, visual_half_units(fragment, language))
        elapsed_units = 0
        duration_ms = max(1, timed.end_ms - timed.start_ms)
        for group_index, (group_start, group_end) in enumerate(groups):
            group_text = fragment[group_start:group_end]
            group_units = max(1, visual_half_units(group_text, language))
            start_ms = timed.start_ms + round(duration_ms * elapsed_units / total_units)
            elapsed_units += group_units
            end_ms = (
                timed.end_ms
                if group_index == len(groups) - 1
                else timed.start_ms + round(duration_ms * elapsed_units / total_units)
            )
            split_atoms.append(
                TimedAtom(
                    SourceAtom(
                        text=group_text,
                        source_start=timed.atom.source_start + group_start,
                        source_end=timed.atom.source_start + group_end,
                        paragraph_before=(
                            timed.atom.paragraph_before and group_index == 0
                        ),
                    ),
                    start_ms,
                    max(start_ms + 1, end_ms),
                )
            )
    return split_atoms


def _is_korean_emergency_boundary(
    source_text: str,
    boundary: int,
    *,
    language: str,
    display_profile: SubtitleDisplayProfile,
) -> bool:
    if _language_root(language) != "ko" or not (0 < boundary < len(source_text)):
        return False
    start = boundary
    while start > 0 and source_text[start - 1].isalnum():
        start -= 1
    end = boundary
    while end < len(source_text) and source_text[end].isalnum():
        end += 1
    if start == boundary or end == boundary:
        return False
    word = source_text[start:end]
    if _display_width(word, language) <= display_profile.line_width(language):
        return False
    return boundary - start in {
        cluster_end for _cluster_start, cluster_end in grapheme_spans(word)
    }


def _last_word(text: str) -> str:
    words = re.findall(r"[^\W_]+(?:['’][^\W_]+)*\.?", text.casefold(), flags=re.UNICODE)
    return words[-1] if words else ""


def _first_word(text: str) -> str:
    words = re.findall(r"[^\W_]+(?:['’][^\W_]+)*", text.casefold(), flags=re.UNICODE)
    return words[0] if words else ""


def _boundary_level(text: str) -> int:
    stripped = text.rstrip()
    while stripped and stripped[-1] in '”’」』»)]}】］':
        stripped = stripped[:-1].rstrip()
    if stripped.endswith((".", "!", "?", "。", "！", "？")):
        return 3
    if stripped.endswith((";", ":", "；", "：")):
        return 2
    if stripped.endswith((",", "，", "、")):
        return 1
    return 0


def _preferred_char_limit(
    profile: CueProfile,
    display_profile: SubtitleDisplayProfile,
    language: str,
) -> int:
    if _language_root(language) in {"ja", "ko"}:
        if display_profile.max_lines > 1:
            return display_profile.total_width(language)
        return min(profile.preferred_max, display_profile.total_width(language))
    return max(profile.preferred_max, display_profile.total_width(language))


def _candidate_char_limit(
    profile: CueProfile,
    display_profile: SubtitleDisplayProfile,
    language: str,
) -> int:
    if _language_root(language) in {"ja", "ko"}:
        return display_profile.total_width(language)
    return max(profile.emergency_max, display_profile.total_width(language))


def _legal_boundary(atoms: list[TimedAtom], end: int, root: str) -> bool:
    current = _display_text(atoms[end].atom.text, root)
    next_text = _display_text(atoms[end + 1].atom.text, root) if end + 1 < len(atoms) else ""
    if not current:
        return False
    if current.rstrip().endswith(tuple(_opening_for(root))):
        return False
    if next_text.lstrip().startswith(tuple(_closing_for(root))):
        return False
    if root == "ja":
        if current.rstrip().endswith(tuple(_JAPANESE_FORBIDDEN_END)):
            return False
        if next_text.lstrip().startswith(tuple(_JAPANESE_FORBIDDEN_START)):
            return False
    abbreviations = _abbreviations_for(root)
    return not (
        root in {"de", "en", "es"}
        and _last_word(current) in abbreviations
        and next_text
    )


def _crosses_paragraph(atoms: list[TimedAtom], start: int, end: int) -> bool:
    return any(atoms[index].atom.paragraph_before for index in range(start + 1, end + 1))


def _candidate_cost(
    atoms: list[TimedAtom],
    start: int,
    end: int,
    *,
    source_text: str,
    language: str,
    profile: CueProfile,
    display_profile: SubtitleDisplayProfile,
) -> float:
    root = _language_root(language)
    text = _display_text(
        source_text[atoms[start].atom.source_start : atoms[end].atom.source_end],
        language,
    )
    length = _display_width(text, language)
    target_max = profile.target_max * max(1, display_profile.max_lines)
    preferred_max = _preferred_char_limit(profile, display_profile, language)
    if profile.target_min <= length <= target_max:
        cost = 0.0
    elif length < profile.target_min:
        cost = (profile.target_min - length) * 4.0
    else:
        cost = (length - target_max) * 3.0
    if length > preferred_max:
        cost += (length - preferred_max) * 15.0
    duration_ms = max(1, atoms[end].end_ms - atoms[start].start_ms)
    if duration_ms < 1_200:
        cost += (1_200 - duration_ms) / 20
    elif duration_ms > 4_500:
        cost += (duration_ms - 4_500) / 40
    cps = length / (duration_ms / 1_000)
    if cps > profile.max_cps:
        cost += (cps - profile.max_cps) * 8
    level = _boundary_level(text)
    cost -= {0: 0, 1: 45, 2: 80, 3: 150}[level]
    last_word = _last_word(text)
    next_text = (
        _display_text(atoms[end + 1].atom.text, language) if end + 1 < len(atoms) else ""
    )
    if last_word in _WEAK_ENDINGS.get(root, set()) and level < 3:
        cost += 100
    if _first_word(next_text) in _BAD_NEXT.get(root, set()) and level < 3:
        cost += 65
    if end + 1 < len(atoms):
        gap = atoms[end + 1].start_ms - atoms[end].end_ms
        if gap >= 280:
            cost -= 70
        elif gap <= 60 and level == 0:
            cost += 20
        if atoms[end + 1].atom.paragraph_before:
            cost -= 450
    return cost


def _segment(
    atoms: list[TimedAtom],
    *,
    source_text: str,
    language: str,
    display_profile: SubtitleDisplayProfile = DEFAULT_DISPLAY_PROFILE,
) -> list[tuple[int, int]]:
    root = _language_root(language)
    profile = _PROFILES.get(root, _DEFAULT_PROFILE)
    candidate_limit = _candidate_char_limit(profile, display_profile, language)
    count = len(atoms)
    best_cost = [float("inf")] * (count + 1)
    best_next: list[int | None] = [None] * (count + 1)
    best_cost[count] = 0.0
    for start in range(count - 1, -1, -1):
        for end in range(start, count):
            if _crosses_paragraph(atoms, start, end):
                break
            text = _display_text(
                source_text[atoms[start].atom.source_start : atoms[end].atom.source_end],
                language,
            )
            length = _display_width(text, language)
            single_atom = start == end
            if length > candidate_limit and not single_atom:
                break
            duration_ms = atoms[end].end_ms - atoms[start].start_ms
            if duration_ms > _MAX_CUE_MS and not single_atom:
                break
            if end + 1 < count and not _legal_boundary(atoms, end, root):
                continue
            cost = _candidate_cost(
                atoms,
                start,
                end,
                source_text=source_text,
                language=language,
                profile=profile,
                display_profile=display_profile,
            )
            total = cost + best_cost[end + 1]
            if total < best_cost[start]:
                best_cost[start] = total
                best_next[start] = end + 1
        if best_next[start] is None:
            best_next[start] = min(count, start + 1)
            best_cost[start] = best_cost[best_next[start]] + 10_000
    ranges: list[tuple[int, int]] = []
    cursor = 0
    while cursor < count:
        next_cursor = best_next[cursor] or cursor + 1
        ranges.append((cursor, next_cursor - 1))
        cursor = next_cursor
    return ranges


def _cue_has_paragraph_before(cue: SubtitleCue, source_text: str) -> bool:
    leading = re.match(r"\s*", source_text[cue.source_start : cue.source_end])
    return bool(leading and re.search(r"(?:\r?\n)\s*(?:\r?\n)", leading.group(0)))


def _merge_cue_pair(
    left: SubtitleCue,
    right: SubtitleCue,
    *,
    source_text: str,
    language: str,
) -> SubtitleCue:
    return SubtitleCue(
        sequence=left.sequence,
        text=_normalize_fragment(source_text[left.source_start : right.source_end], language),
        source_start=left.source_start,
        source_end=right.source_end,
        start_ms=min(left.start_ms, right.start_ms),
        end_ms=max(left.end_ms, right.end_ms),
    )


def _merge_short_cues(
    cues: list[SubtitleCue],
    *,
    source_text: str,
    language: str,
    allow_cross_paragraph: bool = False,
    display_profile: SubtitleDisplayProfile = DEFAULT_DISPLAY_PROFILE,
) -> list[SubtitleCue]:
    root = _language_root(language)
    profile = _PROFILES.get(root, _DEFAULT_PROFILE)
    candidate_limit = _candidate_char_limit(profile, display_profile, language)
    short_threshold_ms = max(_MIN_CUE_MS, min(1_200, profile.min_duration_ms))
    merged = list(cues)
    cursor = 0
    while cursor < len(merged):
        cue = merged[cursor]
        if cue.end_ms - cue.start_ms >= short_threshold_ms or len(merged) == 1:
            cursor += 1
            continue
        candidates: list[tuple[float, int, SubtitleCue]] = []
        can_merge_previous = cursor > 0 and (
            allow_cross_paragraph or not _cue_has_paragraph_before(cue, source_text)
        )
        can_merge_next = cursor + 1 < len(merged) and (
            allow_cross_paragraph
            or not _cue_has_paragraph_before(merged[cursor + 1], source_text)
        )
        if can_merge_previous:
            candidate = _merge_cue_pair(
                merged[cursor - 1],
                cue,
                source_text=source_text,
                language=language,
            )
            candidates.append(
                (
                    _merge_candidate_cost(
                        candidate,
                        language,
                        profile,
                        display_profile=display_profile,
                    ),
                    cursor - 1,
                    candidate,
                )
            )
        if can_merge_next:
            candidate = _merge_cue_pair(
                cue,
                merged[cursor + 1],
                source_text=source_text,
                language=language,
            )
            candidates.append(
                (
                    _merge_candidate_cost(
                        candidate,
                        language,
                        profile,
                        display_profile=display_profile,
                    ),
                    cursor,
                    candidate,
                )
            )
        if not candidates:
            cursor += 1
            continue
        within_limit = [
            item
            for item in candidates
            if _display_width(item[2].text, language) <= candidate_limit
        ]
        if not within_limit:
            rebalanced = None
            replace_at = cursor
            if can_merge_previous:
                rebalanced = _rebalance_cue_pair(
                    merged[cursor - 1],
                    cue,
                    source_text=source_text,
                    language=language,
                    profile=profile,
                    display_profile=display_profile,
                )
                replace_at = cursor - 1
            if rebalanced is None and can_merge_next:
                rebalanced = _rebalance_cue_pair(
                    cue,
                    merged[cursor + 1],
                    source_text=source_text,
                    language=language,
                    profile=profile,
                    display_profile=display_profile,
                )
                replace_at = cursor
            if rebalanced is not None:
                merged[replace_at : replace_at + 2] = list(rebalanced)
                cursor = replace_at + 2
                continue
        else:
            candidates = within_limit
        _cost, replace_at, candidate = min(candidates, key=lambda item: item[0])
        merged[replace_at : replace_at + 2] = [candidate]
        cursor = replace_at + 1
    return [
        SubtitleCue(
            sequence=index,
            text=cue.text,
            source_start=cue.source_start,
            source_end=cue.source_end,
            start_ms=cue.start_ms,
            end_ms=cue.end_ms,
        )
        for index, cue in enumerate(merged, start=1)
    ]


def _merge_remaining_flash_cues(
    cues: list[SubtitleCue],
    *,
    source_text: str,
    language: str,
    display_profile: SubtitleDisplayProfile = DEFAULT_DISPLAY_PROFILE,
) -> list[SubtitleCue]:
    profile = _PROFILES.get(_language_root(language), _DEFAULT_PROFILE)
    candidate_limit = _candidate_char_limit(profile, display_profile, language)
    merged = list(cues)
    cursor = 0
    while cursor < len(merged):
        cue = merged[cursor]
        if cue.end_ms - cue.start_ms >= _MIN_CUE_MS or len(merged) == 1:
            cursor += 1
            continue

        candidates: list[tuple[float, int, SubtitleCue]] = []
        if cursor > 0:
            previous = _merge_cue_pair(
                merged[cursor - 1],
                cue,
                source_text=source_text,
                language=language,
            )
            candidates.append(
                (
                    0 if previous.end_ms - previous.start_ms >= _MIN_CUE_MS else 100,
                    cursor - 1,
                    previous,
                )
            )
        if cursor + 1 < len(merged):
            nxt = _merge_cue_pair(
                cue,
                merged[cursor + 1],
                source_text=source_text,
                language=language,
            )
            candidates.append(
                (
                    0 if nxt.end_ms - nxt.start_ms >= _MIN_CUE_MS else 100,
                    cursor,
                    nxt,
                )
            )
        if not candidates:
            cursor += 1
            continue
        if _language_root(language) in {"ja", "ko"}:
            candidates = [
                item
                for item in candidates
                if _display_width(item[2].text, language) <= candidate_limit
            ]
        if not candidates:
            cursor += 1
            continue

        _cost, replace_at, candidate = min(
            candidates,
            key=lambda item: (
                item[0],
                _merge_candidate_cost(
                    item[2],
                    language,
                    profile,
                    display_profile=display_profile,
                ),
            ),
        )
        merged[replace_at : replace_at + 2] = [candidate]
        cursor = max(0, replace_at - 1)
    return _renumber_cues(merged)


def _rebalance_cue_pair(
    left: SubtitleCue,
    right: SubtitleCue,
    *,
    source_text: str,
    language: str,
    profile: CueProfile,
    display_profile: SubtitleDisplayProfile = DEFAULT_DISPLAY_PROFILE,
) -> tuple[SubtitleCue, SubtitleCue] | None:
    combined_start = left.source_start
    combined_end = right.source_end
    fragment = source_text[combined_start:combined_end]
    atoms = source_atoms(fragment, language)
    duration_ms = max(left.end_ms, right.end_ms) - min(left.start_ms, right.start_ms)
    if len(atoms) < 2 or duration_ms < _MIN_CUE_MS * 2:
        return None
    root = _language_root(language)
    candidate_limit = _candidate_char_limit(profile, display_profile, language)
    candidates: list[tuple[float, int, str, str]] = []
    for atom in atoms[:-1]:
        boundary = combined_start + atom.source_end
        left_text = _display_text(source_text[combined_start:boundary], language)
        right_text = _display_text(source_text[boundary:combined_end], language)
        if not left_text or not right_text:
            continue
        if (
            _display_width(left_text, language) > candidate_limit
            or _display_width(right_text, language) > candidate_limit
        ):
            continue
        if left_text.endswith(tuple(_opening_for(root))) or right_text.startswith(
            tuple(_closing_for(root))
        ):
            continue
        abbreviations = _abbreviations_for(root)
        if root in {"de", "en", "es"} and _last_word(left_text) in abbreviations:
            continue
        score = (
            abs(_display_width(left_text, language) - profile.target_max)
            + abs(_display_width(right_text, language) - profile.target_min)
            - _boundary_level(left_text) * 30
        )
        candidates.append((score, boundary, left_text, right_text))
    if not candidates:
        return None
    _score, boundary, _left_text, _right_text = min(candidates, key=lambda item: item[0])
    start_ms = min(left.start_ms, right.start_ms)
    end_ms = max(left.end_ms, right.end_ms)
    left_length = max(1, boundary - combined_start)
    total_length = max(1, combined_end - combined_start)
    boundary_ms = start_ms + round((end_ms - start_ms) * left_length / total_length)
    boundary_ms = min(end_ms - _MIN_CUE_MS, max(start_ms + _MIN_CUE_MS, boundary_ms))
    return (
        SubtitleCue(
            left.sequence,
            _normalize_fragment(source_text[combined_start:boundary], language),
            combined_start,
            boundary,
            start_ms,
            boundary_ms,
        ),
        SubtitleCue(
            right.sequence,
            _normalize_fragment(source_text[boundary:combined_end], language),
            boundary,
            combined_end,
            boundary_ms,
            end_ms,
        ),
    )


def _merge_candidate_cost(
    cue: SubtitleCue,
    language: str,
    profile: CueProfile,
    *,
    display_profile: SubtitleDisplayProfile = DEFAULT_DISPLAY_PROFILE,
) -> float:
    length = _display_width(cue.text, language)
    over_limit = max(0, length - _candidate_char_limit(profile, display_profile, language))
    over_target = max(
        0,
        length - (profile.target_max * max(1, display_profile.max_lines)),
    )
    duration = cue.end_ms - cue.start_ms
    duration_penalty = max(0, duration - _MAX_CUE_MS) / 10
    return over_limit * 10_000 + over_target * 100 + duration_penalty + length


def _optimize_timeline(cues: list[SubtitleCue], audio_duration_ms: int) -> list[SubtitleCue]:
    optimized = list(cues)
    for index in range(len(optimized) - 1):
        current = optimized[index]
        nxt = optimized[index + 1]
        if current.end_ms > nxt.start_ms:
            boundary = max(current.start_ms + 1, min(current.end_ms, nxt.start_ms))
            optimized[index] = SubtitleCue(
                current.sequence,
                current.text,
                current.source_start,
                current.source_end,
                current.start_ms,
                boundary,
            )
            optimized[index + 1] = SubtitleCue(
                nxt.sequence,
                nxt.text,
                nxt.source_start,
                nxt.source_end,
                boundary,
                nxt.end_ms,
            )
    for index, cue in enumerate(optimized):
        if cue.end_ms - cue.start_ms >= _MIN_CUE_MS:
            continue
        previous_end = optimized[index - 1].end_ms if index else 0
        next_start = (
            optimized[index + 1].start_ms
            if index + 1 < len(optimized)
            else audio_duration_ms
        )
        start_ms = max(previous_end, min(cue.start_ms, next_start - _MIN_CUE_MS))
        end_ms = min(
            next_start,
            audio_duration_ms,
            max(cue.end_ms, start_ms + _MIN_CUE_MS),
        )
        if end_ms - start_ms < _MIN_CUE_MS and index + 1 < len(optimized):
            needed = _MIN_CUE_MS - (end_ms - start_ms)
            next_cue = optimized[index + 1]
            movable = max(0, next_cue.end_ms - next_cue.start_ms - _MIN_CUE_MS)
            shift = min(needed, movable)
            end_ms += shift
            optimized[index + 1] = SubtitleCue(
                next_cue.sequence,
                next_cue.text,
                next_cue.source_start,
                next_cue.source_end,
                next_cue.start_ms + shift,
                next_cue.end_ms,
            )
        optimized[index] = SubtitleCue(
            cue.sequence,
            cue.text,
            cue.source_start,
            cue.source_end,
            start_ms,
            min(end_ms, start_ms + _MAX_CUE_MS),
        )
    return optimized


def _extend_for_reading_speed(
    cues: list[SubtitleCue],
    *,
    language: str,
    audio_duration_ms: int,
) -> list[SubtitleCue]:
    if not cues:
        return []
    profile = _PROFILES.get(_language_root(language), _DEFAULT_PROFILE)
    extended = list(cues)

    def need(cue: SubtitleCue) -> int:
        length = _display_width(cue.text, language)
        required = min(_MAX_CUE_MS, round(length / profile.max_cps * 1_000))
        return max(0, required - (cue.end_ms - cue.start_ms))

    first = extended[0]
    leading = min(first.start_ms, need(first))
    if leading:
        extended[0] = SubtitleCue(
            first.sequence,
            first.text,
            first.source_start,
            first.source_end,
            first.start_ms - leading,
            first.end_ms,
        )
    for index in range(len(extended) - 1):
        left = extended[index]
        right = extended[index + 1]
        gap = max(0, right.start_ms - left.end_ms)
        if not gap:
            continue
        left_need = need(left)
        right_need = need(right)
        total_need = left_need + right_need
        if not total_need:
            continue
        if total_need <= gap:
            left_share = left_need
            right_share = right_need
        else:
            left_share = round(gap * left_need / total_need)
            right_share = gap - left_share
        extended[index] = SubtitleCue(
            left.sequence,
            left.text,
            left.source_start,
            left.source_end,
            left.start_ms,
            left.end_ms + left_share,
        )
        extended[index + 1] = SubtitleCue(
            right.sequence,
            right.text,
            right.source_start,
            right.source_end,
            right.start_ms - right_share,
            right.end_ms,
        )
    last = extended[-1]
    trailing = min(max(0, audio_duration_ms - last.end_ms), need(last))
    if trailing:
        extended[-1] = SubtitleCue(
            last.sequence,
            last.text,
            last.source_start,
            last.source_end,
            last.start_ms,
            last.end_ms + trailing,
        )
    return extended


_ASCII_OPENING = frozenset("([{")
_ASCII_CLOSING = frozenset(")]}.!?,;:")


def _starts_with_closing(text: str, root: str) -> bool:
    stripped = text.lstrip()
    if not stripped:
        return False
    return stripped[0] in _closing_for(root) or stripped[0] in _ASCII_CLOSING or (
        root == "ja" and stripped[0] in _JAPANESE_FORBIDDEN_START
    )


def _ends_with_opening(text: str, root: str) -> bool:
    stripped = text.rstrip()
    if not stripped:
        return False
    if stripped[-1] in {"\"", "'"}:
        quote_count = stripped.count(stripped[-1])
        if quote_count % 2 == 0:
            return False
        previous = stripped[-2] if len(stripped) >= 2 else ""
        return not previous or previous.isspace() or previous in ",:;([{"
    return stripped[-1] in _opening_for(root) or stripped[-1] in _ASCII_OPENING or (
        root == "ja" and stripped[-1] in _JAPANESE_FORBIDDEN_END
    )


def _is_standalone_punctuation(text: str) -> bool:
    display = text.strip()
    return bool(display) and not any(character.isalnum() for character in display)


def _problem_direction(text: str, root: str) -> str | None:
    display = text.strip()
    if not display:
        return "previous"
    if _is_standalone_punctuation(display):
        return "previous"
    if _ends_with_opening(display, root):
        return "next"
    if _starts_with_closing(display, root):
        return "previous"
    return None


def _renumber_cues(cues: list[SubtitleCue]) -> list[SubtitleCue]:
    return [
        SubtitleCue(
            sequence=index,
            text=cue.text,
            source_start=cue.source_start,
            source_end=cue.source_end,
            start_ms=cue.start_ms,
            end_ms=cue.end_ms,
        )
        for index, cue in enumerate(cues, start=1)
    ]


def _repair_problem_cues(
    cues: list[SubtitleCue],
    *,
    source_text: str,
    language: str,
    display_profile: SubtitleDisplayProfile = DEFAULT_DISPLAY_PROFILE,
) -> list[SubtitleCue]:
    root = _language_root(language)
    profile = _PROFILES.get(root, _DEFAULT_PROFILE)
    repaired = list(cues)
    cursor = 0
    while cursor < len(repaired):
        cue = repaired[cursor]
        display = _display_text(cue.text, language)
        direction = _problem_direction(display, root)
        if direction is None:
            cursor += 1
            continue

        allow_cross_paragraph = _is_standalone_punctuation(display)
        candidates: list[tuple[float, int, SubtitleCue]] = []
        if cursor > 0 and (
            allow_cross_paragraph or not _cue_has_paragraph_before(cue, source_text)
        ):
            candidate = _merge_cue_pair(
                repaired[cursor - 1],
                cue,
                source_text=source_text,
                language=language,
            )
            penalty = 0 if direction == "previous" else 25
            candidates.append(
                (
                    _merge_candidate_cost(
                        candidate,
                        language,
                        profile,
                        display_profile=display_profile,
                    )
                    + penalty,
                    cursor - 1,
                    candidate,
                )
            )
        if cursor + 1 < len(repaired) and (
            allow_cross_paragraph
            or not _cue_has_paragraph_before(repaired[cursor + 1], source_text)
        ):
            candidate = _merge_cue_pair(
                cue,
                repaired[cursor + 1],
                source_text=source_text,
                language=language,
            )
            penalty = 0 if direction == "next" else 25
            candidates.append(
                (
                    _merge_candidate_cost(
                        candidate,
                        language,
                        profile,
                        display_profile=display_profile,
                    )
                    + penalty,
                    cursor,
                    candidate,
                )
            )
        if not candidates:
            cursor += 1
            continue
        if root in {"ja", "ko"}:
            candidate_limit = _candidate_char_limit(profile, display_profile, language)
            candidates = [
                item
                for item in candidates
                if _display_width(item[2].text, language) <= candidate_limit
            ]
        if not candidates:
            cursor += 1
            continue

        _cost, replace_at, candidate = min(candidates, key=lambda item: item[0])
        repaired[replace_at : replace_at + 2] = [candidate]
        cursor = max(0, replace_at - 1)
    return _renumber_cues(repaired)


def _timestamp(milliseconds: int) -> str:
    milliseconds = max(0, int(milliseconds))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


_SRT_TIME_PATTERN = re.compile(
    r"^(\d{2}):(\d{2}):(\d{2}),(\d{3}) --> "
    r"(\d{2}):(\d{2}):(\d{2}),(\d{3})$"
)


def _timestamp_to_ms(groups: tuple[str, ...]) -> int:
    hours, minutes, seconds, milliseconds = (int(value) for value in groups)
    return ((hours * 60 + minutes) * 60 + seconds) * 1_000 + milliseconds


def _parse_written_srt(content: str) -> list[tuple[int, int, int, str]]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not normalized:
        raise ValueError("subtitle SRT readback failed: empty file")
    parsed: list[tuple[int, int, int, str]] = []
    for expected_sequence, block in enumerate(normalized.split("\n\n"), start=1):
        lines = block.split("\n")
        if len(lines) < 3 or not "".join(lines[2:]).strip():
            raise ValueError("subtitle SRT readback failed: malformed cue")
        try:
            sequence = int(lines[0])
        except ValueError as exc:
            raise ValueError("subtitle SRT readback failed: invalid sequence") from exc
        if sequence != expected_sequence:
            raise ValueError("subtitle SRT readback failed: non-contiguous sequence")
        match = _SRT_TIME_PATTERN.fullmatch(lines[1])
        if match is None:
            raise ValueError("subtitle SRT readback failed: invalid timestamp")
        start_ms = _timestamp_to_ms(match.groups()[:4])
        end_ms = _timestamp_to_ms(match.groups()[4:])
        if end_ms <= start_ms:
            raise ValueError("subtitle SRT readback failed: invalid cue duration")
        if any(not line.strip() for line in lines[2:]):
            raise ValueError("subtitle SRT readback failed: empty cue line")
        parsed.append((sequence, start_ms, end_ms, "\n".join(lines[2:])))
    return parsed


def _line_break_text(
    text: str,
    language: str,
    display_profile: SubtitleDisplayProfile,
) -> str:
    display = _display_text(text, language).replace("\n", " ")
    root = _language_root(language)
    if display_profile.max_lines <= 1:
        return display
    width = display_profile.line_width(language)
    if _display_width(display, language) <= width:
        return display
    if _display_width(display, language) > width * display_profile.max_lines:
        return display
    units = _shared_language_units(display, language)
    candidates: list[tuple[int, int]] = []
    for unit in units[:-1]:
        boundary = unit.source_end
        left = display[:boundary].rstrip()
        right = display[boundary:].lstrip()
        if not left or not right:
            continue
        if (
            _display_width(left, language) > width
            or _display_width(right, language) > width
        ):
            continue
        if left.endswith(tuple(_opening_for(root))) or right.startswith(
            tuple(_closing_for(root))
        ):
            continue
        balance = abs(_display_width(left, language) - _display_width(right, language))
        punctuation_bonus = _boundary_level(left) * -8
        candidates.append((balance + punctuation_bonus, boundary))
    if not candidates:
        return display
    _score, boundary = min(candidates, key=lambda item: item[0])
    return f"{display[:boundary].rstrip()}\n{display[boundary:].lstrip()}"


def _apply_line_breaks(
    cues: list[SubtitleCue],
    *,
    language: str,
    display_profile: SubtitleDisplayProfile,
) -> list[SubtitleCue]:
    if display_profile.max_lines <= 1:
        return cues
    return [
        SubtitleCue(
            sequence=cue.sequence,
            text=_line_break_text(cue.text, language, display_profile),
            source_start=cue.source_start,
            source_end=cue.source_end,
            start_ms=cue.start_ms,
            end_ms=cue.end_ms,
        )
        for cue in cues
    ]


def _layout_quality(
    *,
    source_text: str,
    language: str,
    cues: list[SubtitleCue],
    audio_duration_ms: int,
    display_profile: SubtitleDisplayProfile,
) -> dict[str, object]:
    boundaries = {cue.source_end for cue in cues[:-1]}
    protected_kinds = {
        "katakana",
        "kanji_compound",
        "noun_particle",
        "number_unit",
        "protected_phrase",
        "verb_phrase",
        "expression",
        "han_word",
        "word",
    }
    break_examples: list[dict[str, object]] = []
    language_unit_break_count = 0
    root = _language_root(language)
    line_width = display_profile.line_width(language)
    for unit in _shared_language_units(source_text, language):
        if unit.kind not in protected_kinds:
            continue
        unit_text = source_text[unit.source_start : unit.source_end]
        if root == "ko" and _display_width(unit_text, language) > line_width:
            # An eojeol wider than a physical line has no whitespace boundary.
            # The solver may fall back to complete Hangul/grapheme boundaries.
            continue
        leading = len(unit_text) - len(unit_text.lstrip())
        trailing = len(unit_text.rstrip())
        meaningful_start = unit.source_start + leading
        meaningful_end = unit.source_start + trailing
        for boundary in boundaries:
            if meaningful_start < boundary < meaningful_end:
                language_unit_break_count += 1
                if len(break_examples) < 10:
                    break_examples.append(
                        {
                            "text": unit.text.strip(),
                            "kind": unit.kind,
                            "boundary": boundary,
                        }
                    )
                break
    line_width_violation_count = 0
    line_width_violation_examples: list[dict[str, object]] = []
    for cue in cues:
        lines = _display_text(cue.text, language).splitlines() or [cue.text]
        if len(lines) > display_profile.max_lines:
            line_width_violation_count += 1
            if len(line_width_violation_examples) < 10:
                line_width_violation_examples.append(
                    {
                        "sequence": cue.sequence,
                        "line_count": len(lines),
                        "max_line_width": max(
                            (_display_width(line, language) for line in lines),
                            default=0,
                        ),
                        "text": cue.text,
                    }
                )
            continue
        if any(_display_width(line, language) > line_width for line in lines):
            line_width_violation_count += 1
            if len(line_width_violation_examples) < 10:
                line_width_violation_examples.append(
                    {
                        "sequence": cue.sequence,
                        "line_count": len(lines),
                        "max_line_width": max(
                            _display_width(line, language) for line in lines
                        ),
                        "text": cue.text,
                    }
                )
    flicker_cue_count = sum(1 for cue in cues if cue.end_ms - cue.start_ms < 1_000)
    short_cue_count = sum(1 for cue in cues if cue.end_ms - cue.start_ms < 1_500)
    cue_count = max(1, len(cues))
    audio_minutes = max(audio_duration_ms / 60_000, 1 / 60)
    quote_fragment_count = sum(
        1
        for cue in cues
        if _starts_with_closing(_display_text(cue.text, language), _language_root(language))
        or _ends_with_opening(_display_text(cue.text, language), _language_root(language))
    )
    semantic_boundary_score = max(
        0.0,
        1.0 - (language_unit_break_count / max(1, len(cues) - 1)),
    )
    return {
        "language_unit_break_count": language_unit_break_count,
        "language_unit_break_examples": break_examples,
        "semantic_boundary_score": round(semantic_boundary_score, 4),
        "flicker_cue_count": flicker_cue_count,
        "short_cue_count": short_cue_count,
        "short_cue_ratio": round(short_cue_count / cue_count, 4),
        "flicker_ratio": round(flicker_cue_count / cue_count, 4),
        "cue_density_per_minute": round(len(cues) / audio_minutes, 3),
        "quote_fragment_count": quote_fragment_count,
        "line_width_violation_count": line_width_violation_count,
        "line_width_violation_examples": line_width_violation_examples,
        "display_profile": display_profile.name,
        "max_lines": display_profile.max_lines,
        "line_width": line_width,
    }


class SubtitleLayoutSolver:
    """Single production entry point for deterministic cue layout."""

    version = "1"

    def solve(
        self,
        *,
        timed_atoms: list[TimedAtom],
        source_text: str,
        language: str,
        audio_duration_ms: int,
        display_profile: SubtitleDisplayProfile,
    ) -> list[SubtitleCue]:
        ranges = _segment(
            timed_atoms,
            source_text=source_text,
            language=language,
            display_profile=display_profile,
        )
        cues: list[SubtitleCue] = []
        for start, end in ranges:
            source_start = timed_atoms[start].atom.source_start
            source_end = timed_atoms[end].atom.source_end
            cues.append(
                SubtitleCue(
                    sequence=len(cues) + 1,
                    text=_normalize_fragment(source_text[source_start:source_end], language),
                    source_start=source_start,
                    source_end=source_end,
                    start_ms=timed_atoms[start].start_ms,
                    end_ms=timed_atoms[end].end_ms,
                )
            )
        cues = _merge_short_cues(
            cues,
            source_text=source_text,
            language=language,
            display_profile=display_profile,
        )
        cues = _optimize_timeline(cues, audio_duration_ms)
        cues = _extend_for_reading_speed(
            cues,
            language=language,
            audio_duration_ms=audio_duration_ms,
        )
        cues = _repair_problem_cues(
            cues,
            source_text=source_text,
            language=language,
            display_profile=display_profile,
        )
        cues = _optimize_timeline(cues, audio_duration_ms)
        cues = _merge_short_cues(
            cues,
            source_text=source_text,
            language=language,
            allow_cross_paragraph=True,
            display_profile=display_profile,
        )
        cues = _repair_problem_cues(
            cues,
            source_text=source_text,
            language=language,
            display_profile=display_profile,
        )
        cues = _merge_remaining_flash_cues(
            cues,
            source_text=source_text,
            language=language,
            display_profile=display_profile,
        )
        return _apply_line_breaks(
            cues,
            language=language,
            display_profile=display_profile,
        )


class SubtitlePipeline:
    # 3.4 introduces scoped audio-window alignment and baseline timing merge.
    # A distinct identity prevents 2.9.5/3.3 caches and failed recovery plans
    # from being mistaken for results produced by the new algorithm.
    version = "3.4.0"

    def __init__(
        self,
        *,
        minimum_mapping_confidence: float = 0.98,
        display_profile: str | SubtitleDisplayProfile | None = None,
    ) -> None:
        self.minimum_mapping_confidence = minimum_mapping_confidence
        self.display_profile = display_profile_for(display_profile)
        self.layout_solver = SubtitleLayoutSolver()

    def build(
        self,
        *,
        source_text: str,
        language: str,
        timings: list[RawTiming],
        audio_duration_ms: int,
        minimum_mapping_confidence: float | None = None,
        maximum_unmatched_run: int = 32,
        warning_unmatched_run: int | None = None,
        display_profile: str | SubtitleDisplayProfile | None = None,
    ) -> SubtitleDocument:
        if not source_text:
            raise ValueError("subtitle source text is empty")
        if audio_duration_ms <= 0:
            raise ValueError("subtitle audio duration must be positive")
        active_display_profile = display_profile_for(display_profile or self.display_profile)
        atoms = source_atoms(source_text, language)
        mapping = _map_timings(
            atoms,
            timings,
            audio_duration_ms=audio_duration_ms,
            minimum_confidence=(
                self.minimum_mapping_confidence
                if minimum_mapping_confidence is None
                else minimum_mapping_confidence
            ),
            maximum_unmatched_run=maximum_unmatched_run,
        )
        timed_atoms = list(mapping.timed_atoms)
        timed_atoms = _split_overlong_cjk_atoms(
            timed_atoms,
            source_text=source_text,
            language=language,
            display_profile=active_display_profile,
        )
        confidence = mapping.confidence
        cues = self.layout_solver.solve(
            timed_atoms=timed_atoms,
            source_text=source_text,
            language=language,
            audio_duration_ms=audio_duration_ms,
            display_profile=active_display_profile,
        )
        quality = self._validate(
            source_text=source_text,
            language=language,
            cues=cues,
            audio_duration_ms=audio_duration_ms,
            mapping_confidence=confidence,
            display_profile=active_display_profile,
            mapping_warnings=(
                [
                    "timing source has interpolated unmatched source text "
                    f"({mapping.longest_unmatched_run} canonical characters)"
                ]
                if warning_unmatched_run is not None
                and mapping.longest_unmatched_run > warning_unmatched_run
                else []
            ),
        )
        return SubtitleDocument(
            source_text=source_text,
            language=language,
            audio_duration_ms=audio_duration_ms,
            cues=tuple(cues),
            quality=quality,
            timing_source_spans=tuple(
                TimingSourceSpan(
                    text=timed.atom.text,
                    source_start=timed.atom.source_start,
                    source_end=timed.atom.source_end,
                    start_ms=timed.start_ms,
                    end_ms=timed.end_ms,
                )
                for timed in timed_atoms
            ),
        )

    def _validate(
        self,
        *,
        source_text: str,
        language: str,
        cues: list[SubtitleCue],
        audio_duration_ms: int,
        mapping_confidence: float,
        display_profile: SubtitleDisplayProfile = DEFAULT_DISPLAY_PROFILE,
        mapping_warnings: list[str] | None = None,
    ) -> SubtitleQuality:
        if not cues:
            raise ValueError("subtitle validation failed: no cues")
        root = _language_root(language)
        profile = _PROFILES.get(root, _DEFAULT_PROFILE)
        if cues[0].source_start != 0 or cues[-1].source_end != len(source_text):
            raise ValueError("subtitle validation failed: source spans do not cover the script")
        warnings: list[str] = list(mapping_warnings or [])
        preferred_limit_count = 0
        emergency_limit_count = 0
        duration_guidance_count = 0
        reading_speed_count = 0
        max_chars = 0
        max_duration_ms = 0
        large_gap_count = 0
        max_gap_ms = 0
        large_gap_examples: list[dict[str, object]] = []
        max_cps = 0.0
        previous_source_end = 0
        previous_source_start = 0
        previous_time_end = 0
        previous_time_start = 0
        previous_display = ""
        for cue in cues:
            display = _display_text(cue.text, language)
            if cue.source_start != previous_source_end:
                raise ValueError("subtitle validation failed: source spans are not contiguous")
            if cue.start_ms < previous_time_end:
                raise ValueError("subtitle validation failed: overlapping cue")
            if previous_source_end > 0 and cue.source_start == previous_source_end:
                gap_ms = cue.start_ms - previous_time_end
                if gap_ms > _LARGE_GAP_WARNING_MS:
                    large_gap_count += 1
                    max_gap_ms = max(max_gap_ms, gap_ms)
                    if len(large_gap_examples) < 5:
                        large_gap_examples.append(
                            {
                                "start_ms": previous_time_end,
                                "end_ms": cue.start_ms,
                                "gap_ms": gap_ms,
                                "context_start_ms": previous_time_start,
                                "context_end_ms": cue.end_ms,
                                "source_start": previous_source_start,
                                "source_end": cue.source_end,
                                "before": previous_display.strip(),
                                "after": display.strip(),
                            }
                        )
            duration_ms = cue.end_ms - cue.start_ms
            if duration_ms < _MIN_CUE_MS:
                raise ValueError("subtitle validation failed: flash cue below 500ms")
            if duration_ms > _MAX_CUE_MS:
                duration_guidance_count += 1
            if cue.end_ms > audio_duration_ms:
                raise ValueError("subtitle validation failed: cue exceeds audio duration")
            lines = display.splitlines() or [display]
            if (
                not display
                or "\r" in display
                or "\t" in display
                or len(lines) > display_profile.max_lines
                or any(not line.strip() for line in lines)
            ):
                raise ValueError("subtitle validation failed: empty or malformed cue")
            if not any(character.isalnum() for character in display):
                raise ValueError("subtitle validation failed: standalone punctuation cue")
            if _starts_with_closing(display, root) or _ends_with_opening(display, root):
                raise ValueError("subtitle validation failed: dangling punctuation or quote")
            if root == "ja" and (
                display.startswith(tuple(_JAPANESE_FORBIDDEN_START))
                or display.endswith(tuple(_JAPANESE_FORBIDDEN_END))
            ):
                raise ValueError("subtitle validation failed: Japanese kinsoku violation")
            if (
                root in {"de", "en", "es", "ko"}
                and 0 < cue.source_end < len(source_text)
                and source_text[cue.source_end - 1].isalnum()
                and source_text[cue.source_end].isalnum()
                and not _is_korean_emergency_boundary(
                    source_text,
                    cue.source_end,
                    language=language,
                    display_profile=display_profile,
                )
            ):
                raise ValueError("subtitle validation failed: word split")
            length = _display_width(display, language)
            max_chars = max(max_chars, round(length))
            max_duration_ms = max(max_duration_ms, duration_ms)
            if length > profile.preferred_max:
                preferred_limit_count += 1
            if length > profile.emergency_max:
                emergency_limit_count += 1
            cps = length / (duration_ms / 1_000)
            max_cps = max(max_cps, cps)
            if cps > profile.max_cps:
                reading_speed_count += 1
            previous_source_end = cue.source_end
            previous_source_start = cue.source_start
            previous_time_end = cue.end_ms
            previous_time_start = cue.start_ms
            previous_display = display
        rendered = normalize_output_text("".join(cue.text for cue in cues), language)
        expected = normalize_output_text(source_text, language)
        if rendered != expected:
            raise ValueError("subtitle validation failed: rendered text differs from source")
        audio_minutes = audio_duration_ms / 60_000
        minimum_long_form_cues = max(2, int(audio_minutes * 2))
        if (
            audio_duration_ms >= 120_000
            and len(cues) < minimum_long_form_cues
            and len(expected) > len(cues) * profile.emergency_max * 2
        ):
            raise ValueError(
                "subtitle validation failed: catastrophic cue density "
                f"({len(cues)} cues for {audio_minutes:.1f} minutes)"
            )
        cue_gate = score_cue_quality(cues, language=language, profile=profile)
        layout_quality = _layout_quality(
            source_text=source_text,
            language=language,
            cues=cues,
            audio_duration_ms=audio_duration_ms,
            display_profile=display_profile,
        )
        layout_hard_issues: list[dict[str, object]] = []
        if layout_quality["language_unit_break_count"]:
            layout_hard_issues.append(
                {
                    "code": "language_unit_split",
                    "severity": "hard",
                    "sequence": 0,
                    "start_ms": 0,
                    "end_ms": 0,
                    "duration_ms": 0,
                    "chars": 0,
                    "cps": 0,
                    "text": str(layout_quality["language_unit_break_examples"][:3]),
                }
            )
        if layout_quality["line_width_violation_count"]:
            line_width_message = (
                f"{layout_quality['line_width_violation_count']} cues exceed "
                "line width guidance"
            )
            if root in {"ja", "ko"}:
                examples = layout_quality["line_width_violation_examples"]
                layout_hard_issues.append(
                    {
                        "code": "cjk_line_width_exceeded",
                        "severity": "hard",
                        "sequence": (
                            int(examples[0]["sequence"]) if examples else 0
                        ),
                        "start_ms": 0,
                        "end_ms": 0,
                        "duration_ms": 0,
                        "chars": (
                            float(examples[0]["max_line_width"]) if examples else 0
                        ),
                        "cps": 0,
                        "text": str(examples[:3]),
                    }
                )
            else:
                warnings.append(line_width_message)
        if layout_quality["short_cue_ratio"] > 0.25:
            warnings.append(
                "subtitle cue density is high; "
                f"short_cue_ratio={layout_quality['short_cue_ratio']}"
            )
        hard_issues = [issue.as_dict() for issue in cue_gate.hard_issues] + layout_hard_issues
        if hard_issues:
            examples = "; ".join(
                f"#{issue.get('sequence')} {issue.get('code')} cps={issue.get('cps')} "
                f"chars={issue.get('chars')} duration_ms={issue.get('duration_ms')}"
                for issue in hard_issues[:3]
            )
            raise ValueError(
                "subtitle validation failed: cue quality hard gate: "
                + examples
            )
        if preferred_limit_count:
            warnings.append(
                f"{preferred_limit_count} cues exceed preferred character guidance"
            )
        if emergency_limit_count:
            warnings.append(
                f"{emergency_limit_count} cues exceed emergency character guidance"
            )
        if reading_speed_count:
            warnings.append(f"{reading_speed_count} cues exceed reading-speed guidance")
        if duration_guidance_count:
            warnings.append(
                f"{duration_guidance_count} cues exceed preferred duration guidance"
            )
        if large_gap_count:
            warnings.append(
                f"{large_gap_count} large subtitle timing gap(s) detected; "
                f"max_gap_ms={max_gap_ms}"
            )
        return SubtitleQuality(
            mapping_confidence=mapping_confidence,
            source_coverage=1.0,
            cue_count=len(cues),
            word_split_count=0,
            overlap_count=0,
            flash_count=0,
            max_chars=max_chars,
            min_duration_ms=min(cue.end_ms - cue.start_ms for cue in cues),
            max_duration_ms=max_duration_ms,
            large_gap_count=large_gap_count,
            max_gap_ms=max_gap_ms,
            large_gap_examples=tuple(large_gap_examples),
            max_cps=round(max_cps, 3),
            warnings=tuple(dict.fromkeys(warnings)),
            quality_level=cue_gate.level,
            hard_issue_count=len(hard_issues),
            hard_issues=tuple(hard_issues),
            quality_issues=tuple(issue.as_dict() for issue in cue_gate.issues),
            layout_quality=layout_quality,
            language_unit_break_count=int(layout_quality["language_unit_break_count"]),
            line_width_violation_count=int(layout_quality["line_width_violation_count"]),
            flicker_cue_count=int(layout_quality["flicker_cue_count"]),
            short_cue_ratio=float(layout_quality["short_cue_ratio"]),
            cue_density_per_minute=float(layout_quality["cue_density_per_minute"]),
        )

    def write_srt(self, document: SubtitleDocument, output_path: Path) -> Path:
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = output_path.with_suffix(f"{output_path.suffix}.part")
        lines: list[str] = []
        for cue in document.cues:
            lines.extend(
                [
                    str(cue.sequence),
                    f"{_timestamp(cue.start_ms)} --> {_timestamp(cue.end_ms)}",
                    _display_text(cue.text, document.language),
                    "",
                ]
            )
        content = "\n".join(lines)
        parsed: list[tuple[int, int, int, str]] = []
        try:
            with part_path.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            parsed = _parse_written_srt(part_path.read_text(encoding="utf-8"))
            expected = [
                (
                    cue.sequence,
                    cue.start_ms,
                    cue.end_ms,
                    _display_text(cue.text, document.language),
                )
                for cue in document.cues
            ]
            if parsed != expected:
                raise SubtitlePublicationError(
                    "subtitle SRT readback failed: serialized cues changed",
                    diagnostics={
                        "failure_stage": "srt_readback_serialization",
                        "part_srt_path": str(part_path),
                        "publisher_cues_before_write": [item[3] for item in expected],
                        "srt_parser_cues": [item[3] for item in parsed],
                    },
                )
            rendered = canonicalize_srt_readback(
                source_text=document.source_text,
                language=document.language,
                cue_spans=[(cue.source_start, cue.source_end) for cue in document.cues],
                parsed_texts=[item[3] for item in parsed],
            )
            expected_canonical = normalize_output_text(
                document.source_text, document.language
            )
            if rendered != expected_canonical:
                raise SubtitlePublicationError(
                    "subtitle SRT readback failed: source text coverage changed",
                    diagnostics={
                        "failure_stage": "srt_readback_coverage",
                        "part_srt_path": str(part_path),
                        "publisher_cues_before_write": [item[3] for item in expected],
                        "srt_parser_cues": [item[3] for item in parsed],
                        "coverage_diff": build_coverage_diff(
                            expected_canonical,
                            rendered,
                        ),
                    },
                )
            atomic_replace(part_path, output_path)
        except SubtitlePublicationError:
            raise
        except Exception as exc:
            stage = (
                "srt_readback_parse"
                if part_path.is_file()
                else "srt_part_write"
            )
            raise SubtitlePublicationError(
                str(exc),
                diagnostics={
                    "failure_stage": stage,
                    "part_srt_path": str(part_path),
                    "publisher_cues_before_write": [
                        _display_text(cue.text, document.language)
                        for cue in document.cues
                    ],
                    "srt_parser_cues": [item[3] for item in parsed],
                },
            ) from exc
        return output_path
