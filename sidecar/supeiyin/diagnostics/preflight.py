from __future__ import annotations

import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from supeiyin.alignment.runtime import AlignmentRuntimeManager, AlignmentRuntimeStatus
from supeiyin.domain.models import OutputFormat, TtsMode
from supeiyin.domain.voice_capabilities import voice_capabilities
from supeiyin.engine.job_output import output_extension, safe_output_name
from supeiyin.persistence.repository import Repository
from supeiyin.text.ingest import read_document
from supeiyin.usage.billing import estimate_billable_characters


class CredentialLookup(Protocol):
    def get(self, credential_id: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class PreflightRequest:
    language: str
    input_path: Path | None = None
    input_text: str | None = None
    account_id: str | None = None
    voice_short_name: str | None = None
    output_format: OutputFormat | None = None
    mode: TtsMode | None = None
    output_dir: Path | None = None
    task_name: str | None = None
    subtitle_requested: bool = True


def probe_azure_network(region: str) -> dict[str, object]:
    """Probe DNS/TLS routing without sending credentials or synthesis text."""

    normalized = str(region or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9-]{2,40}", normalized):
        return {
            "status": "danger",
            "detail": "Azure region 格式无效",
            "region": normalized,
        }
    url = (
        f"https://{normalized}.tts.speech.microsoft.com/"
        "cognitiveservices/voices/list"
    )
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "SuPeiYin/3.0 network-preflight"},
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            response.read(1)
            status_code = int(getattr(response, "status", 200))
    except urllib.error.HTTPError as exc:
        if exc.code not in {400, 401, 403, 404, 405}:
            return {
                "status": "warning",
                "detail": f"Azure endpoint HTTP {exc.code}",
                "region": normalized,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        status_code = int(exc.code)
    except (OSError, urllib.error.URLError) as exc:
        return {
            "status": "warning",
            "detail": f"Azure 网络探针失败：{type(exc).__name__}: {exc}"[:500],
            "region": normalized,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    return {
        "status": "ok",
        "detail": f"Azure region={normalized} 的 DNS/TLS/HTTP 路径可达",
        "region": normalized,
        "http_status": status_code,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }


class PreflightDiagnostics:
    """Own the reusable, bounded preflight policy behind every transport."""

    def __init__(
        self,
        *,
        repository: Repository,
        credential_store: CredentialLookup | None = None,
        runtime_probe: Callable[[], AlignmentRuntimeStatus] | None = None,
        network_probe: Callable[[str], dict[str, object]] | None = None,
        cache_ttl_seconds: float = 60.0,
    ) -> None:
        self._repository = repository
        self._credential_store = credential_store
        self._runtime_probe = runtime_probe or (lambda: AlignmentRuntimeManager().status())
        self._network_probe = network_probe or (lambda region: probe_azure_network(region))
        self._cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._runtime_lock = threading.Lock()
        self._runtime_cache: tuple[float, AlignmentRuntimeStatus] | None = None
        self._network_lock = threading.Lock()
        self._network_cache: dict[str, tuple[float, dict[str, object]]] = {}

    def inspect(self, request: PreflightRequest) -> dict[str, object]:
        text = self._load_text(request)
        checks: dict[str, dict[str, object]] = {}
        checks["output"] = self._inspect_output(request, text)
        account, account_check = self._inspect_account(request.account_id)
        checks["account"] = account_check
        checks["azure_network"] = self._inspect_network(account)
        checks["voice_mode"] = self._inspect_voice_mode(request)
        checks["subtitle_runtime"] = self._inspect_runtime(
            requested=request.subtitle_requested
        )
        checks["transport"] = self._inspect_transport()
        return {
            "language": request.language,
            **self._inspect_text(text),
            "checks": checks,
            "ready": not any(item["status"] == "danger" for item in checks.values()),
        }

    @staticmethod
    def _load_text(request: PreflightRequest) -> str:
        if request.input_text is not None and request.input_text.strip():
            return request.input_text
        if request.input_path is not None:
            return read_document(request.input_path)
        raise ValueError("请选择稿件文件或粘贴文稿正文。")

    @staticmethod
    def _inspect_text(text: str) -> dict[str, object]:
        return {
            "raw_text_characters": len(text),
            "cleaned_text": text,
            "cleaned_text_characters": len(text),
            "estimated_billable_characters": estimate_billable_characters(text),
            "estimated_savings": 0,
            "cleaned": False,
            "source_qa_warnings": _source_qa_warnings(text),
        }

    @staticmethod
    def _inspect_output(
        request: PreflightRequest,
        text: str,
    ) -> dict[str, object]:
        if request.output_dir is None:
            return {
                "status": "unknown",
                "detail": "未提供输出目录，无法检查写入、空间和路径长度",
            }
        output_dir = request.output_dir.expanduser()
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            probe = output_dir / f".supeiyin-write-probe-{uuid4().hex}.tmp"
            probe.write_bytes(b"ok")
            probe.unlink(missing_ok=True)
            usage = shutil.disk_usage(output_dir)
            estimated_bytes = max(64 * 1024 * 1024, len(text) * 64)
            final_name = safe_output_name(request.task_name or "supeiyin_audio")
            extension = (
                output_extension(request.output_format)
                if request.output_format is not None
                else ".mp3"
            )
            final_path = output_dir / f"{final_name}_full{extension}"
            path_length = len(str(final_path.resolve()))
            if usage.free < estimated_bytes:
                output_status = "danger"
                output_detail = "输出盘剩余空间不足以安全生成临时文件和最终产物"
            elif path_length >= 240:
                output_status = "danger"
                output_detail = f"预计最终路径长度 {path_length}，请缩短目录或任务名"
            else:
                output_status = "ok"
                output_detail = (
                    f"可写；剩余 {usage.free / 1024**3:.1f} GB；"
                    f"预计最终路径 {path_length} 字符"
                )
            return {
                "status": output_status,
                "detail": output_detail,
                "free_bytes": usage.free,
                "estimated_required_bytes": estimated_bytes,
                "final_path": str(final_path),
                "target_exists": final_path.exists(),
            }
        except OSError as exc:
            return {
                "status": "danger",
                "detail": f"输出目录不可用：{type(exc).__name__}: {exc}"[:500],
            }

    def _inspect_account(
        self,
        account_id: str | None,
    ) -> tuple[Any | None, dict[str, object]]:
        if not account_id:
            return None, {
                "status": "unknown",
                "detail": "未提供账号，无法检查凭据和 region",
            }
        try:
            account = self._repository.get_account(account_id)
        except KeyError:
            return None, {"status": "danger", "detail": "所选账号不存在"}
        credential_available = (
            self._credential_store.get(account.credential_id) is not None
            if self._credential_store is not None
            else None
        )
        return account, {
            "status": (
                "danger"
                if not account.enabled or credential_available is False
                else "ok"
            ),
            "detail": (
                "账号已禁用"
                if not account.enabled
                else (
                    "本机凭据缺失"
                    if credential_available is False
                    else f"账号可用；region={account.region}"
                )
            ),
            "region": account.region,
            "credential_available": credential_available,
        }

    def _inspect_network(self, account: Any | None) -> dict[str, object]:
        if account is None:
            return {
                "status": "unknown",
                "detail": "未提供账号，无法探测 Azure region 的 DNS/TLS/HTTP 路径",
            }
        with self._network_lock:
            cached = self._network_cache.get(account.region)
            if cached is None or time.monotonic() - cached[0] >= self._cache_ttl_seconds:
                cached = (time.monotonic(), self._network_probe(account.region))
                self._network_cache[account.region] = cached
            return dict(cached[1])

    @staticmethod
    def _inspect_voice_mode(request: PreflightRequest) -> dict[str, object]:
        if request.voice_short_name is None or request.mode is None:
            return {
                "status": "unknown",
                "detail": "未提供音色/模式，无法检查能力组合",
            }
        capabilities = voice_capabilities(request.voice_short_name)
        mode_supported = request.mode != TtsMode.BATCH or capabilities.supports_batch
        return {
            "status": "ok" if mode_supported else "danger",
            "detail": (
                f"{request.voice_short_name} 支持 {request.mode.value}"
                if mode_supported
                else f"{request.voice_short_name} 不支持 Batch，请切换 REST"
            ),
            "voice_family": capabilities.voice_family,
            "batch_state": capabilities.batch_state,
        }

    def _inspect_runtime(self, *, requested: bool) -> dict[str, object]:
        if not requested:
            return {"status": "ok", "detail": "本任务未请求字幕", "ready": None}
        with self._runtime_lock:
            cached = self._runtime_cache
            if cached is None or time.monotonic() - cached[0] >= self._cache_ttl_seconds:
                cached = (time.monotonic(), self._runtime_probe())
                self._runtime_cache = cached
            runtime_status = cached[1]
        runtime_ready = bool(runtime_status.ready)
        return {
            "status": "ok" if runtime_ready else "warning",
            "detail": runtime_status.message,
            "device": runtime_status.alignment_device or runtime_status.device_name,
            "ready": runtime_ready,
        }

    @staticmethod
    def _inspect_transport() -> dict[str, object]:
        proxy = {
            name: value
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
            if (value := os.environ.get(name))
        }
        return {
            "status": "ok",
            "detail": "本次预检已通过带 token 的本地 HTTP；备用 pipe 状态见诊断页",
            "proxy_configured": bool(proxy),
            "no_proxy_has_loopback": any(
                token in str(proxy.get("NO_PROXY", "")).lower()
                for token in ("127.0.0.1", "localhost", "*")
            ),
        }


def _source_qa_warnings(text: str) -> list[str]:
    warnings: list[str] = []
    if not text.strip():
        return warnings
    currency_units = {
        unit
        for unit in ("元", "円", "日元", "人民币", "美元", "欧元", "$", "€", "¥")
        if unit in text
    }
    if len(currency_units) >= 2:
        warnings.append(
            "检测到货币单位混用："
            + " / ".join(sorted(currency_units))
            + "。字幕会忠实原稿输出，不自动改写。"
        )
    if re.search(r"[“”\"『』「」]{2,}", text):
        warnings.append("检测到连续引号，建议发布前检查对白标点。")
    for opening, closing in (("“", "”"), ("「", "」"), ("『", "』")):
        if text.count(opening) != text.count(closing):
            warnings.append(f"检测到 {opening}{closing} 引号数量不匹配，建议检查原稿。")
            break
    latin_letters = len(re.findall(r"[A-Za-z]", text))
    if latin_letters >= 200 and re.search(r"[a-z][A-Z]", text):
        warnings.append("检测到拉丁文本疑似缺少词间空格，可能影响配音和字幕可读性。")
    return warnings[:6]
