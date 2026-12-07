from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from local_subtitle_aligner.operation import (
    RuntimeOperation,
    RuntimeOperationStopped,
    run_probe,
    runtime_operation,
)
from supeiyin.alignment.process import (
    external_python_dll_context,
    external_python_environment,
)


@dataclass(frozen=True, slots=True)
class AlignmentRuntimeStatus:
    ready: bool
    runtime_dir: Path
    python_path: Path
    message: str
    cuda_available: bool | None = None
    cuda_usable: bool | None = None
    torch_version: str | None = None
    device_name: str | None = None
    device_capability: str | None = None
    torch_cuda: str | None = None
    device_status: str | None = None
    alignment_device: str | None = None
    runtime_probe_warning: str | None = None
    python_version: str | None = None
    profile: str | None = None
    requested_device: str | None = None
    fallback_reason: str | None = None
    rollback_available: bool = False


@dataclass(frozen=True, slots=True)
class AlignmentRuntimeBenchmark:
    ok: bool
    runtime_dir: Path
    python_path: Path
    message: str
    cuda_available: bool | None = None
    cuda_usable: bool | None = None
    torch_version: str | None = None
    device_name: str | None = None
    device_capability: str | None = None
    torch_cuda: str | None = None
    device_status: str | None = None
    alignment_device: str | None = None
    runtime_probe_warning: str | None = None
    python_version: str | None = None
    benchmark_device: str | None = None
    benchmark_seconds: float | None = None


@dataclass
class _SharedPreparation:
    operation: RuntimeOperation
    result: Future = field(default_factory=Future)
    waiters: int = 0
    message: str = ""

    def progress(self, message: str) -> None:
        self.operation.check()
        with _PREPARATIONS_LOCK:
            self.message = message[:1024]


_PREPARATIONS_LOCK = threading.Lock()
_PREPARATIONS: dict[str, _SharedPreparation] = {}


