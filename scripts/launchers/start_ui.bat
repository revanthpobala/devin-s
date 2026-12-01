@echo off
setlocal
title Stock Trading Operations Cockpit UI
cd /d "%~dp0..\.."
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

if exist "data\ui_stopped.flag" del /f /q "data\ui_stopped.flag" >nul 2>&1

echo Stopping any stale Cockpit UI / child daemons on port 8050...
call "%~dp0stop_ui.bat" --quiet
if errorlevel 1 (
    net session >nul 2>&1
    if errorlevel 1 (
        echo [INFO] Existing process requires Administrator privileges to stop. Elevating...
        powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
        exit /b 0
    )
    echo [ERROR] Could not free port 8050 even with Administrator privileges.
    pause
    exit /b 1
)
if exist "data\ui_stopped.flag" del /f /q "data\ui_stopped.flag" >nul 2>&1

:loop
echo [%DATE% %TIME%] Starting Trading Cockpit UI on port 8050...
"%PY%" run_ui.py --port 8050 --no-browser
if exist "data\ui_stopped.flag" (
    echo [%DATE% %TIME%] UI stopped cleanly via stop_ui.bat.
    exit /b 0
)
echo [%DATE% %TIME%] UI server exited unexpectedly (code %ERRORLEVEL%); restarting in 3s...
timeout /t 3 /nobreak >nul
goto loop
