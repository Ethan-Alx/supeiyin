from __future__ import annotations

from dataclasses import asdict, dataclass, field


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

class SubtitleLayoutError(ValueError):
    """A source layout failure that must not invalidate acoustic timing."""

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
    layout_identity: dict[str, object] = field(default_factory=dict)
