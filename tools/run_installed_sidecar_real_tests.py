from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import httpx

OUTPUT_FORMAT = "audio-24khz-160kbitrate-mono-mp3"
LANGUAGE_LOCALES = {
    "zh": "zh-CN",
    "en": "en-US",
    "es": "es-US",
    "de": "de-DE",
    "ja": "ja-JP",
    "ko": "ko-KR",
}
TERMINAL_STATUSES = {
    "completed",
    "failed",
    "recoverable_failed",
    "cancelled",
    "interrupted",
}


@dataclass(frozen=True, slots=True)
class RealTestConfig:
    account_name: str
    documents: dict[str, Path]
    voices: dict[str, str]
    modes: tuple[str, ...]
    output_dir: Path
    run_label: str = "v260"
    token: str = "supeiyin-real-test-token"
    timeout_seconds: float = 10_800
    poll_seconds: float = 10
    sidecar_path: Path | None = None
    source_data_dir: Path | None = None
    ffmpeg_path: Path | None = None


@dataclass(frozen=True, slots=True)
class CaseSpec:
    display_name: str
    language_key: str
    language: str
    mode: str
    voice: str
    input_path: Path


def load_config(path: Path, *, validate_paths: bool = True) -> RealTestConfig:
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    documents = {
        str(key): Path(str(value))
        for key, value in dict(payload.get("documents") or {}).items()
    }
    voices = {
        str(key): str(value)
        for key, value in dict(payload.get("voices") or {}).items()
    }
    missing_keys = [
        key for key in LANGUAGE_LOCALES if key not in documents or key not in voices
    ]
    if missing_keys:
        raise ValueError(
            "real-test config is missing document/voice entries for: "
            + ", ".join(missing_keys)
        )
    modes = tuple(str(value).lower() for value in payload.get("modes", ("rest", "batch")))
    invalid_modes = [value for value in modes if value not in {"rest", "batch"}]
    if invalid_modes:
        raise ValueError(f"unsupported real-test modes: {invalid_modes}")
    if validate_paths:
        missing_paths = [str(value) for value in documents.values() if not value.is_file()]
        if missing_paths:
            raise FileNotFoundError(
                "real-test manuscript files are missing: " + ", ".join(missing_paths)
            )
    return RealTestConfig(
        account_name=str(payload["account_name"]),
        documents=documents,
        voices=voices,
        modes=modes,
        output_dir=Path(str(payload["output_dir"])),
        run_label=str(payload.get("run_label") or "v260"),
        token=str(payload.get("token") or "supeiyin-real-test-token"),
        timeout_seconds=float(payload.get("timeout_seconds") or 10_800),
        poll_seconds=float(payload.get("poll_seconds") or 10),
        sidecar_path=(
            Path(str(payload["sidecar_path"])) if payload.get("sidecar_path") else None
        ),
        source_data_dir=(
            Path(str(payload["source_data_dir"]))
            if payload.get("source_data_dir")
            else None
        ),
        ffmpeg_path=(
            Path(str(payload["ffmpeg_path"])) if payload.get("ffmpeg_path") else None
        ),
    )


def select_account(
    accounts: list[dict[str, Any]],
    account_name: str,
) -> dict[str, Any]:
    for account in accounts:
        if str(account.get("display_name")) == account_name:
            return account
    available = ", ".join(str(item.get("display_name")) for item in accounts) or "(none)"
    raise ValueError(
        f"requested account {account_name!r} was not found; available accounts: {available}"
    )


def build_case_specs(
    *,
    documents: dict[str, Path],
    voices: dict[str, str],
    modes: tuple[str, ...],
    run_label: str,
) -> list[CaseSpec]:
    specs: list[CaseSpec] = []
    for language_key in LANGUAGE_LOCALES:
        for mode in modes:
            specs.append(
                CaseSpec(
                    display_name=f"{run_label}_{language_key}_{mode}",
                    language_key=language_key,
                    language=LANGUAGE_LOCALES[language_key],
                    mode=mode,
                    voice=voices[language_key],
                    input_path=documents[language_key],
                )
            )
    return specs


