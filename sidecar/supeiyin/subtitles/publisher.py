from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from supeiyin.domain.models import Chunk, Job
from supeiyin.media.atomic import atomic_replace
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.subtitles.canonical import (
    analyze_text_features,
    build_coverage_diff,
    canonicalize_srt_readback,
    canonicalize_subtitle_text,
)
from supeiyin.subtitles.pipeline import (
    SubtitleDocument,
    SubtitlePipeline,
    SubtitlePublicationError,
)
from supeiyin.subtitles.timing_store import write_atomic_json
from supeiyin.subtitles.timing_trust import TimingTrustReport


@dataclass(frozen=True, slots=True)
class PublishedSubtitle:
    srt_path: Path
    quality: dict[str, object]


def _quality_level(quality: dict[str, object]) -> str:
    if int(quality.get("hard_issue_count") or 0) > 0:
        return "needs_repair"
    if float(quality.get("source_coverage") or 0) < 0.98:
        return "needs_repair"
    if int(quality.get("word_split_count") or 0) > 0:
        return "needs_repair"
    if int(quality.get("overlap_count") or 0) > 0:
        return "needs_repair"
    if int(quality.get("flash_count") or 0) > 0:
        return "needs_repair"
    if quality.get("warnings"):
        return "review"
    return "publishable"


def _enrich_quality(
    quality: dict[str, object],
    *,
    message: str,
) -> dict[str, object]:
    enriched = dict(quality)
    enriched["subtitle_renderer"] = "fast_reliable"
    enriched["cache_hit"] = "reused cached" in (message or "").lower()
    enriched["quality_level"] = _quality_level(enriched)
    return enriched


def _annotate_gap_chunks(
    quality: dict[str, object],
    chunks: Sequence[Chunk],
) -> dict[str, object]:
    examples = quality.get("large_gap_examples")
    if not isinstance(examples, list | tuple) or not examples:
        return quality
    boundaries: list[tuple[int, int]] = []
    offset_ms = 0
    for chunk in chunks:
        offset_ms += max(0, int(chunk.duration_ms or 0))
        boundaries.append((offset_ms, chunk.sequence))
    annotated: list[dict[str, object]] = []
    for raw in examples:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        start_ms = int(item.get("start_ms", 0) or 0)
        item["chunk_sequence"] = next(
            (sequence for end_ms, sequence in boundaries if start_ms <= end_ms),
            chunks[-1].sequence if chunks else 1,
        )
        annotated.append(item)
    enriched = dict(quality)
    enriched["large_gap_examples"] = annotated
    return enriched


