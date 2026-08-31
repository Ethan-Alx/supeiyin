"""Install and health-check a subtitle runtime in a brand-new isolated directory.

This is an internal qualification gate, not a unit test. It exercises the same
managed CPython, uv cache, hash-locked dependency graph, atomic activation and
CPU/CUDA fallback path used by colleague machines without touching the user's
active subtitle runtime.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from local_subtitle_aligner.runtime import (
    DEFAULT_RUNTIME_REQUIREMENTS,
    ResourceManager,
)


def _runtime_identity(python: Path) -> dict[str, str]:
    probe = subprocess.run(
        [
            str(python),
            "-c",
            (
                "import json,sys,torch;"
                "print(json.dumps({'python':sys.version.split()[0],"
                "'torch':torch.__version__,'cuda_available':torch.cuda.is_available()}))"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    return json.loads(probe.stdout.strip())


def verify_clean_runtime(*, prefer_cuda: bool, keep: bool) -> dict[str, object]:
    root = Path(tempfile.mkdtemp(prefix="supeiyin-clean-runtime-"))
    runtime_dir = root / "runtime"
    progress_tail: list[str] = []
    started = time.monotonic()

    def progress(message: str) -> None:
        progress_tail.append(str(message))
        del progress_tail[:-20]
        print(message, flush=True)

    try:
        manager = ResourceManager(runtime_dir=runtime_dir)
        runtime_python = manager.install_alignment_runtime(
            requirements_path=DEFAULT_RUNTIME_REQUIREMENTS,
            progress=progress,
            prefer_cuda=prefer_cuda,
            allow_cpu_fallback=True,
        )
        health = manager.alignment_runtime_health(require_cuda=prefer_cuda)
        if not health.ready:
            raise RuntimeError(f"clean runtime health failed: {health.message}")
        marker = json.loads(
            (runtime_dir / "active-runtime.json").read_text(encoding="utf-8")
        )
        identity = _runtime_identity(runtime_python)
        profile = str(marker.get("profile") or "")
        if not prefer_cuda and profile not in {"cpu_optimized", "legacy_pascal_cpu"}:
            raise RuntimeError(
                f"CPU runtime activated under a CUDA profile: {profile or '-'}"
            )
        return {
            "status": "passed",
            "requested_device": "cuda" if prefer_cuda else "cpu",
            "runtime_dir": str(runtime_dir),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "health": health.message,
            "profile": profile,
            "fallback_reason": marker.get("fallback_reason"),
            "identity": identity,
            "dependency_lock": str(DEFAULT_RUNTIME_REQUIREMENTS),
            "progress_tail": progress_tail,
        }
    finally:
        if not keep:
            temp_root = Path(tempfile.gettempdir()).resolve()
            resolved = root.resolve()
            if resolved.parent != temp_root or not resolved.name.startswith(
                "supeiyin-clean-runtime-"
            ):
                raise RuntimeError(f"refusing unsafe runtime probe cleanup: {resolved}")
            shutil.rmtree(resolved, ignore_errors=True)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefer-cuda", action="store_true")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--cleanup-cache-root", action="store_true")
    args = parser.parse_args()
    cache_dir = args.cache_dir.resolve() if args.cache_dir else None
    if cache_dir is not None:
        os.environ["UV_CACHE_DIR"] = str(cache_dir)
    try:
        report = verify_clean_runtime(
            prefer_cuda=bool(args.prefer_cuda),
            keep=bool(args.keep),
        )
    except Exception as exc:
        print(f"clean runtime bootstrap verification failed: {exc}")
        return 1
    if cache_dir is not None and args.cleanup_cache_root:
        candidate = cache_dir.parent.parent.resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
        if candidate.parent != temp_root or not candidate.name.startswith(
            "supeiyin-clean-runtime-"
        ):
            print(f"refusing unsafe shared cache cleanup: {candidate}")
            return 1
        shutil.rmtree(candidate, ignore_errors=True)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
