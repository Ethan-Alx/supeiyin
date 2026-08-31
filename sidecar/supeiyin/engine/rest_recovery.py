from __future__ import annotations

import re

_BOUNDARY_PATTERNS = (
    re.compile(r"\n{2,}"),
    re.compile(r"[.!?。！？…][)\"'”’）】》]*"),
    re.compile(r"[,;:，；：、][)\"'”’）】》]*"),
    re.compile(r"\n+"),
    re.compile(r"\s+"),
)


def split_for_rest_recovery(text: str, *, max_chars: int = 1_500) -> list[str]:
    """Split failed REST text without changing one byte of the original text."""
    if max_chars < 100:
        raise ValueError("max_chars must be at least 100")
    if len(text) <= max_chars:
        return [text]

    parts: list[str] = []
    start = 0
    while start < len(text):
        remaining = len(text) - start
        if remaining <= max_chars:
            parts.append(text[start:])
            break

        limit = start + max_chars
        cut = _best_cut(text, start, limit)
        if cut <= start:
            cut = _hard_cut(text, start, limit)
        parts.append(text[start:cut])
        start = cut

    if "".join(parts) != text:
        raise AssertionError("REST recovery split changed source text")
    return [part for part in parts if part]


def _best_cut(text: str, start: int, limit: int) -> int:
    window = text[start:limit]
    for pattern in _BOUNDARY_PATTERNS:
        matches = [match for match in pattern.finditer(window) if match.end() > 0]
        if matches:
            return start + matches[-1].end()
    return -1


def _hard_cut(text: str, start: int, limit: int) -> int:
    window = text[start:limit]
    if not re.search(r"\s", window):
        if re.search(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]", window):
            return limit
        next_space = re.search(r"\s", text[limit:])
        return len(text) if next_space is None else limit + next_space.end()
    for index in range(limit, start, -1):
        before = text[index - 1]
        after = text[index] if index < len(text) else ""
        if before.isspace() or after.isspace():
            return index
    return limit
