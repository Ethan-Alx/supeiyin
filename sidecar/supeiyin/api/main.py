from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from platformdirs import user_data_path

from supeiyin import __version__
from supeiyin.accounts.credentials import CredentialStore
from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.api.app import create_app
from supeiyin.api.lifecycle import LifecycleRegistry
from supeiyin.config.feature_flags import FeatureFlagRegistry, feature_flags_path
from supeiyin.diagnostics.startup import StartupTimingRecorder
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.engine.batch_job import BatchJobRunner
from supeiyin.engine.gates import ConnectionBudget, SchedulerGates
from supeiyin.engine.job_manager import JobManager
from supeiyin.engine.rest_job import RestJobRunner
from supeiyin.media.ffmpeg import ensure_ffmpeg_path, resolve_ffmpeg_path
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.service import SubtitleService
from supeiyin.transport.named_pipe import NamedPipeServer


@dataclass(frozen=True, slots=True)
class SidecarRuntime:
    app: FastAPI
    repository: Repository
    manager: JobManager
    credentials: CredentialStore
    named_pipe: NamedPipeServer


def reserve_loopback_socket() -> socket.socket:
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt":
        server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    server_socket.bind(("127.0.0.1", 0))
    server_socket.listen(128)
    return server_socket


def build_listening_event(port: int, *, pipe_name: str | None = None) -> str:
    payload: dict[str, object] = {
        "event": "listening",
        "port": port,
        "version": __version__,
    }
    if pipe_name:
        payload["pipe_name"] = pipe_name
    return json.dumps(
        payload,
        separators=(",", ":"),
    )


def bootstrap_subtitle_runtime(
    runtime_dir: Path,
    *,
    ffmpeg_path: Path | None,
    enable_cuda: bool | None,
    model: str,
) -> None:
    from local_subtitle_aligner.runtime import (
        ResourceManager,
        auto_cuda_requested,
        prepare_alignment_environment,
    )

    if ffmpeg_path is not None:
        if not ffmpeg_path.is_file():
            raise FileNotFoundError(f"bundled FFmpeg was not found: {ffmpeg_path}")
        os.environ["SUPEIYIN_FFMPEG_PATH"] = str(ffmpeg_path)
    if enable_cuda is not None:
        os.environ["INKFORGE_SUBTITLE_ENABLE_CUDA"] = "1" if enable_cuda else "0"

    def progress(message: str) -> None:
        _print_bootstrap_line(f"BOOTSTRAP {message}")

    manager = ResourceManager(runtime_dir=runtime_dir)
    prepare_alignment_environment(
        manager,
        require_runtime_python=True,
        progress=progress,
    )
    cuda_requested = auto_cuda_requested() if enable_cuda is None else enable_cuda
    manager.install_alignment_runtime(progress=progress, require_cuda=cuda_requested)
    manager.preload_alignment_model(model, progress=progress)
    health = manager.alignment_runtime_health(require_cuda=cuda_requested)
    if not health.ready:
        raise RuntimeError(f"subtitle runtime bootstrap failed: {health.message}")
    removed = cleanup_bootstrap_cache(runtime_dir)
    if removed:
        _print_bootstrap_line(f"BOOTSTRAP 已清理安装缓存 {removed} bytes")
    _print_bootstrap_line(f"BOOTSTRAP_READY {health.message}")


def _print_bootstrap_line(message: str) -> None:
    """Emit progress even when a Windows parent console is not UTF-8."""

    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        stream = getattr(sys.stdout, "buffer", None)
        if stream is not None:
            encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
            stream.write((message + "\n").encode(encoding, errors="replace"))
            stream.flush()
            return
        # Test doubles and redirected text streams may not expose .buffer.
        sys.stdout.write(message.encode("ascii", errors="replace").decode("ascii") + "\n")
        sys.stdout.flush()


def cleanup_bootstrap_cache(runtime_dir: Path) -> int:
    cache_dir = Path(runtime_dir) / "uv-cache"
    if not cache_dir.exists():
        return 0
    removed = sum(
        path.stat().st_size for path in cache_dir.rglob("*") if path.is_file()
    )
    shutil.rmtree(cache_dir, ignore_errors=True)
    return removed


