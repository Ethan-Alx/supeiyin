from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace

from supeiyin.subtitles.profiles import language_root


@dataclass(frozen=True, slots=True)
class LanguageUnit:
    text: str
    source_start: int
    source_end: int
    kind: str
    paragraph_before: bool = False


_PARAGRAPH_RE = re.compile(r"(?:\r?\n)\s*(?:\r?\n)")
_ASCII_BODY = frozenset("'._:-")
_KANJI_NUMERALS = frozenset(
    "零〇一二三四五六七八九十百千万亿兆兩两萬億"
)
_NUMBER_UNITS = (
    "万元",
    "万円",
    "亿元",
    "億円",
    "円",
    "元",
    "美元",
    "日元",
    "岁",
    "歳",
    "年",
    "月",
    "日",
    "時",
    "时",
    "分",
    "秒",
    "%",
)
_JA_PARTICLES = (
    "では",
    "には",
    "とは",
    "から",
    "まで",
    "より",
    "ほど",
    "だけ",
    "でも",
    "の",
    "が",
    "は",
    "を",
    "に",
    "で",
    "と",
    "へ",
    "も",
    "や",
)
def _is_han(character: str) -> bool:
    return (
        "\u3400" <= character <= "\u4dbf"
        or "\u4e00" <= character <= "\u9fff"
        or "\uf900" <= character <= "\ufaff"
        or character == "々"
    )


def _is_hiragana(character: str) -> bool:
    return "\u3040" <= character <= "\u309f"


def _is_katakana(character: str) -> bool:
    return (
        "\u30a0" <= character <= "\u30ff"
        or "\u31f0" <= character <= "\u31ff"
        or character in {"ー", "・"}
    )


def _is_numberish(character: str) -> bool:
    return character.isdigit() or character in _KANJI_NUMERALS


def _consume_ascii(text: str, index: int) -> int:
    end = index + 1
    while end < len(text) and text[end].isascii() and (
        text[end].isalnum() or text[end] in _ASCII_BODY
    ):
        end += 1
    return end


def _consume_word(text: str, index: int) -> int:
    """Consume a Unicode word without splitting accented names or apostrophes."""
    end = index + 1
    while end < len(text) and (
        text[end].isalnum() or text[end] in _ASCII_BODY or text[end] in "'’"
    ):
        end += 1
    return end


def _consume_japanese_latin_word(text: str, index: int) -> int:
    end = index + 1
    while end < len(text):
        character = text[end]
        if _is_han(character) or _is_hiragana(character) or _is_katakana(character):
            break
        if not (
            character.isalnum()
            or character in _ASCII_BODY
            or character in "'’"
        ):
            break
        end += 1
    return end


def _consume_number_unit(text: str, index: int) -> int:
    if not _is_numberish(text[index]):
        return index
    end = index + 1
    while end < len(text) and _is_numberish(text[end]):
        end += 1
    for unit in _NUMBER_UNITS:
        if text.startswith(unit, end):
            return end + len(unit)
    return end


def _match_any(text: str, index: int, values: tuple[str, ...]) -> str | None:
    for value in values:
        if text.startswith(value, index):
            return value
    return None


def _consume_japanese(text: str, index: int) -> tuple[int, str]:
    number_end = _consume_number_unit(text, index)
    if number_end > index:
        return number_end, "number_unit"
    character = text[index]
    if character.isalnum() and not (
        _is_han(character) or _is_hiragana(character) or _is_katakana(character)
    ):
        return _consume_japanese_latin_word(text, index), "word"
    if _is_katakana(character):
        end = index + 1
        while end < len(text) and _is_katakana(text[end]):
            end += 1
        return end, "katakana"
    if _is_han(character):
        end = index + 1
        while end < len(text) and _is_han(text[end]):
            end += 1
        if end < len(text) and _is_hiragana(text[end]):
            particle = _match_any(text, end, _JA_PARTICLES)
            if particle:
                return end + len(particle), "noun_particle"
            hira_end = end + 1
            while hira_end < len(text) and _is_hiragana(text[hira_end]):
                hira_end += 1
            if hira_end - end <= 8:
                return hira_end, "verb_phrase"
        return end, "kanji_compound"
    if _is_hiragana(character):
        end = index + 1
        while end < len(text) and _is_hiragana(text[end]) and end - index < 8:
            end += 1
        return end, "hiragana"
    return index + 1, "punctuation" if not character.isalnum() else "char"


def _consume_chinese(text: str, index: int) -> tuple[int, str]:
    number_end = _consume_number_unit(text, index)
    if number_end > index:
        return number_end, "number_unit"
    character = text[index]
    if character.isalnum() and not _is_han(character):
        return _consume_embedded_word(text, index), "word"
    if _is_han(character):
        end = index + 1
        # A short Han run is one layout atom. This avoids breaking common
        # compound words while still giving the subtitle solver legal breaks
        # every few characters for long unsegmented Chinese prose.
        while end < len(text) and _is_han(text[end]) and end - index < 8:
            end += 1
        return end, "han_word"
    return index + 1, "punctuation" if not character.isalnum() else "char"


def _consume_embedded_word(text: str, index: int) -> int:
    """Keep a foreign word intact without consuming adjoining CJK prose.

    An apostrophe joins letters inside a word; a closing quote before Han
    text is a separate unit. Combining marks belong to their preceding letter.
    """
    def letter(character: str) -> bool:
        return character.isalnum() and not (
            _is_han(character) or _is_hiragana(character) or _is_katakana(character)
            or "\uac00" <= character <= "\ud7af"
        )

    end = index + 1
    while end < len(text):
        character = text[end]
        if letter(character) or unicodedata.category(character).startswith("M"):
            end += 1
        elif (character in _ASCII_BODY or character == "’") and (
            end + 1 < len(text) and letter(text[end + 1])
        ):
            end += 1
        else:
            break
    return end


def analyze_language_units(text: str, language: str) -> list[LanguageUnit]:
    root = language_root(language)
    units: list[LanguageUnit] = []
    pending_paragraph = False
    cursor = 0
    index = 0
    while index < len(text):
        if text[index].isspace():
            whitespace_start = index
            while index < len(text) and text[index].isspace():
                index += 1
            whitespace = text[whitespace_start:index]
            pending_paragraph = pending_paragraph or bool(_PARAGRAPH_RE.search(whitespace))
            if units:
                last = units[-1]
                units[-1] = replace(
                    last,
                    text=text[last.source_start:index],
                    source_end=index,
                )
                cursor = index
            continue

        start = cursor if not units else index
        if root == "ja":
            end, kind = _consume_japanese(text, index)
        elif root == "zh":
            end, kind = _consume_chinese(text, index)
        elif text[index].isalnum() and not _is_han(text[index]):
            end, kind = _consume_word(text, index), "word"
        else:
            end, kind = index + 1, "char"
        units.append(
            LanguageUnit(
                text=text[start:end],
                source_start=start,
                source_end=end,
                kind=kind,
                paragraph_before=pending_paragraph,
            )
        )
        pending_paragraph = False
        cursor = end
        index = end
    return units


def compact_language_spans(text: str, language: str) -> list[LanguageUnit]:
    return analyze_language_units(text, language)
