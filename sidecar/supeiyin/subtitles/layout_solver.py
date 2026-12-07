from __future__ import annotations

from supeiyin.subtitles.layout_profiles import (
    DEFAULT_DISPLAY_PROFILE,
    SubtitleDisplayProfile,
    display_profile_for,
)
from supeiyin.subtitles.layout_segmentation import (
    _candidate_cost,
    _crosses_paragraph,
    _cue_has_paragraph_before,
    _legal_boundary,
    _merge_candidate_cost,
    _merge_cue_pair,
    _merge_remaining_flash_cues,
    _merge_short_cues,
    _rebalance_cue_pair,
    _segment,
    _split_overlong_cjk_atoms,
)
from supeiyin.subtitles.layout_timeline import (
    _apply_line_breaks,
    _extend_for_reading_speed,
    _line_break_text,
    _optimize_timeline,
    _problem_direction,
    _renumber_cues,
    _repair_problem_cues,
    _repair_punctuation_boundaries,
)
from supeiyin.subtitles.models import SubtitleCue, TimedAtom
from supeiyin.subtitles.text_atoms import (
    _DEFAULT_PROFILE,
    _PROFILES,
    _language_root,
    _normalize_fragment,
)


class SubtitleLayoutSolver:
    """Single production entry point for deterministic cue layout."""

    version = "3"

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
