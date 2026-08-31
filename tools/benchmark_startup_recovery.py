from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from supeiyin.build_identity import current_build_identity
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


class _NeverRunner:
    async def run(self, *_args: object) -> Job:
        raise AssertionError("completed history must not be scheduled")


def seed_completed_history(database_path: Path, count: int) -> None:
    repository = Repository(database_path)
    if count <= 0:
        return
    template = Job.new(
        JobCreate(
            display_name="startup benchmark",
            mode=TtsMode.REST,
            language="en-US",
            account_id="benchmark-account",
            region="southeastasia",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=database_path.parent / "benchmark.txt",
            output_dir=database_path.parent / "output",
            subtitle_requested=False,
        )
    )
    template.status = JobStatus.COMPLETED
    repository.create_job(template)
    if count == 1:
        return
    with closing(sqlite3.connect(database_path)) as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE id = ?", (template.id,)
            ).fetchone()
            assert row is not None
            columns = list(row.keys())
            sql = (
                f"INSERT INTO jobs ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})"
            )
            values = []
            for index in range(1, count):
                item = dict(row)
                item["id"] = f"benchmark-job-{index:06d}"
                item["display_name"] = f"startup benchmark {index}"
                values.append(tuple(item[column] for column in columns))
            connection.executemany(sql, values)


def _p95(values: list[float]) -> float:
    if len(values) <= 1:
        return values[0] if values else 0.0
    return float(statistics.quantiles(values, n=100, method="inclusive")[94])


def sustained_monotonic_growth(
    values: Sequence[int | float],
    *,
    window: int = 20,
    minimum_delta: int | float = 0,
) -> bool:
    """Return true only for a material non-decreasing observation tail."""

    required = max(2, int(window))
    if len(values) < required:
        return False
    tail = [float(value) for value in values[-required:]]
    return (
        all(current >= previous for previous, current in zip(tail, tail[1:]))
        and tail[-1] - tail[0] >= float(minimum_delta)
    )


def summarize_soak_samples(
    samples: Sequence[Mapping[str, object]],
    *,
    elapsed_seconds: float,
    required_seconds: float = 86_400,
) -> dict[str, object]:
    """Evaluate the plan's 24-hour resource and responsiveness gate."""

    health_values = [float(sample.get("health_ms") or 0) for sample in samples]
    metric_policies = {
        "rss_bytes": 32 * 1024 * 1024,
        "handle_count": 32,
        "retained_tasks": 10,
        "database_queue_depth": 5,
    }
    growth: dict[str, bool] = {}
    for name, minimum_delta in metric_policies.items():
        values = [float(sample.get(name) or 0) for sample in samples]
        growth[name] = sustained_monotonic_growth(
            values,
            window=20,
            minimum_delta=minimum_delta,
        )
    health_p95 = _p95(health_values) if health_values else float("inf")
    ready_failures = sum(not bool(sample.get("ready")) for sample in samples)
    violations = [name for name, increasing in growth.items() if increasing]
    if ready_failures:
        violations.append("readiness_failures")
    if health_p95 >= 250:
        violations.append("health_p95")
    operational_passed = bool(samples) and not violations
    duration_qualified = elapsed_seconds >= required_seconds
    return {
        "sample_count": len(samples),
        "elapsed_seconds": round(float(elapsed_seconds), 3),
        "required_seconds": float(required_seconds),
        "duration_qualified": duration_qualified,
        "health_p95_ms": round(health_p95, 3),
        "readiness_failures": ready_failures,
        "sustained_monotonic_growth": growth,
        "violations": violations,
        "operational_passed": operational_passed,
        "passed": operational_passed and duration_qualified,
    }


def _http_json(
    *,
    port: int,
    token: str,
    path: str,
    method: str = "GET",
    payload: Mapping[str, object] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any] | list[Any], float]:
    body = None
    headers = {"Authorization": f"Bearer {token}"}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=body,
        method=method,
        headers=headers,
    )
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status = int(response.status)
        decoded = json.loads(response.read().decode("utf-8"))
    return status, decoded, (time.perf_counter() - started) * 1_000


