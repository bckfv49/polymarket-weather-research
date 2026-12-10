@echo off
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Show-Results.ps1" %*
if errorlevel 1 (
  echo Failed to refresh reports. Check the message above.
  pause
  exit /b 1
)
