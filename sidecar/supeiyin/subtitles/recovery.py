from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from supeiyin.domain.models import Job
from supeiyin.subtitles.pipeline import SubtitlePipeline


@dataclass(frozen=True, slots=True)
class SubtitleRecoveryPlan:
    failure_class: str
    provider_strategy: str
    mapping_strategy: str
    layout_strategy: str
    force_local: bool
    clear_cache: bool
    low_confidence_only: bool
    relayout_only: bool
    repair_windows: tuple[dict[str, int], ...]
    timing_identity: str
    runtime_identity: str
    changed_dimensions: tuple[str, ...]
    executable: bool
    required_action: str
    fingerprint: str

    def as_dict(self) -> dict[str, object]:
        return {
            "failure_class": self.failure_class,
            "provider_strategy": self.provider_strategy,
            "mapping_strategy": self.mapping_strategy,
            "layout_strategy": self.layout_strategy,
            "force_local": self.force_local,
            "clear_cache": self.clear_cache,
            "low_confidence_only": self.low_confidence_only,
            "relayout_only": self.relayout_only,
            "repair_windows": list(self.repair_windows),
            "timing_identity": self.timing_identity,
            "runtime_identity": self.runtime_identity,
            "changed_dimensions": list(self.changed_dimensions),
            "executable": self.executable,
            "required_action": self.required_action,
            "fingerprint": self.fingerprint,
            "pipeline_version": SubtitlePipeline.version,
        }


def classify_subtitle_failure(job: Job) -> str:
    quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
    code = str(job.error_code or "").upper()
    message = str(job.error_message or "").lower()
    if "RUNTIME" in code or "runtime" in message or "torch" in message:
        return "runtime_unavailable"
    if code == "ARTIFACT_DESTINATION_LOCKED" or any(
        token in message
        for token in ("permissionerror", "winerror 5", "sharing violation", "access denied")
    ):
        return "publication_locked"
    if any(token in message for token in ("dangling punctuation", "quote", "line width")):
        return "layout_boundary"
    if any(
        token in message
        for token in ("source/audio mismatch", "source audio mismatch", "稿音不一致")
    ):
        return "source_audio_mismatch"
    if any(token in message for token in ("mapping", "unmatched", "anchor", "cut")):
        return "mapping_ambiguous"
    if any(token in message for token in ("timing missing", "no timing", "no anchors")):
        return "timing_missing"
    trust = quality.get("timing_trust")
    if isinstance(trust, dict) and trust.get("level") != "trusted":
        return "timing_untrusted"
    if "TIMING" in code or "ALIGN" in code:
        return "timing_untrusted"
    return "unknown"


