from __future__ import annotations

import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def replace_once(path: Path, pattern: str, replacement: str) -> None:
    content = path.read_text(encoding="utf-8")
    updated, count = re.subn(pattern, replacement, content, count=1, flags=re.MULTILINE)
    if count != 1:
        raise RuntimeError(f"version marker not found exactly once: {path}")
    path.write_text(updated, encoding="utf-8", newline="\n")


def main() -> None:
    version = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]
    for name in ("package.json", "package-lock.json", "src-tauri/tauri.conf.json"):
        path = ROOT / name
        data = json.loads(path.read_text(encoding="utf-8"))
        data["version"] = version
        if name == "package-lock.json":
            data["packages"][""]["version"] = version
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    replace_once(ROOT / "src-tauri/Cargo.toml", r'^version = "[^"]+"$', f'version = "{version}"')
    replace_once(
        ROOT / "src-tauri/Cargo.lock",
        r'(name = "supeiyin"\s+version = ")[^"]+("\s+dependencies =)',
        rf"\g<1>{version}\g<2>",
    )
    replace_once(ROOT / "sidecar/pyproject.toml", r'^version = "[^"]+"$', f'version = "{version}"')
    (ROOT / "sidecar/supeiyin/__init__.py").write_text(
        f'__version__ = "{version}"\n', encoding="utf-8"
    )


if __name__ == "__main__":
    main()
