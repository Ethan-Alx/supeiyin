"""Isolated Windows working-set and Python-allocation evidence for media public APIs.

Run with the sidecar interpreter and PYTHONPATH=sidecar. No external services,
models or user audio. Each measured operation uses a fresh Python process.
"""
from __future__ import annotations

import ctypes
import gc
import hashlib
import json
import platform
import subprocess
import sys
import tempfile
import time
import tracemalloc
import wave
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path


class ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in (
            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
            "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
            "PagefileUsage", "PeakPagefileUsage",
        )
    ]


def memory():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    values = ProcessMemoryCounters()
    values.cb = ctypes.sizeof(values)
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(values), values.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"working_set_bytes": values.WorkingSetSize,
            "peak_working_set_bytes": values.PeakWorkingSetSize,
            "commit_bytes": values.PagefileUsage}


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def worker(operation, source, output):
    from supeiyin.media.audio import AudioPart, AudioValidationError, merge_audio, validate_audio

    gc.collect()
    before = memory()
    tracemalloc.start()
    started = time.perf_counter()
    rejected = None
    result = None
    try:
        if operation == "merge":
            result = merge_audio([AudioPart(1, source), AudioPart(2, source)], output)
        else:
            result = validate_audio(source)
    except AudioValidationError as error:
        rejected = str(error)
    elapsed = time.perf_counter() - started
    _current, python_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    after = memory()
    report = {
        "operation": operation, "seconds": elapsed, "before": before, "after": after,
        "python_peak_allocated_bytes": python_peak, "rejected": rejected,
        "duration_seconds": result.duration_seconds if result is not None else None,
    }
    if operation == "merge" and result is not None:
        report.update(output_bytes=output.stat().st_size, output_sha256=file_hash(output))
    print(json.dumps(report))


def main():
    destination = Path(sys.argv[1]).resolve()
    report = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(), "python": sys.version,
        "source_file_sha256": file_hash(Path("sidecar/supeiyin/media/audio.py")),
        "script_sha256": file_hash(Path(__file__)),
        "method": "Fresh worker per operation; warm filesystem; Win32 working-set counters "
                  "and tracemalloc, excluding input construction and output hashing. "
                  "PeakWorkingSetSize includes worker imports; before/after values both retained.",
        "references": [
            "https://learn.microsoft.com/en-us/windows/win32/api/psapi/nf-psapi-getprocessmemoryinfo",
            "https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters",
        ],
        "runs": [],
    }
    with tempfile.TemporaryDirectory(prefix="supeiyin-media-memory-") as temporary:
        root = Path(temporary).resolve()
        assert root.is_relative_to(Path(tempfile.gettempdir()).resolve())
        assert root.name.startswith("supeiyin-media-memory-")
        for size in (64, 256):
            source = root / f"source-{size}.wav"
            pcm_bytes = size * 1024 * 1024
            with wave.open(str(source), "wb") as stream:
                stream.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                block = bytes(65536)
                for _ in range(pcm_bytes // len(block)):
                    stream.writeframesraw(block)
            source_sha256 = file_hash(source)
            for operation in ("validate", "merge", "truncated"):
                if operation == "truncated":
                    with source.open("r+b") as stream:
                        stream.truncate(source.stat().st_size - 17)
                for iteration in range(1, 2 if operation == "truncated" else 4):
                    output = root / f"merged-{size}-{iteration}.wav"
                    completed = subprocess.run(
                        [sys.executable, "-B", str(Path(__file__).resolve()), "--worker",
                         operation, str(source), str(output)],
                        capture_output=True, text=True, encoding="utf-8", check=True,
                        timeout=120, creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    entry = json.loads(completed.stdout)
                    entry.update(input_pcm_mib=size, iteration=iteration,
                                 original_source_sha256=source_sha256)
                    if operation == "truncated":
                        assert entry["rejected"] and "truncated" in entry["rejected"]
                    else:
                        assert entry["rejected"] is None
                        factor = 2 if operation == "merge" else 1
                        assert entry["duration_seconds"] == pcm_bytes * factor / 48000
                        assert entry["python_peak_allocated_bytes"] < 2 * 1024 * 1024
                        if operation == "merge":
                            assert entry["output_bytes"] == pcm_bytes * 2 + 44
                    report["runs"].append(entry)
                    if output.exists():
                        output.unlink()
    report["temporary_audio_removed"] = not root.exists()
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"result": str(destination), "runs": len(report["runs"]),
                      "temporary_audio_removed": report["temporary_audio_removed"]}))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        worker(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
    else:
        main()