def build_recovery_plan(
    job: Job,
    *,
    force_local: bool = False,
    clear_cache: bool = False,
    low_confidence_only: bool = False,
    relayout_only: bool = False,
    repair_windows: Sequence[Mapping[str, object]] = (),
    timing_identity: str = "",
    runtime_identity: str = "",
) -> SubtitleRecoveryPlan:
    failure_class = classify_subtitle_failure(job)
    quality = job.subtitle_quality if isinstance(job.subtitle_quality, dict) else {}
    timing_trust = quality.get("timing_trust")
    trusted_timing = isinstance(timing_trust, dict) and timing_trust.get("level") == "trusted"

    executable = True
    required_action = ""
    effective_relayout_only = relayout_only or (
        failure_class == "layout_boundary" and trusted_timing
    )
    if failure_class == "source_audio_mismatch":
        provider_strategy = "blocked_input_mismatch"
        mapping_strategy = "blocked_input_mismatch"
        layout_strategy = "unchanged"
        changed: tuple[str, ...] = ()
        executable = False
        required_action = "replace_source_or_audio"
    elif failure_class == "runtime_unavailable" and not force_local:
        provider_strategy = "blocked_runtime_unavailable"
        mapping_strategy = "unchanged"
        layout_strategy = "unchanged"
        changed = ()
        executable = False
        required_action = "repair_runtime"
    elif effective_relayout_only:
        provider_strategy = "reuse_trusted_timing"
        mapping_strategy = "reuse_timing"
        layout_strategy = "language_aware_relayout_v2"
        changed = ("layout_strategy",)
    elif force_local or not trusted_timing or failure_class in {
        "timing_untrusted",
        "mapping_ambiguous",
        "runtime_unavailable",
    }:
        provider_strategy = "local_forced_alignment"
        mapping_strategy = "windowed_monotonic_mapping_v2"
        layout_strategy = "language_aware_layout_v2"
        changed = (
            ("runtime", "provider", "mapping_strategy")
            if failure_class == "runtime_unavailable"
            else ("provider", "mapping_strategy")
        )
    else:
        provider_strategy = "reuse_best_timing_candidate"
        mapping_strategy = "chunk_window_mapping_v2"
        layout_strategy = "language_aware_layout_v2"
        changed = ("mapping_strategy",)
    normalized_windows = _normalize_repair_windows(repair_windows)
    if low_confidence_only or normalized_windows:
        changed = (*changed, "scope")

    audio_identity = str(job.merged_path or "")
    if job.merged_path:
        try:
            digest = hashlib.sha256()
            with Path(job.merged_path).open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            audio_identity = digest.hexdigest()
        except OSError:
            pass
    dimensions: dict[str, Any] = {
        "failure_class": failure_class,
        "provider_strategy": provider_strategy,
        "mapping_strategy": mapping_strategy,
        "layout_strategy": layout_strategy,
        "force_local": force_local or provider_strategy == "local_forced_alignment",
        "low_confidence_only": low_confidence_only,
        "relayout_only": effective_relayout_only,
        "repair_windows": normalized_windows,
        "timing_identity": timing_identity,
        "runtime_identity": runtime_identity,
        "executable": executable,
        "required_action": required_action,
        "pipeline_version": SubtitlePipeline.version,
        "source_hash": job.input_sha256 or "",
        "audio_identity": audio_identity,
        "subtitle_source": job.subtitle_source or "",
        "timing_source": job.subtitle_timing_source or "",
    }
    fingerprint = hashlib.sha256(
        json.dumps(dimensions, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    return SubtitleRecoveryPlan(
        failure_class=failure_class,
        provider_strategy=provider_strategy,
        mapping_strategy=mapping_strategy,
        layout_strategy=layout_strategy,
        force_local=bool(dimensions["force_local"]),
        clear_cache=clear_cache,
        low_confidence_only=low_confidence_only,
        relayout_only=effective_relayout_only,
        repair_windows=normalized_windows,
        timing_identity=timing_identity,
        runtime_identity=runtime_identity,
        changed_dimensions=tuple(dict.fromkeys(changed)),
        executable=executable,
        required_action=required_action,
        fingerprint=fingerprint,
    )


def _normalize_repair_windows(
    windows: Sequence[Mapping[str, object]],
) -> tuple[dict[str, int], ...]:
    """Return a deterministic, identity-safe representation of repair scope.

    Cache deletion is deliberately excluded from recovery identity: deleting the
    same cache and rerunning the same provider/range/algorithm is not a different
    recovery strategy.  Window coordinates, timing input and runtime identity are.
    """

    normalized: list[dict[str, int]] = []
    for item in windows:
        window = {
            "sequence": int(item.get("sequence") or 0),
            "audio_start_ms": max(0, int(item.get("audio_start_ms") or 0)),
            "audio_end_ms": max(0, int(item.get("audio_end_ms") or 0)),
            "source_start": max(0, int(item.get("source_start") or 0)),
            "source_end": max(0, int(item.get("source_end") or 0)),
        }
        if window["audio_end_ms"] <= window["audio_start_ms"]:
            raise ValueError("repair window audio_end_ms must be greater than audio_start_ms")
        if window["source_end"] <= window["source_start"]:
            raise ValueError("repair window source_end must be greater than source_start")
        normalized.append(window)
    return tuple(
        sorted(
            normalized,
            key=lambda item: (
                item["sequence"],
                item["audio_start_ms"],
                item["source_start"],
            ),
        )
    )


def derive_repair_windows(
    quality: Mapping[str, object] | None,
    *,
    audio_duration_ms: int,
    source_length: int,
    context_ms: int = 10_000,
) -> tuple[dict[str, int], ...]:
    """Build bounded repair windows from publish-gate evidence.

    The quality report stores both the silent gap and the neighbouring cue spans.
    We align the neighbouring spoken context, not the silence alone, then merge
    overlapping windows so the worker never processes the same range twice.
    Legacy reports without source coordinates are intentionally not guessed.
    """

    examples = quality.get("large_gap_examples") if isinstance(quality, Mapping) else None
    mapping_failure = quality.get("mapping_failure") if isinstance(quality, Mapping) else None
    mapping_window = (
        mapping_failure.get("repair_window")
        if isinstance(mapping_failure, Mapping)
        else None
    )
    if not isinstance(examples, list | tuple):
        examples = ()
    candidates: list[dict[str, int]] = []
    for raw in examples:
        if not isinstance(raw, Mapping):
            continue
        source_start = max(0, int(raw.get("source_start") or 0))
        source_end = min(source_length, max(0, int(raw.get("source_end") or 0)))
        if source_end <= source_start:
            continue
        context_start = int(raw.get("context_start_ms") or raw.get("start_ms") or 0)
        context_end = int(raw.get("context_end_ms") or raw.get("end_ms") or 0)
        start_ms = max(0, context_start - context_ms)
        end_ms = min(audio_duration_ms, context_end + context_ms)
        if end_ms <= start_ms:
            continue
        candidates.append(
            {
                "sequence": int(raw.get("chunk_sequence") or 1),
                "audio_start_ms": start_ms,
                "audio_end_ms": end_ms,
                "source_start": source_start,
                "source_end": source_end,
            }
        )
    if isinstance(mapping_window, Mapping):
        source_start = max(0, int(mapping_window.get("source_start") or 0))
        source_end = min(
            source_length,
            max(0, int(mapping_window.get("source_end") or 0)),
        )
        anchor_start = max(
            0,
            int(mapping_window.get("left_anchor_end_ms") or 0),
        )
        anchor_end = min(
            audio_duration_ms,
            max(
                anchor_start,
                int(mapping_window.get("right_anchor_start_ms") or 0),
            ),
        )
        start_ms = max(0, anchor_start - context_ms)
        end_ms = min(audio_duration_ms, anchor_end + context_ms)
        if source_end > source_start and end_ms > start_ms:
            candidates.append(
                {
                    "sequence": int(mapping_window.get("sequence") or 1),
                    "audio_start_ms": start_ms,
                    "audio_end_ms": end_ms,
                    "source_start": source_start,
                    "source_end": source_end,
                }
            )
    candidates.sort(key=lambda item: (item["audio_start_ms"], item["source_start"]))
    merged: list[dict[str, int]] = []
    for item in candidates:
        if (
            merged
            and item["audio_start_ms"] <= merged[-1]["audio_end_ms"]
            and item["source_start"] <= merged[-1]["source_end"]
        ):
            merged[-1]["audio_end_ms"] = max(
                merged[-1]["audio_end_ms"], item["audio_end_ms"]
            )
            merged[-1]["source_end"] = max(merged[-1]["source_end"], item["source_end"])
            continue
        merged.append(dict(item))
    return _normalize_repair_windows(merged)


def assert_plan_is_new(plan: SubtitleRecoveryPlan, previous: dict[str, object] | None) -> None:
    if not isinstance(previous, dict):
        return
    previous_fingerprint = previous.get("plan_fingerprint")
    previous_outcome = str(previous.get("outcome") or "pending").lower()
    if previous_fingerprint == plan.fingerprint and previous_outcome not in {
        "completed",
        "publishable",
        "review",
    }:
        changed = "、".join(plan.changed_dimensions) or "provider/mapping/layout"
        raise ValueError(
            "字幕恢复计划与上次失败完全相同，已阻止无变化重跑；"
            f"请先改变：{changed}。上次失败分类：{plan.failure_class}。"
        )
