@echo off
setlocal
cd /d "%~dp0\..\.."

set "PY_EXE=.venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

if not "%~1"=="" (
    "%PY_EXE%" -m src.tracking.log_pruner %*
    goto :done
)

:menu
cls
echo ===============================================================================
echo                Automated Log Pruner & 10-Day Retention Service
echo ===============================================================================
echo.
echo Retention Policy: Keeps only the last 10 days of log files.
echo Archive Target:   D:\My-Projects\Stock_Archive\logs (or data\archive\logs)
echo.
echo Please select an option:
echo.
echo   [1] Dry Run Preview (Safe: scan and show files without changing anything)
echo   [2] Execute Archival (Compress files older than 10d into zip/gz, then clean)
echo   [3] Execute Deletion (Directly delete files older than 10d)
echo   [4] Start Continuous Service Daemon (Runs automatically every 24 hours)
echo   [5] Exit
echo.
set /p opt="Enter your choice [1-5] (default=1): "

if "%opt%"=="" set opt=1
if "%opt%"=="1" goto :dryrun
if "%opt%"=="2" goto :archive
if "%opt%"=="3" goto :delete
if "%opt%"=="4" goto :daemon
if "%opt%"=="5" goto :done

echo Invalid option selected.
pause
goto :menu

:dryrun
cls
echo Running safe Dry Run preview...
"%PY_EXE%" -m src.tracking.log_pruner
echo.
pause
goto :menu

:archive
cls
echo Running Log Archival (Compressing files > 10 days to archive)...
"%PY_EXE%" -m src.tracking.log_pruner --execute --action archive
echo.
pause
goto :menu

:delete
cls
echo Running Log Deletion (Deleting files > 10 days)...
"%PY_EXE%" -m src.tracking.log_pruner --execute --action delete
echo.
pause
goto :menu

:daemon
cls
echo Starting continuous Log Pruner service loop (every 24 hours)...
"%PY_EXE%" -m src.tracking.log_pruner --loop --interval-hours 24
pause
goto :menu

:done
exit /b 0