class AlignmentRuntimeManager:
    """Detect and prepare the shared local subtitle alignment runtime."""

    def __init__(self, runtime_dir: Path | None = None) -> None:
        self.runtime_dir = runtime_dir or self.default_runtime_dir()
        self._accelerator_retry_at = 0.0

    @staticmethod
    def default_runtime_dir() -> Path:
        configured = os.environ.get("SUPEIYIN_ALIGNMENT_RUNTIME_DIR")
        if configured:
            return Path(configured)
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "InkForgeSubtitleAligner" / "runtime"
        return Path.home() / ".inkforge_subtitle_aligner" / "runtime"

    def python_path(self) -> Path:
        if os.name == "nt":
            return self.runtime_dir / "python_env" / "Scripts" / "python.exe"
        return self.runtime_dir / "python_env" / "bin" / "python"

    def status(self) -> AlignmentRuntimeStatus:
        deferred = time.monotonic() < self._accelerator_retry_at
        status = self._probe_status(require_accelerator=not deferred)
        if deferred and status.ready:
            return replace(status, runtime_probe_warning='加速组件暂不可用，使用已有匹配环境；稍后自动重试准备')
        return status

    def _probe_status(self, *, require_accelerator: bool = True) -> AlignmentRuntimeStatus:
        python_path = self.python_path()
        if not python_path.exists():
            return AlignmentRuntimeStatus(
                False,
                self.runtime_dir,
                python_path,
                f"missing runtime python: {python_path}",
            )
        modules = ('stable_whisper', 'torch') + (
            ('faster_whisper', 'ctranslate2') if require_accelerator else ())
        check = (
            _RUNTIME_PROBE_SCRIPT
            + "import json, sys\n"
            "import importlib.util\n"
            f"missing=[name for name in {modules!r} "
            "if importlib.util.find_spec(name) is None]\n"
            "if missing:\n"
            "    raise SystemExit('missing packages: ' + ', '.join(missing))\n"
            "import torch\n"
            "payload=probe_runtime(torch)\n"
            "payload['message']=('runtime ok; alignment_device=' + "
            "str(payload.get('alignment_device')))\n"
            "payload['python_version']=sys.version.split()[0]\n"
            "print(json.dumps(payload, ensure_ascii=False))\n"
        )
        try:
            completed = partial(run_probe, launch_context=external_python_dll_context)(
                [str(python_path), "-c", check],
                env=external_python_environment(),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=45,
                check=False,
                **_hidden_subprocess_kwargs(),
            )
        except RuntimeOperationStopped:
            raise
        except subprocess.TimeoutExpired:
            return AlignmentRuntimeStatus(
                False,
                self.runtime_dir,
                python_path,
                "runtime check timed out",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return AlignmentRuntimeStatus(False, self.runtime_dir, python_path, str(exc))
        if completed.returncode == 0:
            raw_message = (completed.stdout or "").strip()
            payload: dict[str, object] = {}
            try:
                payload = json.loads(raw_message)
            except json.JSONDecodeError:
                payload = {}
            activation = self._activation_metadata()
            return AlignmentRuntimeStatus(
                True,
                self.runtime_dir,
                python_path,
                str(payload.get("message") or raw_message or "runtime ok"),
                cuda_available=(
                    bool(payload["cuda_available"])
                    if "cuda_available" in payload
                    else None
                ),
                cuda_usable=(
                    bool(payload["cuda_usable"]) if "cuda_usable" in payload else None
                ),
                torch_version=(
                    str(payload["torch_version"]) if payload.get("torch_version") else None
                ),
                device_name=(
                    str(payload["device_name"]) if payload.get("device_name") else None
                ),
                device_capability=(
                    str(payload["device_capability"])
                    if payload.get("device_capability")
                    else None
                ),
                torch_cuda=str(payload["torch_cuda"]) if payload.get("torch_cuda") else None,
                device_status=(
                    str(payload["device_status"]) if payload.get("device_status") else None
                ),
                alignment_device=(
                    str(payload["alignment_device"])
                    if payload.get("alignment_device")
                    else None
                ),
                runtime_probe_warning=(
                    str(payload["runtime_probe_warning"])
                    if payload.get("runtime_probe_warning")
                    else None
                ),
                python_version=(
                    str(payload["python_version"]) if payload.get("python_version") else None
                ),
                profile=(
                    str(activation["profile"]) if activation.get("profile") else None
                ),
                requested_device=(
                    str(activation["requested_device"])
                    if activation.get("requested_device")
                    else None
                ),
                fallback_reason=(
                    str(activation["fallback_reason"])
                    if activation.get("fallback_reason")
                    else None
                ),
                rollback_available=bool(activation.get("rollback_available")),
            )
        return AlignmentRuntimeStatus(
            False,
            self.runtime_dir,
            python_path,
            (completed.stderr or completed.stdout or "").strip()
            or f"runtime check failed: {completed.returncode}",
        )

    def _activation_metadata(self) -> dict[str, object]:
        marker_path = self.runtime_dir / "active-runtime.json"
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, TypeError):
            return {}
        if not isinstance(marker, dict):
            return {}
        from local_subtitle_aligner.runtime import _verified_runtime_backup
        previous = _verified_runtime_backup(self.runtime_dir, marker)
        return {
            "profile": marker.get("profile"),
            "requested_device": marker.get("requested_device"),
            "fallback_reason": marker.get("fallback_reason"),
            "rollback_available": previous is not None,
        }

    def prepare(
        self, progress: Callable[[str], None] | None = None, *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float = 30 * 60,
    ) -> AlignmentRuntimeStatus:
        """Share preparation by runtime root; callers own only their waiting lease."""
        if not 0 < timeout_seconds <= 30 * 60:
            raise ValueError("runtime preparation timeout must be in (0, 1800] seconds")
        caller = RuntimeOperation(time.monotonic() + timeout_seconds,
                                  cancel_event or threading.Event())
        key = os.path.normcase(str(self.runtime_dir.resolve()))
        while True:
            caller.check()
            with _PREPARATIONS_LOCK:
                shared = _PREPARATIONS.get(key)
                if shared is None:
                    if len(_PREPARATIONS) >= 8:
                        raise RuntimeError("too many independent runtime preparations")
                    shared = _SharedPreparation(RuntimeOperation(time.monotonic() + 30 * 60))
                    _PREPARATIONS[key] = shared
                    shared.waiters = 1
                    owner = threading.Thread(
                        target=self._prepare_owner, args=(key, shared), daemon=True,
                        name="subtitle-runtime-prepare",
                    )
                    try:
                        owner.start()
                    except BaseException:
                        del _PREPARATIONS[key]
                        raise
                    break
                if not shared.operation.cancelled.is_set():
                    shared.waiters += 1
                    break
            # A cancelled owner's cleanup must finish before a replacement starts.
            caller.cancelled.wait(0.05)
        last_message = ""
        try:
            while True:
                caller.check()
                with _PREPARATIONS_LOCK:
                    message = shared.message
                if progress and message and message != last_message:
                    progress(message)
                    last_message = message
                if shared.result.done():
                    return shared.result.result()
                caller.cancelled.wait(0.05)
        finally:
            with _PREPARATIONS_LOCK:
                shared.waiters -= 1
                if shared.waiters == 0:
                    if shared.result.done():
                        if _PREPARATIONS.get(key) is shared:
                            del _PREPARATIONS[key]
                    else:
                        shared.operation.cancelled.set()

    def _prepare_owner(self, key: str, shared: _SharedPreparation) -> None:
        try:
            from local_subtitle_aligner.runtime import _runtime_install_lock

            with runtime_operation(shared.operation):
                # Cover downloads and probes as well as installation across processes.
                with _runtime_install_lock(self.runtime_dir, lock_name="prepare.lock"):
                    result = self._prepare_owned(shared.progress)
                shared.operation.check()
            shared.result.set_result(result)
        except BaseException as exc:
            shared.result.set_exception(exc)
        finally:
            with _PREPARATIONS_LOCK:
                if shared.waiters == 0 and _PREPARATIONS.get(key) is shared:
                    del _PREPARATIONS[key]

    def _prepare_owned(self, progress: Callable[[str], None]) -> AlignmentRuntimeStatus:
        status = self.status()
        if status.ready:
            return status
        try:
            from local_subtitle_aligner.runtime import (
                ResourceManager,
                prepare_alignment_environment,
            )
        except ImportError as exc:
            raise RuntimeError(
                "local subtitle runtime is not installed and the resource manager is unavailable"
            ) from exc
        manager = ResourceManager(runtime_dir=self.runtime_dir)
        try:
            prepare_alignment_environment(
                manager,
                require_runtime_python=True,
                progress=progress,
            )
        except RuntimeOperationStopped:
            raise
        except (OSError, RuntimeError):
            # Staged installation preserves the active environment. A failed
            # optional upgrade must not disable previously working alignment.
            if not self._probe_status(require_accelerator=False).ready:
                raise
            self._accelerator_retry_at = time.monotonic() + 3600
            progress('加速组件准备失败，继续使用已有字幕匹配环境')
            return self.status()
        self._accelerator_retry_at = 0.0
        status = self.status()
        if not status.ready:
            raise RuntimeError(status.message)
        return status

    def repair(
        self,
        *,
        prefer_cuda: bool | None = None,
        model: str = "base",
        progress: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float = 30 * 60,
    ) -> AlignmentRuntimeStatus:
        """Install a staged runtime and preload its model for in-app repair."""

        from local_subtitle_aligner.runtime import _runtime_install_lock

        if not 0 < timeout_seconds <= 30 * 60:
            raise ValueError("runtime repair timeout must be in (0, 1800] seconds")
        operation = RuntimeOperation(time.monotonic() + timeout_seconds,
                                     cancel_event or threading.Event())
        with (
            runtime_operation(operation),
            _runtime_install_lock(self.runtime_dir, lock_name="prepare.lock"),
        ):
            result = self._repair_owned(prefer_cuda=prefer_cuda, model=model, progress=progress)
            operation.check()
            return result

    def _repair_owned(self, *, prefer_cuda, model, progress) -> AlignmentRuntimeStatus:

        try:
            from local_subtitle_aligner.runtime import ResourceManager
        except ImportError as exc:
            raise RuntimeError("subtitle resource manager is unavailable") from exc
        manager = ResourceManager(runtime_dir=self.runtime_dir)
        manager.install_alignment_runtime(
            progress=progress,
            prefer_cuda=prefer_cuda,
            allow_cpu_fallback=True,
        )
        manager.preload_alignment_model(model, progress=progress)
        status = self.status()
        if not status.ready:
            raise RuntimeError(status.message)
        return status

    def rollback(self) -> AlignmentRuntimeStatus:
        """Restore the last atomically activated runtime and verify it."""

        try:
            from local_subtitle_aligner.runtime import (
                ResourceManager,
                _runtime_install_lock,
            )
        except ImportError as exc:
            raise RuntimeError("subtitle resource manager is unavailable") from exc
        with _runtime_install_lock(self.runtime_dir, lock_name="prepare.lock"):
            manager = ResourceManager(runtime_dir=self.runtime_dir)
            manager.rollback_alignment_runtime()
            status = self.status()
            if not status.ready:
                raise RuntimeError(f"字幕运行环境回滚后仍不可用: {status.message}")
            return status

    def benchmark(self) -> AlignmentRuntimeBenchmark:
        python_path = self.python_path()
        if not python_path.exists():
            return AlignmentRuntimeBenchmark(
                False,
                self.runtime_dir,
                python_path,
                f"missing runtime python: {python_path}",
            )
        script = (
            _RUNTIME_PROBE_SCRIPT
            + "import json, sys, time\n"
            "try:\n"
            "    import torch\n"
            "    payload=probe_runtime(torch)\n"
            "    device='cuda:0' if payload.get('cuda_usable') else 'cpu'\n"
            "    size=768 if device.startswith('cuda') else 384\n"
            "    start=time.perf_counter()\n"
            "    a=torch.randn((size,size), device=device)\n"
            "    b=torch.randn((size,size), device=device)\n"
            "    if device.startswith('cuda'): torch.cuda.synchronize()\n"
            "    for _ in range(4):\n"
            "        c=a @ b\n"
            "    if device.startswith('cuda'): torch.cuda.synchronize()\n"
            "    elapsed=time.perf_counter()-start\n"
            "    payload.update({"
            "'ok':True,"
            "'message':'benchmark ok',"
            "'python_version':sys.version.split()[0],"
            "'benchmark_device':device,"
            "'benchmark_seconds':elapsed"
            "})\n"
            "    print(json.dumps(payload, ensure_ascii=False))\n"
            "except Exception as exc:\n"
            "    print(json.dumps({"
            "'ok':False,"
            "'message':type(exc).__name__+': '+str(exc),"
            "'python_version':sys.version.split()[0]"
            "}, ensure_ascii=False))\n"
            "    raise SystemExit(1)\n"
        )
        try:
            completed = partial(run_probe, launch_context=external_python_dll_context)(
                [str(python_path), "-c", script],
                env=external_python_environment(),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=45,
                check=False,
                **_hidden_subprocess_kwargs(),
            )
        except RuntimeOperationStopped:
            raise
        except subprocess.TimeoutExpired:
            return AlignmentRuntimeBenchmark(
                False,
                self.runtime_dir,
                python_path,
                "benchmark timed out",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return AlignmentRuntimeBenchmark(False, self.runtime_dir, python_path, str(exc))
        raw = (completed.stdout or completed.stderr or "").strip()
        payload: dict[str, object] = {}
        try:
            payload = json.loads(raw.splitlines()[-1] if raw else "{}")
        except json.JSONDecodeError:
            payload = {}
        return AlignmentRuntimeBenchmark(
            bool(payload.get("ok")) and completed.returncode == 0,
            self.runtime_dir,
            python_path,
            str(payload.get("message") or raw or f"benchmark failed: {completed.returncode}"),
            cuda_available=(
            bool(payload["cuda_available"]) if "cuda_available" in payload else None
            ),
            cuda_usable=(
                bool(payload["cuda_usable"]) if "cuda_usable" in payload else None
            ),
            torch_version=str(payload["torch_version"]) if payload.get("torch_version") else None,
            device_name=str(payload["device_name"]) if payload.get("device_name") else None,
            device_capability=(
                str(payload["device_capability"]) if payload.get("device_capability") else None
            ),
            torch_cuda=str(payload["torch_cuda"]) if payload.get("torch_cuda") else None,
            device_status=str(payload["device_status"]) if payload.get("device_status") else None,
            alignment_device=(
                str(payload["alignment_device"]) if payload.get("alignment_device") else None
            ),
            runtime_probe_warning=(
                str(payload["runtime_probe_warning"])
                if payload.get("runtime_probe_warning")
                else None
            ),
            python_version=(
                str(payload["python_version"]) if payload.get("python_version") else None
            ),
            benchmark_device=(
                str(payload["benchmark_device"]) if payload.get("benchmark_device") else None
            ),
            benchmark_seconds=(
                float(payload["benchmark_seconds"])
                if payload.get("benchmark_seconds") is not None
                else None
            ),
        )


def _hidden_subprocess_kwargs() -> dict[str, int]:
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


_RUNTIME_PROBE_SCRIPT = r"""
def probe_runtime(torch):
    cuda_available = False
    cuda_usable = False
    device_name = None
    device_capability = None
    warning = None
    arch_list = []
    torch_cuda = getattr(getattr(torch, 'version', None), 'cuda', None) or None
    try:
        cuda_available = bool(torch.cuda.is_available())
    except Exception as exc:
        warning = f"CUDA availability check failed: {type(exc).__name__}: {exc}"
        cuda_available = False
    if cuda_available:
        try:
            device_name = torch.cuda.get_device_name(0)
            capability = torch.cuda.get_device_capability(0)
            device_capability = f"{int(capability[0])}.{int(capability[1])}"
            arch_list = list(torch.cuda.get_arch_list() or [])
            if (int(capability[0]), int(capability[1])) >= (7, 5):
                left=torch.ones((16,16), device='cuda:0')
                right=torch.ones((16,16), device='cuda:0')
                probe_value=(left @ right).sum().item()
                torch.cuda.synchronize()
                if not probe_value:
                    raise RuntimeError('CUDA kernel returned an invalid probe value')
                cuda_usable = True
            else:
                warning = (
                    f"GPU compute capability {device_capability} is not supported by the "
                    f"modern CUDA runtime profile; subtitle alignment will use CPU."
                )
        except Exception as exc:
            warning = (
                f"CUDA probe failed: {type(exc).__name__}: {str(exc)[:240]}; "
                "subtitle alignment will use CPU."
            )
            cuda_usable = False
    return {
        'cuda_available': cuda_available,
        'cuda_usable': cuda_usable,
        'torch_version': getattr(torch, '__version__', None),
        'torch_cuda': torch_cuda,
        'device_name': device_name,
        'device_capability': device_capability,
        'supported_cuda_arches': arch_list[:20],
        'device_status': (
            'cuda'
            if cuda_usable
            else ('cuda_fallback_cpu' if cuda_available else 'cpu')
        ),
        'alignment_device': 'cuda' if cuda_usable else 'cpu',
        'runtime_probe_warning': warning,
    }
"""
