from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .runtime import ResourceManager

PROFILE_TO_MODEL = {
    "fast": "tiny",
    "balanced": "base",
    "accurate": "small",
}


@dataclass(frozen=True)
class AlignmentJobConfig:
    audio_path: Path
    text_path: Path
    output_dir: Path
    output_basename: str
    language: str = "auto"
    model_profile: str = "balanced"
    max_len: int = 50
    offset_seconds: float = 0.0
    retries: int = 2


@dataclass(frozen=True)
class AlignmentJobResult:
    status: str
    srt_path: Path
    vtt_path: Path
    report_path: Path
    message: str


class JsonlProgressWriter:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, status: str, progress: int, message: str, **extra: Any) -> None:
        event = {
            "ts": time.time(),
            "status": status,
            "progress": progress,
            "message": message,
            **extra,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")


CommandRunner = Callable[[list[str]], int]


def default_srt_tool_path() -> Path:
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        return Path(bundle_root) / "tools" / "srt_tool.py"
    return Path(__file__).resolve().parents[1] / "tools" / "srt_tool.py"


def default_python_exe() -> Path:
    if getattr(sys, "frozen", False):
        return ResourceManager().runtime_python_path()
    return Path(sys.executable)


def output_paths(config: AlignmentJobConfig) -> tuple[Path, Path, Path]:
    safe_base = sanitize_basename(config.output_basename)
    srt = config.output_dir / f"{safe_base}.srt"
    return srt, srt.with_suffix(".vtt"), srt.with_suffix(".subtitle_report.json")


def sanitize_basename(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in value.strip())
    return cleaned.strip("._") or "subtitle"


def build_srt_tool_command(
    config: AlignmentJobConfig,
    *,
    python_exe: Path | str | None = None,
    srt_tool_path: Path | str | None = None,
) -> list[str]:
    python_bin = Path(python_exe) if python_exe else default_python_exe()
    tool = Path(srt_tool_path) if srt_tool_path else default_srt_tool_path()
    srt, _vtt, _report = output_paths(config)
    model = PROFILE_TO_MODEL.get(config.model_profile, PROFILE_TO_MODEL["balanced"])
    return [
        str(python_bin),
        str(tool),
        "align",
        "--audio",
        str(config.audio_path),
        "--text",
        str(config.text_path),
        "--out",
        str(srt),
        "--model",
        model,
        "--max-len",
        str(config.max_len),
        "--retries",
        str(config.retries),
        "--offset",
        str(config.offset_seconds),
        "--language",
        str(config.language or "auto"),
        "--no-vtt",
        "--no-report",
    ]


def run_alignment_job(
    config: AlignmentJobConfig,
    *,
    writer: JsonlProgressWriter,
    command_runner: CommandRunner | None = None,
    python_exe: Path | str | None = None,
    srt_tool_path: Path | str | None = None,
) -> AlignmentJobResult:
    srt, vtt, report = output_paths(config)
    runner = command_runner or _run_command

    writer.emit("running", 5, "检查输入文件", stage="validate")
    if not config.audio_path.exists():
        return _fail(writer, srt, vtt, report, f"音频文件不存在: {config.audio_path}")
    if not config.text_path.exists():
        return _fail(writer, srt, vtt, report, f"文稿文件不存在: {config.text_path}")

    config.output_dir.mkdir(parents=True, exist_ok=True)
    command = build_srt_tool_command(config, python_exe=python_exe, srt_tool_path=srt_tool_path)
    python_bin = Path(command[0])
    tool = Path(command[1])
    if not python_bin.exists():
        return _fail(writer, srt, vtt, report, f"缺少字幕运行环境 Python: {python_bin}")
    if not tool.exists():
        return _fail(writer, srt, vtt, report, f"缺少字幕工具脚本: {tool}")
    writer.emit("running", 20, "启动字幕对齐 worker", stage="worker", command=command)
    code = _run_command(command, writer=writer) if command_runner is None else runner(command)
    if code != 0:
        return _fail(
            writer, srt, vtt, report, f"字幕对齐失败，退出码: {code}；详细错误已写入 {writer.path}"
        )

    writer.emit("running", 90, "检查输出文件", stage="outputs")
    if not srt.exists():
        return _fail(writer, srt, vtt, report, f"未生成 SRT: {srt}")

    writer.emit(
        "completed",
        100,
        "字幕对齐完成",
        stage="done",
        srt=str(srt),
    )
    return AlignmentJobResult("completed", srt, vtt, report, "字幕对齐完成")


def _run_command(command: list[str], *, writer: JsonlProgressWriter | None = None) -> int:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    manager = ResourceManager()
    ffmpeg_dirs = [manager.runtime_dir / "bin", manager.runtime_dir.parent / "bin"]
    configured_ffmpeg = env.get("SUPEIYIN_FFMPEG_PATH", "")
    if configured_ffmpeg:
        ffmpeg_dirs.insert(0, Path(configured_ffmpeg).parent)
    existing_dirs = [str(path) for path in ffmpeg_dirs if path.exists()]
    if existing_dirs:
        env["PATH"] = os.pathsep.join(existing_dirs + [env.get("PATH", "")])
    process = subprocess.Popen(
        command,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **_hidden_subprocess_kwargs(),
    )
    assert process.stdout is not None
    for raw_line in process.stdout:
        line = raw_line.strip()
        if not line:
            continue
        if writer:
            writer.emit("running", 35, line[:900], stage="worker_output")
    return process.wait()


def _hidden_subprocess_kwargs() -> dict[str, int]:
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _fail(
    writer: JsonlProgressWriter,
    srt: Path,
    vtt: Path,
    report: Path,
    message: str,
) -> AlignmentJobResult:
    writer.emit("failed", 100, message, stage="failed")
    return AlignmentJobResult("failed", srt, vtt, report, message)
