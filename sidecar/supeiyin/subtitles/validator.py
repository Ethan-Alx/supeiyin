from __future__ import annotations

import bisect
import os
import re
from pathlib import Path

from supeiyin.media.atomic import atomic_replace
from supeiyin.subtitles.canonical import build_coverage_diff, canonicalize_srt_readback
from supeiyin.subtitles.layout_profiles import (
    DEFAULT_DISPLAY_PROFILE,
    SubtitleDisplayProfile,
)
from supeiyin.subtitles.models import (
    SubtitleCue,
    SubtitleDocument,
    SubtitleLayoutError,
    SubtitlePublicationError,
    SubtitleQuality,
)
from supeiyin.subtitles.quality import score_cue_quality
from supeiyin.subtitles.text_atoms import (
    _DEFAULT_PROFILE,
    _JAPANESE_FORBIDDEN_END,
    _JAPANESE_FORBIDDEN_START,
    _LARGE_GAP_WARNING_MS,
    _MAX_CUE_MS,
    _MIN_CUE_MS,
    _PROFILES,
    _candidate_char_limit,
    _display_text,
    _display_width,
    _ends_with_opening,
    _is_korean_emergency_boundary,
    _language_root,
    _shared_language_units,
    _starts_with_closing,
    normalize_output_text,
)

_SRT_TIME_PATTERN = re.compile(
    r"^(\d{2}):(\d{2}):(\d{2}),(\d{3}) --> "
    r"(\d{2}):(\d{2}):(\d{2}),(\d{3})$"
)


def _timestamp(milliseconds: int) -> str:
    milliseconds = max(0, int(milliseconds))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"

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
    sorted_boundaries = sorted(boundaries)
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
        idx = bisect.bisect_right(sorted_boundaries, meaningful_start)
        if idx < len(sorted_boundaries) and sorted_boundaries[idx] < meaningful_end:
            boundary = sorted_boundaries[idx]
            language_unit_break_count += 1
            if len(break_examples) < 10:
                break_examples.append(
                    {
                        "text": unit.text.strip(),
                        "kind": unit.kind,
                        "boundary": boundary,
                    }
                )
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
                        "max_line_width": max(_display_width(line, language) for line in lines),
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


