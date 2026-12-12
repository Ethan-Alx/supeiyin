from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException

from supeiyin import __version__
from supeiyin.accounts.credentials import CredentialStore
from supeiyin.alignment.runtime import AlignmentRuntimeStatus
from supeiyin.api.serializers import _audio_artifact_status
from supeiyin.build_identity import current_build_identity
from supeiyin.domain.models import AzureAccount, Job, JobStatus
from supeiyin.persistence.executor import shared_database_executor
from supeiyin.persistence.repository import Repository

_PROCESS_STARTED_MONOTONIC = time.monotonic()


def _load_job(repository: Repository, job_id: str) -> Job:
    try:
        return repository.get_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="job not found") from exc

async def _load_account_secret(
    repository: Repository,
    credentials: CredentialStore,
    account_id: str,
) -> tuple[AzureAccount, str]:
    return await shared_database_executor().run(
        _load_account_secret_sync,
        repository,
        credentials,
        account_id,
    )

def _load_account_secret_sync(
    repository: Repository,
    credentials: CredentialStore,
    account_id: str,
) -> tuple[AzureAccount, str]:
    try:
        account = repository.get_account(account_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="account not found") from exc
    if not account.enabled:
        raise HTTPException(
            status_code=422,
            detail="当前 Azure 账号已停用；请启用账号或切换其他账号后再提交任务。",
        )
    api_key = credentials.get(account.credential_id)
    if not api_key:
        raise HTTPException(status_code=409, detail="account credential is missing")
    return account, api_key

def _resource_manifest_status() -> dict[str, object]:
    candidates: list[Path] = []
    configured = os.environ.get("SUPEIYIN_RESOURCE_MANIFEST")
    if configured:
        candidates.append(Path(configured))
    executable_dir = Path(sys.executable).resolve().parent
    candidates.extend(
        [
            executable_dir / "resources" / "resource-manifest.json",
            executable_dir.parent / "resources" / "resource-manifest.json",
            Path(__file__).resolve().parents[3]
            / "src-tauri"
            / "resources"
            / "resource-manifest.json",
        ]
    )
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            return {
                "present": False,
                "path": str(candidate),
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }
        resources = data.get("resources") if isinstance(data, dict) else None
        return {
            "present": True,
            "path": str(candidate),
            "schema_version": data.get("schema_version") if isinstance(data, dict) else None,
            "resource_count": len(resources) if isinstance(resources, list) else 0,
            "resources": [
                {
                    "name": item.get("name"),
                    "bundle_path": item.get("bundle_path"),
                    "size_bytes": item.get("size_bytes"),
                    "sha256": item.get("sha256"),
                }
                for item in (resources if isinstance(resources, list) else [])
                if isinstance(item, dict)
            ],
        }
    return {
        "present": False,
        "path": None,
        "error": "resource-manifest.json not found",
    }

def _classify_runtime_repair_error(exc: Exception) -> dict[str, object]:
    """Map installer failures to stable support codes and actionable recovery."""

    message = f"{type(exc).__name__}: {exc}".lower()
    if "ensurepip" in message or "venv" in message and "pip" in message:
        return {
            "error_code": "ensurepip_blocked",
            "recovery_action": (
                "检查安全软件是否隔离临时 pip 文件，将字幕 runtime 与系统临时目录"
                "加入允许列表后重试；"
                "应用会保留上一版健康环境。"
            ),
            "cpu_fallback_available": True,
        }
    if "winerror 1114" in message or "c10.dll" in message:
        return {
            "error_code": "torch_dll_initialization_failed",
            "recovery_action": (
                "更新 Microsoft VC++ x64 运行库和显卡驱动后重试；也可使用 CPU 兼容档，"
                "不会删除上一版健康环境。"
            ),
            "cpu_fallback_available": True,
        }
    if "signature" in message or "sha256" in message or "hash" in message:
        return {
            "error_code": "runtime_integrity_failed",
            "recovery_action": "不要绕过校验；切换可信镜像或网络后继续下载。",
            "cpu_fallback_available": False,
        }
    if "no space" in message or "disk" in message and "space" in message:
        return {
            "error_code": "runtime_disk_space_insufficient",
            "recovery_action": "释放字幕运行环境所在磁盘空间后继续，现有健康环境不会被删除。",
            "cpu_fallback_available": False,
        }
    if any(
        token in message
        for token in ("permissionerror", "access is denied", "拒绝访问", "quarantine")
    ):
        return {
            "error_code": "runtime_security_software_blocked",
            "recovery_action": "检查安全软件隔离记录并允许速配音字幕 runtime 目录，然后重试。",
            "cpu_fallback_available": True,
        }
    if any(
        token in message for token in ("download", "urlerror", "timed out", "connection", "network")
    ):
        return {
            "error_code": "runtime_download_failed",
            "recovery_action": "检查代理或网络后继续；已下载的 .part 会断点续传。",
            "cpu_fallback_available": True,
        }
    if "没有可回滚" in message or "上一版字幕运行环境不存在" in message:
        return {
            "error_code": "runtime_rollback_unavailable",
            "recovery_action": "当前没有可恢复的上一版环境，请执行自动修复或 CPU 兼容档修复。",
            "cpu_fallback_available": True,
        }
    return {
        "error_code": "runtime_install_failed",
        "recovery_action": "保留安装日志并重试；若仍失败，可选择 CPU 兼容档或回滚上一版。",
        "cpu_fallback_available": True,
    }

