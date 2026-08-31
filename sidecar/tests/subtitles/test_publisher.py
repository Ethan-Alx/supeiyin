from __future__ import annotations

import json
from pathlib import Path

import pytest

from supeiyin.domain.models import (
    Chunk,
    Job,
    JobCreate,
    OutputFormat,
    TtsMode,
    VoiceSettings,
)
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.pipeline import (
    SubtitleCue,
    SubtitleDocument,
    SubtitlePipeline,
    SubtitleQuality,
)
from supeiyin.subtitles.publisher import SubtitlePublisher
from supeiyin.subtitles.timing_trust import evaluate_timing_trust


def _job(tmp_path: Path) -> Job:
    source = tmp_path / "story.txt"
    source.write_text("placeholder", encoding="utf-8")
    return Job.new(
        JobCreate(
            display_name="story",
            mode=TtsMode.BATCH,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyMultilingualNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )


def test_publisher_writes_srt_and_internal_quality_report(tmp_path: Path) -> None:
    job = _job(tmp_path)
    repository = Repository(tmp_path / "jobs.db")
    repository.create_job(job)
    source = "First sentence. Second sentence."
    chunks = [
        Chunk.from_text(job.id, 1, "First sentence.", "settings"),
        Chunk.from_text(job.id, 2, " Second sentence.", "settings"),
    ]
    chunks[0].duration_ms = 1_000
    chunks[1].duration_ms = 2_000
    cues = (
        SubtitleCue(1, "First sentence.", 0, 15, 0, 1_000),
        SubtitleCue(2, " Second sentence.", 15, len(source), 3_600, 5_000),
    )
    quality = SubtitleQuality(
        mapping_confidence=1.0,
        source_coverage=1.0,
        cue_count=2,
        word_split_count=0,
        overlap_count=0,
        flash_count=0,
        max_chars=17,
        min_duration_ms=1_000,
        max_duration_ms=1_400,
        large_gap_count=1,
        max_gap_ms=2_600,
        large_gap_examples=(
            {
                "start_ms": 1_000,
                "end_ms": 3_600,
                "gap_ms": 2_600,
                "before": "First sentence.",
                "after": "Second sentence.",
            },
        ),
        max_cps=12.0,
        warnings=("1 large subtitle timing gap(s) detected; max_gap_ms=2600",),
        quality_level="review",
        hard_issue_count=0,
        hard_issues=(),
        quality_issues=(),
    )
    document = SubtitleDocument(
        source_text=source,
        language="en-US",
        audio_duration_ms=5_000,
        cues=cues,
        quality=quality,
    )
    trust = evaluate_timing_trust(
        provider="azure_word_boundary",
        source_text=source,
        timings=[],
        audio_duration_ms=5_000,
    )

    published = SubtitlePublisher(
        internal_root=tmp_path / "internal",
        pipeline=SubtitlePipeline(),
        artifact_publisher=ArtifactPublisher(repository),
    ).publish(
        job=job,
        chunks=chunks,
        document=document,
        srt_path=tmp_path / "output" / "story.srt",
        source="azure_word_boundary",
        message="Azure word boundary mapped to original source",
        final_timing_trust=trust,
        timing_candidates=(trust,),
        timing_fallback_reason="",
    )

    assert published.srt_path.is_file()
    assert published.quality["quality_level"] == "review"
    assert published.quality["subtitle_renderer"] == "fast_reliable"
    assert published.quality["large_gap_examples"][0]["chunk_sequence"] == 1
    report = json.loads(
        (tmp_path / "internal" / job.id / "subtitle_quality.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["pipeline_version"] == SubtitlePipeline.version
    assert report["timing_source"] == "azure_word_boundary"
    assert report["quality"]["quality_level"] == "review"
    assert report["quality"]["timing_candidates"][0]["provider"] == "azure_word_boundary"
    publications = repository.list_artifact_publications(job.id)
    assert len(publications) == 1
    assert publications[0]["artifact_kind"] == "subtitle"
    assert publications[0]["state"] == "completed"


def test_publisher_failure_preserves_part_and_internal_coverage_diagnostics(
    tmp_path: Path,
) -> None:
    job = _job(tmp_path)
    source = '"Expected?" after.'
    snapshot = tmp_path / "internal-source" / "input.txt"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text(source, encoding="utf-8")
    snapshot.with_name("source-document.json").write_text(
        json.dumps(
            {
                "raw_text": source,
                "speech_text": '"Expected?" after.',
                "alignment_text": '"Expected?" after.',
                "subtitle_text": source,
            }
        ),
        encoding="utf-8",
    )
    job.input_snapshot_path = snapshot
    chunks = [Chunk.from_text(job.id, 1, source, "settings")]
    chunks[0].duration_ms = 2_000
    cue = SubtitleCue(1, '"Xxpected?" after.', 0, len(source), 0, 2_000)
    quality = SubtitleQuality(
        mapping_confidence=1.0,
        source_coverage=1.0,
        cue_count=1,
        word_split_count=0,
        overlap_count=0,
        flash_count=0,
        max_chars=len(cue.text),
        min_duration_ms=2_000,
        max_duration_ms=2_000,
        large_gap_count=0,
        max_gap_ms=0,
        large_gap_examples=(),
        max_cps=0.0,
        warnings=(),
        quality_level="publishable",
        hard_issue_count=0,
        hard_issues=(),
        quality_issues=(),
    )
    document = SubtitleDocument(
        source_text=source,
        language="en-US",
        audio_duration_ms=2_000,
        cues=(cue,),
        quality=quality,
    )
    output = tmp_path / "output" / "broken.srt"
    trust = evaluate_timing_trust(
        provider="azure_word_boundary",
        source_text=source,
        timings=[],
        audio_duration_ms=2_000,
    )

    with pytest.raises(ValueError, match="source text coverage changed") as captured:
        SubtitlePublisher(
            internal_root=tmp_path / "internal",
            pipeline=SubtitlePipeline(),
        ).publish(
            job=job,
            chunks=chunks,
            document=document,
            srt_path=output,
            source="azure_word_boundary",
            message="Azure word boundary mapped to original source",
            final_timing_trust=trust,
            timing_candidates=(trust,),
            timing_fallback_reason="",
        )

    assert output.with_suffix(".srt.part").is_file()
    assert not output.exists()
    report_path = tmp_path / "internal" / job.id / "subtitle_failure.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert captured.value.diagnostics["diagnostic_path"] == str(report_path)
    assert report["failure_stage"] == "srt_readback_coverage"
    assert report["timing_source"] == "azure_word_boundary"
    assert report["renderer"] == "fast_reliable"
    assert report["texts"]["original_source_text"] == source
    assert report["texts"]["speech_text"] == source
    assert report["texts"]["alignment_text"] == source
    assert report["texts"]["subtitle_display_text"] == source
    assert report["texts"]["chunk_joined_text"] == source
    assert report["texts"]["publisher_cues_before_write"] == ['"Xxpected?" after.']
    assert report["texts"]["srt_parser_cues"] == ['"Xxpected?" after.']
    diff = report["coverage_diff"]
    assert diff["expected_canonical_text"] == source
    assert diff["actual_canonical_text"] == '"Xxpected?" after.'
    assert diff["first_mismatch"]["expected"]["code_point"] == "U+0045"
    assert diff["first_mismatch"]["actual"]["code_point"] == "U+0058"
    assert diff["edit_counts"] == {
        "missing": 0,
        "added": 0,
        "replaced": 1,
    }
    assert report["timing_provider_source_spans"] == [
        {
            "text": source,
            "source_start": 0,
            "source_end": len(source),
            "start_ms": 0,
            "end_ms": 2_000,
        }
    ]
    assert report["cue_source_spans"] == [
        {"cue_sequence": 1, "source_start": 0, "source_end": len(source)}
    ]
    assert report["text_feature_analysis"]["original_source_text"]["crlf_count"] == 0
    assert report["text_feature_analysis"]["original_source_text"]["straight_quote_count"] == 2
