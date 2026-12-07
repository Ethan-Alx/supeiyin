from __future__ import annotations

import re
import unicodedata

from supeiyin.subtitles.canonical import (
    canonicalize_subtitle_text,
    canonicalize_timing_text,
    collapse_cjk_spacing,
)
from supeiyin.subtitles.display_width import grapheme_spans, visual_width
from supeiyin.subtitles.language_units import LanguageUnit
from supeiyin.subtitles.layout_profiles import SubtitleDisplayProfile
from supeiyin.subtitles.models import SourceAtom
from supeiyin.subtitles.profiles import (
    DEFAULT_PROFILE,
    PROFILES,
    LanguageProfile,
    language_root,
)

CueProfile = LanguageProfile
_PROFILES = PROFILES
_DEFAULT_PROFILE = DEFAULT_PROFILE
_EN_ABBREVIATIONS = {
    "mr.",
    "mrs.",
    "ms.",
    "dr.",
    "prof.",
    "sen.",
    "st.",
    "jr.",
    "sr.",
}
_ES_ABBREVIATIONS = {
    "sr.",
    "sra.",
    "srta.",
    "dr.",
    "dra.",
    "ud.",
    "uds.",
}
_DE_ABBREVIATIONS = {
    "dr.",
    "prof.",
    "bzw.",
    "ca.",
    "etc.",
    "nr.",
    "z.",
    "b.",
    "d.",
    "h.",
    "u.",
    "a.",
}
_WEAK_ENDINGS = {
    "en": {
        "a",
        "an",
        "and",
        "as",
        "at",
        "but",
        "by",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "that",
        "the",
        "to",
        "with",
    },
    "es": {
        "a",
        "al",
        "con",
        "de",
        "del",
        "el",
        "en",
        "la",
        "las",
        "los",
        "o",
        "para",
        "por",
        "que",
        "un",
        "una",
        "y",
    },
    "de": {
        "aber",
        "als",
        "am",
        "an",
        "auf",
        "bei",
        "der",
        "die",
        "das",
        "ein",
        "eine",
        "für",
        "im",
        "in",
        "mit",
        "oder",
        "und",
        "von",
        "zu",
    },
}
_BAD_NEXT = {
    "en": {"and", "but", "of", "or", "than", "that", "to", "who", "which"},
    "es": {"de", "del", "la", "las", "los", "o", "para", "por", "que", "y"},
    "de": {"aber", "als", "der", "die", "das", "oder", "und", "von", "zu"},
}
_OPENING = frozenset("“‘「『«¿¡([{【［")
_CLOSING = frozenset("”’」』»?!.,;:，。！？；：、)]}】］")
_GERMAN_OPENING = frozenset("„‚«")
_GERMAN_CLOSING = frozenset("“‘»")
_JAPANESE_FORBIDDEN_START = frozenset(
    "、。，．？！ーっゃゅょぁぃぅぇぉァィゥェォッャュョ」』）］】"
)
_JAPANESE_FORBIDDEN_END = frozenset("「『（［【")
_ASCII_OPENING = frozenset("([{")
_ASCII_CLOSING = frozenset(")]}.!?,;:")
_MIN_CUE_MS = 500
_MAX_CUE_MS = 6_000
_LARGE_GAP_WARNING_MS = 2_500
_WHITESPACE_RE = re.compile(r"\s+", flags=re.UNICODE)


def _language_root(language: str) -> str:
    return language_root(language)

def _abbreviations_for(root: str) -> set[str]:
    if root == "es":
        return _ES_ABBREVIATIONS
    if root == "de":
        return _DE_ABBREVIATIONS
    return _EN_ABBREVIATIONS

def _opening_for(root: str) -> frozenset[str]:
    if root == "de":
        # German low-opening/high-closing quotes conflict with the English
        # meaning of “ and ‘.  Unioning both sets makes every correctly closed
        # German quotation look like a dangling opener and can merge all
        # following cues into one enormous subtitle.
        return (_OPENING - _GERMAN_CLOSING) | _GERMAN_OPENING
    return _OPENING

def _closing_for(root: str) -> frozenset[str]:
    if root == "de":
        return (_CLOSING - _GERMAN_OPENING) | _GERMAN_CLOSING
    return _CLOSING

def normalize_output_text(text: str, language: str) -> str:
    return canonicalize_subtitle_text(text, language)

def _normalize_fragment(text: str, language: str) -> str:
    normalized = _WHITESPACE_RE.sub(" ", str(text or ""))
    if _language_root(language) in {"zh", "ja"}:
        return collapse_cjk_spacing(normalized)
    return normalized

def _canonical_characters(text: str) -> str:
    return canonicalize_timing_text(text)

def _is_variation_or_combining(character: str) -> bool:
    return bool(
        unicodedata.combining(character) or "VARIATION SELECTOR" in unicodedata.name(character, "")
    )

def _tokenize_spaced(text: str) -> list[SourceAtom]:
    matches = list(re.finditer(r"\S+", text, flags=re.UNICODE))
    if not matches:
        return []
    atoms: list[SourceAtom] = []
    cursor = 0
    for match in matches:
        end = match.end()
        fragment = text[cursor:end]
        atoms.append(
            SourceAtom(
                text=fragment,
                source_start=cursor,
                source_end=end,
                paragraph_before=bool(
                    re.search(
                        r"(?:\r?\n)\s*(?:\r?\n)",
                        fragment[: match.start() - cursor],
                    )
                ),
            )
        )
        cursor = end
    if cursor < len(text):
        last = atoms[-1]
        atoms[-1] = SourceAtom(
            text=text[last.source_start :],
            source_start=last.source_start,
            source_end=len(text),
            paragraph_before=last.paragraph_before,
        )
    return atoms