def _runtime_status_payload(status: AlignmentRuntimeStatus) -> dict[str, object]:
    return {
        "ready": status.ready,
        "runtime_dir": str(status.runtime_dir),
        "python_path": str(status.python_path),
        "message": status.message,
        "cuda_available": getattr(status, "cuda_available", None),
        "cuda_usable": getattr(status, "cuda_usable", None),
        "torch_version": getattr(status, "torch_version", None),
        "device_name": getattr(status, "device_name", None),
        "device_capability": getattr(status, "device_capability", None),
        "torch_cuda": getattr(status, "torch_cuda", None),
        "device_status": getattr(status, "device_status", None),
        "alignment_device": getattr(status, "alignment_device", None),
        "runtime_probe_warning": getattr(status, "runtime_probe_warning", None),
        "python_version": getattr(status, "python_version", None),
        "profile": getattr(status, "profile", None),
        "requested_device": getattr(status, "requested_device", None),
        "fallback_reason": getattr(status, "fallback_reason", None),
        "rollback_available": getattr(status, "rollback_available", False),
    }

def _runtime_benchmark_payload(result: object) -> dict[str, object]:
    return {
        "ok": bool(getattr(result, "ok", False)),
        "runtime_dir": str(getattr(result, "runtime_dir", "")),
        "python_path": str(getattr(result, "python_path", "")),
        "message": str(getattr(result, "message", "")),
        "cuda_available": getattr(result, "cuda_available", None),
        "cuda_usable": getattr(result, "cuda_usable", None),
        "torch_version": getattr(result, "torch_version", None),
        "device_name": getattr(result, "device_name", None),
        "device_capability": getattr(result, "device_capability", None),
        "torch_cuda": getattr(result, "torch_cuda", None),
        "device_status": getattr(result, "device_status", None),
        "alignment_device": getattr(result, "alignment_device", None),
        "runtime_probe_warning": getattr(result, "runtime_probe_warning", None),
        "python_version": getattr(result, "python_version", None),
        "benchmark_device": getattr(result, "benchmark_device", None),
        "benchmark_seconds": getattr(result, "benchmark_seconds", None),
    }

def _artifact_status_summary(repository: Repository, jobs: list[Job]) -> dict[str, object]:
    audio_states: dict[str, int] = {}
    subtitle_states: dict[str, int] = {}
    for job in jobs:
        audio = repository.get_audio_artifact(job.id)
        subtitle = repository.get_subtitle_artifact(job.id)
        audio_states[audio.status.value] = audio_states.get(audio.status.value, 0) + 1
        subtitle_states[subtitle.status.value] = subtitle_states.get(subtitle.status.value, 0) + 1
    return {
        "audio": audio_states,
        "subtitle": subtitle_states,
    }

