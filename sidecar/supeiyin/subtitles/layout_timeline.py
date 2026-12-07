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
from supeiyin.subtitles.layout_segmentation import (
    _cue_has_paragraph_before,
    _merge_candidate_cost,
    _merge_cue_pair,
    _rebalance_cue_pair,
    _renumber_cues,
)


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
            optimized[index + 1].start_ms if index + 1 < len(optimized) else audio_duration_ms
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

def _repair_punctuation_boundaries(cues, *, source_text, language):
    """Transfer punctuation at a failed boundary without moving spoken words.

    This is a separate fallback from merging/rebalancing complete cues. Source
    offsets remain contiguous, and all acoustic endpoints remain unchanged.
    Ambiguous straight quotes and paragraph boundaries are left to validation.
    """
    repaired = list(cues)
    count = 0
    root = _language_root(language)
    for index in range(len(repaired) - 1):
        left, right = repaired[index:index + 2]
        boundary = left.source_end
        if boundary != right.source_start:
            continue
        moved = boundary
        # A closing mark belongs to the spoken text on its left.
        while moved < right.source_end and source_text[moved] in _closing_for(root):
            moved += 1
        if moved == boundary:
            # An opening mark belongs to the spoken text on its right.
            while moved > left.source_start and source_text[moved - 1] in _opening_for(root):
                moved -= 1
        if moved == boundary:
            continue
        left_text = source_text[left.source_start:moved]
        right_text = source_text[moved:right.source_end]
        if not all(any(c.isalnum() for c in text) for text in (left_text, right_text)):
            continue
        repaired[index] = replace(left, source_end=moved,
                                  text=_normalize_fragment(left_text, language))
        repaired[index + 1] = replace(right, source_start=moved,
                                      text=_normalize_fragment(right_text, language))
        count += 1
    return repaired, count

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
        candidate_limit = _candidate_char_limit(profile, display_profile, language)
        within_limit = [
            item for item in candidates if _display_width(item[2].text, language) <= candidate_limit
        ]
        if not within_limit:
            rebalanced_candidates: list[tuple[float, int, tuple[SubtitleCue, SubtitleCue]]] = []
            if cursor > 0 and (
                allow_cross_paragraph or not _cue_has_paragraph_before(cue, source_text)
            ):
                rebalanced = _rebalance_cue_pair(
                    repaired[cursor - 1],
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
                            )
                            + (0 if direction == "previous" else 25),
                            cursor - 1,
                            rebalanced,
                        )
                    )
            if cursor + 1 < len(repaired) and (
                allow_cross_paragraph
                or not _cue_has_paragraph_before(repaired[cursor + 1], source_text)
            ):
                rebalanced = _rebalance_cue_pair(
                    cue,
                    repaired[cursor + 1],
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
                            )
                            + (0 if direction == "next" else 25),
                            cursor,
                            rebalanced,
                        )
                    )
            if rebalanced_candidates:
                _cost, replace_at, rebalanced = min(
                    rebalanced_candidates,
                    key=lambda item: item[0],
                )
                repaired[replace_at : replace_at + 2] = list(rebalanced)
                # The pair has already been reconsidered at every legal source
                # boundary.  Moving forward prevents malformed unmatched quote
                # runs from oscillating forever between equivalent splits.
                cursor = replace_at + 2
                continue
            cursor += 1
            continue
        candidates = within_limit

        _cost, replace_at, candidate = min(candidates, key=lambda item: item[0])
        repaired[replace_at : replace_at + 2] = [candidate]
        cursor = max(0, replace_at - 1)
    return _renumber_cues(repaired)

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
        if _display_width(left, language) > width or _display_width(right, language) > width:
            continue
        if _ends_with_opening(left, root) or _starts_with_closing(right, root):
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
