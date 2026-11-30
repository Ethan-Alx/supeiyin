import asyncio
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.domain.models import Job, JobCreate, OutputFormat, TtsMode, VoiceSettings


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["complete", "cancel", "timeout", "crash"])
async def test_task_session_reuses_process_and_reaps_it_on_every_exit(tmp_path, ending):
    source = tmp_path / "source.txt"
    source.write_text("hello world", encoding="utf-8")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    marker = tmp_path / "started.json"
    worker = tmp_path / "worker.py"
    sidecar = Path(__file__).resolve().parents[2]
    worker.write_text(
        "import sys,os,time,json\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(sidecar)!r})\n"
        "import supeiyin.alignment.worker as w\n"
        "def align(manifest, output, **kwargs):\n"
        f"    Path({str(marker)!r}).write_text(json.dumps(os.getpid()))\n"
        "    text=json.loads(Path(manifest).read_text(encoding='utf-8'))[0]['text']\n"
        "    if text == 'hang': time.sleep(60)\n"
        "    if text == 'crash': os._exit(7)\n"
        "    Path(output).write_text(json.dumps({'timings':[{'text':text,'start_ms':0,"
        "'end_ms':1000}], 'runtime':{'pid':os.getpid()}}),encoding='utf-8')\n"
        "w.align_manifest=align\nw.main()\n", encoding="utf-8",
    )
    preparations = []

    class Runtime:
        runtime_dir = tmp_path / "runtime"

        def prepare(self, **kwargs):
            preparations.append(1)
            return SimpleNamespace(runtime_dir=self.runtime_dir, python_path=Path(sys.executable))

    job = Job.new(JobCreate(display_name="session", mode=TtsMode.REST, language="en-US",
                            account_id="local-subtitle", region="local",
                            voice=VoiceSettings(short_name="local-subtitle-only",
                                                output_format=OutputFormat.MP3_24K_160K),
                            input_path=source, output_dir=tmp_path / "out"))
    runner = LocalAlignmentRunner(runtime_manager=Runtime(), worker_path=worker,
                                  command_timeout_seconds=2 if ending == "timeout" else 60)
    async with runner.task_session() as session:
        assert session.process is None  # Valid imported timings never start a worker.
        first = await runner.align_job(job=job, chunks=[], merged_path=audio)
        pid = first.runtime["pid"]
        marker.unlink()
        source.write_text("hello again" if ending == "complete" else (
            "crash" if ending == "crash" else "hang"), encoding="utf-8")
        task = asyncio.create_task(runner.align_job(job=job, chunks=[], merged_path=audio))
        if ending == "cancel":
            async def wait_started():
                while not marker.exists():
                    await asyncio.sleep(0.02)
            await asyncio.wait_for(wait_started(), 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif ending in {"timeout", "crash"}:
            with pytest.raises(subprocess.TimeoutExpired if ending == "timeout" else RuntimeError):
                await task
        else:
            second = await task
            assert second.runtime["pid"] == pid
            assert second.timings[0].text == "hello again"
    assert session.process.poll() is not None
    assert all(not thread.is_alive() for thread in session.threads)
    assert preparations == [1]
