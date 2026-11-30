import hashlib
import json
import os
from pathlib import Path

import pytest

from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import (
    AzureAccount,
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    TtsMode,
    VoiceSettings,
)
from supeiyin.engine.preparer import JobPreparer
from supeiyin.persistence.repository import Repository
from supeiyin.text.splitter import SplitProfile


@pytest.mark.parametrize("mode", [TtsMode.REST, TtsMode.BATCH])
@pytest.mark.parametrize("interruption", ["snapshot", "chunks", "source_metadata", "source_json"])
def test_preparer_resumes_interrupted_preparation_without_replacing_the_accepted_manuscript(
    tmp_path, monkeypatch, mode, interruption,
):
    text = "Original spacing stays.\n\nSecond paragraph. " * 400
    source = tmp_path / "story.txt"
    source.write_text(text, encoding="utf-8")
    job = Job.new(JobCreate(
        display_name="interrupted preparation", mode=mode, language="en-US",
        account_id="test", region="local", input_path=source, output_dir=tmp_path / "output",
        voice=VoiceSettings(short_name="en-US-JennyNeural",
                            output_format=OutputFormat.MP3_24K_160K),
    ))
    job.transition(JobStatus.QUEUED)

    class ProcessExit(BaseException):
        pass

    class InterruptedRepository(Repository):
        def add_chunks(self, *args, **kwargs):
            super().add_chunks(*args, **kwargs)
            if interruption == "chunks":
                raise ProcessExit()

        def save_source_document(self, *args, **kwargs):
            super().save_source_document(*args, **kwargs)
            if interruption == "source_metadata":
                raise ProcessExit()

    repository = InterruptedRepository(tmp_path / "jobs.db")
    repository.create_job(job)
    replace = os.replace

    def exit_after_publish(before, after):
        replace(before, after)
        if Path(after).name == {
            "snapshot": "input.txt", "source_json": "source-document.json",
        }.get(interruption):
            raise ProcessExit()

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", exit_after_publish)
        with pytest.raises(ProcessExit):
            JobPreparer(repository, tmp_path / "jobs").prepare(job.id)
    before_chunks = repository.list_chunks(job.id)
    source.write_text("This is a different manuscript.", encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    recovered = JobPreparer(repository, tmp_path / "jobs").prepare(job.id)
    assert recovered.input_snapshot_path is not None
    assert recovered.input_snapshot_path.read_text(encoding="utf-8") == text
    assert recovered.input_sha256 == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert recovered.input_characters == len(text)
    chunks = repository.list_chunks(job.id)
    assert recovered.total_chunks == len(chunks) > 0
    if before_chunks:
        assert [chunk.chunk_id for chunk in chunks] == [chunk.chunk_id for chunk in before_chunks]
    assert "different manuscript" not in "".join(chunk.text for chunk in chunks)
    document = json.loads(recovered.input_snapshot_path.with_name(
        "source-document.json",
    ).read_text(encoding="utf-8"))
    assert document["subtitle_text"] == text
    assert repository.get_source_document_metadata(job.id)["raw_sha256"] == recovered.input_sha256
    assert repository.get_job(job.id).input_sha256 == recovered.input_sha256


def test_preparer_snapshots_and_splits_chinese_batch_idempotently(tmp_path: Path) -> None:
    source = tmp_path / "原稿.txt"
    source.write_text("这是一个完整句子。" * 1_300, encoding="utf-8")
    job = Job.new(
        JobCreate(
            display_name="中文 Batch",
            mode=TtsMode.BATCH,
            language="zh-CN",
            account_id="account-1",
            region="southeastasia",
            voice=VoiceSettings(
                short_name="zh-CN-XiaoqiuNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository = Repository(tmp_path / "jobs.db")
    repository.create_job(job)
    preparer = JobPreparer(repository, tmp_path / "job-data")

    first = preparer.prepare(job.id)
    first_ids = [chunk.chunk_id for chunk in repository.list_chunks(job.id)]
    second = preparer.prepare(job.id)
    second_ids = [chunk.chunk_id for chunk in repository.list_chunks(job.id)]

    assert first.input_snapshot_path and first.input_snapshot_path.is_file()
    assert first.input_sha256
    assert first.input_characters == len(source.read_text(encoding="utf-8"))
    assert first.total_chunks >= 2
    assert all(len(chunk.text) <= 10_000 for chunk in repository.list_chunks(job.id))
    source_document = repository.get_source_document_metadata(job.id)
    assert source_document["raw_path"] == str(first.input_snapshot_path)
    assert source_document["language"] == "zh-CN"
    assert source_document["text_characters"] == first.input_characters
    assert source_document["metadata"]["span_count"] == first.input_characters
    assert source_document["metadata"]["language_profile"] == "zh"
    assert source_document["metadata"]["language_unit_count"] > 0
    assert source_document["metadata"]["legal_boundary_count"] > 0
    assert first_ids == second_ids
    assert second.total_chunks == first.total_chunks


@pytest.mark.parametrize("damage", ["changed", "missing"])
def test_preparer_rejects_damaged_prepared_snapshot_without_rebuilding_chunks(tmp_path, damage):
    source = tmp_path / "story.txt"
    source.write_text("Original source.", encoding="utf-8")
    job = Job.new(JobCreate(
        display_name="snapshot identity", mode=TtsMode.REST, language="en-US",
        account_id="test", region="local", input_path=source, output_dir=tmp_path / "output",
        voice=VoiceSettings(short_name="en-US-JennyNeural",
                            output_format=OutputFormat.MP3_24K_160K),
    ))
    job.transition(JobStatus.QUEUED)
    repository = Repository(tmp_path / "jobs.db")
    repository.create_job(job)
    preparer = JobPreparer(repository, tmp_path / "jobs")
    prepared = preparer.prepare(job.id)
    original_chunks = repository.list_chunks(job.id)
    if damage == "changed":
        prepared.input_snapshot_path.write_text("Changed source.", encoding="utf-8")
    else:
        prepared.input_snapshot_path.unlink()
    source.write_text("External replacement.", encoding="utf-8")
    with pytest.raises((ValueError, FileNotFoundError)):
        preparer.prepare(job.id)
    assert repository.list_chunks(job.id) == original_chunks
    assert repository.get_job(job.id).input_sha256 == prepared.input_sha256
    assert prepared.input_snapshot_path.exists() == (damage == "changed")


def test_preparer_rejects_long_cjk_rest_after_durable_acceptance_when_batch_is_verified(
    tmp_path: Path,
) -> None:
    source = tmp_path / "long-story.txt"
    source.write_text("这是一个需要转为批量模式的长句。" * 800, encoding="utf-8")
    job = Job.new(
        JobCreate(
            display_name="deferred CJK preflight",
            mode=TtsMode.REST,
            language="zh-CN",
            account_id="account-1",
            region="southeastasia",
            voice=VoiceSettings(
                short_name="zh-CN-XiaoqiuNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    repository = Repository(tmp_path / "jobs.db")
    repository.create_account(
        AzureAccount(
            id="account-1",
            display_name="account",
            region="southeastasia",
            credential_id="credential-account-1",
        )
    )
    repository.create_job(job)
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")
    cache.mark_supported(
        "southeastasia",
        "zh-CN-XiaoqiuNeural",
        OutputFormat.MP3_24K_160K.value,
        "verified Batch support",
        account_scope="credential-account-1",
    )
    preparer = JobPreparer(
        repository,
        tmp_path / "job-data",
        batch_capability_cache=cache,
    )

    with pytest.raises(ValueError, match="切换 Batch"):
        preparer.prepare(job.id)

    assert repository.get_job(job.id).status == JobStatus.QUEUED
    assert repository.list_chunks(job.id) == []


@pytest.mark.parametrize("language", ["ja-JP", "ko-KR"])
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (TtsMode.BATCH, SplitProfile.JA_KO_BATCH),
        (TtsMode.REST, SplitProfile.JA_KO_REST),
    ],
)
def test_preparer_uses_japanese_korean_profiles(
    tmp_path: Path,
    language: str,
    mode: TtsMode,
    expected: SplitProfile,
) -> None:
    job = Job.new(
        JobCreate(
            display_name="日韓語切分",
            mode=mode,
            language=language,
            account_id="account-1",
            region="southeastasia",
            voice=VoiceSettings(
                short_name=(
                    "ja-JP-NanamiNeural" if language == "ja-JP" else "ko-KR-SunHiNeural"
                ),
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=tmp_path / "story.txt",
            output_dir=tmp_path / "output",
        )
    )

    assert JobPreparer._profile(job) == expected


@pytest.mark.parametrize(
    ("mode", "expected_name"),
    [
        (TtsMode.REST, "EN_MAI_REST"),
        (TtsMode.BATCH, "EN_MAI_BATCH"),
    ],
)
def test_preparer_uses_mai_specific_english_profiles(
    tmp_path: Path,
    mode: TtsMode,
    expected_name: str,
) -> None:
    job = Job.new(
        JobCreate(
            display_name="MAI longform",
            mode=mode,
            language="en-US",
            account_id="account-1",
            region="westus3",
            voice=VoiceSettings(
                short_name="en-US-Iris:MAI-Voice-2",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=tmp_path / "story.txt",
            output_dir=tmp_path / "output",
        )
    )

    expected = getattr(SplitProfile, expected_name, None)
    assert expected is not None
    assert JobPreparer._profile(job) == expected
