from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(
    not os.environ.get("SUPEIYIN_FROZEN_GUARDIAN"),
    reason="set SUPEIYIN_FROZEN_GUARDIAN to run the frozen updater guardian test",
)
def test_frozen_guardian_restores_a_partial_install_tree(tmp_path: Path) -> None:
    guardian = Path(os.environ["SUPEIYIN_FROZEN_GUARDIAN"])
    transaction = tmp_path / "update-rollback"
    backup = transaction / "previous-install"
    install = tmp_path / "application"
    sentinel = transaction / "pending.marker"
    backup.mkdir(parents=True)
    install.mkdir()
    (backup / "old-resource.txt").write_text("verified-old-tree", encoding="utf-8")
    (install / "partial-new.dll").write_text("partial", encoding="utf-8")
    sentinel.write_text("3.0.0\n", encoding="utf-8")

    completed = subprocess.run(
        [
            str(guardian),
            "--sentinel",
            str(sentinel),
            "--backup",
            str(backup),
            "--install",
            str(install),
            "--relaunch",
            str(install / "supeiyin.exe"),
            "--recover-now",
        ],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert (install / "old-resource.txt").read_text(encoding="utf-8") == "verified-old-tree"
    assert not (install / "partial-new.dll").exists()
    assert not sentinel.exists()
    report = json.loads(
        (transaction / "guardian-result.json").read_text(encoding="utf-8")
    )
    assert report["outcome"] == "restored"
    assert report["error"] is None
