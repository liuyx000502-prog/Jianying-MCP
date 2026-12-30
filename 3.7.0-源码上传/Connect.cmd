@echo off
setlocal
cd /d "%~dp0"
"%~dp0runtime\python.exe" -E -s -B -X utf8 "%~dp0connect.py" %*
exit /b %errorlevel%