def build_runtime(
    data_dir: Path,
    *,
    session_token: str,
    ffmpeg_path: Path | None = None,
) -> SidecarRuntime:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_path = resolve_ffmpeg_path(data_dir, explicit=ffmpeg_path)

    def ffmpeg_resolver() -> Path:
        return ensure_ffmpeg_path(data_dir, explicit=ffmpeg_path)

    startup_timings = StartupTimingRecorder()
    started = time.perf_counter()
    repository = Repository(data_dir / "jobs.db")
    startup_timings.record("database_open", (time.perf_counter() - started) * 1000)
    # Account/task reads belong to the authenticated API and are executed by
    # the repository executor there.  Reading the whole account table here
    # delayed the first ready probe without providing any readiness guarantee.
    batch_capability_cache = BatchCapabilityCache(data_dir / "batch-capabilities.json")
    credentials = CredentialStore()
    gates = SchedulerGates(
        global_jobs=int(os.getenv("SUPEIYIN_TTS_GLOBAL_JOBS", "5")),
        per_key_jobs=int(os.getenv("SUPEIYIN_TTS_PER_KEY_JOBS", "5")),
        per_key_requests=int(os.getenv("SUPEIYIN_TTS_PER_KEY_REQUESTS", "5")),
    )
    connection_budget = ConnectionBudget(32)
    jobs_root = data_dir / "jobs"
    feature_flags = FeatureFlagRegistry(feature_flags_path(data_dir))
    subtitle_service = SubtitleService(
        alignment_runner=LocalAlignmentRunner(),
        internal_root=jobs_root,
        feature_flags=feature_flags,
        artifact_publisher=ArtifactPublisher(repository),
    )
    rest_runner = RestJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=jobs_root,
        gates=gates,
        subtitle_service=subtitle_service,
        defer_subtitles=True,
        ffmpeg_path=ffmpeg_path,
        ffmpeg_resolver=ffmpeg_resolver,
        feature_flags=feature_flags,
        batch_capability_cache=batch_capability_cache,
    )
    batch_runner = BatchJobRunner(
        repository=repository,
        credentials=credentials,
        jobs_root=jobs_root,
        gates=gates,
        connection_budget=connection_budget,
        subtitle_service=subtitle_service,
        defer_subtitles=True,
        ffmpeg_path=ffmpeg_path,
        ffmpeg_resolver=ffmpeg_resolver,
        batch_capability_cache=batch_capability_cache,
        feature_flags=feature_flags,
    )
    manager = JobManager(
        repository,
        rest_runner=rest_runner,
        batch_runner=batch_runner,
        subtitle_service=subtitle_service,
        jobs_root=jobs_root,
    )
    app = create_app(
        repository=repository,
        session_token=session_token,
        credential_store=credentials,
        job_manager=manager,
        batch_capability_cache=batch_capability_cache,
        feature_flags=feature_flags,
        startup_timings=startup_timings,
    )
    named_pipe = NamedPipeServer(
        app,
        data_dir=data_dir,
        session_token=session_token,
    )
    app.state.named_pipe = named_pipe
    lifecycle = app.state.lifecycle
    if not isinstance(lifecycle, LifecycleRegistry):
        raise RuntimeError("Sidecar lifecycle registry is unavailable")

    async def start_named_pipe() -> None:
        named_pipe.start(asyncio.get_running_loop())

    lifecycle.add_startup(start_named_pipe)
    lifecycle.add_shutdown(named_pipe.stop)
    lifecycle.add_startup(manager.start)
    lifecycle.add_shutdown(manager.stop)
    return SidecarRuntime(app, repository, manager, credentials, named_pipe)


def main(argv: list[str] | None = None) -> int:
    _configure_console_encoding()
    parser = argparse.ArgumentParser(prog="supeiyin-sidecar")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--bootstrap-runtime", action="store_true")
    parser.add_argument("--runtime-dir", type=Path)
    parser.add_argument("--ffmpeg-path", type=Path)
    parser.add_argument("--enable-cuda", action="store_true", default=None)
    parser.add_argument("--model", default="base")
    args = parser.parse_args(argv)
    if args.bootstrap_runtime:
        bootstrap_subtitle_runtime(
            args.runtime_dir or (user_data_path("InkForgeSubtitleAligner") / "runtime"),
            ffmpeg_path=args.ffmpeg_path,
            enable_cuda=args.enable_cuda,
            model=str(args.model),
        )
        return 0
    session_token = os.environ.get("SUPEIYIN_SESSION_TOKEN", "")
    if not session_token:
        parser.error("SUPEIYIN_SESSION_TOKEN is required")
    data_dir = args.data_dir or user_data_path("SuPeiYin", "InkForge")
    ffmpeg_value = os.environ.get("SUPEIYIN_FFMPEG_PATH", "")
    ffmpeg_path = Path(ffmpeg_value) if ffmpeg_value else None
    runtime = build_runtime(data_dir, session_token=session_token, ffmpeg_path=ffmpeg_path)
    server_socket = reserve_loopback_socket()
    port = int(server_socket.getsockname()[1])
    runtime.app.state.port = port
    print(
        build_listening_event(
            port,
            pipe_name=runtime.named_pipe.name if os.name == "nt" else None,
        ),
        flush=True,
    )
    config = uvicorn.Config(
        runtime.app,
        host=None,
        port=None,
        log_level="info",
        access_log=False,
    )
    server = uvicorn.Server(config)
    runtime.app.state.uvicorn_server = server
    server.run(sockets=[server_socket])
    return 0


def _configure_console_encoding() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
