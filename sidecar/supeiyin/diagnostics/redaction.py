from __future__ import annotations

import re

_HEADER_SECRET = re.compile(
    r"(?i)(\b(?:ocp-apim-subscription-key|authorization)\b\s*:\s*)([^\s,;]+)"
)
_NAMED_SECRET = re.compile(
    r"(?i)(\b(?:api[_-]?key|subscription[_-]?key|password|access[_-]?token|sig)\b\s*[:=]\s*)"
    r"([^\s,;]+)"
)
_QUERY_SECRET = re.compile(r"(?i)([?&](?:sig|token|access_token)=)([^&\s]+)")


def redact(value: object) -> str:
    safe = str(value)
    safe = _HEADER_SECRET.sub(r"\1[REDACTED]", safe)
    safe = _NAMED_SECRET.sub(r"\1[REDACTED]", safe)
    return _QUERY_SECRET.sub(r"\1[REDACTED]", safe)
