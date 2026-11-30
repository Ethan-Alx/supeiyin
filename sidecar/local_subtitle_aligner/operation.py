"""Cooperative ownership and bounded subprocess work for runtime preparation."""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from typing import Any


class RuntimeOperationStopped(Exception):
    """Preparation stopped intentionally; never retry it as an install failure."""


class RuntimePreparationCancelled(RuntimeOperationStopped):
    pass


class RuntimePreparationTimeout(RuntimeOperationStopped, TimeoutError):
    pass


@dataclass
class RuntimeOperation:
    deadline: float
    cancelled: threading.Event = field(default_factory=threading.Event)

    def check(self) -> None:
        if self.cancelled.is_set():
            raise RuntimePreparationCancelled("runtime preparation cancelled")
        if time.monotonic() >= self.deadline:
            raise RuntimePreparationTimeout("runtime preparation deadline exceeded")


_LOCAL = threading.local()
_DLL_LOCK = threading.RLock()


@contextmanager
def dll_launch_lock() -> Iterator[None]:
    """The DLL search directory is process-global, shared by both launchers."""
    while not _DLL_LOCK.acquire(timeout=0.05):
        check_operation()
    try:
        check_operation()
        yield
    finally:
        _DLL_LOCK.release()


def current_operation() -> RuntimeOperation | None:
    return getattr(_LOCAL, "operation", None)


def check_operation() -> None:
    operation = current_operation()
    if operation is not None:
        operation.check()


@contextmanager
def runtime_operation(operation: RuntimeOperation) -> Iterator[None]:
    previous = current_operation()
    _LOCAL.operation = operation
    try:
        operation.check()
        yield
    finally:
        _LOCAL.operation = previous


def _terminate_tree(process: subprocess.Popen, job=None) -> None:
    if job is not None:
        job.close()
    elif os.name == "nt":
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=2, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    else:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    if process.poll() is None:
        with suppress(OSError):
            process.kill()
    process.wait(timeout=3)


def start_owned_process(command: list[str], *, launch_context: Callable = nullcontext, **kwargs):
    """Launch into an owned tree before permitting any child execution."""
    if os.name != "nt":
        kwargs.setdefault("start_new_session", True)
    job = None
    process = None
    try:
        if os.name == "nt":
            from local_subtitle_aligner.windows_job import WindowsProcessJob

            job = WindowsProcessJob()
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x4  # CREATE_SUSPENDED
        with launch_context():
            check_operation()
            process = subprocess.Popen(command, **kwargs)
            if job is not None:
                job.assign_and_resume(process)
    except BaseException:
        if job is not None:
            job.close()
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        raise
    return process, job


def run_controlled(
    command: list[str], *, timeout: float = 30 * 60,
    on_stdout: Callable[[str], None] | None = None,
    launch_context: Callable = nullcontext,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """Drain bounded pipes while checking cancellation and an absolute deadline."""
    check_operation()
    deadline = time.monotonic() + timeout
    check = kwargs.pop("check", False)
    kwargs.pop("capture_output", None)
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)
    kwargs.setdefault("text", True)
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    process, job = start_owned_process(command, launch_context=launch_context, **kwargs)
    events: queue.Queue[tuple[int, str | None]] = queue.Queue(maxsize=64)
    stop = threading.Event()

    def put(item: tuple[int, str | None]) -> None:
        while not stop.is_set():
            try:
                events.put(item, timeout=0.05)
                return
            except queue.Full:
                continue

    def read(index: int, stream: Any) -> None:
        try:
            while not stop.is_set():
                line = stream.readline(8192)
                if not line:
                    break
                put((index, line))
        finally:
            put((index, None))

    streams = [process.stdout, process.stderr]
    readers = [threading.Thread(target=read, args=(index, stream), daemon=True)
               for index, stream in enumerate(streams) if stream is not None]
    output = ["", ""]
    closed = 0
    try:
        for reader in readers:
            reader.start()
        while closed < len(readers) or process.poll() is None:
            check_operation()
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(command, timeout, output[0], output[1])
            try:
                index, line = events.get(timeout=0.05)
            except queue.Empty:
                continue
            if line is None:
                closed += 1
            else:
                output[index] = (output[index] + line)[-65536:]
                if index == 0 and on_stdout:
                    on_stdout(line)
        code = process.wait(timeout=1)
        check_operation()
    except BaseException:
        _terminate_tree(process, job)
        raise
    finally:
        stop.set()
        if job is not None:
            job.close()
        for reader in readers:
            if reader.ident is not None:
                reader.join(timeout=1)
        for stream in streams:
            if stream is not None:
                stream.close()
    if check and code:
        raise subprocess.CalledProcessError(code, command, output[0], output[1])
    return subprocess.CompletedProcess(command, code, output[0], output[1])


def run_probe(command: list[str], *, launch_context: Callable = nullcontext, **kwargs):
    # Preserve injected subprocess runners outside managed preparation.
    if current_operation() is None:
        with launch_context():
            return subprocess.run(command, **kwargs)
    return run_controlled(command, launch_context=launch_context, **kwargs)
