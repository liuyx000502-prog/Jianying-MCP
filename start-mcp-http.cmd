@echo off
setlocal
cd /d "%~dp0"
set "PATH=%~dp0runtime;%PATH%"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "JY_TRANSPORT=%LOCAL_JIANYING_TRANSPORT%"
if "%JY_TRANSPORT%"=="" set "JY_TRANSPORT=streamable-http"
set "JY_HOST=%LOCAL_JIANYING_HOST%"
if "%JY_HOST%"=="" set "JY_HOST=127.0.0.1"
set "JY_PORT=%LOCAL_JIANYING_PORT%"
if "%JY_PORT%"=="" set "JY_PORT=8765"
"%~dp0runtime\python.exe" -E -s -B -X utf8 "%~dp0server.py" --transport "%JY_TRANSPORT%" --host "%JY_HOST%" --port "%JY_PORT%"
