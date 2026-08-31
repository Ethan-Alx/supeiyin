from __future__ import annotations

import json
from pathlib import Path

import pytest

from supeiyin.alignment.runner import AlignmentResult
from supeiyin.domain.models import Chunk, Job, JobCreate, OutputFormat, TtsMode, VoiceSettings
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline, TimingMappingError
from supeiyin.subtitles.service import SubtitleGenerationError, SubtitleService


def make_job(tmp_path: Path, *, language: str = "en-US") -> Job:
    source = tmp_path / "story.txt"
    source.write_text("placeholder", encoding="utf-8")
    return Job.new(
        JobCreate(
            display_name="story",
            mode=TtsMode.BATCH,
            language=language,
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name=(
                    "de-DE-KatjaNeural"
                    if language.lower().startswith("de")
                    else "en-US-JennyMultilingualNeural"
                ),
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )


def make_chunk(job: Job, tmp_path: Path, sequence: int, text: str, duration_ms: int) -> Chunk:
    chunk = Chunk.from_text(job.id, sequence, text, "settings")
    chunk.duration_ms = duration_ms
    chunk.output_path = tmp_path / "chunks" / f"{sequence:04d}.mp3"
    chunk.output_path.parent.mkdir(parents=True, exist_ok=True)
    chunk.output_path.write_bytes(b"audio")
    return chunk


def test_source_document_snapshot_is_authoritative_over_chunk_text(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    snapshot = tmp_path / "source" / "input.txt"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text("Raw subtitle source.", encoding="utf-8")
    snapshot.with_name("source-document.json").write_text(
        json.dumps({"subtitle_text": "Original spacing stays."}),
        encoding="utf-8",
    )
    job.input_snapshot_path = snapshot
    chunk = Chunk.from_text(job.id, 1, "Cleanedspacingstays", "settings")

    assert SubtitleService._source_text_for_job(job, [chunk]) == "Original spacing stays."


@pytest.mark.asyncio
async def test_azure_word_boundaries_and_forced_alignment_share_the_same_renderer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = make_job(tmp_path)
    text = "The receipt stayed inside the pocket."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": word, "AudioOffset": index * 6_000_000, "Duration": 5_000_000}
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )

    alignment_calls = 0

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            nonlocal alignment_calls
            alignment_calls += 1
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 600, (index + 1) * 600)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="local timing",
            )

    service = SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    )
    publisher_calls: list[tuple[int, str]] = []
    original_publish = service.publisher.publish

    def publish_spy(**kwargs):
        publisher_calls.append((id(service.publisher), str(kwargs["source"])))
        return original_publish(**kwargs)

    monkeypatch.setattr(service.publisher, "publish", publish_spy)
    result = await service.generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )
    local_result = await service.generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story-local.srt",
        azure_word_paths={1: word_path},
        force_local=True,
    )

    assert result.source == "azure_word_boundary"
    assert result.srt_path.is_file()
    assert "pocket." in result.srt_path.read_text(encoding="utf-8")
    assert result.quality["source_coverage"] == 1.0
    assert result.quality["subtitle_renderer"] == "fast_reliable"
    assert result.quality["quality_level"] in {"publishable", "review"}
    assert result.quality["timing_trust"]["level"] == "trusted"
    assert result.quality["timing_trust"]["provider"] == "azure_word_boundary"
    assert result.quality["timing_trust"]["anchor_count"] == len(text.split())
    assert result.quality["timing_fallback_reason"] == ""
    assert local_result.source == "local_forced_alignment"
    assert local_result.quality["subtitle_renderer"] == "fast_reliable"
    assert publisher_calls == [
        (id(service.publisher), "azure_word_boundary"),
        (id(service.publisher), "local_forced_alignment"),
    ]
    assert alignment_calls == 1


