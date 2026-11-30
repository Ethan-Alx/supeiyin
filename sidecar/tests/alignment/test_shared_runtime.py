from __future__ import annotations

import multiprocessing
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from local_subtitle_aligner import runtime as resources
from supeiyin.alignment.runtime import AlignmentRuntimeManager, AlignmentRuntimeStatus


@pytest.mark.parametrize('baseline_ready', [True, False])
def test_optional_accelerator_install_failure_preserves_working_runtime(tmp_path, monkeypatch, baseline_ready):
    manager = AlignmentRuntimeManager(tmp_path)
    installs = []

    def probe(*, require_accelerator=True):
        return AlignmentRuntimeStatus(baseline_ready and not require_accelerator,
            tmp_path, manager.python_path(), 'baseline probe')

    def install(*args, **kwargs):
        installs.append(1)
        raise RuntimeError('download unavailable')

    monkeypatch.setattr(manager, '_probe_status', probe, raising=False)
    monkeypatch.setattr(resources, 'prepare_alignment_environment', install)
    if baseline_ready:
        first = manager.prepare(timeout_seconds=2)
        assert first.ready and first.runtime_probe_warning
        assert manager.prepare(timeout_seconds=2).ready
        assert installs == [1], 'do not retry an unavailable accelerator for every queued job'
    else:
        with pytest.raises(RuntimeError, match='download unavailable'):
            manager.prepare(timeout_seconds=2)


def _prepare_in_separate_process(root, started, release, results):
    root = Path(root)

    class Manager(AlignmentRuntimeManager):
        def status(self):
            return AlignmentRuntimeStatus(
                (root / "ready").exists(), root, self.python_path(), "isolated process runtime"
            )

    def install(_manager, **_kwargs):
        with (root / "owners").open("a", encoding="utf-8") as stream:
            stream.write("owner\n")
        time.sleep(0.15)
        (root / "ready").touch()

    resources.prepare_alignment_environment = install
    started.put(True)
    if not release.wait(5):
        raise TimeoutError("test start barrier")
    results.put(Manager(root).prepare(timeout_seconds=3).ready)


def test_prepare_serializes_downloads_across_processes(tmp_path):
    context = multiprocessing.get_context("spawn")
    started, results = context.Queue(), context.Queue()
    release = context.Event()
    processes = [context.Process(target=_prepare_in_separate_process,
                                 args=(str(tmp_path), started, release, results)) for _ in range(2)]
    try:
        for process in processes:
            process.start()
        assert all(started.get(timeout=5) for _ in processes)
        release.set()
        assert all(results.get(timeout=5) for _ in processes)
        for process in processes:
            process.join(timeout=5)
            assert process.exitcode == 0
        assert (tmp_path / "owners").read_text(encoding="utf-8").splitlines() == ["owner"]
    finally:
        release.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=2)
        started.close()
        results.close()


