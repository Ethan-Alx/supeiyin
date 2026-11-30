import asyncio
import time
import wave
from pathlib import Path

import httpx
import pytest

from supeiyin.api.app import create_app
from supeiyin.domain.models import (
    AzureAccount,
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    TtsMode,
    VoiceSettings,
)
from supeiyin.engine.job_manager import JobManager
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.service import SubtitleGenerationError


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "job", "audio"])
async def test_subtitle_rebuild_hashing_keeps_api_event_loop_responsive(
    tmp_path, monkeypatch, change
):
    repository = Repository(tmp_path / "jobs.db")
    repository.create_account(
        AzureAccount(
            id="account",
            display_name="local test",
            region="eastus",
            credential_id="unused",
        )
    )
    source = tmp_path / "source.txt"
    source.write_text("hello world", encoding="utf-8")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"isolated media identity")
    job = Job.new(
        JobCreate(
            display_name="recovery",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural", output_format=OutputFormat.WAV_24K_16BIT_MONO
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.status = JobStatus.COMPLETED
    job.merged_path = audio
    job.input_snapshot_path = source
    repository.create_job(job)

    class NoTts:
        async def run(self, *_args):
            raise AssertionError("recovery must not synthesize")

    class WaitingSubtitles:
        async def generate(self, **_kwargs):
            await asyncio.Event().wait()

    manager = JobManager(
        repository, rest_runner=NoTts(), batch_runner=NoTts(), subtitle_service=WaitingSubtitles()
    )
    app = create_app(repository=repository, session_token="test", job_manager=manager)
    original_open = Path.open

    def slow_audio_open(path, *args, **kwargs):
        if path == audio and args and args[0] == "rb":
            time.sleep(0.3)
            if change == "job":
                updated = manager.repository.get_job(job.id)
                updated.display_name = "changed during preparation"
                manager.repository.save_job(updated)
            elif change == "audio":
                audio.write_bytes(b"changed media identity and size")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", slow_audio_open)
    ticks = []

    async def heartbeat():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    ticker = asyncio.create_task(heartbeat())
    try:
        await asyncio.sleep(0)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test"},
        ) as client:
            response = await client.post(f"/jobs/{job.id}/subtitles", json={"force_local": True})
            assert response.status_code == (200 if change == "none" else 409), response.text
            if change != "none":
                assert "changed" in response.json()["detail"]
                assert not (repository.get_job(job.id).subtitle_quality or {}).get("recovery_plan")
            await asyncio.sleep(0.02)
            assert (await client.get("/health")).status_code == 200
        assert max(b - a for a, b in zip(ticks, ticks[1:], strict=False)) < 0.2
    finally:
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)
        await manager.stop(grace_period_seconds=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", ["txt", "docx"])
async def test_first_subtitle_import_snapshots_external_manuscript(tmp_path, extension):
    repository = Repository(tmp_path / "jobs.db")
    source = tmp_path / f"original.{extension}"
    if extension == "docx":
        from docx import Document

        document = Document()
        document.add_paragraph("Hello world.")
        document.save(source)
    else:
        source.write_text("Hello world.", encoding="utf-8")
    original_bytes = source.read_bytes()
    audio = tmp_path / "audio.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(24000)
        stream.writeframes(b"\0\0" * 24000)
    seen = []

    class NoTts:
        async def run(self, *_args):
            raise AssertionError("import must not synthesize")

    class StopAfterPreparation:
        async def generate(self, *, job, **_kwargs):
            seen.append(job.input_snapshot_path)
            raise SubtitleGenerationError("test stops after input preparation")

    manager = JobManager(
        repository,
        rest_runner=NoTts(),
        batch_runner=NoTts(),
        subtitle_service=StopAfterPreparation(),
    )
    app = create_app(repository=repository, session_token="test", job_manager=manager)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test"},
        ) as client:
            response = await client.post(
                "/subtitle-jobs",
                json={
                    "display_name": "import",
                    "language": "en-US",
                    "audio_path": str(audio),
                    "input_path": str(source),
                    "output_dir": str(tmp_path / "output"),
                },
            )
        assert response.status_code == 201, response.text
        result = await manager.wait(response.json()["id"])
        assert len(seen) == 1, result.error_message
        assert seen[0] != source
        assert seen[0].is_relative_to(manager.jobs_root / result.id)
        assert seen[0].read_text(encoding="utf-8").strip() == "Hello world."
        assert source.read_bytes() == original_bytes
    finally:
        await manager.stop(grace_period_seconds=0)