def _pipe_json(
    *,
    pipe_name: str,
    token: str,
    path: str,
    timeout: float = 5.0,
) -> tuple[dict[str, Any], float]:
    """Exercise the documented length-prefixed desktop pipe protocol."""

    if os.name != "nt":
        raise RuntimeError("named-pipe benchmark is only available on Windows")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.WaitNamedPipeW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
    kernel.WaitNamedPipeW.restype = ctypes.c_int
    kernel.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
    ]
    kernel.ReadFile.restype = ctypes.c_int
    kernel.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
    ]
    kernel.WriteFile.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int

    def write_all(handle: int, data: bytes) -> None:
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + 65_536]
            buffer = ctypes.create_string_buffer(chunk)
            written = ctypes.c_ulong(0)
            if not kernel.WriteFile(
                ctypes.c_void_p(handle),
                buffer,
                len(chunk),
                ctypes.byref(written),
                None,
            ) or written.value == 0:
                raise OSError(ctypes.get_last_error(), "named-pipe write failed")
            offset += int(written.value)

    def read_exact(handle: int, size: int) -> bytes:
        result = bytearray()
        while len(result) < size:
            buffer = ctypes.create_string_buffer(min(65_536, size - len(result)))
            read = ctypes.c_ulong(0)
            if not kernel.ReadFile(
                ctypes.c_void_p(handle),
                buffer,
                len(buffer),
                ctypes.byref(read),
                None,
            ) or read.value == 0:
                raise OSError(ctypes.get_last_error(), "named-pipe read failed")
            result.extend(buffer.raw[: read.value])
        return bytes(result)

    started = time.perf_counter()
    if not kernel.WaitNamedPipeW(
        ctypes.c_wchar_p(pipe_name),
        max(1, int(timeout * 1_000)),
    ):
        raise TimeoutError(f"named pipe was not available within {timeout:.1f}s")
    handle_value = kernel.CreateFileW(
        ctypes.c_wchar_p(pipe_name),
        0x80000000 | 0x40000000,
        0,
        None,
        3,
        0,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle_value in (None, invalid):
        raise OSError(ctypes.get_last_error(), "named-pipe open failed")
    handle = int(handle_value)
    try:
        request_payload = json.dumps(
            {
                "method": "GET",
                "path": path,
                "headers": {"authorization": f"Bearer {token}"},
            },
            separators=(",", ":"),
        ).encode("utf-8")
        write_all(handle, len(request_payload).to_bytes(4, "little") + request_payload)
        response_size = int.from_bytes(read_exact(handle, 4), "little")
        if response_size <= 0 or response_size > 16 * 1024 * 1024:
            raise RuntimeError(f"invalid named-pipe response size: {response_size}")
        response = json.loads(read_exact(handle, response_size).decode("utf-8"))
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))
    if not isinstance(response, dict):
        raise RuntimeError("named-pipe response is not an object")
    return response, (time.perf_counter() - started) * 1_000


def _wait_for_listening_event(
    process: subprocess.Popen[bytes],
    stdout_path: Path,
    stderr_path: Path,
    *,
    timeout: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    observed_lines: set[str] = set()
    while time.monotonic() < deadline:
        if stdout_path.is_file():
            for raw_line in stdout_path.read_text(
                encoding="utf-8",
                errors="replace",
            ).splitlines():
                line = raw_line.strip()
                if not line or line in observed_lines:
                    continue
                observed_lines.add(line)
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if payload.get("event") != "listening":
                    raise RuntimeError(
                        "sidecar emitted an obsolete or invalid lifecycle event: "
                        f"{payload.get('event')!r}"
                    )
                return payload
        if process.poll() is not None:
            stderr = (
                stderr_path.read_text(encoding="utf-8", errors="replace")
                if stderr_path.is_file()
                else ""
            )
            raise RuntimeError(
                f"sidecar exited before listening (exit={process.returncode}): "
                f"{stderr[-2_000:]}"
            )
        time.sleep(0.05)
    raise TimeoutError(f"sidecar did not emit listening within {timeout:.1f}s")


def _wait_for_ready(
    *,
    process: subprocess.Popen[bytes],
    port: int,
    token: str,
    timeout: float,
) -> tuple[dict[str, Any], float]:
    deadline = time.monotonic() + timeout
    last_error: BaseException | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"sidecar exited before authenticated readiness (exit={process.returncode})"
            )
        try:
            status, payload, elapsed_ms = _http_json(
                port=port,
                token=token,
                path="/health/ready",
                timeout=min(2.0, max(0.1, deadline - time.monotonic())),
            )
            if status == 200 and isinstance(payload, dict) and payload.get("ready") is True:
                return payload, elapsed_ms
        except (OSError, ValueError, urllib.error.HTTPError) as exc:
            last_error = exc
        time.sleep(0.05)
    raise TimeoutError(
        "sidecar did not reach authenticated readiness"
        + (f": {type(last_error).__name__}: {last_error}" if last_error else "")
    )


