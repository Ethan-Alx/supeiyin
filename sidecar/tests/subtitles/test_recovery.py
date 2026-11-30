from pathlib import Path

import pytest

from supeiyin.domain.models import (
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    SubtitleStatus,
    TtsMode,
    VoiceSettings,
)
from supeiyin.subtitles.pipeline import RawTiming, TimingMappingError, map_timings, source_atoms
from supeiyin.subtitles.recovery import (
    assert_plan_is_new,
    build_recovery_plan,
    classify_subtitle_failure,
    derive_repair_windows,
)


@pytest.mark.parametrize("failure", ["layout_boundary", "storage_unavailable",
                                      "publication_locked", "runtime_unavailable"])
def test_structured_failure_drives_recovery_even_with_legacy_error_message(tmp_path, failure):
    job = make_job(tmp_path)
    job.subtitle_quality = {"failure_class": failure,
                            "timing_trust": {"level": "trusted"}}
    assert classify_subtitle_failure(job) == failure
    if failure == "layout_boundary":
        assert build_recovery_plan(job).relayout_only is True


def make_job(tmp_path: Path) -> Job:
    job = Job.new(
        JobCreate(
            display_name="recovery",
            mode=TtsMode.REST,
            language="ja-JP",
            account_id="account",
            region="southeastasia",
            voice=VoiceSettings(
                short_name="ja-JP-NanamiNeural",
                output_format=OutputFormat.WAV_24K_16BIT_MONO,
            ),
            input_path=tmp_path / "source.txt",
            output_dir=tmp_path / "output",
        )
    )
    job.status = JobStatus.COMPLETED
    job.input_sha256 = "source-hash"
    job.merged_path = tmp_path / "audio.wav"
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.error_code = "SUBTITLE_ALIGN_FAILED"
    job.error_message = "timing mapping confidence 0.63 below required 0.95"
    job.subtitle_quality = {"timing_trust": {"level": "unknown"}}
    return job


def test_untrusted_timing_selects_local_windowed_recovery(tmp_path: Path) -> None:
    job = make_job(tmp_path)

    plan = build_recovery_plan(job)

    assert classify_subtitle_failure(job) == "mapping_ambiguous"
    assert plan.provider_strategy == "local_forced_alignment"
    assert plan.force_local is True
    assert "provider" in plan.changed_dimensions


