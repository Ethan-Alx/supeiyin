from __future__ import annotations

import re

_HEADER_SECRET = re.compile(
    r"(?i)(\b(?:ocp-apim-subscription-key|authorization)\b\s*:\s*"
    r"(?:(?:bearer|basic|token)\s+)?)([^\s,;\"']+)"
)
_JSON_SECRET = re.compile(
    r'(?i)("(?:api[_-]?key|subscription[_-]?key|ocp-apim-subscription-key|'
    r'password|access[_-]?token|token|secret|authorization|sig)"\s*:\s*")'
    r'(?:(?:bearer|basic|token)\s+)?((?:\\.|[^"\\])*)(")'
)
_NAMED_SECRET = re.compile(
    r"(?i)(\b(?:api[_-]?key|subscription[_-]?key|password|access[_-]?token|secret|sig)\b"
    r"\s*[:=]\s*)([^\s,;\"']+)"
)
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:sig|token|access_token|api_key|key|subscription[-_]key)=)([^&\s]+)"
)


def redact(value: object) -> str:
    safe = str(value)
    safe = _HEADER_SECRET.sub(r"\1[REDACTED]", safe)
    safe = _JSON_SECRET.sub(r"\1[REDACTED]\3", safe)
    safe = _NAMED_SECRET.sub(r"\1[REDACTED]", safe)
    return _QUERY_SECRET.sub(r"\1[REDACTED]", safe)