def _stop_sidecar(
    process: subprocess.Popen[bytes],
    *,
    port: int | None,
    token: str,
) -> None:
    if process.poll() is not None:
        return
    if port is not None:
        try:
            _http_json(
                port=port,
                token=token,
                path="/lifecycle/shutdown",
                method="POST",
                payload={},
                timeout=2.0,
            )
        except (OSError, ValueError, urllib.error.HTTPError):
            pass
    try:
        process.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _force_stop_sidecar(process: subprocess.Popen[bytes]) -> None:
    """Simulate an abrupt desktop/process-tree termination."""

    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _launch_sidecar(
    case_root: Path,
    *,
    sidecar_command: Sequence[str],
    token: str,
    environment: Mapping[str, str] | None,
    label: str,
    startup_timeout: float,
) -> tuple[subprocess.Popen[bytes], int, Path, Path, float]:
    case_root = Path(case_root).resolve()
    case_root.mkdir(parents=True, exist_ok=True)
    stdout_path = case_root / f"{label}-stdout.log"
    stderr_path = case_root / f"{label}-stderr.log"
    env = os.environ.copy()
    env.update(environment or {})
    pyinstaller_temp = case_root / "pyinstaller-temp"
    pyinstaller_temp.mkdir(parents=True, exist_ok=True)
    for orphan in pyinstaller_temp.glob("_MEI*"):
        if orphan.is_dir():
            shutil.rmtree(orphan, ignore_errors=True)
        else:
            orphan.unlink(missing_ok=True)
    env.update(
        {
            "SUPEIYIN_SESSION_TOKEN": token,
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "TEMP": str(pyinstaller_temp),
            "TMP": str(pyinstaller_temp),
        }
    )
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    started = time.perf_counter()
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        process = subprocess.Popen(
            [*sidecar_command, "--data-dir", str(case_root)],
            env=env,
            stdout=stdout,
            stderr=stderr,
            creationflags=creationflags,
        )
    try:
        listening = _wait_for_listening_event(
            process,
            stdout_path,
            stderr_path,
            timeout=startup_timeout,
        )
    except Exception:
        _force_stop_sidecar(process)
        raise
    return (
        process,
        int(listening["port"]),
        stdout_path,
        stderr_path,
        (time.perf_counter() - started) * 1_000,
    )


def _process_resource_metrics(pid: int) -> dict[str, int]:
    """Read Windows RSS/private bytes/handle count without a psutil dependency."""

    if os.name != "nt":
        return {"rss_bytes": 0, "private_bytes": 0, "handle_count": 0}
    from ctypes import wintypes

    class ProcessMemoryCountersEx(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("page_fault_count", wintypes.DWORD),
            ("peak_working_set_size", ctypes.c_size_t),
            ("working_set_size", ctypes.c_size_t),
            ("quota_peak_paged_pool_usage", ctypes.c_size_t),
            ("quota_paged_pool_usage", ctypes.c_size_t),
            ("quota_peak_non_paged_pool_usage", ctypes.c_size_t),
            ("quota_non_paged_pool_usage", ctypes.c_size_t),
            ("pagefile_usage", ctypes.c_size_t),
            ("peak_pagefile_usage", ctypes.c_size_t),
            ("private_usage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    process_handle_count = kernel32.GetProcessHandleCount
    process_handle_count.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    process_handle_count.restype = wintypes.BOOL
    get_memory = psapi.GetProcessMemoryInfo
    get_memory.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ProcessMemoryCountersEx),
        wintypes.DWORD,
    ]
    get_memory.restype = wintypes.BOOL
    handle = open_process(0x0400 | 0x0010, False, int(pid))
    if not handle:
        raise OSError(ctypes.get_last_error(), f"cannot inspect sidecar pid {pid}")
    try:
        memory = ProcessMemoryCountersEx()
        memory.cb = ctypes.sizeof(memory)
        if not get_memory(handle, ctypes.byref(memory), memory.cb):
            raise OSError(ctypes.get_last_error(), "GetProcessMemoryInfo failed")
        handles = wintypes.DWORD()
        if not process_handle_count(handle, ctypes.byref(handles)):
            raise OSError(ctypes.get_last_error(), "GetProcessHandleCount failed")
        return {
            "rss_bytes": int(memory.working_set_size),
            "private_bytes": int(memory.private_usage),
            "handle_count": int(handles.value),
        }
    finally:
        close_handle(handle)


