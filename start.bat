@echo off
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PYTHONPATH=%~dp0;%~dp0.venv\Lib\site-packages"
echo [Solivaga] Starting backend on http://127.0.0.1:9300 ...
start "" http://127.0.0.1:9300
"%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port 9300
pause