def test_identical_recovery_plan_is_rejected(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    plan = build_recovery_plan(job, force_local=True, clear_cache=True)

    with pytest.raises(ValueError, match="完全相同"):
        assert_plan_is_new(plan, {"plan_fingerprint": plan.fingerprint})


def test_completed_recovery_plan_can_be_run_again_for_manual_republish(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    plan = build_recovery_plan(job, force_local=True, clear_cache=True)

    assert_plan_is_new(
        plan,
        {"plan_fingerprint": plan.fingerprint, "outcome": "completed"},
    )


@pytest.mark.parametrize("outcome", ["cancelled", "interrupted", "pending", "running"])
def test_unfinished_recovery_is_not_a_deterministic_failure(tmp_path, outcome):
    plan = build_recovery_plan(make_job(tmp_path), force_local=True)
    assert_plan_is_new(plan, {"plan_fingerprint": plan.fingerprint, "outcome": outcome})


def test_gap_recovery_keeps_audio_context_and_source_context_paired():
    source = "alpha ZZZ omega"
    with pytest.raises(TimingMappingError) as caught:
        map_timings(
            source_atoms(source, "en"),
            [RawTiming("alpha", 0, 1000), RawTiming("omega", 1000, 2000)],
            audio_duration_ms=2000,
            minimum_confidence=0.7,
        )
    windows = derive_repair_windows(
        {"mapping_failure": caught.value.diagnostics},
        source_length=len(source),
        audio_duration_ms=2000,
    )
    assert windows == (
        {
            "sequence": 1,
            "audio_start_ms": 0,
            "audio_end_ms": 2000,
            "source_start": 0,
            "source_end": len(source),
        },
    )


def test_srt_validation_failure_is_not_misclassified_as_file_lock(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    job.error_code = "SUBTITLE_ALIGN_FAILED"
    job.error_message = "subtitle validation failed: dangling punctuation or quote"
    job.subtitle_quality = {"failure_stage": "srt_validation"}

    assert classify_subtitle_failure(job) == "layout_boundary"


def test_layout_failure_with_trusted_timing_automatically_relayouts_only(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    job.error_message = "subtitle validation failed: dangling punctuation or quote"
    job.subtitle_quality = {"timing_trust": {"level": "trusted"}}

    plan = build_recovery_plan(job)

    assert plan.executable is True
    assert plan.relayout_only is True
    assert plan.provider_strategy == "reuse_trusted_timing"
    assert plan.changed_dimensions == ("layout_strategy",)


def test_unverified_mismatch_requires_distinct_alignment_instead_of_blocking(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    job.error_message = "source/audio mismatch at source offset 977"

    plan = build_recovery_plan(job)

    assert plan.executable is True
    assert plan.required_action == ""
    assert plan.force_local is True
    assert "provider" in plan.changed_dimensions


def test_runtime_failure_requires_runtime_repair_before_alignment_retry(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    job.error_message = "runtime unavailable: torch DLL import failed"

    blocked = build_recovery_plan(job)
    after_repair = build_recovery_plan(
        job,
        force_local=True,
        runtime_identity="runtime-repaired-v2",
    )

    assert blocked.executable is False
    assert blocked.required_action == "repair_runtime"
    assert after_repair.executable is True
    assert after_repair.force_local is True
    assert "runtime" in after_repair.changed_dimensions


def test_recovery_fingerprint_uses_audio_content_hash(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    job.merged_path.write_bytes(b"audio-a")
    first = build_recovery_plan(job, force_local=True)
    original_stat = job.merged_path.stat()

    job.merged_path.write_bytes(b"audio-b")
    # Preserve size and mtime to prove that file metadata is not the identity.
    import os

    os.utime(
        job.merged_path,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    second = build_recovery_plan(job, force_local=True)

    assert first.fingerprint != second.fingerprint


def test_recovery_fingerprint_changes_when_repair_window_changes(tmp_path: Path) -> None:
    job = make_job(tmp_path)

    first = build_recovery_plan(
        job,
        force_local=True,
        low_confidence_only=True,
        repair_windows=(
            {
                "sequence": 2,
                "audio_start_ms": 10_000,
                "audio_end_ms": 20_000,
                "source_start": 100,
                "source_end": 180,
            },
        ),
    )
    second = build_recovery_plan(
        job,
        force_local=True,
        low_confidence_only=True,
        repair_windows=(
            {
                "sequence": 2,
                "audio_start_ms": 20_000,
                "audio_end_ms": 30_000,
                "source_start": 180,
                "source_end": 260,
            },
        ),
    )

    assert first.fingerprint != second.fingerprint
    assert "scope" in first.changed_dimensions


def test_cache_clear_alone_does_not_create_a_new_recovery_plan(tmp_path: Path) -> None:
    job = make_job(tmp_path)

    without_clear = build_recovery_plan(job, force_local=True, clear_cache=False)
    with_clear = build_recovery_plan(job, force_local=True, clear_cache=True)

    assert without_clear.fingerprint == with_clear.fingerprint
    assert "cache" not in with_clear.changed_dimensions


def test_recovery_fingerprint_tracks_timing_and_runtime_identity(tmp_path: Path) -> None:
    job = make_job(tmp_path)

    first = build_recovery_plan(
        job,
        force_local=True,
        timing_identity="timing-a",
        runtime_identity="runtime-a",
    )
    second = build_recovery_plan(
        job,
        force_local=True,
        timing_identity="timing-b",
        runtime_identity="runtime-a",
    )
    third = build_recovery_plan(
        job,
        force_local=True,
        timing_identity="timing-b",
        runtime_identity="runtime-b",
    )

    assert first.fingerprint != second.fingerprint
    assert second.fingerprint != third.fingerprint


@pytest.mark.parametrize("legacy_mapping", [False, True])
@pytest.mark.parametrize("earlier_source", [False, True])
def test_repair_windows_use_spoken_context_and_merge_overlaps(
    legacy_mapping, earlier_source,
) -> None:
    windows = derive_repair_windows(
        {
            "large_gap_examples": [
                {
                    "chunk_sequence": 2,
                    "start_ms": 20_000,
                    "end_ms": 27_000,
                    "context_start_ms": 18_000,
                    "context_end_ms": 29_000,
                    "source_start": 100,
                    "source_end": 180,
                },
                {
                    "chunk_sequence": 2,
                    "start_ms": 28_000,
                    "end_ms": 34_000,
                    "context_start_ms": 27_000,
                    "context_end_ms": 36_000,
                    "source_start": 90 if earlier_source else 170,
                    "source_end": 250,
                },
            ],
            "mapping_failure": {"repair_window": {"source_start": 100, "source_end": 180}}
            if legacy_mapping else {},
        },
        audio_duration_ms=50_000,
        source_length=300,
    )

    assert windows == (
        {
            "sequence": 2,
            "audio_start_ms": 18_000,
            "audio_end_ms": 36_000,
            "source_start": 90 if earlier_source else 100,
            "source_end": 250,
        },
    )


def test_legacy_gap_evidence_without_source_spans_is_not_guessed() -> None:
    assert (
        derive_repair_windows(
            {"large_gap_examples": [{"start_ms": 10_000, "end_ms": 20_000}]},
            audio_duration_ms=30_000,
            source_length=100,
        )
        == ()
    )


def test_unpaired_legacy_mapping_window_does_not_guess_audio_context() -> None:
    windows = derive_repair_windows(
        {
            "mapping_failure": {
                "failure_kind": "continuous_unmatched_run",
                "repair_window": {
                    "sequence": 1,
                    "source_start": 3000,
                    "source_end": 3978,
                    "left_anchor_end_ms": 40_000,
                    "right_anchor_start_ms": 40_000,
                },
            }
        },
        audio_duration_ms=90_000,
        source_length=12_000,
    )

    assert windows == ()