def _write_checkpoint(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def run_sidecar_soak(
    root: Path,
    *,
    sidecar_command: Sequence[str],
    duration_seconds: float = 86_400,
    required_duration_seconds: float = 86_400,
    sample_interval_seconds: float = 30,
    workload_interval_seconds: float = 300,
    environment: Mapping[str, str] | None = None,
    checkpoint_path: Path | None = None,
) -> dict[str, Any]:
    """Exercise a real Sidecar process while recording long-run resource trends."""

    root.mkdir(parents=True, exist_ok=True)
    _seed_sidecar_case(root, 300)
    token = f"soak-{os.getpid()}-{int(time.time())}"
    process, port, stdout_path, stderr_path, _ = _launch_sidecar(
        root,
        sidecar_command=sidecar_command,
        token=token,
        environment=environment,
        label="soak",
        startup_timeout=30,
    )
    listening = _wait_for_listening_event(
        process,
        stdout_path,
        stderr_path,
        timeout=1,
    )
    pipe_name = str(listening.get("pipe_name") or "")
    started = time.monotonic()
    deadline = started + max(0.1, float(duration_seconds))
    next_workload = started
    samples: list[dict[str, object]] = []
    accepted_job_ids: list[str] = []
    sample_index = 0
    try:
        while time.monotonic() < deadline or not samples:
            sample_index += 1
            sampled_at = datetime.now(UTC).isoformat()
            sample: dict[str, object] = {
                "index": sample_index,
                "sampled_at": sampled_at,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "ready": False,
            }
            try:
                _status, health, health_ms = _http_json(
                    port=port,
                    token=token,
                    path="/health/ready",
                    timeout=5,
                )
                if not isinstance(health, dict):
                    raise RuntimeError("readiness payload is not an object")
                activity = health.get("job_activity")
                activity = activity if isinstance(activity, dict) else {}
                lifecycle = health.get("lifecycle")
                lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
                database = lifecycle.get("database_executor")
                database = database if isinstance(database, dict) else {}
                submitted = int(database.get("submitted") or 0)
                completed = int(database.get("completed") or 0)
                active = int(database.get("active") or 0)
                retained_tasks = sum(
                    int(value or 0)
                    for key, value in activity.items()
                    if str(key).startswith("retained_")
                )
                active_tasks = sum(
                    int(value or 0)
                    for key, value in activity.items()
                    if str(key).startswith("active_")
                )
                service_pid = int(health.get("pid") or process.pid)
                sample.update(
                    {
                        "ready": health.get("ready") is True,
                        "pid": service_pid,
                        "health_ms": round(health_ms, 3),
                        "uptime_seconds": health.get("uptime_seconds"),
                        "retained_tasks": retained_tasks,
                        "active_tasks": active_tasks,
                        "database_queue_depth": max(
                            0,
                            submitted - completed - active,
                        ),
                        "database_queue_wait_max_ms": database.get(
                            "queue_wait_max_ms"
                        ),
                        **_process_resource_metrics(service_pid),
                    }
                )
                if os.name == "nt":
                    if not pipe_name:
                        raise RuntimeError("soak Sidecar has no named-pipe identity")
                    response, pipe_ms = _pipe_json(
                        pipe_name=pipe_name,
                        token=token,
                        path="/health/ready",
                        timeout=5,
                    )
                    sample["pipe_health_ms"] = round(pipe_ms, 3)
                    sample["pipe_status"] = int(response.get("status") or 0)
                    if sample["pipe_status"] != 200:
                        raise RuntimeError("named-pipe health failed during soak")
            except Exception as exc:
                sample["error"] = f"{type(exc).__name__}: {exc}"[:500]
            now = time.monotonic()
            if now >= next_workload and process.poll() is None:
                request_id = f"soak-{sample_index}-{int(now * 1000)}"
                try:
                    status_code, accepted, acceptance_ms = _http_json(
                        port=port,
                        token=token,
                        path="/jobs",
                        method="POST",
                        payload={
                            "display_name": f"soak cycle {sample_index}",
                            "mode": "rest",
                            "language": "en-US",
                            "account_id": "benchmark-account",
                            "region": "southeastasia",
                            "voice": {
                                "short_name": "en-US-JennyNeural",
                                "output_format": "riff-24khz-16bit-mono-pcm",
                                "rate": 1.0,
                                "pitch_hz": 0,
                                "volume": 1.0,
                                "style": "default",
                                "style_degree": 1.0,
                            },
                            "input_text": "This local soak cycle tests durable acceptance.",
                            "output_dir": str(root / "output"),
                            "subtitle_requested": False,
                            "client_request_id": request_id,
                        },
                        timeout=5,
                    )
                    if status_code != 201 or not isinstance(accepted, dict):
                        raise RuntimeError(f"workload acceptance returned {status_code}")
                    accepted_job_ids.append(str(accepted["id"]))
                    sample["workload_acceptance_ms"] = round(acceptance_ms, 3)
                    sample["workload_job_id"] = str(accepted["id"])
                except Exception as exc:
                    sample["workload_error"] = f"{type(exc).__name__}: {exc}"[:500]
                next_workload = now + max(1.0, float(workload_interval_seconds))
            samples.append(sample)
            elapsed = time.monotonic() - started
            summary = summarize_soak_samples(
                samples,
                elapsed_seconds=elapsed,
                required_seconds=required_duration_seconds,
            )
            partial: dict[str, object] = {
                "schema_version": 1,
                "mode": "sidecar_24h_soak",
                "sidecar_command": [str(part) for part in sidecar_command],
                "build_identity": (
                    health.get("build_identity")
                    if isinstance(locals().get("health"), dict)
                    else current_build_identity().as_dict()
                ),
                "summary": summary,
                "accepted_job_ids": accepted_job_ids,
                "samples": samples,
                "passed": bool(summary["passed"]),
            }
            if checkpoint_path is not None:
                _write_checkpoint(checkpoint_path, partial)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(max(0.1, sample_interval_seconds), remaining, 60.0))
    finally:
        _stop_sidecar(process, port=port, token=token)
    elapsed = time.monotonic() - started
    summary = summarize_soak_samples(
        samples,
        elapsed_seconds=elapsed,
        required_seconds=required_duration_seconds,
    )
    report = {
        "schema_version": 1,
        "mode": "sidecar_24h_soak",
        "sidecar_command": [str(part) for part in sidecar_command],
        "build_identity": (
            health.get("build_identity")
            if isinstance(locals().get("health"), dict)
            else current_build_identity().as_dict()
        ),
        "summary": summary,
        "accepted_job_ids": accepted_job_ids,
        "samples": samples,
        "passed": bool(summary["passed"]),
    }
    if checkpoint_path is not None:
        _write_checkpoint(checkpoint_path, report)
    return report


