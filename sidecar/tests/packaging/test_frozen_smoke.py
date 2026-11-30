import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import wave
import zipfile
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

        # Exercise the packaged import/service/publisher modules, without an
        # Azure account, model download, or any real user material.
        bundle = tmp_path / "results"
        bundle.mkdir()
        with wave.open(str(bundle / "0001.wav"), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(24000)
            audio.writeframes(b"\0\0" * 48000)
        (bundle / "0001.word.json").write_text(json.dumps([
            {"Text": "Hello", "AudioOffset": 0, "Duration": 800},
            {"Text": "brave", "AudioOffset": 900, "Duration": 0},
            {"Text": ",", "AudioOffset": 1019, "Duration": 0},
            {"Text": "world.", "AudioOffset": 1000, "Duration": 800},
        ]), encoding="utf-8")
        (bundle / "summary.json").write_text(json.dumps({"results": [{
            "status": "Succeeded", "audioFileName": "0001.wav",
            "wordBoundaryFileName": "0001.word.json",
            "contents": ["<speak><voice>Hello brave world.</voice></speak>"],
        }]}), encoding="utf-8")
        archive = tmp_path / "results.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            for item in bundle.iterdir():
                zipped.write(item, item.name)
        bundle_request = urllib.request.Request(
            f"http://127.0.0.1:{ready['port']}/subtitle-jobs",
            data=json.dumps({
                "display_name": "frozen bundle", "language": "en-US",
                "timing_bundle_path": str(archive), "bundle_entry_id": "0",
                "output_dir": str(tmp_path / "output"), "client_request_id": "frozen-bundle",
            }).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(bundle_request, timeout=10) as response:
            job = json.loads(response.read().decode("utf-8"))
        deadline = time.monotonic() + 20
        while job["subtitle_status"] not in {"completed", "needs_repair", "failed"}:
            assert time.monotonic() < deadline, job
            time.sleep(0.1)
            details = urllib.request.Request(
                f"http://127.0.0.1:{ready['port']}/jobs/{job['id']}",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(details, timeout=5) as response:
                job = json.loads(response.read().decode("utf-8"))
        assert job["subtitle_status"] == "completed", job
        assert job["subtitle_quality"]["alignment_runtime"]["inference_executed"] is False
        assert job["subtitle_quality"]["source_coverage"] == 1
        identity = job["subtitle_quality"]["layout_identity"]
        assert identity["schema"] == 1
        assert identity["pipeline_version"] == job["subtitle_pipeline_version"]
        assert len(identity["key"]) == 64
        assert identity["display_profile"]["name"] == "short_video_single_line"
        assert "Hello brave world." in Path(job["srt_path"]).read_text(encoding="utf-8")
        # Seed the reported legacy failure only in this test's isolated DB.
        # The packaged HTTP endpoint must permit the second algorithm.
        with sqlite3.connect(tmp_path / "data" / "jobs.db") as connection:
            connection.execute(
                "UPDATE jobs SET subtitle_status='needs_repair', "
                "error_code='SUBTITLE_ALIGN_FAILED', error_message=? WHERE id=?",
                ("source/audio mismatch likely: timing mapping confidence 0.2732 "
                 "below required 0.9500; first unmatched canonical source offset 0", job["id"]),
            )
        recovery_request = urllib.request.Request(
            f"http://127.0.0.1:{ready['port']}/jobs/{job['id']}/subtitles/recovery-plan",
            data=b"{}", method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(recovery_request, timeout=10) as response:
            plan = json.loads(response.read().decode("utf-8"))
        assert plan["executable"] is True, plan
        assert plan["force_local"] is True
        assert plan["alignment_profile"] == "repair"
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
