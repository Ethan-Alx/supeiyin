from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import supeiyin.alignment.runner as runner_module
import supeiyin.alignment.runtime as runtime_module
import supeiyin.alignment.worker as worker_module
from supeiyin.alignment.runner import (
    AlignmentProcessCancelled,
    LocalAlignmentRunner,
    external_python_dll_context,
    external_python_environment,
)
from supeiyin.alignment.runtime import AlignmentRuntimeManager
from supeiyin.domain.models import Chunk, Job, JobCreate, OutputFormat, TtsMode, VoiceSettings
from supeiyin.subtitles.pipeline import RawTiming


def test_external_python_environment_removes_pyinstaller_python_overrides(monkeypatch) -> None:
    monkeypatch.setenv("PYTHONHOME", "C:/bad-python-home")
    monkeypatch.setenv("PYTHONPATH", "C:/bad-python-path")
    monkeypatch.setenv("_MEIPASS2", "C:/bundle")
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", "C:/bundle")
    monkeypatch.setenv("KEEP_ME", "yes")

    environment = external_python_environment()

    assert "PYTHONHOME" not in environment
    assert "PYTHONPATH" not in environment
    assert "_MEIPASS2" not in environment
    assert "_PYI_APPLICATION_HOME_DIR" not in environment
    assert environment["KEEP_ME"] == "yes"
    assert environment["PYTHONUTF8"] == "1"
    assert environment["PYTHONIOENCODING"] == "utf-8"


@pytest.mark.parametrize(
    ("name", "capability", "arches", "expected_profile"),
    [
        (
            "NVIDIA GeForce RTX 4060",
            (8, 9),
            ["sm_75", "sm_86", "sm_90", "sm_120"],
            "cuda_ada",
        ),
        (
            "NVIDIA GeForce RTX 5060",
            (12, 0),
            ["sm_75", "sm_86", "sm_90", "sm_120"],
            "cuda_blackwell",
        ),
    ],
)
def test_alignment_worker_runtime_probe_uses_real_kernel_for_modern_cuda(
    name: str,
    capability: tuple[int, int],
    arches: list[str],
    expected_profile: str,
) -> None:
    class FakeTensor:
        def __matmul__(self, _other):
            return self

        def sum(self):
            return self

        def item(self):
            return 256.0

    class FakeCuda:
        synchronized = False

        @staticmethod
        def is_available():
            return True

        @staticmethod
        def get_device_name(_index):
            return name

        @staticmethod
        def get_device_capability(_index):
            return capability

        @staticmethod
        def get_arch_list():
            return arches

        @classmethod
        def synchronize(cls):
            cls.synchronized = True

    fake_torch = SimpleNamespace(
        __version__="2.11.0+cu128",
        version=SimpleNamespace(cuda="12.8"),
        cuda=FakeCuda,
        ones=lambda *_args, **_kwargs: FakeTensor(),
    )

    probe = worker_module._probe_runtime_device(fake_torch)

    assert probe["cuda_available"] is True
    assert probe["cuda_usable"] is True
    assert probe["alignment_device"] == "cuda"
    assert probe["device_status"] == "cuda"
    assert probe["runtime_profile"] == expected_profile
    assert probe["runtime_probe_warning"] is None
    assert FakeCuda.synchronized is True


def test_external_python_dll_context_restores_pyinstaller_directory() -> None:
    events: list[str | None] = []

    with external_python_dll_context(
        bundle_root="C:/bundle",
        set_directory=events.append,
    ):
        events.append("child-started")

    assert events == [None, "child-started", "C:/bundle"]