def test_simultaneous_prepare_runs_resource_preparation_once(tmp_path, monkeypatch):
    entered = threading.Event()
    second_status = threading.Event()
    release = threading.Event()
    ready = threading.Event()
    calls = []
    probes = []

    def status(manager):
        probes.append(1)
        if len(probes) == 2:
            second_status.set()
        return AlignmentRuntimeStatus(
            ready.is_set(), manager.runtime_dir, manager.python_path(), "test runtime"
        )

    def install(_manager, **_kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(2)
        ready.set()

    monkeypatch.setattr(AlignmentRuntimeManager, "status", status)
    monkeypatch.setattr(resources, "prepare_alignment_environment", install)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(AlignmentRuntimeManager(tmp_path).prepare)
        try:
            assert entered.wait(1)
            second = pool.submit(AlignmentRuntimeManager(tmp_path).prepare)
            second_status.wait(0.2)
        finally:
            release.set()
        assert first.result(timeout=1).ready
        assert second.result(timeout=1).ready
    assert len(calls) == 1


def test_prepare_deadline_stops_trickling_download_and_keeps_partial(tmp_path, monkeypatch):
    finished = threading.Event()
    owner_stopped = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                for _ in range(1000):
                    if finished.wait(0.02):
                        break
                    self.wfile.write(b"x")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    definition = resources.ResourceDefinition(
        id="slow-test", label="isolated slow resource", version="1",
        url=f"http://127.0.0.1:{server.server_port}/resource", sha256="",
        size_bytes=1000, relative_path="downloads/test.bin",
    )

    def install(manager, **_kwargs):
        try:
            manager.download_definition(definition)
        finally:
            owner_stopped.set()

    monkeypatch.setattr(resources, "prepare_alignment_environment", install)
    manager = AlignmentRuntimeManager(tmp_path / "runtime")
    try:
        with pytest.raises(TimeoutError, match="deadline"):
            manager.prepare(timeout_seconds=0.3)
        assert owner_stopped.wait(1)
        partial = manager.runtime_dir / "downloads/test.bin.part"
        assert 0 < partial.stat().st_size < 1000
        assert not partial.with_suffix("").exists()
        assert requests == ["/resource"]
    finally:
        finished.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


@pytest.mark.parametrize("leave_reason", ["cancel", "deadline"])
def test_prepare_shares_owner_and_detaches_only_leaving_waiter(
    tmp_path, monkeypatch, leave_reason
):
    entered = threading.Event()
    joined = threading.Event()
    finish = threading.Event()
    ready = threading.Event()
    cancel = threading.Event()
    calls = []

    def status(manager):
        return AlignmentRuntimeStatus(
            ready.is_set(), manager.runtime_dir, manager.python_path(), "test runtime"
        )

    def install(_manager, *, progress, **_kwargs):
        calls.append(1)
        entered.set()
        while not finish.wait(0.01):
            progress("preparing")
        ready.set()

    monkeypatch.setattr(AlignmentRuntimeManager, "status", status)
    monkeypatch.setattr(resources, "prepare_alignment_environment", install)
    first = AlignmentRuntimeManager(tmp_path / "runtime")
    second = AlignmentRuntimeManager(tmp_path / "runtime")
    with ThreadPoolExecutor(max_workers=2) as pool:
        survivor = pool.submit(first.prepare, timeout_seconds=3)
        try:
            assert entered.wait(1)
            leaving = pool.submit(
                second.prepare, lambda _: joined.set(), cancel_event=cancel,
                timeout_seconds=0.25 if leave_reason == "deadline" else 3,
            )
            assert joined.wait(1)
            cancel.set() if leave_reason == "cancel" else None
            with pytest.raises(Exception, match="cancelled|deadline"):
                leaving.result(timeout=1)
            assert not survivor.done()
        finally:
            finish.set()
        assert survivor.result(timeout=1).ready
    assert len(calls) == 1


def test_last_waiter_cancel_stops_owner_and_next_prepare_can_retry(tmp_path, monkeypatch):
    entered = threading.Event()
    stopped = threading.Event()
    cancel = threading.Event()
    calls = []

    def status(manager):
        return AlignmentRuntimeStatus(
            len(calls) > 1, manager.runtime_dir, manager.python_path(), "test runtime"
        )

    def install(_manager, *, progress, **_kwargs):
        calls.append(1)
        if len(calls) > 1:
            return
        entered.set()
        try:
            while True:
                progress("preparing")
                time.sleep(0.01)
        finally:
            stopped.set()

    monkeypatch.setattr(AlignmentRuntimeManager, "status", status)
    monkeypatch.setattr(resources, "prepare_alignment_environment", install)
    manager = AlignmentRuntimeManager(tmp_path / "runtime")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(manager.prepare, cancel_event=cancel, timeout_seconds=2)
        try:
            assert entered.wait(1)
        finally:
            cancel.set()
        with pytest.raises(Exception, match="cancelled"):
            pending.result(timeout=1)
    assert stopped.wait(1)
    assert manager.prepare(timeout_seconds=2).ready
    assert len(calls) == 2


@pytest.mark.parametrize("leave_reason", ["cancel", "deadline"])
def test_prepare_reaps_silent_install_process(tmp_path, monkeypatch, leave_reason):
    started = threading.Event()
    reaped = threading.Event()
    cancel = threading.Event()
    completed_file = tmp_path / "must-not-complete"
    processes = []
    real_popen = subprocess.Popen

    def popen(command, **kwargs):
        process = real_popen(command, **kwargs)
        if command[0] == sys.executable:
            processes.append(process)
            started.set()
        return process

    def status(manager):
        return AlignmentRuntimeStatus(False, manager.runtime_dir, manager.python_path(), "missing")

    def install(_manager, *, progress, **_kwargs):
        try:
            resources._run_install_step(
                [sys.executable, "-c", "import time, pathlib; time.sleep(20); "
                 f"pathlib.Path({str(completed_file)!r}).touch()"],
                progress, "isolated test installer",
            )
        finally:
            reaped.set()

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(AlignmentRuntimeManager, "status", status)
    monkeypatch.setattr(resources, "prepare_alignment_environment", install)
    manager = AlignmentRuntimeManager(tmp_path / "runtime")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(manager.prepare, cancel_event=cancel,
                              timeout_seconds=0.5 if leave_reason == "deadline" else 3)
        assert started.wait(1)
        start = time.monotonic()
        if leave_reason == "cancel":
            cancel.set()
        with pytest.raises(Exception, match="cancelled|deadline"):
            pending.result(timeout=2)
        assert reaped.wait(5)
        assert time.monotonic() - start < 5
    assert len(processes) == 1
    assert processes[0].poll() is not None
    assert not completed_file.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows descendant ownership")
@pytest.mark.parametrize("leave_reason", ["cancel", "deadline"])
def test_prepare_cancel_reaps_descendant_after_installer_parent_has_exited(
    tmp_path, monkeypatch, leave_reason
):
    ready = tmp_path / "descendant-ready"
    finished = tmp_path / "descendant-finished"
    reaped = threading.Event()
    cancelled = threading.Event()
    parents = []
    real_popen = subprocess.Popen

    def popen(command, **kwargs):
        process = real_popen(command, **kwargs)
        if command[0] == sys.executable:
            parents.append(process)
        return process

    child = (
        "import pathlib,time; "
        f"pathlib.Path({str(ready)!r}).touch(); time.sleep(4); "
        f"pathlib.Path({str(finished)!r}).touch()"
    )
    parent = f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {child!r}])"

    def install(_manager, *, progress, **_kwargs):
        try:
            resources._run_install_step(
                [sys.executable, "-c", parent], progress, "isolated parent-exit installer"
            )
        finally:
            reaped.set()

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(resources, "prepare_alignment_environment", install)
    monkeypatch.setattr(
        AlignmentRuntimeManager, "status", lambda manager: AlignmentRuntimeStatus(
            False, manager.runtime_dir, manager.python_path(), "missing"
        ),
    )
    manager = AlignmentRuntimeManager(tmp_path / "runtime")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            manager.prepare, cancel_event=cancelled,
            timeout_seconds=2 if leave_reason == "deadline" else 10,
        )
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), "descendant did not start"
            assert len(parents) == 1
            assert parents[0].wait(timeout=2) == 0
            if leave_reason == "cancel":
                cancelled.set()
            with pytest.raises(Exception, match="cancelled|deadline"):
                pending.result(timeout=3)
            assert reaped.wait(2), "runtime owner remained blocked on orphaned stdout"
            assert not finished.exists(), "descendant outlived cancellation"
        finally:
            cancelled.set()
            # The isolated child always exits after four seconds, including
            # on the red version. Never leave an unbounded test process.
            reaped.wait(6)


