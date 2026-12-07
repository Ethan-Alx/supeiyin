from __future__ import annotations

from pathlib import Path

from supeiyin.subtitles.layout_identity import layout_identity
from supeiyin.subtitles.layout_profiles import (
    DEFAULT_DISPLAY_PROFILE,
    SubtitleDisplayProfile,
    display_profile_for,
)
from supeiyin.subtitles.layout_solver import (
    SubtitleLayoutSolver,
    _apply_line_breaks,
    _candidate_cost,
    _crosses_paragraph,
    _cue_has_paragraph_before,
    _extend_for_reading_speed,
    _legal_boundary,
    _line_break_text,
    _merge_candidate_cost,
    _merge_cue_pair,
    _merge_remaining_flash_cues,
    _merge_short_cues,
    _optimize_timeline,
    _problem_direction,
    _rebalance_cue_pair,
    _renumber_cues,
    _repair_problem_cues,
    _repair_punctuation_boundaries,
    _segment,
    _split_overlong_cjk_atoms,
)
from supeiyin.subtitles.models import (
    RawTiming,
    SourceAtom,
    SubtitleCue,
    SubtitleDocument,
    SubtitleLayoutError,
    SubtitlePublicationError,
    SubtitleQuality,
    TimedAtom,
    TimingMapping,
    TimingMappingError,
    TimingSourceSpan,
)
from supeiyin.subtitles.text_atoms import (
    CueProfile,
    _BAD_NEXT,
    _CLOSING,
    _DE_ABBREVIATIONS,
    _DEFAULT_PROFILE,
    _EN_ABBREVIATIONS,
    _ES_ABBREVIATIONS,
    _GERMAN_CLOSING,
    _GERMAN_OPENING,
    _JAPANESE_FORBIDDEN_END,
    _JAPANESE_FORBIDDEN_START,
    _LARGE_GAP_WARNING_MS,
    _MAX_CUE_MS,
    _MIN_CUE_MS,
    _OPENING,
    _PROFILES,
    _WEAK_ENDINGS,
    _WHITESPACE_RE,
    _abbreviations_for,
    _boundary_level,
    _candidate_char_limit,
    _canonical_characters,
    _canonical_with_owner,
    _closing_for,
    _display_text,
    _display_width,
    _ends_with_opening,
    _first_word,
    _is_korean_emergency_boundary,
    _is_standalone_punctuation,
    _is_variation_or_combining,
    _language_root,
    _last_word,
    _normalize_fragment,
    _opening_for,
    _preferred_char_limit,
    _shared_language_units,
    _starts_with_closing,
    _tokenize_compact,
    _tokenize_spaced,
    normalize_output_text,
    source_atoms,
)
from supeiyin.subtitles.timing_mapper import (
    _bounded_gap_matches,
    _longest_increasing_anchor_chain,
    _map_timings,
    _missing_timing_windows,
    _unique_gram_positions,
    _windowed_monotonic_matching_pairs,
    map_timings,
)
from supeiyin.subtitles.validator import (
    _SRT_TIME_PATTERN,
    _layout_quality,
    _parse_written_srt,
    _timestamp,
    _timestamp_to_ms,
    validate_subtitle_cues,
    write_subtitle_srt,
)


class SubtitlePipeline:
    # 3.4 introduces scoped audio-window alignment and baseline timing merge.
    # A distinct identity prevents 2.9.5/3.3 caches and failed recovery plans
    # from being mistaken for results produced by the new algorithm.
    # 3.4.1 bounds final Latin flash-cue repair and reports gross source/audio
    # mismatches as input problems that must not be retried unchanged.
    # 3.5 rejects infeasible timing gaps and versions the source-faithful layout
    # independently from reusable acoustic timing candidates.
    version = "3.6.0"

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
        # A collapsed provider phrase cannot supply independent times for its
        # words. Detect it before layout's overlap normalization can manufacture
        # flash cues, including when this builder is called outside the service.
        from supeiyin.subtitles.word_boundaries import imported_timing_repair_windows

        repair_windows = imported_timing_repair_windows(
            source_text, language, timings, audio_duration_ms, dense_only=True,
        )
        if repair_windows:
            raise TimingMappingError(
                "subtitle timing contains collapsed anchors requiring local audio repair",
                diagnostics={
                    "failure_kind": "collapsed_timing_anchor",
                    "mapping_confidence": mapping.confidence,
                    "repair_windows": list(repair_windows),
                },
            )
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
        cues, boundary_repairs = _repair_punctuation_boundaries(
            cues, source_text=source_text, language=language,
        )
        if boundary_repairs:
            cues = _apply_line_breaks(cues, language=language,
                                      display_profile=active_display_profile)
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
        quality.layout_quality["punctuation_boundary_repairs"] = boundary_repairs
        return SubtitleDocument(
            source_text=source_text,
            language=language,
            audio_duration_ms=audio_duration_ms,
            layout_identity=layout_identity(
                source_text=source_text, language=language, timings=timings,
                audio_duration_ms=audio_duration_ms, display_profile=active_display_profile,
                pipeline_version=self.version, solver_version=self.layout_solver.version,
                minimum_mapping_confidence=(
                    self.minimum_mapping_confidence if minimum_mapping_confidence is None
                    else minimum_mapping_confidence
                ),
                maximum_unmatched_run=maximum_unmatched_run,
                warning_unmatched_run=warning_unmatched_run,
            ),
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
        return validate_subtitle_cues(
            source_text=source_text,
            language=language,
            cues=cues,
            audio_duration_ms=audio_duration_ms,
            mapping_confidence=mapping_confidence,
            display_profile=display_profile,
            mapping_warnings=mapping_warnings,
        )

    def write_srt(self, document: SubtitleDocument, output_path: Path) -> Path:
        return write_subtitle_srt(document, output_path)
