from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from supeiyin import __version__


@dataclass(frozen=True, slots=True)
class BuildIdentity:
    product_version: str
    build_id: str
    git_commit: str | None
    dirty: bool
    build_channel: str
    build_time: str
    artifact_sha256: dict[str, str]

    def as_dict(self) -> dict[str, object]:
        return {
            "product_version": self.product_version,
            "build_id": self.build_id,
            "git_commit": self.git_commit,
            "dirty": self.dirty,
            "build_channel": self.build_channel,
            "build_time": self.build_time,
            "artifact_sha256": dict(self.artifact_sha256),
        }


def _git_value(root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _bundled_identity() -> dict[str, object] | None:
    roots = []
    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        roots.append(Path(str(frozen_root)))
    roots.extend(
        [
            Path(__file__).resolve().parent,
            Path(__file__).resolve().parents[2] / "packaging" / "sidecar",
        ]
    )
    for root in roots:
        path = root / "build-identity.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and payload.get("build_id"):
            return payload
    return None


@lru_cache(maxsize=1)
def current_build_identity() -> BuildIdentity:
    root = Path(__file__).resolve().parents[2]
    bundled = _bundled_identity()
    commit = (
        os.getenv("SUPEIYIN_GIT_COMMIT")
        or _git_value(root, "rev-parse", "HEAD")
        or (
            str((bundled or {}).get("git_commit"))
            if bundled and bundled.get("git_commit")
            else None
        )
    )
    status = _git_value(root, "status", "--porcelain") or ""
    dirty = bool(
        os.getenv("SUPEIYIN_BUILD_DIRTY") == "1"
        or status
        or (bundled or {}).get("dirty") is True
    )
    channel = os.getenv("SUPEIYIN_BUILD_CHANNEL") or str(
        (bundled or {}).get("build_channel") or "dev"
    )
    short_commit = (commit or "nogit")[:12]
    build_id = (
        os.getenv("SUPEIYIN_BUILD_ID")
        or str((bundled or {}).get("build_id") or "")
        or f"{__version__}-{short_commit}-{'dirty' if dirty else 'clean'}"
    )
    artifact_sha256 = {
        key.removeprefix("SUPEIYIN_ARTIFACT_SHA256_").lower(): value
        for key, value in os.environ.items()
        if key.startswith("SUPEIYIN_ARTIFACT_SHA256_") and value
    }
    return BuildIdentity(
        product_version=__version__,
        build_id=build_id,
        git_commit=commit,
        dirty=dirty,
        build_channel=channel,
        build_time=(
            os.getenv("SUPEIYIN_BUILD_TIME")
            or str((bundled or {}).get("build_time") or "")
            or datetime.now(UTC).isoformat()
        ),
        artifact_sha256=artifact_sha256,
    )
