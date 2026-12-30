@echo off
setlocal
cd /d "%~dp0"
set "PATH=%~dp0runtime;%PATH%"
"%~dp0runtime\python.exe" -E -s -B -X utf8 check_isolated.py
exit /b %errorlevel%
