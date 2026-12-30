@echo off
setlocal
cd /d "%~dp0"
set "PATH=%~dp0runtime;%PATH%"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
"%~dp0runtime\python.exe" -E -s -B -X utf8 "%~dp0server.py" --transport stdio
exit /b %errorlevel%