@pytest.mark.asyncio
async def test_german_synthesis_word_boundaries_publish_original_german_srt(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="de-DE")
    text = "Frau Dr. Weber prüft die Überweisung in München."
    chunk = make_chunk(job, tmp_path, 1, text, 8_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": word,
                        "AudioOffset": index * 8_000_000,
                        "Duration": 7_000_000,
                    }
                    for index, word in enumerate(text.split())
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class AlignmentMustNotRun:
        async def align_job(self, **_kwargs):
            raise AssertionError("trusted German Azure timing must not force local alignment")

    result = await SubtitleService(
        alignment_runner=AlignmentMustNotRun(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "german.srt",
        azure_word_paths={1: word_path},
    )

    srt = result.srt_path.read_text(encoding="utf-8")
    assert result.source == "azure_word_boundary"
    assert result.quality["source_coverage"] == 1.0
    assert result.quality["word_split_count"] == 0
    assert result.quality["overlap_count"] == 0
    assert "Dr. Weber" in srt
    assert "Überweisung" in srt
    assert "München" in srt


@pytest.mark.asyncio
async def test_relayout_only_reuses_complete_azure_timing_without_alignment(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The receipt stayed inside the pocket."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": word, "AudioOffset": index * 6_000_000, "Duration": 5_000_000}
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )

    class AlignmentMustNotRun:
        async def align_job(self, **_kwargs):
            raise AssertionError("relayout-only must not run forced alignment")

    result = await SubtitleService(
        alignment_runner=AlignmentMustNotRun(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
        relayout_only=True,
    )

    assert result.source == "azure_word_boundary"
    assert result.srt_path.is_file()


@pytest.mark.asyncio
async def test_relayout_only_requires_reusable_timing(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The receipt stayed inside the pocket."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)

    class AlignmentMustNotRun:
        async def align_job(self, **_kwargs):
            raise AssertionError("relayout-only must fail before forced alignment")

    with pytest.raises(SubtitleGenerationError, match="relayout requires complete trusted timing"):
        await SubtitleService(
            alignment_runner=AlignmentMustNotRun(),
            internal_root=tmp_path / "internal",
        ).generate(
            job=job,
            chunks=[chunk],
            merged_path=tmp_path / "merged.mp3",
            srt_path=tmp_path / "output" / "story.srt",
            azure_word_paths={},
            relayout_only=True,
        )


@pytest.mark.asyncio
async def test_azure_same_start_punctuation_does_not_force_local_alignment(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "No, Nico said, you will find it."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": "No", "AudioOffset": 0, "Duration": 10_000_000},
                    {"Text": ",", "AudioOffset": 10_000_000},
                    {"Text": "Nico", "AudioOffset": 10_000_000, "Duration": 800_000},
                    {"Text": "said", "AudioOffset": 17_000_000, "Duration": 8_000_000},
                    {"Text": ",", "AudioOffset": 25_000_000},
                    {"Text": "you", "AudioOffset": 25_000_000, "Duration": 900_000},
                    {"Text": "will", "AudioOffset": 31_000_000, "Duration": 8_000_000},
                    {"Text": "find", "AudioOffset": 39_000_000, "Duration": 8_000_000},
                    {"Text": "it", "AudioOffset": 47_000_000, "Duration": 2_000_000},
                    {"Text": ".", "AudioOffset": 49_000_000},
                ]
            }
        ),
        encoding="utf-8",
    )

    class AlignmentMustNotRun:
        async def align_job(self, **_kwargs):
            raise AssertionError("same-start punctuation should not reject Azure timing")

    result = await SubtitleService(
        alignment_runner=AlignmentMustNotRun(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert result.source == "azure_word_boundary"
    assert result.quality["timing_trust"]["level"] == "trusted"
    assert result.quality["timing_trust"]["monotonic_violation_count"] == 0
    assert result.quality["timing_fallback_reason"] == ""


@pytest.mark.asyncio
async def test_force_local_rebuild_skips_valid_azure_word_boundaries(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The local rebuild must use forced alignment."
    chunk = make_chunk(job, tmp_path, 1, text, 12_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": word, "AudioOffset": index * 7_000_000, "Duration": 5_000_000}
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )
    received_options: list[tuple[bool, bool, bool]] = []

    class FakeAlignment:
        async def align_job(
            self,
            *,
            clear_cache: bool = False,
            low_confidence_only: bool = False,
            whole_document: bool = False,
            **_kwargs,
        ):
            received_options.append((clear_cache, low_confidence_only, whole_document))
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 700, (index + 1) * 700)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="aligned",
                details=(
                    {
                        "sequence": 1,
                        "mapping_confidence": 0.991,
                        "longest_unmatched_run": 3,
                        "checkpoint_reused": False,
                    },
                ),
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
        force_local=True,
        clear_cache=True,
        low_confidence_only=True,
    )

    assert received_options == [(True, True, True)]
    assert result.source == "local_forced_alignment"
    assert result.quality["alignment_details"] == [
        {
            "sequence": 1,
            "mapping_confidence": 0.991,
            "longest_unmatched_run": 3,
            "checkpoint_reused": False,
        }
    ]


@pytest.mark.asyncio
async def test_untrusted_chunk_alignment_retries_with_whole_document_source(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="ko-KR")
    original = "박씨 집안의 시아버지는 여러 해 동안 시어머니를 때리고 욕했다."
    source_path = tmp_path / "original.txt"
    source_path.write_text(original, encoding="utf-8")
    job.subtitle_source_path = source_path
    chunk = make_chunk(
        job,
        tmp_path,
        1,
        "박씨집안의시아버지는여러해동안시어머니를때리고욕했다.",
        8_000,
    )
    calls: list[bool] = []

    class FakeAlignment:
        async def align_job(self, *, whole_document: bool = False, **_kwargs):
            calls.append(whole_document)
            if not whole_document:
                return AlignmentResult(
                    timings=(RawTiming("엉뚱한", 0, 500),),
                    source="local_forced_alignment",
                    message="bad chunk alignment",
                )
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 800, (index + 1) * 800)
                    for index, word in enumerate(original.split())
                ),
                source="local_forced_alignment",
                message="whole document alignment",
                details=(
                    {
                        "sequence": 1,
                        "mapping_confidence": 0.995,
                        "longest_unmatched_run": 0,
                        "alignment_seconds": 2.1,
                    },
                ),
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={},
    )

    assert calls == [False, True]
    assert result.source == "local_forced_alignment"
    assert result.srt_path.is_file()
    assert result.quality["timing_fallback_reason"]


