@echo off
setlocal
echo SuPeiYin subtitle runtime repair
echo Close SuPeiYin before continuing.
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0repair_subtitle_runtime.ps1" -AppDir "%~dp0." %*
set "exitCode=%ERRORLEVEL%"
echo.
echo Repair exit code: %exitCode%
if not "%exitCode%"=="0" pause
exit /b %exitCode%
