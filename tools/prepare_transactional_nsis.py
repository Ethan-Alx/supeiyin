from __future__ import annotations

import argparse
import os
from pathlib import Path


class TransactionalNsisError(RuntimeError):
    pass


MARKER = "; SUPEIYIN_TRANSACTIONAL_UPDATE_V1"


def _replace_once(source: str, anchor: str, replacement: str, *, label: str) -> str:
    count = source.count(anchor)
    if count != 1:
        raise TransactionalNsisError(
            f"Tauri NSIS {label} anchor count is {count}, expected exactly 1"
        )
    return source.replace(anchor, replacement, 1)


def patch_nsis_template(source: str, guardian_path: Path) -> str:
    """Inject a fail-closed update snapshot around Tauri's old uninstall step."""
    if MARKER in source:
        return source
    guardian_path = guardian_path.resolve()
    if not guardian_path.is_file() or guardian_path.stat().st_size == 0:
        raise TransactionalNsisError(
            f"update recovery guardian is missing or empty: {guardian_path}"
        )
    guardian_nsis = str(guardian_path).replace("/", "\\")

    # PageLeaveReinstall is entered only when an existing installation was
    # detected.  Snapshot at this common seam so both Tauri's in-place updater
    # mode and its WiX/NSIS uninstall-first branches are protected exactly once.
    # Matching the complete function entry keeps this fail-closed if upstream
    # restructures the reinstall flow.
    reinstall_entry = (
        "Function PageLeaveReinstall\n"
        "  ${NSD_GetState} $R2 $R1\n"
    )
    source = _replace_once(
        source,
        reinstall_entry,
        reinstall_entry + "  Call SupeiyinCreateUpdateBackup\n",
        label="existing-installation entry",
    )

    functions = rf'''{MARKER}
Function SupeiyinCreateUpdateBackup
  ; The update-mode NSIS flow removes the old application before copying the
  ; replacement. Snapshot it first and leave an out-of-process guardian plus
  ; RunOnce recovery so installer failure, termination, or reboot is reversible.
  StrCpy $R0 "$LOCALAPPDATA\${{BUNDLEID}}\update-rollback"
  CreateDirectory "$R0"
  SetOutPath "$R0"
  File /a "/oname=guardian.exe" "{guardian_nsis}"

  IfFileExists "$R0\pending.marker" 0 supeiyin_no_pending_update
    ExecWait '"$R0\guardian.exe" --recover-now --sentinel "$R0\pending.marker" --backup "$R0\previous-install" --install "$INSTDIR" --relaunch "$INSTDIR\${{MAINBINARYNAME}}.exe"' $R7
    IfFileExists "$R0\pending.marker" 0 supeiyin_no_pending_update
      Abort "A previous SuPeiYin update could not be recovered. The existing installation was not changed."

  supeiyin_no_pending_update:
  RMDir /r "$R0\previous-install"
  CreateDirectory "$R0\previous-install"
  nsExec::ExecToStack '"$SYSDIR\robocopy.exe" "$INSTDIR" "$R0\previous-install" /E /COPY:DAT /DCOPY:DAT /R:2 /W:1 /XJ /NFL /NDL /NJH /NJS /NP'
  Pop $R7
  Pop $R6
  ${{If}} $R7 >= 8
    RMDir /r "$R0\previous-install"
    Abort "Unable to snapshot the existing SuPeiYin installation. The update was cancelled before uninstalling it."
  ${{EndIf}}

  ; Preserve the two current-user registration keys removed by the old
  ; uninstaller. Registry export failures are non-fatal because the files are
  ; sufficient to relaunch and the next successful install rewrites the keys.
  nsExec::ExecToLog '"$SYSDIR\reg.exe" export "HKCU\${{UNINSTKEY}}" "$R0\old-uninstall.reg" /y'
  Pop $R7
  nsExec::ExecToLog '"$SYSDIR\reg.exe" export "HKCU\${{MANUPRODUCTKEY}}" "$R0\old-product.reg" /y'
  Pop $R7

  FileOpen $R7 "$R0\pending.marker" w
  FileWrite $R7 "${{VERSION}}$\r$\n"
  FileClose $R7
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\RunOnce" "SuPeiYinUpdateRecovery" '"$R0\guardian.exe" --recover-now --sentinel "$R0\pending.marker" --backup "$R0\previous-install" --install "$INSTDIR" --relaunch "$INSTDIR\${{MAINBINARYNAME}}.exe"'
  System::Call 'kernel32::GetCurrentProcessId() i .r8'
  Exec '"$R0\guardian.exe" --sentinel "$R0\pending.marker" --backup "$R0\previous-install" --install "$INSTDIR" --relaunch "$INSTDIR\${{MAINBINARYNAME}}.exe" --installer-pid $R8'
FunctionEnd

Function SupeiyinCommitUpdateBackup
  StrCpy $R0 "$LOCALAPPDATA\${{BUNDLEID}}\update-rollback"
  Delete "$R0\pending.marker"
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\RunOnce" "SuPeiYinUpdateRecovery"
FunctionEnd

'''
    source = _replace_once(
        source,
        "Function .onInstSuccess\n",
        functions + "Function .onInstSuccess\n  Call SupeiyinCommitUpdateBackup\n",
        label="installation success",
    )
    return source


def patch_file(path: Path, guardian_path: Path, output: Path | None = None) -> Path:
    output = output or path
    patched = patch_nsis_template(path.read_text(encoding="utf-8-sig"), guardian_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".part")
    # makensis uses the BOM to distinguish Unicode input from the active
    # Windows code page.  Dropping it corrupts Chinese product strings before
    # compilation even though the Python text itself is valid UTF-8.
    temporary.write_text(patched, encoding="utf-8-sig", newline="\n")
    os.replace(temporary, output)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inject transactional rollback into a generated Tauri NSIS script."
    )
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--guardian", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        output = patch_file(args.input.resolve(), args.guardian.resolve(), args.output)
    except (OSError, UnicodeError, TransactionalNsisError) as exc:
        print(f"TRANSACTIONAL_NSIS_FAILED: {exc}")
        return 1
    print(f"TRANSACTIONAL_NSIS_READY path={output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