@pytest.mark.asyncio
async def test_scoped_recovery_does_not_expand_to_whole_document(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="ja-JP")
    text = "異常な窓だけを再処理します。"
    chunk = make_chunk(job, tmp_path, 1, text, 8_000)
    calls: list[bool] = []

    class FakeAlignment:
        async def align_job(self, *, whole_document: bool = False, **_kwargs):
            calls.append(whole_document)
            return AlignmentResult(
                timings=(RawTiming("一致しない", 0, 500),),
                source="local_forced_alignment",
                message="scoped alignment remained untrusted",
            )

    with pytest.raises(
        SubtitleGenerationError,
        match="full-document alignment was not started",
    ):
        await SubtitleService(
            alignment_runner=FakeAlignment(),
            internal_root=tmp_path / "internal",
        ).generate(
            job=job,
            chunks=[chunk],
            merged_path=tmp_path / "merged.mp3",
            srt_path=tmp_path / "output" / "story.srt",
            azure_word_paths={},
            low_confidence_only=True,
            retry_sequences={1},
        )

    assert calls == [False]


@pytest.mark.asyncio
async def test_missing_word_json_uses_forced_alignment_instead_of_estimation(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The pocket cannot be split into poc and ket."
    chunk = make_chunk(job, tmp_path, 1, text, 12_000)
    calls = 0

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            nonlocal calls
            calls += 1
            words = text.split()
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 700, (index + 1) * 700)
                    for index, word in enumerate(words)
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    service = SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    )
    result = await service.generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={},
    )

    assert calls == 1
    assert result.source == "local_forced_alignment"
    assert "poc\n\n" not in result.srt_path.read_text(encoding="utf-8")
    assert result.quality["subtitle_renderer"] == "fast_reliable"
    assert result.quality["cache_hit"] is False
    assert (tmp_path / "internal" / job.id / "subtitle_quality.json").is_file()
    assert not list((tmp_path / "output").glob("*.json"))


@pytest.mark.asyncio
async def test_subtitle_source_path_preserves_readable_original_spacing(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="en-US")
    original = "Title: The Family\n\nCouncil forced the mafia boss to step down."
    source_path = tmp_path / "subtitle-source.txt"
    source_path.write_text(original, encoding="utf-8")
    job.subtitle_source_path = source_path
    chunk = make_chunk(
        job,
        tmp_path,
        1,
        "Title:TheFamily Councilforcedthemafiabosstostepdown.",
        8_000,
    )

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=(
                    RawTiming("Title:TheFamily", 0, 1_400),
                    RawTiming("Councilforcedthemafiabosstostepdown.", 1_400, 8_000),
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={},
    )

    srt = result.srt_path.read_text(encoding="utf-8")
    text_lines = [
        line
        for line in srt.splitlines()
        if line.strip() and "-->" not in line and not line.strip().isdigit()
    ]
    flattened = " ".join(text_lines)
    assert "Title: The Family" in srt
    assert "Council forced the mafia boss" in flattened
    assert "Title:TheFamily" not in srt


