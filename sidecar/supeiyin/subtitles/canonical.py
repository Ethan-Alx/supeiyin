from __future__ import annotations

import difflib
import hashlib
import re
import unicodedata
from collections.abc import Sequence

from supeiyin.subtitles.profiles import language_root

_WHITESPACE_RE = re.compile(r"\s+", flags=re.UNICODE)
_CJK_ADJACENT_SPACE_RE = re.compile(
    r"(?<=[\u3000-\u9fff\uf900-\ufaff\uff00-\uffef])\s+"
    r"|\s+(?=[\u3000-\u9fff\uf900-\ufaff\uff00-\uffef])"
)
_ENTITY_RE = re.compile(r"&(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);")


def collapse_cjk_spacing(text: str) -> str:
    """Remove spaces adjacent to CJK characters while keeping spaces between Latin words."""
    return _CJK_ADJACENT_SPACE_RE.sub("", text)


def canonicalize_subtitle_text(text: str, language: str) -> str:
    """Canonical text used for source-to-SRT coverage decisions.

    The transform is deliberately symmetric: source text and parsed SRT text
    both receive NFC normalization and the same whitespace treatment. Unicode
    punctuation is preserved, so quotes, dashes, and ellipses cannot disappear
    behind a permissive coverage comparison.
    """

    normalized = unicodedata.normalize("NFC", str(text or ""))
    normalized = _WHITESPACE_RE.sub(" ", normalized)
    if language_root(language) in {"zh", "ja"}:
        normalized = collapse_cjk_spacing(normalized)
    return normalized.strip()


def canonicalize_timing_text(text: str) -> str:
    """Matching projection derived by the shared subtitle canonicalizer.

    Timing providers are evidence rather than display text. NFKC/casefold and
    the letter/number projection retain the established tolerant mapping while
    keeping the normalization policy in one module.
    """

    normalized = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return "".join(
        character for character in normalized if unicodedata.category(character)[:1] in {"L", "N"}
    )


def canonicalize_srt_readback(
    *,
    source_text: str,
    language: str,
    cue_spans: Sequence[tuple[int, int]],
    parsed_texts: Sequence[str],
) -> str:
    """Reconstruct parsed cue coverage with authoritative source boundaries.

    SRT blocks do not encode whether adjacent source spans touched punctuation
    or were separated by spaces/paragraph breaks. Source spans do. This keeps
    real word separators without inventing a space before attached quotes or
    punctuation.
    """

    if len(cue_spans) != len(parsed_texts):
        raise ValueError("subtitle SRT readback failed: cue span count changed")

    compact_language = language_root(language) in {"zh", "ja"}
    parts: list[str] = []
    previous_span: tuple[int, int] | None = None
    source_length = len(source_text)
    for (start, end), parsed_text in zip(cue_spans, parsed_texts, strict=True):
        if start < 0 or end < start or end > source_length:
            raise ValueError("subtitle SRT readback failed: cue source span is invalid")
        if previous_span is not None and not compact_language:
            previous_start, previous_end = previous_span
            previous_source = source_text[previous_start:previous_end]
            current_source = source_text[start:end]
            gap = source_text[previous_end:start] if start >= previous_end else ""
            if (
                (previous_source and previous_source[-1].isspace())
                or any(character.isspace() for character in gap)
                or (current_source and current_source[0].isspace())
            ):
                parts.append(" ")
        parts.append(canonicalize_subtitle_text(parsed_text, language))
        previous_span = (start, end)
    return "".join(parts)


def _code_point(character: str) -> dict[str, str] | None:
    if not character:
        return None
    return {
        "character": character,
        "code_point": f"U+{ord(character):04X}",
        "name": unicodedata.name(character, "UNKNOWN"),
        "category": unicodedata.category(character),
    }


