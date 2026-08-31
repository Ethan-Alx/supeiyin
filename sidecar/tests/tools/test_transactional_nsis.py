from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MODULE_PATH = ROOT / "tools" / "prepare_transactional_nsis.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("prepare_transactional_nsis", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _template() -> str:
    return """Var OldMainBinaryName

Function PageLeaveReinstall
  ${NSD_GetState} $R2 $R1

  ${If} $UpdateMode = 1
    Goto reinst_done
  ${EndIf}

  reinst_uninstall:
    HideWindow
    ClearErrors
    ${If} $WixMode = 1
      ReadRegStr $R1 HKLM "$R6" "UninstallString"
      ExecWait '$R1' $0
    ${Else}
      StrCpy $R1 "$R1 _?=$4" ; append uninstall directory
      ExecWait '$R1' $0
    ${EndIf}
FunctionEnd

Section Install
  !ifmacrodef NSIS_HOOK_POSTINSTALL
    !insertmacro NSIS_HOOK_POSTINSTALL
  !endif
SectionEnd

Function .onInstSuccess
  DetailPrint "done"
FunctionEnd
"""


def test_transactional_patch_snapshots_before_old_uninstaller_and_commits_last(
    tmp_path: Path,
) -> None:
    module = _load_module()
    guardian = tmp_path / "supeiyin-update-guardian.exe"
    guardian.write_bytes(b"MZ guardian")

    patched = module.patch_nsis_template(_template(), guardian)

    snapshot = patched.index(
        "Function PageLeaveReinstall\n"
        "  ${NSD_GetState} $R2 $R1\n"
        "  Call SupeiyinCreateUpdateBackup"
    )
    uninstall_calls = [
        index
        for index in range(len(patched))
        if patched.startswith("ExecWait '$R1' $0", index)
    ]
    assert len(uninstall_calls) == 2
    assert patched.count("Call SupeiyinCreateUpdateBackup") == 1
    assert snapshot < patched.index("Goto reinst_done")
    assert all(snapshot < uninstall for uninstall in uninstall_calls)
    assert "SuPeiYinUpdateRecovery" in patched
    assert "--installer-pid" in patched
    assert '$"' not in patched
    assert "Function .onInstSuccess\n  Call SupeiyinCommitUpdateBackup" in patched
    assert "SUPEIYIN_TRANSACTIONAL_UPDATE_V1" in patched


def test_transactional_patch_is_idempotent(tmp_path: Path) -> None:
    module = _load_module()
    guardian = tmp_path / "guardian.exe"
    guardian.write_bytes(b"MZ guardian")

    once = module.patch_nsis_template(_template(), guardian)
    twice = module.patch_nsis_template(once, guardian)

    assert twice == once
    assert twice.count("SUPEIYIN_TRANSACTIONAL_UPDATE_V1") == 1


def test_transactional_patch_fails_closed_when_tauri_template_changes(
    tmp_path: Path,
) -> None:
    module = _load_module()
    guardian = tmp_path / "guardian.exe"
    guardian.write_bytes(b"MZ guardian")

    with pytest.raises(module.TransactionalNsisError, match="anchor"):
        module.patch_nsis_template("Section Install\nSectionEnd\n", guardian)


def test_transactional_patch_requires_a_real_guardian(tmp_path: Path) -> None:
    module = _load_module()

    with pytest.raises(module.TransactionalNsisError, match="guardian"):
        module.patch_nsis_template(_template(), tmp_path / "missing.exe")


def test_transactional_patch_file_preserves_a_utf8_bom_for_makensis(
    tmp_path: Path,
) -> None:
    module = _load_module()
    source = tmp_path / "installer.nsi"
    source.write_text(_template(), encoding="utf-8-sig")
    guardian = tmp_path / "guardian.exe"
    guardian.write_bytes(b"MZ guardian")

    module.patch_file(source, guardian)

    assert source.read_bytes().startswith(b"\xef\xbb\xbf")


def test_stable_release_rebuilds_and_resigns_transactional_nsis() -> None:
    script = (ROOT / "packaging" / "build_stable_release.ps1").read_text(
        encoding="utf-8"
    )

    assert "supeiyin-update-guardian" in script
    assert "prepare_transactional_nsis.py" in script
    assert "makensis.exe" in script
    assert "& $MakeNsis /WX" in script
    assert '$RebuiltInstaller = Join-Path' in script
    assert (
        "Copy-Item -LiteralPath $RebuiltInstaller -Destination $Installer.FullName -Force"
        in script
    )
    assert "signer sign" in script
    assert "Transactional NSIS rebuild failed" in script
    remove_index = script.index(
        "Remove-Item -LiteralPath $RebuiltInstaller -Force -ErrorAction SilentlyContinue"
    )
    makensis_index = script.index("& $MakeNsis /WX")
    assert remove_index < makensis_index


def test_current_generated_tauri_nsis_shape_is_supported(tmp_path: Path) -> None:
    module = _load_module()
    generated = ROOT / "src-tauri" / "target" / "release" / "nsis" / "x64" / "installer.nsi"
    if not generated.is_file():
        pytest.skip("run a Tauri NSIS build to validate its generated template")
    guardian = tmp_path / "guardian.exe"
    guardian.write_bytes(b"MZ guardian")

    patched = module.patch_nsis_template(
        generated.read_text(encoding="utf-8-sig"),
        guardian,
    )

    assert patched.count("Call SupeiyinCreateUpdateBackup") == 1
    assert patched.count("ExecWait '$R1' $0") >= 2
