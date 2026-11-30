from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager, suppress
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


@pytest.fixture(autouse=True)
def isolated_model_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "isolated-home")

def _patch_worker_processes(monkeypatch, run, tmp_path):
    real_popen = subprocess.Popen

    def completed_worker(command, **options):
        completed = run(command, **options)
        response = tmp_path / f"worker-response-{uuid.uuid4().hex}.json"
        response.write_text(json.dumps({
            "stdout": completed.stdout or "", "stderr": completed.stderr or "",
            "returncode": completed.returncode,
        }), encoding="utf-8")
        # Simulate model output, but keep actual pipes and OS ownership for
        # controlled launch/cancellation instead of fabricating process handles.
        return real_popen([
            sys.executable, "-c",
            "import sys,json,pathlib; "
            "result=json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')); "
            "sys.stdout.write(result['stdout']); sys.stderr.write(result['stderr']); "
            "sys.exit(result['returncode'])",
            str(response),
        ], **options)

    monkeypatch.setattr(runner_module.subprocess, "run", run)
    monkeypatch.setattr(runner_module.subprocess, "Popen", completed_worker)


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
        def prepare(self, **_kwargs):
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
    assert (runtime_dir / "tooling" / "alignment_worker.py").read_text(encoding="utf-8") == "worker"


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
        def prepare(self, **_kwargs):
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
        def prepare(self, **_kwargs):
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
            "duration_ms": 3_000,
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
@pytest.mark.parametrize("noisy_worker", [False, True])
async def test_alignment_runner_returns_global_raw_timings(
    tmp_path: Path, monkeypatch, noisy_worker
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
    chunk = Chunk.from_text(job.id, 1, "hello world", "settings")
    chunk.output_path = audio
    chunk.duration_ms = 2_000

    class ReadyRuntime:
        def prepare(self, **_kwargs):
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
        return subprocess.CompletedProcess(
            command, 0, stdout="x" * (2 * 1024 * 1024) if noisy_worker else "aligned", stderr=""
        )

    _patch_worker_processes(monkeypatch, fake_run, tmp_path)
    result = await LocalAlignmentRunner(
        runtime_manager=ReadyRuntime(),
        worker_path=worker,
    ).align_job(job=job, chunks=[chunk], merged_path=audio)

    assert result.source == "local_forced_alignment"
    assert [timing.text for timing in result.timings] == ["hello", "world"]
    assert result.timings[-1].end_ms == 1_800
    assert len(result.message) <= 33_000


@pytest.mark.asyncio
async def test_alignment_runner_reuses_matching_timing_cache(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty-home")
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
        def __init__(self):
            self.runtime_dir = runtime_dir

        def prepare(self, **_kwargs):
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

    _patch_worker_processes(monkeypatch, fake_run, tmp_path)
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

    # A persisted recovery execution may be resumed with clear_cache still true.
    # Clearing is a completed stage, so newly produced checkpoints must survive.
    job.subtitle_quality = {"recovery_execution_id": "recovery-one"}
    await runner.align_job(job=job, chunks=[chunk], merged_path=audio, clear_cache=True)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("completed checkpoint", encoding="utf-8")
    restarted = LocalAlignmentRunner(runtime_manager=ReadyRuntime(), worker_path=worker)
    await restarted.align_job(job=job, chunks=[chunk], merged_path=audio, clear_cache=True)
    assert marker.read_text(encoding="utf-8") == "completed checkpoint"
    assert calls == 3
    job.subtitle_quality = {"recovery_execution_id": "recovery-two"}
    await restarted.align_job(job=job, chunks=[chunk], merged_path=audio, clear_cache=True)
    assert not marker.exists()
    assert calls == 4

    # Display-only revisions preserve acoustic work; worker changes invalidate it.
    monkeypatch.setattr(runner_module.SubtitlePipeline, "version", "layout-only-test")
    await restarted.align_job(job=job, chunks=[chunk], merged_path=audio)
    assert calls == 4
    worker.write_text("worker implementation changed", encoding="utf-8")
    await restarted.align_job(job=job, chunks=[chunk], merged_path=audio)
    assert calls == 5

    # Same model name, size and modification time must not hide changed weights.
    weights = runtime_dir / "models" / "base.pt"
    weights.parent.mkdir(parents=True, exist_ok=True)
    weights.write_bytes(b"a" * (1024 * 1024 + 1))
    await restarted.align_job(job=job, chunks=[chunk], merged_path=audio)
    assert calls == 6
    stamp = weights.stat()
    weights.write_bytes(b"b" * (1024 * 1024 + 1))
    os.utime(weights, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    await restarted.align_job(job=job, chunks=[chunk], merged_path=audio)
    assert calls == 7
    weights.unlink()

    # A validated result is readable without probing or preparing an installed
    # inference environment. This also works after restarting the application.
    unavailable = AlignmentRuntimeManager(runtime_dir=runtime_dir)

    def fail_prepare(*_args, **_kwargs):
        raise AssertionError("cached timing must not prepare the model runtime")

    monkeypatch.setattr(unavailable, "prepare", fail_prepare)
    offline = LocalAlignmentRunner(runtime_manager=unavailable, worker_path=worker)
    cached = await offline.align_job(job=job, chunks=[chunk], merged_path=audio)
    assert cached.runtime["inference_executed"] is False
    assert calls == 7
    with pytest.raises(RuntimeError, match="requires baseline timings"):
        await offline.align_job(
            job=job,
            chunks=[chunk],
            merged_path=audio,
            repair_windows=(
                {"source_start": 0, "source_end": 5, "audio_start_ms": 0, "audio_end_ms": 800},
            ),
        )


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
        def prepare(self, **_kwargs):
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

    _patch_worker_processes(monkeypatch, fake_run, tmp_path)
    await LocalAlignmentRunner(
        runtime_manager=ReadyRuntime(),
        worker_path=worker,
    ).align_job(job=job, chunks=[chunk], merged_path=audio)

    assert str(runtime_dir / "bin") in seen_path.split(";")


@pytest.mark.asyncio
@pytest.mark.parametrize("low_confidence_only", [True, False])
@pytest.mark.parametrize("snapshot_kind", ["legacy", "saved_text", "saved_document"])
@pytest.mark.parametrize("overlap_kind", ["none", "existing", "introduced"])
async def test_alignment_runner_extracts_and_merges_only_requested_window(
    tmp_path: Path, monkeypatch, low_confidence_only: bool, snapshot_kind: str,
    overlap_kind: str,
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
    if snapshot_kind != "legacy":
        snapshot = tmp_path / "snapshot" / "input.txt"
        snapshot.parent.mkdir()
        snapshot.write_text("before repaired after", encoding="utf-8")
        job.input_snapshot_path = snapshot
        job.subtitle_source_path = source
        source.write_text("before external after", encoding="utf-8")
        if snapshot_kind == "saved_document":
            snapshot.write_text("before raw-text after", encoding="utf-8")
            snapshot.with_name("source-document.json").write_text(
                json.dumps({"subtitle_text": "before repaired after",
                            "alignment_text": "different alignment representation"}),
                encoding="utf-8",
            )

    class ReadyRuntime:
        def prepare(self, **_kwargs):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=python_path)

    seen_manifest: list[dict[str, object]] = []

    def fake_run(command, **_kwargs):
        if Path(command[0]) == ffmpeg:
            Path(command[-1]).write_bytes(b"window-audio")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        manifest_path = Path(command[command.index("--manifest") + 1])
        seen_manifest.extend(json.loads(manifest_path.read_text(encoding="utf-8")))
        output_path = Path(command[command.index("--out") + 1])
        window_timings = [{"text": seen_manifest[-1]["text"],
                           "start_ms": 2_100, "end_ms": 2_900}]
        if overlap_kind == "introduced":
            window_timings.append({"text": "overlap", "start_ms": 2_800, "end_ms": 2_950})
        output_path.write_text(
            json.dumps(
                {
                    "timings": window_timings,
                    "details": [{"window_id": 1}],
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="aligned", stderr="")

    _patch_worker_processes(monkeypatch, fake_run, tmp_path)
    runner = LocalAlignmentRunner(
        runtime_manager=ReadyRuntime(), worker_path=worker
    )
    window = {
        "sequence": 1, "audio_start_ms": 2_000, "audio_end_ms": 3_000,
        "source_start": 7, "source_end": 15,
    }
    tail = (RawTiming("tail", 4_890, 5_000),) if overlap_kind == "existing" else ()
    if overlap_kind == "introduced":
        from supeiyin.subtitles.pipeline import TimingMappingError
        with pytest.raises(TimingMappingError, match="overlapping timing anchors") as rejected:
            await runner.align_job(
                job=job, chunks=[], merged_path=audio, repair_windows=(window,),
                baseline_timings=(RawTiming("before", 0, 900),
                                  RawTiming("broken", 2_000, 3_000),
                                  RawTiming("after", 4_000, 4_900)),
            )
        assert rejected.value.diagnostics["failure_kind"] == "repair_boundary_conflict"
        return
    result = await runner.align_job(
        job=job,
        chunks=[],
        merged_path=audio,
        low_confidence_only=low_confidence_only,
        repair_windows=(window,),
        baseline_timings=(
            RawTiming("before", 0, 900),
            RawTiming("broken", 2_000, 3_000),
            RawTiming("after", 4_000, 4_900),
            *tail,
        ),
    )

    assert [timing.text for timing in result.timings] == [
        "before", "repaired", "after", *(["tail"] if tail else []),
    ]
    assert seen_manifest[0]["text"] == "repaired"
    assert seen_manifest[0]["timeline_offset_ms"] == 2_000
    assert Path(str(seen_manifest[0]["audio"])).read_bytes() == b"window-audio"
    if not low_confidence_only:
        updated_after = RawTiming("after", 4_100, 4_950)
        reused = await runner.align_job(
            job=job, chunks=[], merged_path=audio, repair_windows=(window,),
            baseline_timings=(result.timings[0], result.timings[1], updated_after, *tail),
        )
        assert reused.timings[2] == updated_after
        assert len(seen_manifest) == 1  # Reuse the window without re-running inference.
    if snapshot_kind == "saved_document":
        snapshot.with_name("source-document.json").write_text(
            json.dumps({"subtitle_text": "before replaced after"}), encoding="utf-8",
        )
        changed = await runner.align_job(
            job=job, chunks=[], merged_path=audio, repair_windows=(window,),
            baseline_timings=result.timings,
        )
        assert changed.timings[1].text == "replaced"
        assert len(seen_manifest) == 2  # Snapshot content is part of the cache identity.


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during_prepare,parent_exits", [(False, False), (True, False),
                                                               (False, True)])
async def test_public_alignment_cancellation_reaps_worker_without_progress_callback(
    tmp_path, monkeypatch, cancel_during_prepare, parent_exits
):
    ready = tmp_path / "worker-started"
    finished = tmp_path / "worker-finished"
    worker = tmp_path / "worker.py"
    worker.write_text(
        "import sys, time, json\nfrom pathlib import Path\n"
        f"Path({str(ready)!r}).touch()\ntime.sleep(3)\n"
        "output = Path(sys.argv[sys.argv.index('--out')+1])\n"
        "output.write_text(json.dumps({'timings':["
        "{'text':'hello','start_ms':0,'end_ms':800}]}), encoding='utf-8')\n"
        f"Path({str(finished)!r}).touch()\n",
        encoding="utf-8",
    )
    if parent_exits:
        leaf_worker = tmp_path / "leaf-worker.py"
        leaf_worker.write_text(worker.read_text(encoding="utf-8"), encoding="utf-8")
        worker.write_text(
            "import subprocess,sys\n"
            f"subprocess.Popen([sys.executable, {str(leaf_worker)!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
    source = tmp_path / "source.txt"
    source.write_text("hello", encoding="utf-8")
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio")
    job = Job.new(
        JobCreate(
            display_name="cancel", mode=TtsMode.REST, language="en-US",
            account_id="test", region="local", input_path=source,
            output_dir=tmp_path / "output",
            voice=VoiceSettings(short_name="test", output_format=OutputFormat.MP3_24K_160K),
        )
    )
    chunk = Chunk.from_text(job.id, 1, "hello", "settings")
    chunk.output_path = audio
    chunk.duration_ms = 1000

    class ReadyRuntime:
        runtime_dir = tmp_path / "runtime"

        def prepare(self, **_kwargs):
            if cancel_during_prepare:
                ready.touch()
                time.sleep(0.3)
            return SimpleNamespace(runtime_dir=self.runtime_dir, python_path=Path(sys.executable))

    launched = []
    processes = []
    launch_context_released = threading.Event()
    real_popen = runner_module.subprocess.Popen

    @contextmanager
    def launch_context():
        try:
            yield
        finally:
            launch_context_released.set()

    def popen(command, **options):
        if "--manifest" in command:
            launched.append(command)
        process = real_popen(command, **options)
        if "--manifest" in command:
            processes.append(process)
        return process

    monkeypatch.setattr(runner_module.subprocess, "Popen", popen)
    monkeypatch.setattr(runner_module, "external_python_dll_context", launch_context)
    runner = LocalAlignmentRunner(runtime_manager=ReadyRuntime(), worker_path=worker,
                                  command_timeout_seconds=10)
    task = asyncio.create_task(runner.align_job(job=job, chunks=[chunk], merged_path=audio))
    try:
        async with asyncio.timeout(5):
            while not ready.exists():
                await asyncio.sleep(0.02)
            if parent_exits:
                while not processes or processes[0].poll() is None:
                    await asyncio.sleep(0.02)
        started = time.monotonic()
        if not cancel_during_prepare:
            assert launch_context_released.is_set(), "DLL launch lock held throughout inference"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < 1.5
        assert not finished.exists()
        assert len(launched) == (0 if cancel_during_prepare else 1)
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_mode", ["cancel", "repeat_cancel", "timeout"])
async def test_window_extraction_cancellation_and_timeout_reap_ffmpeg(
    tmp_path, monkeypatch, stop_mode,
):
    ready = tmp_path / "crop-started"
    finished = tmp_path / "crop-finished"
    crop_script = tmp_path / "crop.py"
    crop_script.write_text(
        "import sys, time\nfrom pathlib import Path\n"
        "Path(sys.argv[1]).write_bytes(b'partial wav')\n"
        f"Path({str(ready)!r}).touch()\ntime.sleep(3)\n"
        f"Path({str(finished)!r}).touch()\n",
        encoding="utf-8",
    )
    source = tmp_path / "source.txt"
    source.write_text("hello", encoding="utf-8")
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio")
    runtime_dir = tmp_path / "runtime"
    ffmpeg = runtime_dir / "bin" / "ffmpeg.exe"
    ffmpeg.parent.mkdir(parents=True)
    ffmpeg.write_bytes(b"isolated ffmpeg placeholder")
    job = Job.new(JobCreate(
        display_name="cancel crop", mode=TtsMode.REST, language="en-US",
        account_id="test", region="local", input_path=source,
        output_dir=tmp_path / "output",
        voice=VoiceSettings(short_name="test", output_format=OutputFormat.MP3_24K_160K),
    ))

    class ReadyRuntime:
        def prepare(self, **_kwargs):
            return SimpleNamespace(runtime_dir=runtime_dir, python_path=Path(sys.executable))

    processes = []
    real_popen = subprocess.Popen

    def popen(command, **options):
        if Path(command[0]) == ffmpeg:
            process = real_popen([sys.executable, str(crop_script), command[-1]], **options)
            processes.append(process)
            return process
        assert "--manifest" not in command, "cancelled extraction must not launch inference"
        return real_popen(command, **options)

    monkeypatch.delenv("SUPEIYIN_FFMPEG_PATH", raising=False)
    monkeypatch.setattr(subprocess, "Popen", popen)
    task = asyncio.create_task(LocalAlignmentRunner(
        runtime_manager=ReadyRuntime(), worker_path=crop_script,
        command_timeout_seconds=0.3 if stop_mode == "timeout" else 10,
    ).align_job(
        job=job, chunks=[], merged_path=audio,
        repair_windows=({"sequence": 1, "source_start": 0, "source_end": 5,
                         "audio_start_ms": 0, "audio_end_ms": 1000},),
        baseline_timings=(RawTiming("hello", 0, 1000),),
    ))
    try:
        if stop_mode == "timeout":
            # A correct short deadline may reap Python before it writes the
            # readiness file, especially while another model is running.
            # Assert timeout/reaping directly; cancellation needs the ready gate.
            with pytest.raises(subprocess.TimeoutExpired):
                await task
            assert processes, "timeout test must exercise the crop subprocess"
        else:
            async with asyncio.timeout(5):
                while not ready.exists():
                    await asyncio.sleep(0.01)
            task.cancel()
            if stop_mode == "repeat_cancel":
                await asyncio.sleep(0.01)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert all(process.poll() is not None for process in processes)
        assert not finished.exists(), "cancel returned only after the full crop completed"
        assert not list((runtime_dir / "tooling" / "windows").rglob("*.wav"))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