def build_coverage_diff(
    expected: str,
    actual: str,
    *,
    context_characters: int = 100,
) -> dict[str, object]:
    """Describe a rejected coverage comparison with bounded diagnostic work.

    This report never decides whether to publish. Large unresolved spans are
    labelled explicitly instead of inventing exact edit counts or running a
    quadratic matcher over the whole manuscript.
    """
    prefix = 0
    while prefix < min(len(expected), len(actual)) and expected[prefix] == actual[prefix]:
        prefix += 1
    expected_end, actual_end = len(expected), len(actual)
    while (
        expected_end > prefix
        and actual_end > prefix
        and expected[expected_end - 1] == actual[actual_end - 1]
    ):
        expected_end -= 1
        actual_end -= 1
    # Preserve existing detailed diagnostics for short text. Long common
    # prefix/suffix runs need no matching and retain their absolute offsets.
    offset = 0 if max(len(expected), len(actual)) <= 1024 else prefix
    if offset == 0 and max(len(expected), len(actual)) <= 1024:
        expected_end, actual_end = len(expected), len(actual)
    expected_middle, actual_middle = expected[offset:expected_end], actual[offset:actual_end]
    counts_exact = len(expected_middle) * len(actual_middle) <= 1_000_000
    if counts_exact:
        opcodes = (
            (tag, es + offset, ee + offset, ass + offset, ae + offset)
            for tag, es, ee, ass, ae in difflib.SequenceMatcher(
                None,
                expected_middle,
                actual_middle,
                autojunk=False,
            ).get_opcodes()
        )
    else:
        opcodes = iter([("unresolved", offset, expected_end, offset, actual_end)])
    missing = 0
    added = 0
    replaced = 0
    operations: list[dict[str, object]] = []
    for tag, expected_start, expected_end, actual_start, actual_end in opcodes:
        if tag == "equal":
            continue
        expected_count = expected_end - expected_start
        actual_count = actual_end - actual_start
        if tag == "delete":
            missing += expected_count
        elif tag == "insert":
            added += actual_count
        else:
            paired = min(expected_count, actual_count)
            replaced += paired
            missing += expected_count - paired
            added += actual_count - paired
        if len(operations) < 20:
            operations.append(
                {
                    "operation": tag,
                    "expected_span": [expected_start, expected_end],
                    "actual_span": [actual_start, actual_end],
                    "expected_text": expected[
                        expected_start : min(expected_end, expected_start + 160)
                    ],
                    "actual_text": actual[actual_start : min(actual_end, actual_start + 160)],
                    "text_truncated": expected_count > 160 or actual_count > 160,
                }
            )

    first_index = prefix
    context_characters = max(0, min(200, context_characters))
    context_start = max(0, first_index - context_characters)
    context_end = first_index + context_characters + 1
    punctuation_groups = {
        "quotes": "\"'“”‘’",
        "dashes": "-‐‑‒–—―",
        "ellipses": ".…",
        "entities": "&<>",
    }
    return {
        "expected_canonical_text": expected[:160],
        "actual_canonical_text": actual[:160],
        "canonical_text_truncated": len(expected) > 160 or len(actual) > 160,
        "expected_sha256": hashlib.sha256(expected.encode("utf-8")).hexdigest(),
        "actual_sha256": hashlib.sha256(actual.encode("utf-8")).hexdigest(),
        "expected_characters": len(expected),
        "actual_characters": len(actual),
        "first_mismatch": {
            "index": first_index,
            "expected": _code_point(expected[first_index : first_index + 1]),
            "actual": _code_point(actual[first_index : first_index + 1]),
            "expected_context": expected[context_start:context_end],
            "actual_context": actual[context_start:context_end],
        },
        "edit_counts_exact": counts_exact,
        "edit_counts": {
            "missing": missing,
            "added": added,
            "replaced": replaced,
        }
        if counts_exact
        else None,
        "operations": operations,
        "cause_checks": {
            "whitespace_counts_differ": sum(character.isspace() for character in expected)
            != sum(character.isspace() for character in actual),
            "punctuation_counts": {
                name: {
                    "expected": sum(expected.count(character) for character in characters),
                    "actual": sum(actual.count(character) for character in characters),
                }
                for name, characters in punctuation_groups.items()
            },
            "expected_nfc_changes": unicodedata.normalize("NFC", expected) != expected,
            "actual_nfc_changes": unicodedata.normalize("NFC", actual) != actual,
            "expected_nfkc_changes": unicodedata.normalize("NFKC", expected) != expected,
            "actual_nfkc_changes": unicodedata.normalize("NFKC", actual) != actual,
        },
    }


def analyze_text_features(text: str) -> dict[str, object]:
    """Describe raw transformations that commonly explain coverage drift."""

    value = str(text or "")
    crlf_count = value.count("\r\n")
    return {
        "characters": len(value),
        "crlf_count": crlf_count,
        "lone_lf_count": value.count("\n") - crlf_count,
        "paragraph_break_count": len(re.findall(r"(?:\r?\n){2,}", value)),
        "tab_count": value.count("\t"),
        "multiple_horizontal_space_runs": len(re.findall(r"[ \u00A0]{2,}", value)),
        "straight_quote_count": value.count('"') + value.count("'"),
        "curly_quote_count": sum(value.count(character) for character in "“”‘’"),
        "dash_count": sum(value.count(character) for character in "-‐‑‒–—―"),
        "ellipsis_count": value.count("…") + value.count("..."),
        "html_xml_entity_count": len(_ENTITY_RE.findall(value)),
        "nfc_changes": unicodedata.normalize("NFC", value) != value,
        "nfkc_changes": unicodedata.normalize("NFKC", value) != value,
    }
