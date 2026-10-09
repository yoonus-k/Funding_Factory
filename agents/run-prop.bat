@echo off
REM Watches the FundedNext account. Read-only: it cannot place an order there.
cd /d "%~dp0\.."
.venv\Scripts\python -m prop_hedge --role prop --config agents\prop.yaml --log-level INFO
pause