def _account_status_summary(
    repository: Repository,
    accounts: list[AzureAccount],
) -> dict[str, object]:
    warning_count = 0
    critical_count = 0
    enabled_count = 0
    for account in accounts:
        if account.enabled:
            enabled_count += 1
        usage = repository.account_usage_summary(account.id)
        if usage.warning_level == "critical":
            critical_count += 1
        elif usage.warning_level == "warning":
            warning_count += 1
    return {
        "enabled": enabled_count,
        "disabled": max(0, len(accounts) - enabled_count),
        "usage_warning": warning_count,
        "usage_critical": critical_count,
    }

def _local_service_status(
    app: FastAPI,
    data_dir: Path,
    log_paths: list[Path],
) -> dict[str, object]:
    started_monotonic = float(getattr(app.state, "started_monotonic", _PROCESS_STARTED_MONOTONIC))
    uptime_seconds = max(0.0, time.monotonic() - started_monotonic)
    return {
        "pid": os.getpid(),
        "port": getattr(app.state, "port", None),
        "uptime_seconds": round(uptime_seconds, 1),
        "python_executable": sys.executable,
        "data_dir": str(data_dir),
        "log_paths": [str(path) for path in log_paths],
    }

def _database_status(repository: Repository) -> dict[str, object]:
    database_path = repository.database_path
    wal_path = Path(f"{database_path}-wal")
    shm_path = Path(f"{database_path}-shm")
    try:
        status = repository.database_status(timeout_seconds=10.0)
        return {
            "path": str(database_path),
            "exists": database_path.exists(),
            "byte_size": database_path.stat().st_size if database_path.exists() else 0,
            "wal_byte_size": wal_path.stat().st_size if wal_path.exists() else 0,
            "shm_byte_size": shm_path.stat().st_size if shm_path.exists() else 0,
            **status,
        }
    except Exception as exc:
        return {
            "path": str(database_path),
            "exists": database_path.exists(),
            "probe": "error",
            "integrity_check": "not_run",
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }

def _disk_status(data_dir: Path) -> dict[str, object]:
    try:
        usage = shutil.disk_usage(data_dir)
        return {
            "path": str(data_dir),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
        }
    except Exception as exc:
        return {
            "path": str(data_dir),
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }

def _cleanup_disposable_cache(
    data_dir: Path,
    *,
    now: datetime | None = None,
    protected_job_ids: set[str] | None = None,
    max_scan_seconds: float = 45.0,
    dry_run: bool = False,
) -> dict[str, object]:
    reference_time = (now or datetime.now(UTC)).timestamp()
    started = time.monotonic()
    protected_job_ids = protected_job_ids or set()
    deleted: list[str] = []
    bytes_reclaimed = 0
    counts: dict[str, int] = {}
    seen: set[Path] = set()

    def process_path(path: Path, *, max_age_seconds: float, category: str) -> bool:
        nonlocal bytes_reclaimed
        try:
            resolved = path.resolve()
        except OSError:
            return True
        if resolved in seen or not path.is_file():
            return True
        seen.add(resolved)
        try:
            stat = path.stat()
        except OSError:
            return True
        if reference_time - stat.st_mtime < max_age_seconds:
            return True
        if not dry_run:
            try:
                path.unlink()
            except OSError:
                return True
        deleted.append(str(path))
        bytes_reclaimed += stat.st_size
        counts[category] = counts.get(category, 0) + 1
        return True

    policies = (
        (data_dir / "previews", lambda _name: True, 7 * 24 * 60 * 60, "previews"),
        (
            data_dir / "diagnostics",
            lambda name: name.lower().endswith(".zip"),
            30 * 24 * 60 * 60,
            "diagnostics",
        ),
        (
            data_dir / "jobs",
            lambda name: (
                name.lower().endswith((".part", ".part.mp3", ".part.wav"))
                or ".part." in name.lower()
            ),
            24 * 60 * 60,
            "parts",
        ),
    )
    scanned_files = 0
    scan_truncated = False
    for root, matcher, max_age_seconds, category in policies:
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if time.monotonic() - started >= max(1.0, max_scan_seconds):
                scan_truncated = True
                break
            scanned_files += 1
            if category == "parts":
                try:
                    relative = path.relative_to(root)
                    job_id = relative.parts[0] if relative.parts else ""
                except ValueError:
                    job_id = ""
                if job_id in protected_job_ids:
                    continue
            if matcher(path.name):
                process_path(path, max_age_seconds=max_age_seconds, category=category)
        if scan_truncated:
            break
    return {
        "files_deleted": len(deleted),
        "bytes_reclaimed": bytes_reclaimed,
        "categories": counts,
        "deleted_paths": deleted[:50],
        "scanned_files": scanned_files,
        "scan_truncated": scan_truncated,
        "dry_run": dry_run,
    }