def validate_subtitle_cues(
    *,
    source_text: str,
    language: str,
    cues: list[SubtitleCue],
    audio_duration_ms: int,
    mapping_confidence: float,
    display_profile: SubtitleDisplayProfile = DEFAULT_DISPLAY_PROFILE,
    mapping_warnings: list[str] | None = None,
) -> SubtitleQuality:
    def layout_error(message, kind, cue=None):
        diagnostics = {"failure_kind": kind}
        if cue is not None:
            diagnostics.update(sequence=cue.sequence, source_start=cue.source_start,
                source_end=cue.source_end, start_ms=cue.start_ms, end_ms=cue.end_ms)
        return SubtitleLayoutError(message, diagnostics=diagnostics)

    if not cues:
        raise ValueError("subtitle validation failed: no cues")
    root = _language_root(language)
    profile = _PROFILES.get(root, _DEFAULT_PROFILE)
    if cues[0].source_start != 0 or cues[-1].source_end != len(source_text):
        raise ValueError("subtitle validation failed: source spans do not cover the script")
    expected = normalize_output_text(source_text, language)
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
    flash_cue_count = sum(cue.end_ms - cue.start_ms < _MIN_CUE_MS for cue in cues)
    if audio_duration_ms >= 120_000 and flash_cue_count / len(cues) > 0.25:
        raise ValueError(
            "subtitle validation failed: catastrophic cue density "
            f"({flash_cue_count}/{len(cues)} cues below {_MIN_CUE_MS}ms "
            f"across {audio_minutes:.1f} minutes)"
        )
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
    catastrophic_width_limit = (
        _candidate_char_limit(
            profile,
            display_profile,
            language,
        )
        * 2
    )
    for cue in cues:
        display = _display_text(cue.text, language)
        length = _display_width(display, language)
        if root not in {"zh", "ja", "ko"} and length > catastrophic_width_limit:
            raise ValueError(
                "subtitle validation failed: catastrophic cue span "
                f"(sequence {cue.sequence}, width {length:.0f}, "
                f"maximum {catastrophic_width_limit})"
            )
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
            raise SubtitleLayoutError(
                "subtitle validation failed: flash cue below 500ms",
                diagnostics={"failure_kind": "short_cue", "sequence": cue.sequence,
                    "source_start": cue.source_start, "source_end": cue.source_end,
                    "start_ms": cue.start_ms, "end_ms": cue.end_ms},
            )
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
            raise layout_error("subtitle validation failed: empty or malformed cue", "malformed_cue", cue)
        if not any(character.isalnum() for character in display):
            raise layout_error("subtitle validation failed: standalone punctuation cue", "punctuation_only", cue)
        if _starts_with_closing(display, root) or _ends_with_opening(display, root):
            raise SubtitleLayoutError(
                "subtitle validation failed: dangling punctuation or quote "
                f"(cue {cue.sequence}, source {cue.source_start}:{cue.source_end}, "
                f"time {cue.start_ms}:{cue.end_ms}ms)",
                diagnostics={
                    "failure_kind": "dangling_punctuation_or_quote",
                    "sequence": cue.sequence,
                    "source_start": cue.source_start,
                    "source_end": cue.source_end,
                    "start_ms": cue.start_ms,
                    "end_ms": cue.end_ms,
                },
            )
        if root == "ja" and (
            display.startswith(tuple(_JAPANESE_FORBIDDEN_START))
            or display.endswith(tuple(_JAPANESE_FORBIDDEN_END))
        ):
            raise layout_error("subtitle validation failed: Japanese kinsoku violation", "kinsoku_violation", cue)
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
            raise layout_error("subtitle validation failed: word split", "word_split", cue)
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
    if rendered != expected:
        raise layout_error("subtitle validation failed: rendered text differs from source", "rendered_source_mismatch")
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
            f"{layout_quality['line_width_violation_count']} cues exceed line width guidance"
        )
        if root in {"ja", "ko"}:
            examples = layout_quality["line_width_violation_examples"]
            layout_hard_issues.append(
                {
                    "code": "cjk_line_width_exceeded",
                    "severity": "hard",
                    "sequence": (int(examples[0]["sequence"]) if examples else 0),
                    "start_ms": 0,
                    "end_ms": 0,
                    "duration_ms": 0,
                    "chars": (float(examples[0]["max_line_width"]) if examples else 0),
                    "cps": 0,
                    "text": str(examples[:3]),
                }
            )
        else:
            warnings.append(line_width_message)
    if layout_quality["short_cue_ratio"] > 0.25:
        warnings.append(
            f"subtitle cue density is high; short_cue_ratio={layout_quality['short_cue_ratio']}"
        )
    hard_issues = [issue.as_dict() for issue in cue_gate.hard_issues] + layout_hard_issues
    if hard_issues:
        examples = "; ".join(
            f"#{issue.get('sequence')} {issue.get('code')} cps={issue.get('cps')} "
            f"chars={issue.get('chars')} duration_ms={issue.get('duration_ms')}"
            for issue in hard_issues[:3]
        )
        raise ValueError("subtitle validation failed: cue quality hard gate: " + examples)
    if preferred_limit_count:
        warnings.append(f"{preferred_limit_count} cues exceed preferred character guidance")
    if emergency_limit_count:
        warnings.append(f"{emergency_limit_count} cues exceed emergency character guidance")
    if reading_speed_count:
        warnings.append(f"{reading_speed_count} cues exceed reading-speed guidance")
    if duration_guidance_count:
        warnings.append(f"{duration_guidance_count} cues exceed preferred duration guidance")
    if large_gap_count:
        warnings.append(
            f"{large_gap_count} large subtitle timing gap(s) detected; max_gap_ms={max_gap_ms}"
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


def write_subtitle_srt(document: SubtitleDocument, output_path: Path) -> Path:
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
        expected_canonical = normalize_output_text(document.source_text, document.language)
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
        stage = "srt_readback_parse" if part_path.is_file() else "srt_part_write"
        raise SubtitlePublicationError(
            str(exc),
            diagnostics={
                "failure_stage": stage,
                "part_srt_path": str(part_path),
                "publisher_cues_before_write": [
                    _display_text(cue.text, document.language) for cue in document.cues
                ],
                "srt_parser_cues": [item[3] for item in parsed],
            },
        ) from exc
    return output_path
