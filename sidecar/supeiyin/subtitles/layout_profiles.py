from __future__ import annotations

from dataclasses import dataclass

from supeiyin.subtitles.profiles import language_root


@dataclass(frozen=True, slots=True)
class SubtitleDisplayProfile:
    name: str
    max_lines: int
    line_width_latin: int
    line_width_zh: int
    line_width_ja: int
    line_width_ko: int

    def line_width(self, language: str) -> int:
        root = language_root(language)
        if root == "zh":
            return self.line_width_zh
        if root == "ja":
            return self.line_width_ja
        if root == "ko":
            return self.line_width_ko
        return self.line_width_latin

    def total_width(self, language: str) -> int:
        return self.line_width(language) * max(1, self.max_lines)


DISPLAY_PROFILES: dict[str, SubtitleDisplayProfile] = {
    "short_video_single_line": SubtitleDisplayProfile(
        name="short_video_single_line",
        max_lines=1,
        line_width_latin=42,
        line_width_zh=18,
        line_width_ja=16,
        line_width_ko=16,
    ),
    "comfortable_two_line": SubtitleDisplayProfile(
        name="comfortable_two_line",
        max_lines=2,
        line_width_latin=42,
        line_width_zh=18,
        line_width_ja=16,
        line_width_ko=16,
    ),
}
DEFAULT_DISPLAY_PROFILE = DISPLAY_PROFILES["short_video_single_line"]


def display_profile_for(
    profile: str | SubtitleDisplayProfile | None,
) -> SubtitleDisplayProfile:
    if isinstance(profile, SubtitleDisplayProfile):
        return profile
    if not profile:
        return DEFAULT_DISPLAY_PROFILE
    return DISPLAY_PROFILES.get(str(profile), DEFAULT_DISPLAY_PROFILE)
