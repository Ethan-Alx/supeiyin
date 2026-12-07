"""Black-box lifecycle gate for the packaged Windows desktop executable.

The probe uses an isolated Sidecar data directory so it never reads, writes, or
stops the user's normal SuPeiYin service. It verifies two complete generations:
window start -> authenticated ready -> reject a duplicate instance -> WM_CLOSE
-> main/Sidecar exit -> lock removal. A second generation catches stale-lock
recovery regressions.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path
from typing import Iterable


STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
TH32CS_SNAPPROCESS = 0x00000002


class ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _require_windows() -> None:
    if os.name != "nt":
        raise RuntimeError("desktop lifecycle verification requires Windows")


def _process_alive(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
        False,
        pid,
    )
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _process_tree(root_pid: int) -> set[int]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    parents: dict[int, int] = {}
    try:
        entry = ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(ProcessEntry32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)

    tree = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, parent in parents.items():
            if parent in tree and pid not in tree:
                tree.add(pid)
                changed = True
    return tree


def _close_main_window(pid: int) -> bool:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    WM_CLOSE = 0x0010
    matches: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def enum_cb(hwnd, _lparam):
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value != pid or not user32.IsWindowVisible(hwnd):
            return True
        buffer = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buffer, 256)
        title = buffer.value.strip()
        if title and not title.endswith("-siw"):
            matches.append((hwnd, title))
        return True

    user32.EnumWindows(enum_cb, 0)
    if matches:
        preferred = next(
            (hwnd for hwnd, title in matches if "速配音" in title),
            matches[0][0],
        )
        return bool(user32.PostMessageW(preferred, WM_CLOSE, 0, 0))

    command = (
        f"$p=Get-Process -Id {pid} -ErrorAction Stop; "
        "if($p.CloseMainWindow()){'closed'}else{'not-closed'}"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        check=False,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.returncode == 0 and "closed" in completed.stdout


def _wait_until(predicate, timeout: float, message: str, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # transient startup reads are expected
            last_error = exc
        time.sleep(interval)
    detail = f": {last_error}" if last_error else ""
    raise TimeoutError(f"{message}{detail}")


def _read_json(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _health_ready(lock: dict[str, object]) -> bool:
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(lock['port'])}/health/ready",
        headers={"Authorization": f"Bearer {lock['token']}"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=3) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return response.status == 200 and bool(payload.get("ready"))


def _terminate_for_cleanup(pids: Iterable[int]) -> None:
    alive = [str(pid) for pid in pids if _process_alive(pid)]
    if not alive:
        return
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", alive[0]],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _run_generation(executable: Path, data_dir: Path, generation: int) -> dict[str, object]:
    env = os.environ.copy()
    env["SUPEIYIN_DESKTOP_SMOKE_DATA_DIR"] = str(data_dir)
    process = subprocess.Popen([str(executable)], env=env)
    tracked_pids: set[int] = {process.pid}
    lock_path = data_dir / "sidecar.lock.json"
    started_at = time.monotonic()
    try:
        lock = _wait_until(
            lambda: _read_json(lock_path),
            timeout=45,
            message=f"generation {generation} did not create a Sidecar lock",
        )
        assert isinstance(lock, dict)
        _wait_until(
            lambda: _health_ready(lock),
            timeout=20,
            message=f"generation {generation} did not become authenticated-ready",
        )
        tracked_pids.update(_process_tree(process.pid))
        tracked_pids.add(int(lock["pid"]))
        startup_seconds = round(time.monotonic() - started_at, 3)

        # Starting the same executable again must not create another desktop
        # owner or another Sidecar. The plugin forwards activation to the first
        # window and the duplicate exits promptly.
        duplicate = subprocess.Popen([str(executable)], env=env)
        _wait_until(
            lambda: duplicate.poll() is not None,
            timeout=10,
            message=f"generation {generation} duplicate desktop did not exit",
        )
        duplicate_exit_code = duplicate.returncode
        if duplicate_exit_code != 0:
            raise AssertionError(
                f"generation {generation} duplicate exited with {duplicate_exit_code}"
            )
        if process.poll() is not None:
            raise AssertionError(
                f"generation {generation} original desktop exited after duplicate activation"
            )
        lock_after_duplicate = _read_json(lock_path)
        if lock_after_duplicate != lock:
            raise AssertionError(
                f"generation {generation} duplicate replaced the Sidecar owner/lock"
            )
        if not _health_ready(lock):
            raise AssertionError(
                f"generation {generation} Sidecar stopped after duplicate activation"
            )

        _wait_until(
            lambda: _close_main_window(process.pid),
            timeout=10,
            message=f"generation {generation} did not expose a closeable main window",
        )
        _wait_until(
            lambda: process.poll() is not None,
            timeout=40,
            message=f"generation {generation} main process did not exit after WM_CLOSE",
        )
        _wait_until(
            lambda: all(not _process_alive(pid) for pid in tracked_pids),
            timeout=35,
            message=f"generation {generation} left a desktop/Sidecar process alive",
        )
        _wait_until(
            lambda: not lock_path.exists(),
            timeout=5,
            message=f"generation {generation} left sidecar.lock.json behind",
        )
        stale_locks = list(data_dir.glob("sidecar.lock.stale.*.json"))
        if stale_locks:
            raise AssertionError(
                f"generation {generation} required stale recovery: "
                + ", ".join(path.name for path in stale_locks)
            )
        return {
            "generation": generation,
            "startup_seconds": startup_seconds,
            "main_pid": process.pid,
            "sidecar_pid": int(lock["pid"]),
            "duplicate_exit_code": duplicate_exit_code,
            "exit_code": process.returncode,
        }
    finally:
        if process.poll() is None:
            tracked_pids.update(_process_tree(process.pid))
        _terminate_for_cleanup(sorted(tracked_pids))


def verify_desktop_lifecycle(executable: Path) -> dict[str, object]:
    _require_windows()
    executable = executable.resolve()
    if not executable.is_file():
        raise FileNotFoundError(executable)
    sidecar = executable.with_name("supeiyin-sidecar.exe")
    if not sidecar.is_file():
        raise FileNotFoundError(sidecar)

    root = Path(tempfile.mkdtemp(prefix="supeiyin-desktop-lifecycle-"))
    try:
        generations = [
            _run_generation(executable, root, generation)
            for generation in (1, 2)
        ]
        return {
            "status": "passed",
            "executable": str(executable),
            "isolated_data_dir": str(root),
            "generations": generations,
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--executable",
        type=Path,
        default=Path("src-tauri/target/release/supeiyin.exe"),
    )
    args = parser.parse_args()
    try:
        report = verify_desktop_lifecycle(args.executable)
    except Exception as exc:
        print(f"desktop lifecycle verification failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
