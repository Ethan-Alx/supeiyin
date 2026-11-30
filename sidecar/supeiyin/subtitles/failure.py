from __future__ import annotations

from typing import Any

from supeiyin.domain.models import Job


def diagnostics_for_subtitle_error(
    subtitle_service: object,
    error: BaseException,
) -> dict[str, object] | None:
    provider = getattr(subtitle_service, "diagnostics_for", None)
    raw = provider(error) if callable(provider) else getattr(error, "diagnostics", None)
    return dict(raw) if isinstance(raw, dict) else None


def apply_subtitle_failure_diagnostics(
    job: Job,
    diagnostics: dict[str, object] | None,
) -> None:
    """Apply the same failed-publication metadata to every orchestration path."""

    # Import identity belongs to the input, not to an individual failed attempt.
    previous = job.subtitle_quality or {}
    provenance = previous.get("timing_bundle")
    progress = previous.get("alignment_progress") or {}
    diagnostics = dict(diagnostics or {})
    diagnostics.setdefault("quality_level", "needs_repair")
    execution = progress.get("subtitle_execution") or previous.get("subtitle_execution")
    if execution and "subtitle_execution" not in diagnostics:
        diagnostics["subtitle_execution"] = dict(execution)
    if progress:
        diagnostics["alignment_progress"] = {
            **progress, "stage": "failed", "event": "failed",
            "message": "字幕处理未完成，请查看错误信息。",
        }
    job.subtitle_quality = (
        {**(diagnostics or {}), "timing_bundle": provenance}
        if isinstance(provenance, dict) else diagnostics
    )
    job.subtitle_source = _optional_text(diagnostics, "subtitle_source")
    job.subtitle_timing_source = (
        _optional_text(diagnostics, "timing_source")
        or _optional_text(diagnostics, "timing_provider")
    )


def _optional_text(
    diagnostics: dict[str, Any] | None,
    key: str,
) -> str | None:
    if not isinstance(diagnostics, dict):
        return None
    value = diagnostics.get(key)
    if not isinstance(value, str):
        return None
    clean = value.strip()
    return clean if clean and clean.lower() != "unknown" else None
