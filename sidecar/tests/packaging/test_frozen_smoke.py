import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from supeiyin import __version__


@pytest.mark.skipif(
    not os.environ.get("SUPEIYIN_FROZEN_EXE"),
    reason="set SUPEIYIN_FROZEN_EXE to run frozen sidecar smoke test",
)
def test_frozen_sidecar_starts_and_serves_health(tmp_path: Path) -> None:
    exe = Path(os.environ["SUPEIYIN_FROZEN_EXE"])
    token = "smoke-token"
    env = os.environ.copy()
    env["SUPEIYIN_SESSION_TOKEN"] = token
    process = subprocess.Popen(
        [str(exe), "--data-dir", str(tmp_path / "data")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert process.stdout is not None
        ready_line = process.stdout.readline().strip()
        ready = json.loads(ready_line)
        assert ready["event"] == "listening"
        request = urllib.request.Request(
            f"http://127.0.0.1:{ready['port']}/health",
            headers={"Authorization": f"Bearer {token}"},
        )
        deadline = time.monotonic() + 10
        while True:
            try:
                with urllib.request.urlopen(request, timeout=2) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        assert payload["status"] == "ok"
        assert payload["version"] == __version__

        ready_request = urllib.request.Request(
            f"http://127.0.0.1:{ready['port']}/health/ready",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(ready_request, timeout=5) as response:
            ready_payload = json.loads(response.read().decode("utf-8"))
        assert ready_payload["ready"] is True
        assert ready_payload["build_identity"]["product_version"] == __version__
        assert ready_payload["build_identity"]["build_id"]

        cleanup_request = urllib.request.Request(
            f"http://127.0.0.1:{ready['port']}/diagnostics/cache-cleanup",
            data=b"{}",
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(cleanup_request, timeout=5) as response:
            cleanup_payload = json.loads(response.read().decode("utf-8"))
        assert cleanup_payload["status"] in {"completed", "queued", "running"}

        create_payload = json.dumps(
            {
                "display_name": "frozen pasted manuscript",
                "mode": "rest",
                "language": "ko-KR",
                "account_id": "missing-account-for-smoke",
                "region": "southeastasia",
                "voice": {
                    "short_name": "ko-KR-SunHiNeural",
                    "output_format": "riff-24khz-16bit-mono-pcm",
                    "rate": 1.0,
                    "pitch_hz": 0,
                    "volume": 1.0,
                    "style": "default",
                    "style_degree": 1.0,
                },
                "input_text": "붙여 넣은 원고입니다.",
                "output_dir": str(tmp_path / "output"),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        create_request = urllib.request.Request(
            f"http://127.0.0.1:{ready['port']}/jobs",
            data=create_payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(create_request, timeout=5)
        assert error.value.code == 404
    finally:
        if sys.platform == "win32" and process.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        elif process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        if process.returncode not in {0, -15, 1} and sys.platform != "win32":
            raise AssertionError(f"unexpected return code: {process.returncode}")
