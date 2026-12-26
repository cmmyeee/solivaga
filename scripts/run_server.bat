@echo off
rem Solivaga backend launcher without browser popup (for supervised / background runs).
setlocal
cd /d "%~dp0.."
set "PY=%CD%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PYTHONPATH=%CD%;%CD%\.venv\Lib\site-packages"
echo [Solivaga] %DATE% %TIME% starting on http://127.0.0.1:9300
"%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port 9300
echo [Solivaga] %DATE% %TIME% exited with code %ERRORLEVEL%
