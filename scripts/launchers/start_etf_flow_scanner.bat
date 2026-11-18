@echo off
title Big 4 ETF Macro Flow & GEX Scanner (SPY, QQQ, IWM, SMH)
cd /d "%~dp0..\.."

echo ======================================================================
echo STARTING DEDICATED BIG 4 ETF FLOW & GEX SCANNER
echo Universe: SPY (S&P), QQQ (Tech), IWM (Russell), SMH (Semis)
echo Scanning interval: 60 seconds (Flow: 60s, GEX: 180s)
echo ======================================================================
echo.

python -m src.data.etf_flow_engine --loop --interval 60

pause

