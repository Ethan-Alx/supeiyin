from __future__ import annotations

import re

_HORIZONTAL_WHITESPACE_RE = re.compile(r"[ \t\f\v\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+")
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")
_CJK_INTERNAL_SPACE_RE = re.compile(
    r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]) "
    r"(?=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])"
)


def _is_cjk_ideograph(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2A6DF
        or 0x2A700 <= codepoint <= 0x2B73F
        or 0x2B740 <= codepoint <= 0x2B81F
        or 0x2B820 <= codepoint <= 0x2CEAF
        or 0x2CEB0 <= codepoint <= 0x2EBEF
        or 0x30000 <= codepoint <= 0x3134F
        or 0x31350 <= codepoint <= 0x323AF
    )


def estimate_billable_characters(text: str) -> int:
    """Estimate Azure TTS billable characters.

    Whitespace remains billable. CJK ideographs are counted as two estimated
    billable characters to match Azure's public billing guidance.
    """

    return sum(2 if _is_cjk_ideograph(char) else 1 for char in text)


def clean_redundant_whitespace(text: str) -> str:
    """Collapse clearly redundant whitespace without removing word boundaries."""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [
        _CJK_INTERNAL_SPACE_RE.sub("", _HORIZONTAL_WHITESPACE_RE.sub(" ", line).strip())
        for line in normalized.split("\n")
    ]
    cleaned = "\n".join(lines).strip()
    return _EXCESS_BLANK_LINES_RE.sub("\n\n", cleaned)
