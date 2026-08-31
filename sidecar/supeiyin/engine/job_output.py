from __future__ import annotations

import re
import zipfile
from pathlib import Path

from supeiyin.domain.models import OutputFormat
from supeiyin.media.atomic import atomic_replace


def output_extension(output_format: OutputFormat) -> str:
    return ".wav" if output_format == OutputFormat.WAV_24K_16BIT_MONO else ".mp3"


def safe_output_name(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return value[:120] or "supeiyin_audio"


def package_files(output_path: Path, files: list[Path]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = output_path.with_suffix(f"{output_path.suffix}.part")
    part_path.unlink(missing_ok=True)
    try:
        with zipfile.ZipFile(part_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file_path in files:
                archive.write(file_path, arcname=file_path.name)
        atomic_replace(part_path, output_path)
    except PermissionError:
        raise
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise
