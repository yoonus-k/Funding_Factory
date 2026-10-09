@echo off
REM Places the mirror on the personal Exness account.
REM Stays in shadow until BOTH hedge.yaml and the dashboard say execute.
cd /d "%~dp0\.."
.venv\Scripts\python -m prop_hedge --role hedge --config agents\hedge.yaml --log-level INFO
pause