def test_alignment_worker_process_honors_cancellation_event(tmp_path: Path) -> None:
    script = tmp_path / "slow-worker.py"
    script.write_text(
        "\n".join(
            [
                "import json",
                "import time",
                (
                    "print(json.dumps({'progress_event': 'alignment', "
                    "'event': 'heartbeat'}), flush=True)"
                ),
                "time.sleep(2)",
            ]
        ),
        encoding="utf-8",
    )
    cancel_event = threading.Event()
    timer = threading.Timer(0.1, cancel_event.set)
    runner = LocalAlignmentRunner(command_timeout_seconds=10)
    started = time.monotonic()

    timer.start()
    try:
        with pytest.raises(AlignmentProcessCancelled):
            runner._run_worker_with_progress(
                [sys.executable, str(script)],
                env=external_python_environment(),
                progress_callback=lambda _event: None,
                cancel_event=cancel_event,
            )
    finally:
        timer.cancel()

    assert time.monotonic() - started < 1.5


def test_runtime_status_uses_external_python_isolation(tmp_path: Path, monkeypatch) -> None:
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_bytes(b"fake")
    seen_environment: dict[str, str] = {}
    context_events: list[str] = []

    @contextmanager
    def fake_context():
        context_events.append("enter")
        yield
        context_events.append("exit")

    def fake_run(_command, **kwargs):
        seen_environment.update(kwargs["env"])
        return subprocess.CompletedProcess([], 0, stdout="runtime ok", stderr="")

    monkeypatch.setenv("PYTHONHOME", "C:/bad-python-home")
    monkeypatch.setattr(runtime_module, "external_python_dll_context", fake_context, raising=False)
    monkeypatch.setattr(runtime_module.subprocess, "run", fake_run)

    status = AlignmentRuntimeManager(runtime_dir=runtime_dir).status()

    assert status.ready is True
    assert "PYTHONHOME" not in seen_environment
    assert context_events == ["enter", "exit"]


