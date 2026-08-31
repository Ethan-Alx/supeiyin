from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Protocol

from supeiyin.subtitles.profiles import LanguageProfile, profile_for


class CueLike(Protocol):
    sequence: int
    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class CueQualityIssue:
    code: str
    severity: str
    sequence: int
    start_ms: int
    end_ms: int
    duration_ms: int
    chars: int
    cps: float
    text: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CueQualityGate:
    level: str
    issues: tuple[CueQualityIssue, ...]

    @property
    def hard_issues(self) -> tuple[CueQualityIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "hard")

    @property
    def warnings(self) -> tuple[CueQualityIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity != "hard")


def _display_length(text: str) -> int:
    return len(str(text or "").strip())


def _issue(
    *,
    code: str,
    severity: str,
    cue: CueLike,
    chars: int,
    cps: float,
) -> CueQualityIssue:
    return CueQualityIssue(
        code=code,
        severity=severity,
        sequence=int(cue.sequence),
        start_ms=int(cue.start_ms),
        end_ms=int(cue.end_ms),
        duration_ms=max(0, int(cue.end_ms) - int(cue.start_ms)),
        chars=chars,
        cps=round(cps, 3),
        text=str(cue.text).strip()[:120],
    )


def score_cue_quality(
    cues: list[CueLike],
    *,
    language: str,
    profile: LanguageProfile | None = None,
) -> CueQualityGate:
    active_profile = profile or profile_for(language)
    issues: list[CueQualityIssue] = []
    for cue in cues:
        duration_ms = max(1, int(cue.end_ms) - int(cue.start_ms))
        chars = _display_length(cue.text)
        cps = chars / (duration_ms / 1_000)
        if chars and cps > active_profile.hard_cps * 3:
            issues.append(
                _issue(
                    code="extreme_reading_speed",
                    severity="warning",
                    cue=cue,
                    chars=chars,
                    cps=cps,
                )
            )
            continue
        if (
            duration_ms <= active_profile.min_duration_ms + 100
            and chars >= active_profile.preferred_max
        ):
            issues.append(
                _issue(
                    code="long_text_at_minimum_duration",
                    severity="warning",
                    cue=cue,
                    chars=chars,
                    cps=cps,
                )
            )
            continue
        if duration_ms > active_profile.max_duration_ms and chars <= 6:
            issues.append(
                _issue(
                    code="short_text_at_excessive_duration",
                    severity="warning",
                    cue=cue,
                    chars=chars,
                    cps=cps,
                )
            )
            continue
        if cps > active_profile.soft_cps:
            issues.append(
                _issue(
                    code="reading_speed_guidance",
                    severity="warning",
                    cue=cue,
                    chars=chars,
                    cps=cps,
                )
            )
    level = "needs_repair" if any(issue.severity == "hard" for issue in issues) else (
        "review" if issues else "publishable"
    )
    return CueQualityGate(level=level, issues=tuple(issues))