_RECOVERY_PHASES: dict[str, tuple[TtsMode, JobStatus]] = {
    "rest_running": (TtsMode.REST, JobStatus.RUNNING),
    "batch_submitting": (TtsMode.BATCH, JobStatus.PREPARING),
    "batch_downloading": (TtsMode.BATCH, JobStatus.DOWNLOADING),
    "merging": (TtsMode.REST, JobStatus.MERGING),
    "subtitling": (TtsMode.REST, JobStatus.SUBTITLING),
}


def _seed_recovery_phase(case_root: Path, phase: str) -> tuple[str, str | None, int]:
    mode, status = _RECOVERY_PHASES[phase]
    case_root.mkdir(parents=True, exist_ok=True)
    source = case_root / "recovery-source.txt"
    source.write_text("A durable job must survive an abrupt process exit.", encoding="utf-8")
    repository = Repository(case_root / "jobs.db")
    try:
        job = repository.list_jobs()[0]
    except IndexError:
        job = Job.new(
            JobCreate(
                display_name=f"hard kill {phase}",
                mode=mode,
                language="en-US",
                account_id="benchmark-account",
                region="southeastasia",
                voice=VoiceSettings(
                    short_name="en-US-JennyNeural",
                    output_format=OutputFormat.MP3_24K_160K,
                ),
                input_path=source,
                output_dir=case_root / "output",
                subtitle_requested=phase == "subtitling",
            )
        )
        repository.create_job(
            job,
            command_scope="synthesis",
            client_request_id=f"hard-kill-{phase}",
            payload_fingerprint=f"hard-kill-{phase}-payload-v1",
        )
    try:
        repository.get_account("benchmark-account")
    except KeyError:
        repository.create_account(
            AzureAccount(
                id="benchmark-account",
                display_name="Hard-kill benchmark",
                region="southeastasia",
                credential_id="benchmark-credential",
            )
        )
    job = repository.get_job(job.id)
    job.mode = mode
    job.status = status
    job.error_code = None
    job.error_message = None
    if mode == TtsMode.BATCH:
        job.batch_synthesis_id = f"hard-kill-remote-{phase}"
        job.batch_submitted = phase == "batch_downloading"
    job.revision += 1
    job.updated_at = datetime.now(UTC)
    repository.save_job(job, expected_revision=job.persisted_revision)
    return job.id, job.batch_synthesis_id, job.revision


def run_hard_kill_recovery_matrix(
    root: Path,
    *,
    sidecar_command: Sequence[str],
    phases: tuple[str, ...] = tuple(_RECOVERY_PHASES),
    cycles: int = 20,
    environment: Mapping[str, str] | None = None,
    startup_timeout: float = 30.0,
) -> dict[str, Any]:
    """Hard-kill and restart the real Sidecar at each durable domain stage."""

    unknown = [phase for phase in phases if phase not in _RECOVERY_PHASES]
    if unknown:
        raise ValueError(f"unknown recovery phase: {unknown[0]}")
    root.mkdir(parents=True, exist_ok=True)
    threshold_ms = 10_000
    cases: list[dict[str, Any]] = []
    identities: list[dict[str, Any]] = []
    for phase in phases:
        case_root = root / phase
        readable_values: list[float] = []
        completed = 0
        previous_revision = -1
        preserved_remote_id: str | None = None
        for cycle in range(1, max(1, cycles) + 1):
            job_id, remote_id, seeded_revision = _seed_recovery_phase(case_root, phase)
            if preserved_remote_id is None:
                preserved_remote_id = remote_id
            elif remote_id != preserved_remote_id:
                raise RuntimeError(f"{phase} remote operation identity changed before restart")
            token = f"hard-kill-{os.getpid()}-{phase}-{cycle}"
            process, _port, _stdout, _stderr, _ = _launch_sidecar(
                case_root,
                sidecar_command=sidecar_command,
                token=token,
                environment=environment,
                label=f"cycle-{cycle}-crashed",
                startup_timeout=startup_timeout,
            )
            _force_stop_sidecar(process)

            restart_started = time.perf_counter()
            restarted, port, _stdout, _stderr, _ = _launch_sidecar(
                case_root,
                sidecar_command=sidecar_command,
                token=token,
                environment=environment,
                label=f"cycle-{cycle}-restarted",
                startup_timeout=startup_timeout,
            )
            try:
                ready, _ = _wait_for_ready(
                    process=restarted,
                    port=port,
                    token=token,
                    timeout=min(startup_timeout, threshold_ms / 1_000),
                )
                _, payload, _ = _http_json(
                    port=port,
                    token=token,
                    path=f"/jobs/{job_id}",
                    timeout=2.0,
                )
                readable_ms = (time.perf_counter() - restart_started) * 1_000
                if not isinstance(payload, dict) or payload.get("id") != job_id:
                    raise RuntimeError(f"{phase} durable job is not readable after restart")
                revision = int(payload.get("revision") or 0)
                if revision < max(seeded_revision, previous_revision):
                    raise RuntimeError(f"{phase} job revision regressed after restart")
                if payload.get("status") == JobStatus.DRAFT.value:
                    raise RuntimeError(f"{phase} job status regressed to draft")
                if preserved_remote_id is not None and (
                    payload.get("batch_synthesis_id") != preserved_remote_id
                ):
                    raise RuntimeError(f"{phase} remote operation identity was not preserved")
                repository = Repository(case_root / "jobs.db")
                if len(repository.list_jobs()) != 1:
                    raise RuntimeError(f"{phase} restart duplicated or lost the durable job")
                identity = ready.get("build_identity")
                if isinstance(identity, dict):
                    identities.append(identity)
                previous_revision = revision
                readable_values.append(readable_ms)
                completed += 1
            finally:
                _stop_sidecar(restarted, port=port, token=token)
        maximum = max(readable_values, default=float("inf"))
        cases.append(
            {
                "phase": phase,
                "cycles_requested": max(1, cycles),
                "cycles_completed": completed,
                "max_readable_ms": round(maximum, 3),
                "p95_readable_ms": round(_p95(readable_values), 3),
                "remote_operation_id": preserved_remote_id,
                "passed": completed == max(1, cycles) and maximum < threshold_ms,
            }
        )
    build_identity = identities[0] if identities else current_build_identity().as_dict()
    return {
        "schema_version": 1,
        "mode": "sidecar_hard_kill_recovery",
        "sidecar_command": [str(part) for part in sidecar_command],
        "build_identity": build_identity,
        "requirements": {"readable_within_ms": threshold_ms},
        "cases": cases,
        "passed": all(bool(case["passed"]) for case in cases),
    }