def test_runtime_status_reports_cuda_cpu_fallback(tmp_path: Path, monkeypatch) -> None:
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_bytes(b"fake")
    previous = runtime_dir / "backups" / "python_env-old"
    previous.mkdir(parents=True)
    (runtime_dir / "active-runtime.json").write_text(
        json.dumps(
            {
                "profile": "cpu_optimized",
                "requested_device": "cuda",
                "fallback_reason": "WinError 1114 c10.dll",
                "previous_runtime": str(previous),
            }
        ),
        encoding="utf-8",
    )

    def fake_run(_command, **_kwargs):
        return subprocess.CompletedProcess(
            [],
            0,
            stdout=json.dumps(
                {
                    "message": "runtime ok; alignment_device=cpu",
                    "cuda_available": True,
                    "cuda_usable": False,
                    "torch_version": "2.11.0+cu128",
                    "torch_cuda": "12.8",
                    "device_name": "NVIDIA GeForce GTX 1060 5GB",
                    "device_capability": "6.1",
                    "device_status": "cuda_fallback_cpu",
                    "alignment_device": "cpu",
                    "runtime_probe_warning": (
                        "GPU compute capability 6.1 is not supported by this "
                        "PyTorch build; subtitle alignment will use CPU."
                    ),
                    "python_version": "3.11.9",
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(runtime_module.subprocess, "run", fake_run)

    status = AlignmentRuntimeManager(runtime_dir=runtime_dir).status()

    assert status.ready is True
    assert status.cuda_available is True
    assert status.cuda_usable is False
    assert status.alignment_device == "cpu"
    assert status.device_status == "cuda_fallback_cpu"
    assert status.device_capability == "6.1"
    assert "will use CPU" in (status.runtime_probe_warning or "")
    assert status.profile == "cpu_optimized"
    assert status.requested_device == "cuda"
    assert status.fallback_reason == "WinError 1114 c10.dll"
    assert status.rollback_available is True


def test_alignment_worker_runtime_probe_uses_cpu_for_unsupported_cuda() -> None:
    class FakeCuda:
        @staticmethod
        def is_available():
            return True

        @staticmethod
        def get_device_name(_index):
            return "NVIDIA GeForce GTX 1060 5GB"

        @staticmethod
        def get_device_capability(_index):
            return (6, 1)

        @staticmethod
        def get_arch_list():
            return ["sm_75", "sm_80", "sm_86"]

        @staticmethod
        def synchronize():
            raise AssertionError("unsupported CUDA must not run a tensor probe")

    fake_torch = SimpleNamespace(
        __version__="2.11.0+cu128",
        version=SimpleNamespace(cuda="12.8"),
        cuda=FakeCuda,
        empty=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("unsupported CUDA must not allocate tensors")
        ),
    )

    probe = worker_module._probe_runtime_device(fake_torch)

    assert probe["cuda_available"] is True
    assert probe["cuda_usable"] is False
    assert probe["alignment_device"] == "cpu"
    assert probe["device_status"] == "cuda_fallback_cpu"
    assert probe["runtime_profile"] == "legacy_pascal_cpu"
    assert "not supported" in str(probe["runtime_probe_warning"])


def test_frozen_alignment_worker_is_staged_outside_pyinstaller_bundle(tmp_path: Path) -> None:
    bundle_root = tmp_path / "_MEI123456"
    bundled_worker = bundle_root / "supeiyin" / "alignment" / "worker.py"
    bundled_worker.parent.mkdir(parents=True)
    bundled_worker.write_text("worker", encoding="utf-8")
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("python", encoding="utf-8")
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio")
    text = tmp_path / "story.txt"
    text.write_text("hello", encoding="utf-8")
    job = Job.new(
        JobCreate(
            display_name="staging",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=text,
            output_dir=tmp_path,
        )
    )

    class ReadyRuntime:
        def prepare(self):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=python_path)

    runner = LocalAlignmentRunner(
        runtime_manager=ReadyRuntime(),
        worker_path=bundled_worker,
    )

    command = runner._command(
        python_path=python_path,
        runtime_dir=runtime_dir,
        job=job,
        chunks=[],
        merged_path=audio,
    )

    assert Path(command[1]).is_relative_to(runtime_dir)
    assert "_MEI" not in str(command[1])
    assert (runtime_dir / "tooling" / "alignment_worker.py").read_text(
        encoding="utf-8"
    ) == "worker"


def test_staged_alignment_worker_has_no_sidecar_package_dependency(tmp_path: Path) -> None:
    staged_worker = tmp_path / "alignment_worker.py"
    staged_worker.write_text(
        Path(str(worker_module.__file__)).read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    completed = subprocess.run(
        [sys.executable, "-I", "-S", str(staged_worker), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "ModuleNotFoundError" not in completed.stderr


def test_chunk_manifest_is_not_written_to_user_output_directory(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("python", encoding="utf-8")
    worker = tmp_path / "alignment_worker.py"
    worker.write_text("worker", encoding="utf-8")
    user_output = tmp_path / "user-output"
    user_output.mkdir()
    chunk_audio = tmp_path / "chunks" / "0001.mp3"
    chunk_audio.parent.mkdir()
    chunk_audio.write_bytes(b"audio")
    text = tmp_path / "story.txt"
    text.write_text("hello world", encoding="utf-8")
    job = Job.new(
        JobCreate(
            display_name="story",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=text,
            output_dir=user_output,
        )
    )
    chunk = Chunk.from_text(job.id, 1, "hello world", "settings")
    chunk.output_path = chunk_audio

    class ReadyRuntime:
        def prepare(self):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=python_path)

    runner = LocalAlignmentRunner(runtime_manager=ReadyRuntime(), worker_path=worker)

    command = runner._command(
        python_path=python_path,
        runtime_dir=runtime_dir,
        job=job,
        chunks=[chunk],
        merged_path=tmp_path / "merged.mp3",
    )

    manifest_path = Path(command[command.index("--manifest") + 1])
    assert manifest_path.exists()
    assert manifest_path.is_relative_to(runtime_dir)
    assert not (user_output / "story.chunks.json").exists()


def test_whole_document_manifest_uses_merged_audio_and_original_subtitle_source(
    tmp_path: Path,
) -> None:
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("python", encoding="utf-8")
    worker = tmp_path / "alignment_worker.py"
    worker.write_text("worker", encoding="utf-8")
    merged_audio = tmp_path / "merged.mp3"
    merged_audio.write_bytes(b"merged audio")
    cleaned_input = tmp_path / "cleaned.txt"
    cleaned_input.write_text("박씨집안의시아버지는여러해동안", encoding="utf-8")
    original_source = tmp_path / "original.txt"
    original_source.write_text("박씨 집안의 시아버지는 여러 해 동안", encoding="utf-8")
    chunk_audio = tmp_path / "chunks" / "0001.mp3"
    chunk_audio.parent.mkdir()
    chunk_audio.write_bytes(b"chunk audio")
    job = Job.new(
        JobCreate(
            display_name="korean",
            mode=TtsMode.BATCH,
            language="ko-KR",
            account_id="account",
            region="southeastasia",
            voice=VoiceSettings(
                short_name="ko-KR-YuJinNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=cleaned_input,
            output_dir=tmp_path / "output",
            subtitle_source_path=original_source,
        )
    )
    chunk = Chunk.from_text(job.id, 1, "박씨집안의시아버지는여러해동안", "settings")
    chunk.output_path = chunk_audio
    chunk.duration_ms = 3_000

    class ReadyRuntime:
        def prepare(self):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=python_path)

    runner = LocalAlignmentRunner(runtime_manager=ReadyRuntime(), worker_path=worker)

    command = runner._command(
        python_path=python_path,
        runtime_dir=runtime_dir,
        job=job,
        chunks=[chunk],
        merged_path=merged_audio,
        whole_document=True,
    )

    manifest_path = Path(command[command.index("--manifest") + 1])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest == [
        {
            "sequence": 1,
            "audio": str(merged_audio),
            "text": "박씨 집안의 시아버지는 여러 해 동안",
            "duration_ms": 0,
        }
    ]


def test_scoped_retry_changes_alignment_cache_identity(tmp_path: Path) -> None:
    source = tmp_path / "story.txt"
    source.write_text("hello world", encoding="utf-8")
    merged_path = tmp_path / "merged.mp3"
    merged_path.write_bytes(b"audio")
    job = Job.new(
        JobCreate(
            display_name="story",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    runner = LocalAlignmentRunner()

    full = runner._cache_key(job=job, merged_path=merged_path)
    scoped = runner._cache_key(
        job=job,
        merged_path=merged_path,
        low_confidence_only=True,
        retry_sequences={3, 7},
    )
    other_scope = runner._cache_key(
        job=job,
        merged_path=merged_path,
        low_confidence_only=True,
        retry_sequences={3},
    )

    assert full != scoped
    assert scoped != other_scope


@pytest.mark.asyncio
async def test_alignment_runner_returns_global_raw_timings(tmp_path: Path, monkeypatch) -> None:
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("python", encoding="utf-8")
    worker = tmp_path / "alignment_worker.py"
    worker.write_text("worker", encoding="utf-8")
    source = tmp_path / "story.txt"
    source.write_text("hello world", encoding="utf-8")
    audio = tmp_path / "0001.mp3"
    audio.write_bytes(b"audio")
    job = Job.new(
        JobCreate(
            display_name="story",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    chunk = Chunk.from_text(job.id, 1, "hello world", "settings")
    chunk.output_path = audio
    chunk.duration_ms = 2_000

    class ReadyRuntime:
        def prepare(self):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=python_path)

    def fake_run(command, **_kwargs):
        output_path = Path(command[command.index("--out") + 1])
        output_path.write_text(
            json.dumps(
                {
                    "timings": [
                        {"text": "hello", "start_ms": 0, "end_ms": 800},
                        {"text": "world", "start_ms": 900, "end_ms": 1_800},
                    ]
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="aligned", stderr="")

    monkeypatch.setattr(runner_module.subprocess, "run", fake_run)
    result = await LocalAlignmentRunner(
        runtime_manager=ReadyRuntime(),
        worker_path=worker,
    ).align_job(job=job, chunks=[chunk], merged_path=audio)

    assert result.source == "local_forced_alignment"
    assert [timing.text for timing in result.timings] == ["hello", "world"]
    assert result.timings[-1].end_ms == 1_800


@pytest.mark.asyncio
async def test_alignment_runner_reuses_matching_timing_cache(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("python", encoding="utf-8")
    worker = tmp_path / "alignment_worker.py"
    worker.write_text("worker", encoding="utf-8")
    source = tmp_path / "story.txt"
    source.write_text("hello world", encoding="utf-8")
    audio = tmp_path / "0001.mp3"
    audio.write_bytes(b"audio")
    job = Job.new(
        JobCreate(
            display_name="story",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    job.input_sha256 = "source-hash"
    chunk = Chunk.from_text(job.id, 1, "hello world", "settings")
    chunk.output_path = audio
    chunk.duration_ms = 2_000

    class ReadyRuntime:
        def prepare(self):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=python_path)

    calls = 0
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        nonlocal calls
        calls += 1
        commands.append(list(command))
        output_path = Path(command[command.index("--out") + 1])
        output_path.write_text(
            json.dumps(
                {
                    "timings": [
                        {"text": "hello", "start_ms": 0, "end_ms": 800},
                        {"text": "world", "start_ms": 900, "end_ms": 1_800},
                    ]
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="aligned", stderr="")

    monkeypatch.setattr(runner_module.subprocess, "run", fake_run)
    runner = LocalAlignmentRunner(runtime_manager=ReadyRuntime(), worker_path=worker)

    first = await runner.align_job(job=job, chunks=[chunk], merged_path=audio)
    second = await runner.align_job(job=job, chunks=[chunk], merged_path=audio)
    next_job = Job.new(
        JobCreate(
            display_name="story again",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output-2",
        )
    )
    next_job.input_sha256 = "source-hash"
    next_chunk = Chunk.from_text(next_job.id, 1, "hello world", "settings")
    next_chunk.output_path = audio
    next_chunk.duration_ms = 2_000
    third = await runner.align_job(job=next_job, chunks=[next_chunk], merged_path=audio)
    checkpoint_dir = Path(commands[0][commands[0].index("--checkpoint-dir") + 1])
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    marker = checkpoint_dir / "stale.json"
    marker.write_text("stale", encoding="utf-8")
    fourth = await runner.align_job(
        job=job,
        chunks=[chunk],
        merged_path=audio,
        clear_cache=True,
        low_confidence_only=True,
    )

    assert calls == 2
    assert [timing.text for timing in first.timings] == ["hello", "world"]
    assert [timing.text for timing in second.timings] == ["hello", "world"]
    assert second.message == "subtitle alignment reused cached timings"
    assert [timing.text for timing in third.timings] == ["hello", "world"]
    assert third.message == "subtitle alignment reused cached timings"
    assert [timing.text for timing in fourth.timings] == ["hello", "world"]
    assert "--low-confidence-only" in commands[-1]
    assert not marker.exists()


@pytest.mark.asyncio
async def test_alignment_runner_exposes_runtime_ffmpeg_to_worker_path(
    tmp_path: Path, monkeypatch
) -> None:
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("python", encoding="utf-8")
    ffmpeg = runtime_dir / "bin" / "ffmpeg.exe"
    ffmpeg.parent.mkdir(parents=True)
    ffmpeg.write_text("ffmpeg", encoding="utf-8")
    worker = tmp_path / "alignment_worker.py"
    worker.write_text("worker", encoding="utf-8")
    source = tmp_path / "story.txt"
    source.write_text("hello world", encoding="utf-8")
    audio = tmp_path / "0001.mp3"
    audio.write_bytes(b"audio")
    job = Job.new(
        JobCreate(
            display_name="story",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )
    chunk = Chunk.from_text(job.id, 1, "hello world", "settings")
    chunk.output_path = audio
    chunk.duration_ms = 2_000

    class ReadyRuntime:
        def prepare(self):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=python_path)

    seen_path = ""

    def fake_run(command, **kwargs):
        nonlocal seen_path
        seen_path = kwargs["env"]["PATH"]
        output_path = Path(command[command.index("--out") + 1])
        output_path.write_text(
            json.dumps(
                {
                    "timings": [
                        {"text": "hello", "start_ms": 0, "end_ms": 800},
                        {"text": "world", "start_ms": 900, "end_ms": 1_800},
                    ]
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="aligned", stderr="")

    monkeypatch.setattr(runner_module.subprocess, "run", fake_run)
    await LocalAlignmentRunner(
        runtime_manager=ReadyRuntime(),
        worker_path=worker,
    ).align_job(job=job, chunks=[chunk], merged_path=audio)

    assert str(runtime_dir / "bin") in seen_path.split(";")


@pytest.mark.asyncio
async def test_alignment_runner_extracts_and_merges_only_requested_window(
    tmp_path: Path, monkeypatch
) -> None:
    runtime_dir = tmp_path / "runtime"
    python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
    python_path.parent.mkdir(parents=True)
    python_path.write_text("python", encoding="utf-8")
    ffmpeg = runtime_dir / "bin" / "ffmpeg.exe"
    ffmpeg.parent.mkdir(parents=True)
    ffmpeg.write_text("ffmpeg", encoding="utf-8")
    worker = tmp_path / "alignment_worker.py"
    worker.write_text("worker", encoding="utf-8")
    source = tmp_path / "story.txt"
    source.write_text("before repaired after", encoding="utf-8")
    audio = tmp_path / "full.mp3"
    audio.write_bytes(b"full-audio")
    job = Job.new(
        JobCreate(
            display_name="window repair",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account",
            region="eastus",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=source,
            output_dir=tmp_path / "output",
        )
    )

    class ReadyRuntime:
        def prepare(self):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=python_path)

    seen_manifest: list[dict[str, object]] = []

    def fake_run(command, **_kwargs):
        if Path(command[0]) == ffmpeg:
            Path(command[-1]).write_bytes(b"window-audio")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        manifest_path = Path(command[command.index("--manifest") + 1])
        seen_manifest.extend(json.loads(manifest_path.read_text(encoding="utf-8")))
        output_path = Path(command[command.index("--out") + 1])
        output_path.write_text(
            json.dumps(
                {
                    "timings": [
                        {"text": "repaired", "start_ms": 2_100, "end_ms": 2_900}
                    ],
                    "details": [{"window_id": 1}],
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="aligned", stderr="")

    monkeypatch.setattr(runner_module.subprocess, "run", fake_run)
    result = await LocalAlignmentRunner(
        runtime_manager=ReadyRuntime(), worker_path=worker
    ).align_job(
        job=job,
        chunks=[],
        merged_path=audio,
        low_confidence_only=True,
        repair_windows=(
            {
                "sequence": 1,
                "audio_start_ms": 2_000,
                "audio_end_ms": 3_000,
                "source_start": 7,
                "source_end": 15,
            },
        ),
        baseline_timings=(
            RawTiming("before", 0, 900),
            RawTiming("broken", 2_000, 3_000),
            RawTiming("after", 4_000, 4_900),
        ),
    )

    assert [timing.text for timing in result.timings] == ["before", "repaired", "after"]
    assert seen_manifest[0]["text"] == "repaired"
    assert seen_manifest[0]["timeline_offset_ms"] == 2_000
    assert Path(str(seen_manifest[0]["audio"])).read_bytes() == b"window-audio"
