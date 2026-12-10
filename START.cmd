@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto missing_python
if not "%~1"=="" goto command
".venv\Scripts\python.exe" -u -m weatherbot watch
goto finished
:command
".venv\Scripts\python.exe" -u -m weatherbot "%~1"
exit /b %errorlevel%
:missing_python
echo Python environment not found. See README.md for installation.
pause
exit /b 1
:finished
pause
endlocal
