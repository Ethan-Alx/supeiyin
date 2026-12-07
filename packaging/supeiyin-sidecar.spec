# -*- mode: python ; coding: utf-8 -*-

import shutil
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

block_cipher = None
app_root = Path(SPECPATH).parent
sidecar_root = app_root / "sidecar"
launcher = Path(SPECPATH) / "sidecar_launcher.py"
uv_path = shutil.which("uv")
runtime_wheelhouse = sidecar_root / "runtime-wheels"
runtime_wheel_patterns = (
    "openai_whisper-20250625-*.whl",
    "stable_ts-2.19.1-*.whl",
)
runtime_wheels = []
for pattern in runtime_wheel_patterns:
    matches = sorted(runtime_wheelhouse.glob(pattern))
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly one bundled runtime wheel for {pattern}, "
            f"found {len(matches)} in {runtime_wheelhouse}"
        )
    runtime_wheels.append(matches[0])
runtime_datas = [
    (
        str(sidecar_root / "supeiyin" / "alignment" / "worker.py"),
        "supeiyin/alignment",
    ),
    (
        str(sidecar_root / "local_subtitle_aligner" / "resources" / "resource_manifest.json"),
        "local_subtitle_aligner/resources",
    ),
    (
        str(sidecar_root / "local_subtitle_aligner" / "resources" / "runtime_pack_manifest.json"),
        "local_subtitle_aligner/resources",
    ),
    (
        str(sidecar_root / "local_subtitle_aligner" / "resources" / "runtime_manifest_keys.json"),
        "local_subtitle_aligner/resources",
    ),
    (
        str(sidecar_root / "requirements-local-subtitle-runtime.txt"),
        ".",
    ),
    (
        str(runtime_wheelhouse / "manifest.json"),
        "runtime-wheels",
    ),
]
runtime_pack_signature = (
    sidecar_root
    / "local_subtitle_aligner"
    / "resources"
    / "runtime_pack_manifest.json.sig"
)
if runtime_pack_signature.is_file():
    runtime_datas.append(
        (str(runtime_pack_signature), "local_subtitle_aligner/resources")
    )
runtime_datas.extend((str(wheel), "runtime-wheels") for wheel in runtime_wheels)
if uv_path:
    runtime_datas.append((uv_path, "tools"))
build_identity_path = Path(SPECPATH) / "build-identity.json"
if build_identity_path.is_file():
    runtime_datas.append((str(build_identity_path), "."))

a = Analysis(
    [str(launcher)],
    pathex=[str(sidecar_root)],
    binaries=[],
    datas=runtime_datas,
    hiddenimports=[
        "keyring.backends.Windows",
        "local_subtitle_aligner.runtime",
        "uvicorn.lifespan.on",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        *collect_submodules("supeiyin"),
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "IPython",
        "PIL",
        "PyQt5",
        "PySide6",
        "matplotlib",
        "notebook",
        "numpy",
        "pandas",
        "pytest",
        "tkinter",
        "torch",
        "whisper",
    ],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    exclude_binaries=False,
    name="supeiyin-sidecar",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