def test_input_snapshot_is_authoritative_when_chunk_text_was_transformed(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="en-US")
    original = "Title: The Family\n\nCouncil forced the mafia boss to step down."
    snapshot_path = tmp_path / "jobs" / "story" / "input.txt"
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(original, encoding="utf-8")
    job.input_snapshot_path = snapshot_path
    chunk = make_chunk(
        job,
        tmp_path,
        1,
        "Title:TheFamily Councilforcedthemafiabosstostepdown.",
        8_000,
    )

    assert SubtitleService._source_text_for_job(job, [chunk]) == original


@pytest.mark.asyncio
async def test_invalid_azure_mapping_falls_back_to_forced_alignment(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    text = "Original source text must remain unchanged."
    chunk = make_chunk(job, tmp_path, 1, text, 5_000)
    word_path = tmp_path / "bad.word.json"
    word_path.write_text(
        '{"WordBoundary":[{"Text":"unrelated","AudioOffset":0,"Duration":1000}]}',
        encoding="utf-8",
    )

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 700, (index + 1) * 700)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert result.source == "local_forced_alignment"


@pytest.mark.asyncio
async def test_invalid_azure_timeline_falls_back_to_forced_alignment(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    text = "Every word remains.\n\nOriginal text stays.\n\nNothing is omitted."
    chunk = make_chunk(job, tmp_path, 1, text, 6_000)
    word_path = tmp_path / "flash.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {"Text": word, "AudioOffset": 59_000_000, "Duration": 100_000}
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )
    calls = 0

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            nonlocal calls
            calls += 1
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 700, (index + 1) * 700)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="aligned",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert calls == 1
    assert result.source == "local_forced_alignment"


@pytest.mark.asyncio
async def test_sparse_long_form_azure_anchor_falls_back_to_forced_alignment(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    words = [f"word{index}" for index in range(200)]
    text = " ".join(words)
    duration_ms = 600_000
    chunk = make_chunk(job, tmp_path, 1, text, duration_ms)
    word_path = tmp_path / "sparse.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": text,
                        "AudioOffset": 0,
                        "Duration": duration_ms * 10_000,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    calls = 0

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            nonlocal calls
            calls += 1
            step_ms = duration_ms // len(words)
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * step_ms, (index + 1) * step_ms)
                    for index, word in enumerate(words)
                ),
                source="local_forced_alignment",
                message="aligned after Azure timing trust rejection",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert calls == 1
    assert result.source == "local_forced_alignment"
    assert result.quality["timing_fallback_reason"]
    trust = result.quality["timing_trust"]
    assert trust["level"] == "trusted"
    assert trust["provider"] == "local_forced_alignment"
    rejected = result.quality["timing_candidates"][0]
    assert rejected["level"] == "untrusted"
    assert rejected["anchor_count"] == 1
    assert rejected["anchors_per_minute"] < 1


@pytest.mark.asyncio
async def test_only_untrusted_azure_chunks_use_local_alignment(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    first_text = " ".join(f"first{index}" for index in range(120))
    second_words = [f"second{index}" for index in range(120)]
    second_text = " ".join(second_words)
    first = make_chunk(job, tmp_path, 1, first_text, 120_000)
    second = make_chunk(job, tmp_path, 2, second_text, 120_000)
    first_word_path = tmp_path / "0001.word.json"
    first_word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": word,
                        "AudioOffset": index * 10_000_000,
                        "Duration": 8_000_000,
                    }
                    for index, word in enumerate(first_text.split())
                ]
            }
        ),
        encoding="utf-8",
    )
    second_word_path = tmp_path / "0002.word.json"
    second_word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": second_text,
                        "AudioOffset": 0,
                        "Duration": 120_000 * 10_000,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    received_sequences: list[list[int]] = []

    class FakeAlignment:
        async def align_job(self, *, chunks: list[Chunk], **_kwargs):
            received_sequences.append([chunk.sequence for chunk in chunks])
            step_ms = 120_000 // len(second_words)
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * step_ms, (index + 1) * step_ms)
                    for index, word in enumerate(second_words)
                ),
                source="local_forced_alignment",
                message="aligned only the rejected chunk",
                details=(
                    {
                        "sequence": 2,
                        "duration_ms": 120_000,
                        "mapping_confidence": 1.0,
                        "longest_unmatched_run": 0,
                    },
                ),
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
    ).generate(
        job=job,
        chunks=[first, second],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: first_word_path, 2: second_word_path},
    )

    assert received_sequences == [[2]]
    assert result.source == "hybrid_azure_local_alignment"
    assert result.quality["timing_trust"]["level"] == "trusted"
    assert result.quality["timing_trust"]["provider"] == "hybrid_azure_local_alignment"
    assert result.quality["timing_fallback_reason"]


