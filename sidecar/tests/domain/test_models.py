from pathlib import Path

import pytest

from supeiyin.domain.models import (
    InvalidTransition,
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    TtsMode,
    VoiceSettings,
)


def make_job() -> Job:
    request = JobCreate(
        display_name="长文配音",
        mode=TtsMode.REST,
        language="zh-CN",
        account_id="account-1",
        region="southeastasia",
        voice=VoiceSettings(
            short_name="zh-CN-XiaoqiuNeural",
            output_format=OutputFormat.MP3_24K_160K,
            rate=1.0,
            pitch_hz=0,
            volume=1.0,
            style="default",
            style_degree=1.0,
        ),
        input_path=Path("C:/input/story.txt"),
        output_dir=Path("C:/output"),
    )
    return Job.new(request)


def test_completed_job_cannot_return_to_running() -> None:
    job = make_job()
    job.transition(JobStatus.QUEUED)
    job.transition(JobStatus.PREPARING)
    job.transition(JobStatus.RUNNING)
    job.transition(JobStatus.VALIDATING)
    job.transition(JobStatus.MERGING)
    job.transition(JobStatus.SUBTITLING)
    job.transition(JobStatus.PACKAGING)
    job.transition(JobStatus.COMPLETED)

    with pytest.raises(InvalidTransition):
        job.transition(JobStatus.RUNNING)


def test_paused_job_can_resume_without_resetting_completed_chunks() -> None:
    job = make_job()
    job.transition(JobStatus.QUEUED)
    job.transition(JobStatus.PREPARING)
    job.transition(JobStatus.RUNNING)
    job.total_chunks = 5
    job.completed_chunks = 3
    job.transition(JobStatus.PAUSING)
    job.transition(JobStatus.PAUSED)
    job.transition(JobStatus.QUEUED)

    assert job.completed_chunks == 3
    assert job.total_chunks == 5


def test_recoverable_failed_job_can_be_queued_for_missing_chunk_recovery() -> None:
    job = make_job()
    job.transition(JobStatus.QUEUED)
    job.transition(JobStatus.PREPARING)
    job.transition(JobStatus.RUNNING)

    job.transition(JobStatus.RECOVERABLE_FAILED)
    job.transition(JobStatus.QUEUED)

    assert job.status == JobStatus.QUEUED


def test_subtitling_can_enter_cancelling_state() -> None:
    job = make_job()
    job.transition(JobStatus.QUEUED)
    job.transition(JobStatus.PREPARING)
    job.transition(JobStatus.RUNNING)
    job.transition(JobStatus.VALIDATING)
    job.transition(JobStatus.MERGING)
    job.transition(JobStatus.SUBTITLING)
    job.transition(JobStatus.CANCELLING)

    assert job.status == JobStatus.CANCELLING
