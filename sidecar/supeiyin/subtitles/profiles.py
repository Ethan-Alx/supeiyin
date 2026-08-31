from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LanguageProfile:
    code: str
    target_min: int
    target_max: int
    preferred_max: int
    emergency_max: int
    soft_cps: float
    hard_cps: float
    min_duration_ms: int = 500
    max_duration_ms: int = 6_000

    @property
    def max_cps(self) -> float:
        return self.soft_cps


PROFILES: dict[str, LanguageProfile] = {
    "en": LanguageProfile("en", 36, 42, 42, 50, 20.0, 35.0),
    "es": LanguageProfile("es", 36, 42, 42, 50, 17.0, 30.0),
    "de": LanguageProfile("de", 36, 42, 46, 56, 17.0, 30.0),
    "zh": LanguageProfile("zh", 12, 18, 22, 28, 11.0, 22.0, min_duration_ms=900),
    "ja": LanguageProfile("ja", 14, 18, 20, 24, 10.0, 20.0, min_duration_ms=900),
    "ko": LanguageProfile("ko", 12, 18, 22, 28, 12.0, 24.0, min_duration_ms=900),
}
DEFAULT_PROFILE = PROFILES["en"]


def language_root(language: str) -> str:
    return str(language or "en").lower().replace("_", "-").split("-", 1)[0]


def profile_for(language: str) -> LanguageProfile:
    return PROFILES.get(language_root(language), DEFAULT_PROFILE)