@pytest.mark.asyncio
async def test_azure_publish_gate_rejection_records_reason_and_uses_local_alignment(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path, language="ko-KR")
    text = "나는 옆에서 젓가락으로 갈비 한 점을 건드리며 맞은편을 보았다."
    chunk = make_chunk(job, tmp_path, 1, text, 12_000)
    word_path = tmp_path / "0001.word.json"
    word_path.write_text(
        json.dumps(
            {
                "WordBoundary": [
                    {
                        "Text": word,
                        "AudioOffset": index * 10_000_000,
                        "Duration": 8_000_000,
                    }
                    for index, word in enumerate(text.split())
                ]
            }
        ),
        encoding="utf-8",
    )

    class RejectFirstBuildPipeline(SubtitlePipeline):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def build(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ValueError(
                    "subtitle validation failed: cue quality hard gate: "
                    "#1 extreme_reading_speed cps=106.8"
                )
            return super().build(**kwargs)

    class FakeAlignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 1_500, (index + 1) * 1_500)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="aligned after publish gate rejection",
            )

    result = await SubtitleService(
        alignment_runner=FakeAlignment(),
        internal_root=tmp_path / "internal",
        pipeline=RejectFirstBuildPipeline(),
    ).generate(
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
        srt_path=tmp_path / "output" / "story.srt",
        azure_word_paths={1: word_path},
    )

    assert result.source == "local_forced_alignment"
    assert "cue quality hard gate" in result.quality["timing_fallback_reason"]


@pytest.mark.asyncio
async def test_alignment_failure_does_not_leave_partial_srt(tmp_path: Path) -> None:
    job = make_job(tmp_path)
    chunk = make_chunk(job, tmp_path, 1, "Audio remains available.", 4_000)
    srt_path = tmp_path / "output" / "story.srt"

    class BrokenAlignment:
        async def align_job(self, **_kwargs):
            raise RuntimeError("alignment runtime unavailable")

    service = SubtitleService(
        alignment_runner=BrokenAlignment(),
        internal_root=tmp_path / "internal",
    )
    with pytest.raises(RuntimeError, match="runtime unavailable") as caught:
        await service.generate(
            job=job,
            chunks=[chunk],
            merged_path=tmp_path / "merged.mp3",
            srt_path=srt_path,
            azure_word_paths={},
        )

    diagnostics = getattr(caught.value, "diagnostics", None)
    assert diagnostics
    assert diagnostics["timing_fallback_reason"] == "Azure word boundary files are unavailable"
    assert diagnostics["timing_candidates"] == []
    assert not srt_path.exists()
    assert not srt_path.with_suffix(".srt.part").exists()


@pytest.mark.asyncio
async def test_mapping_failure_diagnostics_survive_service_recovery_wrapping(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    text = "The repeated paragraph requires a bounded recovery window."
    chunk = make_chunk(job, tmp_path, 1, text, 8_000)
    mapping_evidence = {
        "failure_kind": "continuous_unmatched_run",
        "first_unmatched_canonical_offset": 2500,
        "longest_unmatched_run": 977,
        "maximum_unmatched_run": 256,
        "requires_audio_verification": True,
    }

    class MappingFailurePipeline(SubtitlePipeline):
        def build(self, **_kwargs):
            raise TimingMappingError(
                "timing mapping contains a continuous unmatched source run of 977 characters",
                diagnostics=mapping_evidence,
            )

    class ValidAlignment:
        async def align_job(self, **_kwargs):
            return AlignmentResult(
                timings=tuple(
                    RawTiming(word, index * 1_000, (index + 1) * 1_000)
                    for index, word in enumerate(text.split())
                ),
                source="local_forced_alignment",
                message="valid timing candidate",
            )

    with pytest.raises(SubtitleGenerationError) as captured:
        await SubtitleService(
            alignment_runner=ValidAlignment(),
            internal_root=tmp_path / "internal",
            pipeline=MappingFailurePipeline(),
        ).generate(
            job=job,
            chunks=[chunk],
            merged_path=tmp_path / "merged.mp3",
            srt_path=tmp_path / "output" / "story.srt",
            azure_word_paths={},
        )

    assert captured.value.diagnostics["mapping_failure"] == mapping_evidence
    assert captured.value.diagnostics["first_failure"] == {
        "failure_kind": "continuous_unmatched_run",
        "source_canonical_offset": 2500,
        "unmatched_canonical_characters": 977,
    }