def _seed_sidecar_case(case_root: Path, historical_jobs: int) -> None:
    case_root.mkdir(parents=True, exist_ok=True)
    seed_completed_history(case_root / "jobs.db", historical_jobs)
    repository = Repository(case_root / "jobs.db")
    try:
        repository.get_account("benchmark-account")
    except KeyError:
        repository.create_account(
            AzureAccount(
                id="benchmark-account",
                display_name="Startup benchmark",
                region="southeastasia",
                credential_id="benchmark-credential",
            )
        )


def _measure_sidecar_process(
    case_root: Path,
    *,
    sidecar_command: Sequence[str],
    environment: Mapping[str, str] | None,
    startup_timeout: float,
) -> tuple[dict[str, float], dict[str, Any], str]:
    token = f"startup-benchmark-{os.getpid()}-{case_root.name}"
    stdout_path = case_root / "sidecar-stdout.log"
    stderr_path = case_root / "sidecar-stderr.log"
    env = os.environ.copy()
    env.update(environment or {})
    env.update(
        {
            "SUPEIYIN_SESSION_TOKEN": token,
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    launch_started = time.perf_counter()
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        process = subprocess.Popen(
            [*sidecar_command, "--data-dir", str(case_root)],
            env=env,
            stdout=stdout,
            stderr=stderr,
            creationflags=creationflags,
        )
    port: int | None = None
    try:
        listening = _wait_for_listening_event(
            process,
            stdout_path,
            stderr_path,
            timeout=startup_timeout,
        )
        listening_ms = (time.perf_counter() - launch_started) * 1_000
        port = int(listening["port"])
        ready, _ = _wait_for_ready(
            process=process,
            port=port,
            token=token,
            timeout=startup_timeout,
        )
        ready_ms = (time.perf_counter() - launch_started) * 1_000

        _, health, health_ms = _http_json(
            port=port,
            token=token,
            path="/health/ready",
        )
        if not isinstance(health, dict) or health.get("ready") is not True:
            raise RuntimeError("authenticated readiness regressed after startup")
        pipe_health_ms = 0.0
        if os.name == "nt":
            pipe_name = str(listening.get("pipe_name") or "")
            if not pipe_name:
                raise RuntimeError("Windows listening event has no named-pipe identity")
            pipe_response, pipe_health_ms = _pipe_json(
                pipe_name=pipe_name,
                token=token,
                path="/health/ready",
            )
            if int(pipe_response.get("status") or 0) != 200:
                raise RuntimeError("authenticated named-pipe readiness failed")
        _, accounts, accounts_ms = _http_json(
            port=port,
            token=token,
            path="/accounts",
        )
        if not isinstance(accounts, list) or not any(
            isinstance(account, dict) and account.get("id") == "benchmark-account"
            for account in accounts
        ):
            raise RuntimeError("seeded account is not visible through the HTTP interface")
        _, first_page, first_page_ms = _http_json(
            port=port,
            token=token,
            path=(
                "/jobs-page?summary=true&page=1&page_size=80"
                "&status_filter=all&query="
            ),
        )
        if not isinstance(first_page, dict) or "items" not in first_page:
            raise RuntimeError("task first page response is invalid")

        accepted_status, accepted, acceptance_ms = _http_json(
            port=port,
            token=token,
            path="/jobs",
            method="POST",
            payload={
                "display_name": "startup durable acceptance",
                "mode": "rest",
                "language": "en-US",
                "account_id": "benchmark-account",
                "region": "southeastasia",
                "voice": {
                    "short_name": "en-US-JennyNeural",
                    "output_format": "riff-24khz-16bit-mono-pcm",
                    "rate": 1.0,
                    "pitch_hz": 0,
                    "volume": 1.0,
                    "style": "default",
                    "style_degree": 1.0,
                },
                "input_text": "This task measures durable local acceptance.",
                "output_dir": str(case_root / "output"),
                "subtitle_requested": False,
                "client_request_id": f"benchmark-{case_root.name}",
            },
        )
        if accepted_status != 201 or not isinstance(accepted, dict) or not accepted.get("id"):
            raise RuntimeError("durable job acceptance response is invalid")
        identity = ready.get("build_identity")
        if not isinstance(identity, dict) or not identity.get("build_id"):
            raise RuntimeError("readiness response has no build identity")
        return (
            {
                "launch_to_listening_ms": listening_ms,
                "launch_to_ready_ms": ready_ms,
                "health_ms": health_ms,
                "pipe_health_ms": pipe_health_ms,
                "accounts_ms": accounts_ms,
                "first_page_ms": first_page_ms,
                "durable_acceptance_ms": acceptance_ms,
            },
            identity,
            str(accepted["id"]),
        )
    finally:
        _stop_sidecar(process, port=port, token=token)


def run_sidecar_matrix(
    root: Path,
    *,
    sidecar_command: Sequence[str],
    counts: tuple[int, ...] = (0, 300, 3_000),
    samples: int = 5,
    environment: Mapping[str, str] | None = None,
    startup_timeout: float = 30.0,
) -> dict[str, Any]:
    """Benchmark the authenticated installed/frozen Sidecar interface."""

    root.mkdir(parents=True, exist_ok=True)
    requirements = {
        "health_p95_ms": 250,
        "accounts_p95_ms": 2_000,
        "first_page_p95_ms": 2_000,
        "durable_acceptance_p95_ms": 2_000,
    }
    if os.name == "nt":
        requirements = {
            "health_p95_ms": 250,
            "pipe_health_p95_ms": 250,
            "accounts_p95_ms": 2_000,
            "first_page_p95_ms": 2_000,
            "durable_acceptance_p95_ms": 2_000,
        }
    cases: list[dict[str, Any]] = []
    identities: list[dict[str, Any]] = []
    for count in counts:
        measurements: dict[str, list[float]] = {
            "launch_to_listening_ms": [],
            "launch_to_ready_ms": [],
            "health_ms": [],
            "pipe_health_ms": [],
            "accounts_ms": [],
            "first_page_ms": [],
            "durable_acceptance_ms": [],
        }
        accepted_job_ids: list[str] = []
        for sample in range(max(1, samples)):
            case_root = root / f"jobs-{count}" / f"sample-{sample + 1}"
            _seed_sidecar_case(case_root, count)
            measured, identity, accepted_job_id = _measure_sidecar_process(
                case_root,
                sidecar_command=sidecar_command,
                environment=environment,
                startup_timeout=startup_timeout,
            )
            identities.append(identity)
            accepted_job_ids.append(accepted_job_id)
            for name, value in measured.items():
                measurements[name].append(value)
        p95 = {name: round(_p95(values), 3) for name, values in measurements.items()}
        passed = (
            p95["health_ms"] < requirements["health_p95_ms"]
            and (
                os.name != "nt"
                or p95["pipe_health_ms"] < requirements["pipe_health_p95_ms"]
            )
            and p95["accounts_ms"] < requirements["accounts_p95_ms"]
            and p95["first_page_ms"] < requirements["first_page_p95_ms"]
            and p95["durable_acceptance_ms"]
            < requirements["durable_acceptance_p95_ms"]
        )
        cases.append(
            {
                "historical_jobs": count,
                "samples": max(1, samples),
                "p95_ms": p95,
                "requirements": requirements,
                "accepted_job_ids": accepted_job_ids,
                "passed": passed,
            }
        )
    identity = identities[0] if identities else current_build_identity().as_dict()
    identity_fields = (
        "product_version",
        "build_id",
        "git_commit",
        "dirty",
        "build_channel",
        "artifact_sha256",
    )
    identity_signature = tuple(identity.get(field) for field in identity_fields)
    identity_consistent = all(
        tuple(item.get(field) for field in identity_fields) == identity_signature
        for item in identities
    )
    return {
        "schema_version": 2,
        "mode": "sidecar_http_end_to_end",
        "sidecar_command": [str(part) for part in sidecar_command],
        "build_identity": identity,
        "identity_consistent": identity_consistent,
        "cases": cases,
        "passed": identity_consistent and all(bool(case["passed"]) for case in cases),
    }


async def _measure_recovery_ready(repository: Repository) -> float:
    manager = JobManager(
        repository,
        rest_runner=_NeverRunner(),
        batch_runner=_NeverRunner(),
    )
    started = time.perf_counter()
    manager.start()
    while manager.lifecycle_snapshot()["state"] == "recovering":
        await asyncio.sleep(0)
    elapsed = (time.perf_counter() - started) * 1_000
    await manager.stop()
    return elapsed


async def benchmark_database(database_path: Path, *, samples: int = 5) -> dict[str, Any]:
    measurements: dict[str, list[float]] = {
        "repository_open_ms": [],
        "health_probe_ms": [],
        "first_page_ms": [],
        "recovery_ready_ms": [],
    }
    for _ in range(max(1, samples)):
        started = time.perf_counter()
        repository = Repository(database_path)
        measurements["repository_open_ms"].append((time.perf_counter() - started) * 1_000)

        started = time.perf_counter()
        with closing(sqlite3.connect(database_path)) as connection:
            connection.execute("SELECT 1").fetchone()
        measurements["health_probe_ms"].append((time.perf_counter() - started) * 1_000)

        started = time.perf_counter()
        repository.list_jobs_page(page=1, page_size=80)
        measurements["first_page_ms"].append((time.perf_counter() - started) * 1_000)
        measurements["recovery_ready_ms"].append(await _measure_recovery_ready(repository))

    p95 = {name: round(_p95(values), 3) for name, values in measurements.items()}
    return {
        "samples": max(1, samples),
        "p95_ms": p95,
        "requirements": {
            "health_p95_ms": 250,
            "first_page_p95_ms": 2_000,
        },
        "passed": p95["health_probe_ms"] < 250 and p95["first_page_ms"] < 2_000,
    }


async def run_matrix(
    root: Path,
    *,
    counts: tuple[int, ...] = (0, 300, 3_000),
    samples: int = 5,
) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    cases: list[dict[str, Any]] = []
    for count in counts:
        case_root = root / f"jobs-{count}"
        case_root.mkdir(parents=True, exist_ok=True)
        database_path = case_root / "jobs.db"
        seed_completed_history(database_path, count)
        result = await benchmark_database(database_path, samples=samples)
        cases.append({"historical_jobs": count, **result})
    return {
        "schema_version": 1,
        "mode": "repository_microbenchmark",
        "build_identity": current_build_identity().as_dict(),
        "cases": cases,
        "passed": all(bool(case["passed"]) for case in cases),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark 0/300/3000 history startup paths")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--cycles", type=int, default=20)
    parser.add_argument(
        "--soak-hours",
        type=float,
        default=0,
        help="monitor a real frozen Sidecar for this many hours",
    )
    parser.add_argument("--sample-seconds", type=float, default=30)
    parser.add_argument("--workload-seconds", type=float, default=300)
    parser.add_argument(
        "--soak-smoke",
        action="store_true",
        help="qualify only the requested short duration; never counts as the 24h RC gate",
    )
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument(
        "--hard-kill-matrix",
        action="store_true",
        help="hard-kill and restart the Sidecar in each durable recovery stage",
    )
    parser.add_argument(
        "--sidecar-exe",
        type=Path,
        help="run the authenticated end-to-end matrix against this frozen Sidecar",
    )
    args = parser.parse_args()
    if args.work_dir is None:
        temporary = tempfile.TemporaryDirectory(prefix="supeiyin-startup-benchmark-")
        work_dir = Path(temporary.name)
    else:
        temporary = None
        work_dir = args.work_dir
    try:
        if args.soak_hours > 0:
            if args.sidecar_exe is None:
                parser.error("--soak-hours requires --sidecar-exe")
            duration_seconds = max(1.0, args.soak_hours * 3_600)
            report = run_sidecar_soak(
                work_dir,
                sidecar_command=(str(args.sidecar_exe.resolve()),),
                duration_seconds=duration_seconds,
                required_duration_seconds=(
                    duration_seconds if args.soak_smoke else 86_400
                ),
                sample_interval_seconds=max(0.1, args.sample_seconds),
                workload_interval_seconds=max(1.0, args.workload_seconds),
                checkpoint_path=args.output,
            )
            if args.soak_smoke:
                report["qualification"] = "smoke_only"
        elif args.hard_kill_matrix:
            if args.sidecar_exe is None:
                parser.error("--hard-kill-matrix requires --sidecar-exe")
            report = run_hard_kill_recovery_matrix(
                work_dir,
                sidecar_command=(str(args.sidecar_exe.resolve()),),
                cycles=max(1, args.cycles),
            )
        elif args.sidecar_exe is not None:
            report = run_sidecar_matrix(
                work_dir,
                sidecar_command=(str(args.sidecar_exe.resolve()),),
                samples=max(1, args.samples),
            )
        else:
            report = asyncio.run(run_matrix(work_dir, samples=max(1, args.samples)))
    finally:
        if temporary is not None:
            temporary.cleanup()
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
