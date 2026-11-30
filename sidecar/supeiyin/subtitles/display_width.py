from __future__ import annotations

import unicodedata

from supeiyin.subtitles.profiles import language_root

_ZWJ = "\u200d"


def _is_variation_selector(character: str) -> bool:
    value = ord(character)
    return 0xFE00 <= value <= 0xFE0F or 0xE0100 <= value <= 0xE01EF


def _is_emoji_modifier(character: str) -> bool:
    return 0x1F3FB <= ord(character) <= 0x1F3FF


def _is_regional_indicator(character: str) -> bool:
    return 0x1F1E6 <= ord(character) <= 0x1F1FF


def _hangul_jamo_kind(character: str) -> str | None:
    value = ord(character)
    if 0x1100 <= value <= 0x115F or 0xA960 <= value <= 0xA97C:
        return "L"
    if 0x1160 <= value <= 0x11A7 or 0xD7B0 <= value <= 0xD7C6:
        return "V"
    if 0x11A8 <= value <= 0x11FF or 0xD7CB <= value <= 0xD7FB:
        return "T"
    return None


def grapheme_spans(text: str) -> list[tuple[int, int]]:
    """Return conservative user-perceived character spans without extra runtime deps."""
    if not text:
        return []
    spans: list[tuple[int, int]] = []
    start = 0
    regional_count = 1 if _is_regional_indicator(text[0]) else 0
    hangul_state = _hangul_jamo_kind(text[0])
    for index in range(1, len(text)):
        character = text[index]
        previous = text[index - 1]
        category = unicodedata.category(character)
        jamo_kind = _hangul_jamo_kind(character)
        joins_previous = (
            category.startswith("M")
            or _is_variation_selector(character)
            or _is_emoji_modifier(character)
            or previous == _ZWJ
            or character == _ZWJ
        )
        if (
            hangul_state == "L"
            and jamo_kind in {"L", "V"}
            or hangul_state == "V"
            and jamo_kind in {"V", "T"}
            or hangul_state == "T"
            and jamo_kind == "T"
        ):
            joins_previous = True
        if _is_regional_indicator(character):
            joins_previous = regional_count % 2 == 1
        if not joins_previous:
            spans.append((start, index))
            start = index
            regional_count = 0
            hangul_state = None
        if _is_regional_indicator(character):
            regional_count += 1
        else:
            regional_count = 0
        if jamo_kind is not None:
            hangul_state = jamo_kind
        elif not joins_previous:
            hangul_state = None
    spans.append((start, len(text)))
    return spans


def _cluster_half_units(cluster: str, language: str) -> int:
    root = language_root(language)
    if root not in {"zh", "ja", "ko"}:
        return 2
    bases = [
        character
        for character in cluster
        if character != _ZWJ
        and not unicodedata.category(character).startswith("M")
        and not _is_variation_selector(character)
    ]
    if not bases:
        return 0
    if all(character.isspace() for character in bases):
        return 1
    if any(
        unicodedata.east_asian_width(character) in {"W", "F"} or ord(character) >= 0x1F000
        for character in bases
    ):
        return 2
    return 1


def visual_half_units(text: str, language: str) -> int:
    if language_root(language) not in {"zh", "ja", "ko"} and text.isascii():
        return 2 * (len(text) - text.count("\r") - text.count("\n"))
    return sum(
        _cluster_half_units(text[start:end], language)
        for start, end in grapheme_spans(text)
        if text[start:end] not in {"\r", "\n"}
    )


def visual_width(text: str, language: str) -> float:
    """Measure CJK subtitle width in full-width cells; Latin text counts as half."""
    return visual_half_units(text, language) / 2
