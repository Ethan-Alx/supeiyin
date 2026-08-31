from __future__ import annotations

import argparse
import json
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
STATIC_TARGETS = (
    ".npm-cache",
    ".playwright-cli",
    ".pytest_cache",
    ".rust",
    ".test-temp",
    ".uv-cache",
    "build",
    "dist",
    "node_modules",
    "output",
    "test-results",
    "src-tauri/target",
    "src-tauri/binaries",
    "src-tauri/resources/ffmpeg.exe",
    "src-tauri/resources/resource-manifest.json",
    "src-tauri/resources/user-manual.txt",
    "src-tauri/resources/速配音操作手册.txt",
    "packaging/sidecar/supeiyin-sidecar.sha256.json",
    "packaging/sidecar/supeiyin-sidecar.exe",
    "sidecar/.python",
    "sidecar/.ruff_cache",
    "sidecar/.test-cache",
    "sidecar/.uv-cache",
    "sidecar/.uv-cache-pyinstaller",
    "sidecar/.venv",
    "sidecar/.venv-local",
)


@dataclass(frozen=True)
class Candidate:
    path: str
    size_bytes: int
    kind: str


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def candidates(root: Path = ROOT) -> list[Candidate]:
    root = root.resolve()
    paths = {root / relative for relative in STATIC_TARGETS}
    paths.update(root.glob(".pytest-tmp*"))
    paths.update(root.glob(".test-cache-run-*"))
    paths.update((root / "sidecar").glob(".pytest-tmp*"))
    paths.update((root / "sidecar").glob(".pytest-cache*"))
    return [
        Candidate(
            path=path.relative_to(root).as_posix(),
            size_bytes=_size(path),
            kind="file" if path.is_file() else "directory",
        )
        for path in sorted(paths, key=lambda value: value.as_posix().casefold())
        if path.exists()
    ]


def apply_cleanup(root: Path, items: list[Candidate]) -> list[str]:
    root = root.resolve()
    errors: list[str] = []
    for item in items:
        path = (root / item.path).resolve()
        if root not in path.parents:
            errors.append(f"unsafe path refused: {path}")
            continue
        try:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
        except OSError as exc:
            errors.append(f"{item.path}: {exc}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report reproducible SuPeiYin repository outputs; delete only with --apply."
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    items = candidates(root)
    total = sum(item.size_bytes for item in items)
    errors = apply_cleanup(root, items) if args.apply else []
    payload = {
        "mode": "apply" if args.apply else "dry-run",
        "root": str(root),
        "candidate_count": len(items),
        "candidate_bytes": total,
        "candidates": [asdict(item) for item in items],
        "errors": errors,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"REPO_HYGIENE mode={payload['mode']} candidates={len(items)} "
            f"size_mb={total / 1024 / 1024:.2f}"
        )
        for item in items:
            print(f"- {item.path}: {item.size_bytes / 1024 / 1024:.2f} MB")
        for error in errors:
            print(f"ERROR: {error}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
