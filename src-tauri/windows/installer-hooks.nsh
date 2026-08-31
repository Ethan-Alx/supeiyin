!macro NSIS_HOOK_PREINSTALL
  DetailPrint "Stopping running SuPeiYin processes before installing..."
  nsExec::ExecToLog 'taskkill /F /IM supeiyin.exe /T'
  nsExec::ExecToLog 'taskkill /F /IM supeiyin-sidecar.exe /T'
  nsExec::ExecToLog 'taskkill /F /IM supeiyin-sidecar-x86_64-pc-windows-msvc.exe /T'
  Sleep 1200
!macroend

!macro NSIS_HOOK_POSTINSTALL
  DetailPrint "Checking Microsoft Visual C++ runtime..."
  nsExec::ExecToLog '"$INSTDIR\resources\redist\vc_redist.x64.exe" /install /quiet /norestart /log "$TEMP\supeiyin-vc-redist.log"'
  Pop $R7
  StrCmp $R7 "0" supeiyin_vcredist_done
  StrCmp $R7 "1638" supeiyin_vcredist_done
  StrCmp $R7 "3010" supeiyin_vcredist_reboot
  DetailPrint "Microsoft Visual C++ runtime setup did not finish automatically. The app can still be installed; retry from the resource page if subtitle runtime fails."
  Goto supeiyin_vcredist_done

supeiyin_vcredist_reboot:
  DetailPrint "Microsoft Visual C++ runtime was installed and Windows requested a restart."

supeiyin_vcredist_done:
  DetailPrint "Subtitle runtime downloads are managed inside SuPeiYin with progress, resume, CPU fallback, and rollback."
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  DetailPrint "Stopping running SuPeiYin processes before uninstalling..."
  nsExec::ExecToLog 'taskkill /F /IM supeiyin.exe /T'
  nsExec::ExecToLog 'taskkill /F /IM supeiyin-sidecar.exe /T'
  nsExec::ExecToLog 'taskkill /F /IM supeiyin-sidecar-x86_64-pc-windows-msvc.exe /T'
  Sleep 1200
!macroend