def _tokenize_compact(text: str, language: str) -> list[SourceAtom]:
    from supeiyin.text.language_service import default_language_service

    return [
        SourceAtom(
            text=unit.text,
            source_start=unit.source_start,
            source_end=unit.source_end,
            paragraph_before=unit.paragraph_before,
        )
        for unit in default_language_service.analyze(text, language).units
    ]

def _shared_language_units(text: str, language: str) -> tuple[LanguageUnit, ...]:
    """Return the same language units used by TTS chunk preparation."""
    from supeiyin.text.language_service import default_language_service

    return default_language_service.analyze(text, language).units

def source_atoms(text: str, language: str) -> list[SourceAtom]:
    # The same span-aware units now drive chunk boundaries, mapping, line
    # layout, and QA for every supported language. Provider words are still
    # matched by canonical text, so punctuation/whitespace granularity does
    # not require a second tokenizer with different source offsets.
    return _tokenize_compact(text, language)

def _canonical_with_owner(values: list[str]) -> tuple[str, list[int]]:
    characters: list[str] = []
    owners: list[int] = []
    for index, value in enumerate(values):
        canonical = _canonical_characters(value)
        characters.extend(canonical)
        owners.extend([index] * len(canonical))
    return "".join(characters), owners

def _display_text(text: str, language: str) -> str:
    value = str(text or "")
    if "\n" in value or "\r" in value:
        lines = []
        for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            normalized = _normalize_fragment(line, language).strip()
            if normalized:
                lines.append(normalized)
        return "\n".join(lines)
    return _normalize_fragment(value, language).strip()

def _display_width(text: str, language: str) -> float:
    return visual_width(_display_text(text, language), language)

def _is_korean_emergency_boundary(
    source_text: str,
    boundary: int,
    *,
    language: str,
    display_profile: SubtitleDisplayProfile,
) -> bool:
    if _language_root(language) != "ko" or not (0 < boundary < len(source_text)):
        return False
    start = boundary
    while start > 0 and source_text[start - 1].isalnum():
        start -= 1
    end = boundary
    while end < len(source_text) and source_text[end].isalnum():
        end += 1
    if start == boundary or end == boundary:
        return False
    word = source_text[start:end]
    if _display_width(word, language) <= display_profile.line_width(language):
        return False
    return boundary - start in {cluster_end for _cluster_start, cluster_end in grapheme_spans(word)}

def _last_word(text: str) -> str:
    words = re.findall(r"[^\W_]+(?:['’][^\W_]+)*\.?", text.casefold(), flags=re.UNICODE)
    return words[-1] if words else ""

def _first_word(text: str) -> str:
    words = re.findall(r"[^\W_]+(?:['’][^\W_]+)*", text.casefold(), flags=re.UNICODE)
    return words[0] if words else ""

def _boundary_level(text: str) -> int:
    stripped = text.rstrip()
    while stripped and stripped[-1] in "”’」』»)]}】］":
        stripped = stripped[:-1].rstrip()
    if stripped.endswith((".", "!", "?", "。", "！", "？")):
        return 3
    if stripped.endswith((";", ":", "；", "：")):
        return 2
    if stripped.endswith((",", "，", "、")):
        return 1
    return 0

def _preferred_char_limit(
    profile: CueProfile,
    display_profile: SubtitleDisplayProfile,
    language: str,
) -> int:
    if _language_root(language) in {"ja", "ko"}:
        if display_profile.max_lines > 1:
            return display_profile.total_width(language)
        return min(profile.preferred_max, display_profile.total_width(language))
    return max(profile.preferred_max, display_profile.total_width(language))

def _candidate_char_limit(
    profile: CueProfile,
    display_profile: SubtitleDisplayProfile,
    language: str,
) -> int:
    if _language_root(language) in {"ja", "ko"}:
        return display_profile.total_width(language)
    return max(profile.emergency_max, display_profile.total_width(language))

def _starts_with_closing(text: str, root: str) -> bool:
    stripped = text.lstrip()
    if not stripped:
        return False
    return (
        stripped[0] in _closing_for(root)
        or stripped[0] in _ASCII_CLOSING
        or (root == "ja" and stripped[0] in _JAPANESE_FORBIDDEN_START)
    )

def _ends_with_opening(text: str, root: str) -> bool:
    stripped = text.rstrip()
    if not stripped:
        return False
    if stripped[-1] in {'"', "'"}:
        quote_count = stripped.count(stripped[-1])
        if quote_count % 2 == 0:
            return False
        previous = stripped[-2] if len(stripped) >= 2 else ""
        return not previous or previous.isspace() or previous in ",:;([{"
    return (
        stripped[-1] in _opening_for(root)
        or stripped[-1] in _ASCII_OPENING
        or (root == "ja" and stripped[-1] in _JAPANESE_FORBIDDEN_END)
    )

def _is_standalone_punctuation(text: str) -> bool:
    display = text.strip()
    return bool(display) and not any(character.isalnum() for character in display)
