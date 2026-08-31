from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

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


class AlignmentRuntimeManager:
    """Detect and prepare the shared local subtitle alignment runtime."""

    def __init__(self, runtime_dir: Path | None = None) -> None:
        self.runtime_dir = runtime_dir or self.default_runtime_dir()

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
        python_path = self.python_path()
        if not python_path.exists():
            return AlignmentRuntimeStatus(
                False,
                self.runtime_dir,
                python_path,
                f"missing runtime python: {python_path}",
            )
        check = (
            _RUNTIME_PROBE_SCRIPT
            + "import json, sys\n"
            "import importlib.util\n"
            "missing=[name for name in ('stable_whisper','torch','docx') "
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
            with external_python_dll_context():
                completed = subprocess.run(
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
        previous = Path(str(marker.get("previous_runtime") or ""))
        return {
            "profile": marker.get("profile"),
            "requested_device": marker.get("requested_device"),
            "fallback_reason": marker.get("fallback_reason"),
            "rollback_available": previous.is_dir(),
        }

    def prepare(self, progress: Callable[[str], None] | None = None) -> AlignmentRuntimeStatus:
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
        prepare_alignment_environment(
            manager,
            require_runtime_python=True,
            progress=progress,
        )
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
    ) -> AlignmentRuntimeStatus:
        """Install a staged runtime and preload its model for in-app repair."""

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
            from local_subtitle_aligner.runtime import ResourceManager
        except ImportError as exc:
            raise RuntimeError("subtitle resource manager is unavailable") from exc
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
            with external_python_dll_context():
                completed = subprocess.run(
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
