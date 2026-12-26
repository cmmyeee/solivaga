@echo off
rem Auto-restart wrapper for scripts\run_server.bat
setlocal
cd /d "%~dp0.."
:loop
call "%~dp0run_server.bat"
echo [Solivaga] backend exited (%ERRORLEVEL%), restarting in 3s...
timeout /t 3 /nobreak >nul
goto loop