def _gpu_status() -> dict[str, object]:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return {
            "available": False,
            "driver": None,
            "devices": [],
            "message": "nvidia-smi not found",
        }
    try:
        result = subprocess.run(
            [
                executable,
                "--query-gpu=name,driver_version,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=4,
        )
    except Exception as exc:
        return {
            "available": False,
            "driver": None,
            "devices": [],
            "message": f"{type(exc).__name__}: {exc}"[:300],
        }
    if result.returncode != 0:
        return {
            "available": False,
            "driver": None,
            "devices": [],
            "message": (result.stderr or result.stdout or "nvidia-smi failed")[:300],
        }
    devices: list[dict[str, object]] = []
    driver: str | None = None
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        name, driver_version, memory_total = parts[:3]
        driver = driver or driver_version
        try:
            memory_mb: int | None = int(float(memory_total))
        except ValueError:
            memory_mb = None
        devices.append(
            {
                "name": name,
                "driver_version": driver_version,
                "memory_total_mb": memory_mb,
            }
        )
    return {
        "available": bool(devices),
        "driver": driver,
        "devices": devices,
        "message": "ok" if devices else "no GPU rows returned",
    }

def _recent_error_summary(repository: Repository, jobs: list[Job]) -> dict[str, object]:
    errors: list[dict[str, object]] = []
    azure_error_prefixes = (
        "Azure",
        "AuthenticationError",
        "Network",
        "RateLimit",
        "RemoteProtocol",
        "Batch",
        "HTTP",
    )
    for job in sorted(jobs, key=lambda item: item.updated_at, reverse=True)[:80]:
        if job.error_message:
            message = job.error_message[:500]
            is_azure = any(token in message for token in azure_error_prefixes)
            errors.append(
                {
                    "job_id": job.id,
                    "job_name": job.display_name,
                    "stage": job.status.value,
                    "error_code": job.error_code,
                    "message": message,
                    "is_azure_related": is_azure,
                    "updated_at": job.updated_at.isoformat(),
                }
            )
        for chunk in repository.list_chunks(job.id):
            if not chunk.error_code:
                continue
            message = (chunk.error_message or chunk.error_code)[:500]
            is_azure = any(
                token in message or token in chunk.error_code for token in azure_error_prefixes
            )
            errors.append(
                {
                    "job_id": job.id,
                    "job_name": job.display_name,
                    "stage": f"chunk-{chunk.sequence}",
                    "error_code": chunk.error_code,
                    "message": message,
                    "request_id": chunk.request_id,
                    "is_azure_related": is_azure,
                    "updated_at": job.updated_at.isoformat(),
                }
            )
            if len(errors) >= 30:
                break
        if len(errors) >= 30:
            break
    azure_related = [item for item in errors if item.get("is_azure_related")]
    return {
        "total": len(errors),
        "azure_related": len(azure_related),
        "items": errors[:20],
    }

def _recent_log_paths(
    data_dir: Path,
    *,
    limit: int = 8,
    max_bytes: int = 5 * 1024 * 1024,
) -> list[Path]:
    search_dirs = [
        data_dir / "logs",
        data_dir,
    ]
    candidates: list[Path] = []
    seen: set[Path] = set()
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for pattern in ("*.log", "*.txt"):
            for path in directory.glob(pattern):
                resolved = path.resolve()
                if resolved in seen or not path.is_file():
                    continue
                seen.add(resolved)
                try:
                    if path.stat().st_size > max_bytes:
                        continue
                except OSError:
                    continue
                candidates.append(path)
    candidates.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
    return candidates[:limit]

def _default_preview_text(language: str) -> str:
    if language.lower().startswith("zh"):
        return "这是速配音的音色试听，用于确认声音、语速和音调是否合适。"
    if language.lower().startswith("es"):
        return "Esta es una breve prueba de voz para confirmar el tono y la velocidad."
    return "This is a short voice preview for checking the voice, speed, and pitch."