def test_prepare_lock_open_failure_does_not_leak_thread_lock(tmp_path, monkeypatch):
    lock_path = tmp_path / "prepare.lock"
    lock_path.mkdir()
    monkeypatch.setattr(
        AlignmentRuntimeManager, "status", lambda manager: AlignmentRuntimeStatus(
            True, manager.runtime_dir, manager.python_path(), "ready"
        ),
    )
    manager = AlignmentRuntimeManager(tmp_path)
    with pytest.raises(OSError):
        manager.prepare(timeout_seconds=1)
    lock_path.rmdir()
    assert manager.prepare(timeout_seconds=0.5).ready


def test_first_waiter_deadline_does_not_limit_later_waiter(tmp_path, monkeypatch):
    started = threading.Event()
    joined = threading.Event()
    finish = threading.Event()
    ready = threading.Event()

    def install(_manager, *, progress, **_kwargs):
        started.set()
        while not finish.wait(0.01):
            progress("preparing")
        ready.set()

    monkeypatch.setattr(resources, "prepare_alignment_environment", install)
    monkeypatch.setattr(
        AlignmentRuntimeManager, "status", lambda manager: AlignmentRuntimeStatus(
            ready.is_set(), manager.runtime_dir, manager.python_path(), "test runtime"
        ),
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(AlignmentRuntimeManager(tmp_path).prepare, timeout_seconds=0.3)
        try:
            assert started.wait(1)
            second = pool.submit(AlignmentRuntimeManager(tmp_path).prepare,
                                 lambda _: joined.set(), timeout_seconds=2)
            assert joined.wait(1)
            with pytest.raises(TimeoutError, match="deadline"):
                first.result(timeout=1)
            assert not second.done()
        finally:
            finish.set()
        assert second.result(timeout=1).ready
