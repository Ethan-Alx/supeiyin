from __future__ import annotations

import re
from dataclasses import replace

from supeiyin.subtitles.display_width import grapheme_spans, visual_half_units, visual_width
from supeiyin.subtitles.layout_profiles import (
    DEFAULT_DISPLAY_PROFILE,
    SubtitleDisplayProfile,
    display_profile_for,
)
from supeiyin.subtitles.models import SourceAtom, SubtitleCue, TimedAtom
from supeiyin.subtitles.profiles import LanguageProfile
from supeiyin.subtitles.text_atoms import (
    CueProfile,
    _BAD_NEXT,
    _DEFAULT_PROFILE,
    _JAPANESE_FORBIDDEN_END,
    _JAPANESE_FORBIDDEN_START,
    _MAX_CUE_MS,
    _MIN_CUE_MS,
    _PROFILES,
    _WEAK_ENDINGS,
    _abbreviations_for,
    _boundary_level,
    _candidate_char_limit,
    _closing_for,
    _display_text,
    _display_width,
    _ends_with_opening,
    _first_word,
    _is_korean_emergency_boundary,
    _is_standalone_punctuation,
    _language_root,
    _last_word,
    _normalize_fragment,
    _opening_for,
    _preferred_char_limit,
    _shared_language_units,
    _starts_with_closing,
    source_atoms,
)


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
                    while boundary > group_start and (
                        fragment[group_start:boundary]
                        .rstrip()
                        .endswith(tuple(_JAPANESE_FORBIDDEN_END))
                        or fragment[boundary:].lstrip().startswith(tuple(_JAPANESE_FORBIDDEN_START))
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
                        paragraph_before=(timed.atom.paragraph_before and group_index == 0),
                    ),
                    start_ms,
                    max(start_ms + 1, end_ms),
                )
            )
    return split_atoms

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
    return not (root in {"de", "en", "es"} and _last_word(current) in abbreviations and next_text)

def _crosses_paragraph(atoms: list[TimedAtom], start: int, end: int) -> bool:
    return any(atoms[index].atom.paragraph_before for index in range(start + 1, end + 1))

def _candidate_cost(
    atoms: list[TimedAtom],
    start: int,
    end: int,
    *,
    text: str,
    length: float,
    next_text: str,
    language: str,
    profile: CueProfile,
    display_profile: SubtitleDisplayProfile,
) -> float:
    root = _language_root(language)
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
    atom_display = [_display_text(item.atom.text, language) for item in atoms]
    legal_boundaries = [_legal_boundary(atoms, index, root) for index in range(count)]
    best_cost = [float("inf")] * (count + 1)
    best_next: list[int | None] = [None] * (count + 1)
    best_cost[count] = 0.0
    for start in range(count - 1, -1, -1):
        for end in range(start, count):
            if end > start and atoms[end].atom.paragraph_before:
                break
            text = _display_text(
                source_text[atoms[start].atom.source_start : atoms[end].atom.source_end],
                language,
            )
            length = visual_width(text, language)
            single_atom = start == end
            if length > candidate_limit and not single_atom:
                break
            duration_ms = atoms[end].end_ms - atoms[start].start_ms
            if duration_ms > _MAX_CUE_MS and not single_atom:
                break
            if end + 1 < count and not legal_boundaries[end]:
                continue
            # ASCII quotes are ambiguous in isolation. Check the complete
            # candidate with the same rule as the final publication gate.
            if end + 1 < count and _ends_with_opening(text, root):
                continue
            cost = _candidate_cost(
                atoms,
                start,
                end,
                text=text,
                length=length,
                next_text=atom_display[end + 1] if end + 1 < count else "",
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
    if leading and re.search(r"(?:\r?\n)\s*(?:\r?\n)", leading.group(0)):
        return True
    if cue.source_start <= 0:
        return False
    cursor = cue.source_start
    while cursor > 0 and source_text[cursor - 1].isspace():
        cursor -= 1
    preceding = source_text[cursor : cue.source_start]
    return bool(re.search(r"(?:\r?\n)\s*(?:\r?\n)", preceding))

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
            allow_cross_paragraph or not _cue_has_paragraph_before(merged[cursor + 1], source_text)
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
            item for item in candidates if _display_width(item[2].text, language) <= candidate_limit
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
            cursor += 1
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
        within_limit = [
            item for item in candidates if _display_width(item[2].text, language) <= candidate_limit
        ]
        if not within_limit:
            rebalanced_candidates: list[tuple[float, int, tuple[SubtitleCue, SubtitleCue]]] = []
            if cursor > 0:
                rebalanced = _rebalance_cue_pair(
                    merged[cursor - 1],
                    cue,
                    source_text=source_text,
                    language=language,
                    profile=profile,
                    display_profile=display_profile,
                )
                if rebalanced is not None:
                    rebalanced_candidates.append(
                        (
                            sum(
                                _merge_candidate_cost(
                                    item,
                                    language,
                                    profile,
                                    display_profile=display_profile,
                                )
                                for item in rebalanced
                            ),
                            cursor - 1,
                            rebalanced,
                        )
                    )
            if cursor + 1 < len(merged):
                rebalanced = _rebalance_cue_pair(
                    cue,
                    merged[cursor + 1],
                    source_text=source_text,
                    language=language,
                    profile=profile,
                    display_profile=display_profile,
                )
                if rebalanced is not None:
                    rebalanced_candidates.append(
                        (
                            sum(
                                _merge_candidate_cost(
                                    item,
                                    language,
                                    profile,
                                    display_profile=display_profile,
                                )
                                for item in rebalanced
                            ),
                            cursor,
                            rebalanced,
                        )
                    )
            if rebalanced_candidates:
                _cost, replace_at, rebalanced = min(
                    rebalanced_candidates,
                    key=lambda item: item[0],
                )
                merged[replace_at : replace_at + 2] = list(rebalanced)
                cursor = max(0, replace_at - 1)
                continue
            cursor += 1
            continue
        candidates = within_limit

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
        if _ends_with_opening(left_text, root) or _starts_with_closing(right_text, root):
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
