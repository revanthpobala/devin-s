@echo off
setlocal
title Stop Stock Trading Operations Cockpit UI
cd /d "%~dp0..\.."

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

if not exist "data" mkdir "data"
echo stopped > "data\ui_stopped.flag"

echo Stopping Cockpit UI (port 8050) and managed background daemons...
"%PY%" -c "import sys; sys.path.insert(0,'.'); from src.ui.services.daemon_manager import stop_all_daemons; from src.tracking import backend_control as bc; stop_all_daemons(); bc.stop_process()" >nul 2>&1
"%PY%" scripts\kill_port_8050.py --port 8050
"%PY%" scripts\kill_port_8050.py --port 7777 >nul 2>&1

if /i not "%~1"=="--quiet" (
    echo [OK] Cockpit UI and child daemons stopped cleanly.
    timeout /t 2 /nobreak >nul
)