def prepare_isolated_data_dir(source_data_dir: Path, destination_dir: Path) -> Path:
    source_database = Path(source_data_dir) / "jobs.db"
    if not source_database.is_file():
        raise FileNotFoundError(f"source account database was not found: {source_database}")
    destination_dir = Path(destination_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination_database = destination_dir / "jobs.db"
    destination_database.unlink(missing_ok=True)
    source = sqlite3.connect(source_database)
    try:
        destination = sqlite3.connect(destination_database)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    destination = sqlite3.connect(destination_database)
    try:
        tables = {
            str(row[0])
            for row in destination.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        for table in ("chunks", "events", "usage_events", "jobs"):
            if table in tables:
                destination.execute(f'DELETE FROM "{table}"')
        destination.commit()
    finally:
        destination.close()
    for cache_path in destination_dir.glob("batch-capabilities*"):
        cache_path.unlink(missing_ok=True)
    return destination_database


def force_local_rebuild_payload() -> dict[str, bool]:
    return {
        "force_local": True,
        "clear_cache": True,
        "low_confidence_only": False,
    }


def _srt_time_to_seconds(value: str) -> float:
    hour_s, minute_s, rest = value.split(":")
    second_s, milli_s = rest.split(",")
    return (
        int(hour_s) * 3600
        + int(minute_s) * 60
        + int(second_s)
        + int(milli_s) / 1000
    )


def _parse_srt(path: Path) -> tuple[list[dict[str, Any]], int]:
    if not Path(path).is_file():
        return [], 0
    raw = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    timestamp_pattern = re.compile(
        r"^(\d{2}:\d{2}:\d{2},\d{3})\s+-->\s+(\d{2}:\d{2}:\d{2},\d{3})$"
    )
    timestamp_count = sum(
        1 for line in text.splitlines() if timestamp_pattern.fullmatch(line.strip())
    )
    cues: list[dict[str, Any]] = []
    for block in re.split(r"\n{2,}", text.strip()):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if len(lines) < 3:
            continue
        match = timestamp_pattern.fullmatch(lines[1])
        if match is None:
            continue
        cues.append(
            {
                "index": lines[0],
                "start": _srt_time_to_seconds(match.group(1)),
                "end": _srt_time_to_seconds(match.group(2)),
                "text": " ".join(lines[2:]),
            }
        )
    return cues, timestamp_count


def _canonical_text(value: str, language: str) -> str:
    value = value.replace("\ufeff", "")
    if language.startswith(("zh", "ja")):
        return re.sub(r"\s+", "", value)
    return re.sub(r"\s+", " ", value).strip()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def audit_srt(
    path: Path,
    source_text: str,
    language: str,
) -> dict[str, Any]:
    path = Path(path)
    cues, timestamp_count = _parse_srt(path)
    rendered = "\n".join(str(cue["text"]) for cue in cues)
    source_canonical = _canonical_text(source_text, language)
    rendered_canonical = _canonical_text(rendered, language)
    coverage_ratio = (
        1.0
        if source_canonical == rendered_canonical
        else SequenceMatcher(
            None,
            source_canonical,
            rendered_canonical,
            autojunk=False,
        ).ratio()
    )
    overlap_count = 0
    zero_timestamp_cues = 0
    long_gaps: list[dict[str, Any]] = []
    max_gap = 0.0
    flash_count = 0
    standalone_punctuation = 0
    max_chars = 0
    for index, cue in enumerate(cues):
        duration = float(cue["end"]) - float(cue["start"])
        if duration <= 0:
            zero_timestamp_cues += 1
        if duration < 0.5:
            flash_count += 1
        cue_text = str(cue["text"]).strip()
        max_chars = max(max_chars, len(cue_text))
        if cue_text and re.fullmatch(r"[\W_]+", cue_text, re.UNICODE):
            standalone_punctuation += 1
        if index:
            previous = cues[index - 1]
            gap = float(cue["start"]) - float(previous["end"])
            if gap < 0:
                overlap_count += 1
            max_gap = max(max_gap, gap)
            if gap > 2.5:
                long_gaps.append(
                    {
                        "start": round(float(previous["end"]), 3),
                        "end": round(float(cue["start"]), 3),
                        "gap_seconds": round(gap, 3),
                    }
                )
    issues: list[str] = []
    if not cues:
        issues.append("no timestamped cues")
    if timestamp_count != len(cues):
        issues.append("timestamp line count does not match parsed cue count")
    if zero_timestamp_cues:
        issues.append(f"{zero_timestamp_cues} cues have non-positive duration")
    if overlap_count:
        issues.append(f"{overlap_count} cues overlap")
    return {
        "path": str(path),
        "exists": path.is_file(),
        "sha256": _file_sha256(path) if path.is_file() else None,
        "valid": not issues,
        "issues": issues,
        "cue_count": len(cues),
        "timestamp_count": timestamp_count,
        "zero_timestamp_cues": zero_timestamp_cues,
        "coverage_ratio": round(coverage_ratio, 6),
        "source_canonical_chars": len(source_canonical),
        "rendered_canonical_chars": len(rendered_canonical),
        "overlaps": overlap_count,
        "flash_cues": flash_count,
        "standalone_punctuation_cues": standalone_punctuation,
        "max_chars": max_chars,
        "long_gap_count": len(long_gaps),
        "max_gap_seconds": round(max(0.0, max_gap), 3),
        "long_gaps": long_gaps[:10],
    }


def read_source_text(path: Path) -> str:
    path = Path(path)
    if path.suffix.lower() == ".txt":
        return path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace(
            "\r", "\n"
        )
    if path.suffix.lower() == ".docx":
        from docx import Document

        document = Document(path)
        return "\n".join(paragraph.text for paragraph in document.paragraphs)
    raise ValueError(f"unsupported real-test manuscript type: {path.suffix}")


def compare_srt(first_path: Path, rebuilt_path: Path, language: str) -> dict[str, Any]:
    first_cues, _ = _parse_srt(first_path)
    rebuilt_cues, _ = _parse_srt(rebuilt_path)
    first_text = "\n".join(str(cue["text"]) for cue in first_cues)
    rebuilt_text = "\n".join(str(cue["text"]) for cue in rebuilt_cues)
    changed_timings = 0
    for first, rebuilt in zip(first_cues, rebuilt_cues, strict=False):
        if (
            abs(float(first["start"]) - float(rebuilt["start"])) > 0.05
            or abs(float(first["end"]) - float(rebuilt["end"])) > 0.05
        ):
            changed_timings += 1
    return {
        "first_sha256": _file_sha256(first_path) if first_path.is_file() else None,
        "rebuilt_sha256": (
            _file_sha256(rebuilt_path) if rebuilt_path.is_file() else None
        ),
        "byte_identical": (
            first_path.is_file()
            and rebuilt_path.is_file()
            and _file_sha256(first_path) == _file_sha256(rebuilt_path)
        ),
        "normalized_text_equal": (
            _canonical_text(first_text, language)
            == _canonical_text(rebuilt_text, language)
        ),
        "first_cue_count": len(first_cues),
        "rebuilt_cue_count": len(rebuilt_cues),
        "time_changed_cues_over_50ms": changed_timings,
    }


def _drain_sidecar_output(
    process: subprocess.Popen[str],
    log_path: Path,
) -> None:
    if process.stdout is None:
        return
    with Path(log_path).open("a", encoding="utf-8") as stream:
        for line in process.stdout:
            stream.write(line)
            stream.flush()


def resolve_sidecar_path(config: RealTestConfig) -> Path:
    if config.sidecar_path is not None:
        candidate = config.sidecar_path
    else:
        project_root = Path(__file__).resolve().parents[1]
        candidates = [
            project_root / "packaging" / "sidecar" / "supeiyin-sidecar.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "速配音"
            / "supeiyin-sidecar.exe",
        ]
        candidate = next((value for value in candidates if value.is_file()), candidates[0])
    if not candidate.is_file():
        raise FileNotFoundError(f"2.6 sidecar executable was not found: {candidate}")
    return candidate


def resolve_source_data_dir(config: RealTestConfig) -> Path:
    if config.source_data_dir is not None:
        candidate = config.source_data_dir
    else:
        candidate = (
            Path(os.environ["LOCALAPPDATA"]) / "com.inkforge.supeiyin" / "sidecar"
        )
    if not (candidate / "jobs.db").is_file():
        raise FileNotFoundError(f"source sidecar data directory is invalid: {candidate}")
    return candidate


def start_sidecar(
    *,
    sidecar_path: Path,
    data_dir: Path,
    token: str,
    ffmpeg_path: Path | None,
    log_path: Path,
) -> tuple[subprocess.Popen[str], dict[str, Any]]:
    environment = os.environ.copy()
    environment["SUPEIYIN_SESSION_TOKEN"] = token
    environment["SUPEIYIN_TTS_GLOBAL_JOBS"] = "5"
    environment["SUPEIYIN_TTS_PER_KEY_JOBS"] = "5"
    environment["SUPEIYIN_TTS_PER_KEY_REQUESTS"] = "5"
    if ffmpeg_path is not None:
        if not ffmpeg_path.is_file():
            raise FileNotFoundError(f"configured FFmpeg does not exist: {ffmpeg_path}")
        environment["SUPEIYIN_FFMPEG_PATH"] = str(ffmpeg_path)
    process = subprocess.Popen(
        [str(sidecar_path), "--data-dir", str(data_dir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    ready = read_ready_line(process)
    threading.Thread(
        target=_drain_sidecar_output,
        args=(process, log_path),
        daemon=True,
    ).start()
    return process, ready


def terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def wait_for_job(
    *,
    base_url: str,
    token: str,
    job_id: str,
    case_name: str,
    progress_path: Path,
    poll_seconds: float,
    timeout_seconds: float,
    wait_for_subtitle: bool = False,
) -> dict[str, Any]:
    started = time.monotonic()
    last_signature: tuple[Any, ...] | None = None
    last_written = 0.0
    while True:
        job = api_request("GET", base_url, token, f"/jobs/{job_id}")
        signature = (
            job.get("status"),
            job.get("completed_chunks"),
            job.get("failed_chunks"),
            job.get("subtitle_status"),
            job.get("error_code"),
            job.get("batch_download_method"),
        )
        now = time.monotonic()
        if signature != last_signature or now - last_written >= 60:
            active = [
                chunk
                for chunk in job.get("chunk_summaries", [])
                if chunk.get("status") in {"running", "pending"}
            ]
            with progress_path.open("a", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(
                        {
                            "observed_at": datetime.now().isoformat(timespec="seconds"),
                            "elapsed_seconds": round(now - started, 1),
                            "case": case_name,
                            "job_id": job_id,
                            "status": job.get("status"),
                            "completed_chunks": job.get("completed_chunks"),
                            "total_chunks": job.get("total_chunks"),
                            "failed_chunks": job.get("failed_chunks"),
                            "subtitle_status": job.get("subtitle_status"),
                            "subtitle_source": job.get("subtitle_source"),
                            "error_code": job.get("error_code"),
                            "error_message": job.get("error_message"),
                            "active_requests": [
                                {
                                    "sequence": item.get("sequence"),
                                    "elapsed_seconds": item.get(
                                        "active_elapsed_seconds"
                                    ),
                                    "received_bytes": item.get("received_bytes"),
                                }
                                for item in active
                            ],
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            last_signature = signature
            last_written = now
        job_status = str(job.get("status"))
        subtitle_status = str(job.get("subtitle_status") or "pending")
        subtitle_finished = subtitle_status in {"completed", "needs_repair", "skipped"}
        if job_status in TERMINAL_STATUSES and (
            job_status != "completed" or not wait_for_subtitle or subtitle_finished
        ):
            job["measured_total_seconds"] = round(now - started, 3)
            return job
        if now - started > timeout_seconds:
            raise TimeoutError(
                f"{case_name} ({job_id}) did not finish within {timeout_seconds}s"
            )
        time.sleep(poll_seconds)


def _copy_srt(source: Path, destination: Path) -> Path | None:
    if not source.is_file():
        return None
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    return destination


def rebuild_and_compare_subtitles(
    *,
    base_url: str,
    token: str,
    job: dict[str, Any],
    case: CaseSpec,
    source_text: str,
    output_dir: Path,
    progress_path: Path,
    poll_seconds: float,
    timeout_seconds: float,
) -> dict[str, Any]:
    merged_path = Path(str(job.get("merged_path") or ""))
    if not merged_path.is_file():
        return {"skipped": "merged audio is unavailable"}
    artifacts_dir = output_dir / "artifacts"
    initial_srt = Path(str(job.get("srt_path") or ""))
    initial_copy = _copy_srt(
        initial_srt,
        artifacts_dir / f"{case.display_name}.initial.srt",
    )
    initial_audit = (
        audit_srt(initial_copy, source_text, case.language)
        if initial_copy is not None
        else {"skipped": "initial subtitle is unavailable"}
    )
    started = time.monotonic()
    api_request(
        "POST",
        base_url,
        token,
        f"/jobs/{job['id']}/subtitles",
        force_local_rebuild_payload(),
    )
    rebuilt_job = wait_for_job(
        base_url=base_url,
        token=token,
        job_id=str(job["id"]),
        case_name=f"{case.display_name}:force-local-rebuild",
        progress_path=progress_path,
        poll_seconds=poll_seconds,
        timeout_seconds=timeout_seconds,
        wait_for_subtitle=True,
    )
    rebuilt_srt = Path(str(rebuilt_job.get("srt_path") or ""))
    rebuilt_copy = _copy_srt(
        rebuilt_srt,
        artifacts_dir / f"{case.display_name}.rebuilt.srt",
    )
    rebuilt_audit = (
        audit_srt(rebuilt_copy, source_text, case.language)
        if rebuilt_copy is not None
        else {"skipped": "rebuilt subtitle is unavailable"}
    )
    comparison = (
        compare_srt(initial_copy, rebuilt_copy, case.language)
        if initial_copy is not None and rebuilt_copy is not None
        else {}
    )
    return {
        "rebuild_seconds": round(time.monotonic() - started, 3),
        "initial_audit": initial_audit,
        "rebuilt_audit": rebuilt_audit,
        "comparison": comparison,
        "rebuilt_job": summarize_outputs(rebuilt_job),
    }


def read_ready_line(process: subprocess.Popen[str]) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        line = process.stdout.readline() if process.stdout else ""
        if not line:
            if process.poll() is not None:
                raise RuntimeError(f"sidecar exited early: {process.returncode}")
            time.sleep(0.2)
            continue
        try:
            ready = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ready.get("event") == "listening":
            return ready
    raise TimeoutError("sidecar did not emit ready event")


def api_request(
    method: str,
    base_url: str,
    token: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 120,
) -> Any:
    response = httpx.request(
        method,
        f"{base_url}{path}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=payload,
        timeout=timeout,
    )
    if not response.is_success:
        raise RuntimeError(f"{method} {path} failed: {response.status_code} {response.text[:500]}")
    return response.json()


def real_test_report_title(build_identity: dict[str, Any]) -> str:
    version = str(build_identity.get("product_version") or "").strip()
    if version:
        return f"# 速配音 {version} 中英西德日韩六语真实测试报告"
    return "# 速配音中英西德日韩六语真实测试报告"


def create_job_payload(
    *,
    display_name: str,
    mode: str,
    language: str,
    account_id: str,
    region: str,
    voice: str,
    input_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    return {
        "display_name": display_name,
        "mode": mode,
        "language": language,
        "account_id": account_id,
        "region": region,
        "voice": {
            "short_name": voice,
            "output_format": OUTPUT_FORMAT,
            "rate": 1.0,
            "pitch_hz": 0,
            "volume": 1.0,
            "style": "default",
            "style_degree": 1.0,
        },
        "input_path": str(input_path),
        "output_dir": str(output_dir),
    }


def wait_for_jobs(
    *,
    base_url: str,
    token: str,
    job_ids: list[str],
    output_dir: Path,
    poll_seconds: float,
    timeout_seconds: float,
) -> list[dict[str, Any]]:
    started = time.monotonic()
    last_snapshot: list[dict[str, Any]] = []
    progress_path = output_dir / "installed_real_tests_progress.jsonl"
    terminal = {"completed", "failed", "cancelled"}
    while True:
        jobs = api_request("GET", base_url, token, "/jobs")
        selected = [job for job in jobs if job["id"] in job_ids]
        by_id = {job["id"]: job for job in selected}
        last_snapshot = [by_id[job_id] for job_id in job_ids if job_id in by_id]
        with progress_path.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "elapsed_seconds": round(time.monotonic() - started, 1),
                        "jobs": [
                            {
                                "id": job["id"],
                                "display_name": job["display_name"],
                                "mode": job["mode"],
                                "status": job["status"],
                                "completed_chunks": job["completed_chunks"],
                                "total_chunks": job["total_chunks"],
                                "failed_chunks": job["failed_chunks"],
                                "error_code": job.get("error_code"),
                                "error_message": job.get("error_message"),
                            }
                            for job in last_snapshot
                        ],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        if len(last_snapshot) == len(job_ids) and all(
            job["status"] in terminal for job in last_snapshot
        ):
            return last_snapshot
        if time.monotonic() - started > timeout_seconds:
            raise TimeoutError(f"jobs did not finish within {timeout_seconds}s")
        time.sleep(poll_seconds)


def summarize_outputs(job: dict[str, Any]) -> dict[str, Any]:
    output_keys = ("merged_path", "srt_path", "zip_path")
    files: dict[str, Any] = {}
    for key in output_keys:
        value = job.get(key)
        if not value:
            files[key] = None
            continue
        path = Path(value)
        files[key] = {
            "path": str(path),
            "exists": path.exists(),
            "size_bytes": path.stat().st_size if path.exists() else None,
        }
    return {
        "id": job["id"],
        "display_name": job["display_name"],
        "mode": job["mode"],
        "language": job["language"],
        "voice": job["voice"]["short_name"],
        "status": job["status"],
        "total_chunks": job["total_chunks"],
        "completed_chunks": job["completed_chunks"],
        "failed_chunks": job["failed_chunks"],
        "input_characters": job.get("input_characters"),
        "subtitle_source": job.get("subtitle_source"),
        "subtitle_status": job.get("subtitle_status"),
        "subtitle_timing_source": job.get("subtitle_timing_source"),
        "subtitle_pipeline_version": job.get("subtitle_pipeline_version"),
        "subtitle_quality": job.get("subtitle_quality"),
        "batch_synthesis_id": job.get("batch_synthesis_id"),
        "batch_generation_seconds": job.get("batch_generation_seconds"),
        "batch_download_seconds": job.get("batch_download_seconds"),
        "batch_download_method": job.get("batch_download_method"),
        "audio_duration_seconds": job.get("audio_duration_seconds"),
        "real_time_factor": job.get("real_time_factor"),
        "request_attempts": job.get("request_attempts"),
        "batch_state": job.get("batch_state"),
        "batch_warning": job.get("batch_warning"),
        "measured_total_seconds": job.get("measured_total_seconds"),
        "error_code": job.get("error_code"),
        "error_message": job.get("error_message"),
        "files": files,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run isolated real Azure REST/Batch/subtitle tests against the frozen sidecar."
    )
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    config = load_config(args.config)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    progress_path = config.output_dir / "real_tests_progress.jsonl"
    progress_path.unlink(missing_ok=True)
    sidecar_log_path = config.output_dir / "sidecar.log"
    sidecar_log_path.unlink(missing_ok=True)
    sidecar_path = resolve_sidecar_path(config)
    source_data_dir = resolve_source_data_dir(config)
    isolated_data_dir = config.output_dir / "_sidecar_data"
    prepare_isolated_data_dir(source_data_dir, isolated_data_dir)
    process, ready = start_sidecar(
        sidecar_path=sidecar_path,
        data_dir=isolated_data_dir,
        token=config.token,
        ffmpeg_path=config.ffmpeg_path,
        log_path=sidecar_log_path,
    )
    started_at = datetime.now().isoformat(timespec="seconds")
    report: dict[str, Any] = {}
    try:
        base_url = f"http://127.0.0.1:{ready['port']}"
        health = api_request("GET", base_url, config.token, "/health/ready")
        if not health.get("ready"):
            raise RuntimeError(f"sidecar is not ready: {health.get('status')}")
        build_identity = dict(health.get("build_identity") or {})
        accounts = api_request("GET", base_url, config.token, "/accounts")
        if not accounts:
            raise RuntimeError("no local Azure accounts found")
        account = select_account(accounts, config.account_name)
        account_test = api_request(
            "POST",
            base_url,
            config.token,
            f"/accounts/{account['id']}/test",
            timeout=180,
        )
        if not account_test.get("ok"):
            raise RuntimeError(
                f"selected Azure account failed health check: {account_test.get('detail')}"
            )
        voices = api_request(
            "GET",
            base_url,
            config.token,
            f"/accounts/{account['id']}/voices",
            timeout=180,
        )
        voice_names = {voice["short_name"] for voice in voices}
        missing = [name for name in config.voices.values() if name not in voice_names]
        if missing:
            raise RuntimeError(f"required voices missing from account region: {missing}")
        specs = build_case_specs(
            documents=config.documents,
            voices=config.voices,
            modes=config.modes,
            run_label=config.run_label,
        )
        sources = {
            key: read_source_text(path) for key, path in config.documents.items()
        }
        preflight = {
            key: api_request(
                "POST",
                base_url,
                config.token,
                "/jobs/preflight",
                {
                    "language": LANGUAGE_LOCALES[key],
                    "input_path": str(path),
                    "clean_redundant_whitespace": False,
                },
            )
            for key, path in config.documents.items()
        }
        results: list[dict[str, Any]] = []
        for spec in specs:
            payload = create_job_payload(
                display_name=spec.display_name,
                mode=spec.mode,
                language=spec.language,
                account_id=account["id"],
                region=account["region"],
                voice=spec.voice,
                input_path=spec.input_path,
                output_dir=config.output_dir / "output",
            )
            Path(payload["output_dir"]).mkdir(parents=True, exist_ok=True)
            case_started_at = datetime.now().isoformat(timespec="seconds")
            try:
                created = api_request(
                    "POST",
                    base_url,
                    config.token,
                    "/jobs",
                    payload,
                )
                job = wait_for_job(
                    base_url=base_url,
                    token=config.token,
                    job_id=str(created["id"]),
                    case_name=spec.display_name,
                    progress_path=progress_path,
                    poll_seconds=config.poll_seconds,
                    timeout_seconds=config.timeout_seconds,
                    wait_for_subtitle=True,
                )
                initial_summary = summarize_outputs(job)
                initial_srt_audit = (
                    audit_srt(
                        Path(str(job["srt_path"])),
                        sources[spec.language_key],
                        spec.language,
                    )
                    if job.get("srt_path")
                    else {"skipped": "initial subtitle is unavailable"}
                )
                rebuild = rebuild_and_compare_subtitles(
                    base_url=base_url,
                    token=config.token,
                    job=job,
                    case=spec,
                    source_text=sources[spec.language_key],
                    output_dir=config.output_dir,
                    progress_path=progress_path,
                    poll_seconds=config.poll_seconds,
                    timeout_seconds=config.timeout_seconds,
                )
                result = {
                    "case": spec.display_name,
                    "language_key": spec.language_key,
                    "language": spec.language,
                    "mode": spec.mode,
                    "voice": spec.voice,
                    "input_path": str(spec.input_path),
                    "source_characters": len(sources[spec.language_key]),
                    "started_at": case_started_at,
                    "initial_job": initial_summary,
                    "initial_srt_audit": initial_srt_audit,
                    "rebuild": rebuild,
                }
            except Exception as error:
                result = {
                    "case": spec.display_name,
                    "language_key": spec.language_key,
                    "language": spec.language,
                    "mode": spec.mode,
                    "voice": spec.voice,
                    "input_path": str(spec.input_path),
                    "source_characters": len(sources[spec.language_key]),
                    "started_at": case_started_at,
                    "runner_error": f"{type(error).__name__}: {error}",
                }
            results.append(result)
            partial_path = config.output_dir / "real_tests_report.partial.json"
            partial_path.write_text(
                json.dumps(results, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        report = {
            "started_at": started_at,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "sidecar": str(sidecar_path),
            "data_dir": str(isolated_data_dir),
            "ffmpeg": str(config.ffmpeg_path) if config.ffmpeg_path else "auto",
            "ready": ready,
            "health": health,
            "build_identity": build_identity,
            "account": {
                "id": account["id"],
                "display_name": account["display_name"],
                "region": account["region"],
            },
            "account_test": account_test,
            "voice_count": len(voices),
            "selected_voices": config.voices,
            "preflight": preflight,
            "jobs": results,
        }
        report_path = config.output_dir / "real_tests_report.json"
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        md_path = config.output_dir / "real_tests_report.md"
        lines = [
            real_test_report_title(build_identity),
            "",
            f"- started_at: `{report['started_at']}`",
            f"- finished_at: `{report['finished_at']}`",
            f"- sidecar: `{report['sidecar']}`",
            f"- ffmpeg: `{report['ffmpeg']}`",
            f"- build_id: `{build_identity.get('build_id') or '-'}`",
            f"- git_commit: `{build_identity.get('git_commit') or '-'}`",
            f"- dirty: `{build_identity.get('dirty')}`",
            f"- account: `{account['display_name']} / {account['region']}`",
            f"- voice_count: `{len(voices)}`",
            "",
            "| case | mode | language | voice | status | chunks | subtitle | "
            "total_s | gen_s | dl_s |",
            "|---|---|---|---|---|---:|---|---:|---:|---:|",
        ]
        for result in results:
            job = result.get("initial_job") or {}
            row = (
                "| {case} | {mode} | {language} | {voice} | {status} | "
                "{completed}/{total} | {subtitle} | {elapsed} | {gen} | {dl} |"
            ).format(
                case=result["case"],
                mode=result["mode"],
                language=result["language"],
                voice=result["voice"],
                status=job.get("status") or "runner_error",
                completed=job.get("completed_chunks") or 0,
                total=job.get("total_chunks") or 0,
                subtitle=job.get("subtitle_source") or "-",
                elapsed=job.get("measured_total_seconds") or "",
                gen=job.get("batch_generation_seconds") or "",
                dl=job.get("batch_download_seconds") or "",
            )
            lines.append(row)
        lines.extend(["", "## 产物与字幕审计", ""])
        for result in results:
            lines.append(f"### {result['case']}")
            if result.get("runner_error"):
                lines.append(f"- runner_error: `{result['runner_error']}`")
                continue
            audit = result.get("initial_srt_audit") or {}
            rebuild = result.get("rebuild") or {}
            lines.extend(
                [
                    f"- initial SRT valid: `{audit.get('valid')}`",
                    f"- initial coverage: `{audit.get('coverage_ratio')}`",
                    "- initial cues/timestamps: "
                    f"`{audit.get('cue_count')}/{audit.get('timestamp_count')}`",
                    "- initial overlaps/long gaps: "
                    f"`{audit.get('overlaps')}/{audit.get('long_gap_count')}`",
                    f"- force-local rebuild seconds: `{rebuild.get('rebuild_seconds')}`",
                    "- comparison: "
                    f"`{json.dumps(rebuild.get('comparison') or {}, ensure_ascii=False)}`",
                ]
            )
        md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        failures = [
            result
            for result in results
            if result.get("runner_error")
            or (result.get("initial_job") or {}).get("status") != "completed"
        ]
        print(
            json.dumps(
                {
                    "ok": not failures,
                    "report": str(report_path),
                    "markdown": str(md_path),
                    "failures": [item["case"] for item in failures],
                },
                ensure_ascii=False,
            )
        )
        return 0 if not failures else 2
    finally:
        terminate_process_tree(process)


if __name__ == "__main__":
    raise SystemExit(main())