class SubtitlePublisher:
    """Owns final subtitle artifacts and publish-facing quality metadata."""

    def __init__(
        self,
        *,
        internal_root: Path,
        pipeline: SubtitlePipeline,
        artifact_publisher: ArtifactPublisher | None = None,
    ) -> None:
        self.internal_root = Path(internal_root)
        self.pipeline = pipeline
        self.artifact_publisher = artifact_publisher

    def publish(
        self,
        *,
        job: Job,
        chunks: Sequence[Chunk],
        document: SubtitleDocument,
        srt_path: Path,
        source: str,
        message: str,
        final_timing_trust: TimingTrustReport | None,
        timing_candidates: Sequence[TimingTrustReport],
        timing_fallback_reason: str,
        alignment_details: Sequence[dict[str, object]] = (),
        alignment_runtime: dict[str, object] | None = None,
        timing_provider_attempts: Sequence[dict[str, object]] = (),
    ) -> PublishedSubtitle:
        provider_attempts = tuple(
            dict(item) for item in timing_provider_attempts if isinstance(item, dict)
        )
        try:
            target_srt_path = Path(srt_path)
            if self.artifact_publisher is None:
                self.pipeline.write_srt(document, target_srt_path)
            else:
                prepared_srt_path = self.artifact_publisher.staging_path(target_srt_path)
                self.pipeline.write_srt(document, prepared_srt_path)
                target_srt_path = self.artifact_publisher.publish(
                    job_id=job.id,
                    artifact_kind="subtitle",
                    prepared_path=prepared_srt_path,
                    destination_path=target_srt_path,
                    validator=self._validate_readable_srt,
                )
        except SubtitlePublicationError as exc:
            try:
                self._write_failure_report(
                    error=exc,
                    job=job,
                    chunks=chunks,
                    document=document,
                    source=source,
                    timing_candidates=timing_candidates,
                    timing_fallback_reason=timing_fallback_reason,
                    timing_provider_attempts=provider_attempts,
                )
            except OSError as report_error:
                exc.diagnostics["diagnostic_report_error"] = str(report_error)
            raise
        quality = _annotate_gap_chunks(
            _enrich_quality(document.quality.as_dict(), message=message),
            chunks,
        )
        quality["publication_passed"] = True
        if document.layout_identity:
            # Bind retained/published layout evidence to the exact candidate,
            # profile and layout rules without invalidating acoustic caches.
            quality["layout_identity"] = dict(document.layout_identity)
        quality["timing_trust"] = (
            final_timing_trust.as_dict()
            if final_timing_trust is not None
            else {
                "provider": source or "unknown",
                "level": "unknown",
                "reasons": ["timing trust was not evaluated"],
            }
        )
        quality["timing_candidates"] = [candidate.as_dict() for candidate in timing_candidates]
        quality["timing_fallback_reason"] = timing_fallback_reason
        quality["timing_provider_attempts"] = list(provider_attempts)
        if alignment_details:
            quality["alignment_details"] = [
                dict(item) for item in alignment_details if isinstance(item, dict)
            ]
        if isinstance(alignment_runtime, dict):
            quality["alignment_runtime"] = dict(alignment_runtime)

        try:
            self._write_quality_report(
                job=job,
                source=source,
                quality=quality,
                timing_fallback_reason=timing_fallback_reason,
            )
        except OSError as exc:
            # The validated SRT and publication ledger are already committed.
            # A diagnostic copy cannot undo that successful user artifact.
            quality["diagnostic_report_error"] = str(exc)
            quality["warnings"] = [
                *quality.get("warnings", []),
                "Subtitle quality report could not be saved; published SRT remains available",
            ]
            quality["quality_level"] = _quality_level(quality)
        return PublishedSubtitle(target_srt_path, quality)

    @staticmethod
    def _validate_readable_srt(path: Path) -> str:
        text = Path(path).read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError("published subtitle is empty")
        return text

    def _write_failure_report(
        self,
        *,
        error: SubtitlePublicationError,
        job: Job,
        chunks: Sequence[Chunk],
        document: SubtitleDocument,
        source: str,
        timing_candidates: Sequence[TimingTrustReport],
        timing_fallback_reason: str,
        timing_provider_attempts: Sequence[dict[str, object]],
    ) -> None:
        internal_dir = self.internal_root / job.id
        internal_dir.mkdir(parents=True, exist_ok=True)
        diagnostic_path = internal_dir / "subtitle_failure.json"
        source_payload = self._source_text_payload(job, chunks, document)
        raw_diagnostics = dict(error.diagnostics)
        coverage_diff = raw_diagnostics.get("coverage_diff")
        if not isinstance(coverage_diff, dict):
            expected_canonical = canonicalize_subtitle_text(
                document.source_text,
                document.language,
            )
            parser_cues = [str(value) for value in raw_diagnostics.get("srt_parser_cues", [])]
            try:
                actual_canonical = canonicalize_srt_readback(
                    source_text=document.source_text,
                    language=document.language,
                    cue_spans=[(cue.source_start, cue.source_end) for cue in document.cues],
                    parsed_texts=parser_cues,
                )
            except ValueError:
                actual_canonical = canonicalize_subtitle_text(
                    " ".join(parser_cues),
                    document.language,
                )
            coverage_diff = build_coverage_diff(
                expected_canonical,
                actual_canonical,
            )
        payload: dict[str, Any] = {
            "schema_version": 1,
            "pipeline_version": self.pipeline.version,
            "subtitle_source": "source_document",
            "timing_source": source or "unknown",
            "timing_provider": source or "unknown",
            "renderer": "fast_reliable",
            "failure_stage": raw_diagnostics.get("failure_stage", "subtitle_publish"),
            "error_type": type(error).__name__,
            "error_message": str(error),
            "part_srt_path": raw_diagnostics.get("part_srt_path"),
            "texts": {
                **{name: text[:256] for name, text in source_payload.items()},
                "publisher_cues_before_write": [
                    str(value)[:256]
                    for value in raw_diagnostics.get("publisher_cues_before_write", [])[:20]
                ],
                "srt_parser_cues": [
                    str(value)[:256] for value in raw_diagnostics.get("srt_parser_cues", [])[:20]
                ],
            },
            "text_identities": {
                name: {
                    "characters": len(text),
                    "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    "truncated": len(text) > 256,
                }
                for name, text in source_payload.items()
            },
            "diagnostic_limits": {"text_preview_characters": 256, "span_examples": 20},
            "cue_count": len(document.cues),
            "timing_source_span_count": len(document.timing_source_spans),
            "coverage_diff": coverage_diff,
            "timing_provider_source_spans": [
                {
                    "text": span.text[:256],
                    "source_start": span.source_start,
                    "source_end": span.source_end,
                    "start_ms": span.start_ms,
                    "end_ms": span.end_ms,
                }
                for span in document.timing_source_spans[:20]
            ]
            or [
                {
                    "text": document.source_text[
                        cue.source_start : min(cue.source_end, cue.source_start + 256)
                    ],
                    "source_start": cue.source_start,
                    "source_end": cue.source_end,
                    "start_ms": cue.start_ms,
                    "end_ms": cue.end_ms,
                }
                for cue in document.cues[:20]
            ],
            "cue_source_spans": [
                {
                    "cue_sequence": cue.sequence,
                    "source_start": cue.source_start,
                    "source_end": cue.source_end,
                }
                for cue in document.cues[:20]
            ],
            "timing_candidates": [candidate.as_dict() for candidate in timing_candidates],
            "timing_fallback_reason": timing_fallback_reason,
            "timing_provider_attempts": list(timing_provider_attempts),
        }
        payload["text_feature_analysis"] = {
            name: analyze_text_features(value)
            for name, value in {
                **source_payload,
                "publisher_cues_before_write": "\n".join(
                    str(value) for value in raw_diagnostics.get("publisher_cues_before_write", [])
                ),
                "srt_parser_cues": "\n".join(
                    str(value) for value in raw_diagnostics.get("srt_parser_cues", [])
                ),
            }.items()
        }
        part_path = diagnostic_path.with_suffix(".json.part")
        part_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        atomic_replace(part_path, diagnostic_path)
        coverage = payload.get("coverage_diff")
        compact_diff: dict[str, object] | None = None
        if isinstance(coverage, dict):
            compact_diff = {
                key: coverage.get(key)
                for key in (
                    "expected_characters",
                    "actual_characters",
                    "first_mismatch",
                    "edit_counts",
                    "edit_counts_exact",
                    "cause_checks",
                )
            }
        error.diagnostics.update(
            {
                "quality_level": "needs_repair",
                "subtitle_source": "source_document",
                "subtitle_renderer": "fast_reliable",
                "timing_source": source or "unknown",
                "timing_provider": source or "unknown",
                "failure_stage": payload["failure_stage"],
                "diagnostic_path": str(diagnostic_path),
                "part_srt_path": payload["part_srt_path"],
                "coverage_diff": compact_diff,
                "timing_candidates": payload["timing_candidates"],
                "timing_fallback_reason": timing_fallback_reason,
                "timing_provider_attempts": list(timing_provider_attempts),
            }
        )
        # The full originals and rejected SRT remain in their owned artifacts.
        # Do not copy entire documents into job JSON/API diagnostics as well.
        for name in ("publisher_cues_before_write", "srt_parser_cues"):
            error.diagnostics[name] = payload["texts"][name]

    @staticmethod
    def _source_text_payload(
        job: Job,
        chunks: Sequence[Chunk],
        document: SubtitleDocument,
    ) -> dict[str, str]:
        payload: dict[str, object] = {}
        if job.input_snapshot_path:
            document_path = Path(job.input_snapshot_path).with_name("source-document.json")
            if document_path.is_file():
                try:
                    loaded = json.loads(document_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        payload = loaded
                except (OSError, json.JSONDecodeError):
                    payload = {}
        source_text = document.source_text
        return {
            "original_source_text": str(payload.get("raw_text", source_text)),
            "speech_text": str(payload.get("speech_text", "".join(c.text for c in chunks))),
            "alignment_text": str(payload.get("alignment_text", source_text)),
            "subtitle_display_text": str(payload.get("subtitle_text", source_text)),
            "chunk_joined_text": "".join(chunk.text for chunk in chunks),
        }

    def _write_quality_report(
        self,
        *,
        job: Job,
        source: str,
        quality: dict[str, object],
        timing_fallback_reason: str,
    ) -> None:
        internal_dir = self.internal_root / job.id
        internal_dir.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "pipeline_version": self.pipeline.version,
            "timing_source": source,
            "renderer": quality["subtitle_renderer"],
            "cache_hit": quality["cache_hit"],
            "quality_level": quality["quality_level"],
            "timing_trust": quality["timing_trust"],
            "timing_candidates": quality["timing_candidates"],
            "timing_fallback_reason": timing_fallback_reason,
            "timing_provider_attempts": quality["timing_provider_attempts"],
            "quality": quality,
        }
        write_atomic_json(internal_dir / "subtitle_quality.json", payload)
