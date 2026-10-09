@echo off
REM One-time: build the venv and install the agent. Run from the repo root.
cd /d "%~dp0\.."
py -3.11 -m venv .venv 2>nul || py -3 -m venv .venv
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\pip install MetaTrader5
.venv\Scripts\pip install -e .
echo.
echo Done. Now set the three secrets ONCE, in an ADMIN PowerShell:
echo.
echo   [Environment]::SetEnvironmentVariable('PH_MASTER_KEY','^<the VPS master key^>','Machine')
echo   [Environment]::SetEnvironmentVariable('PH_PROP_PASSWORD','^<INVESTOR password^>','Machine')
echo   [Environment]::SetEnvironmentVariable('PH_HEDGE_PASSWORD','^<exness password^>','Machine')
echo.
echo Then close and reopen your terminal so they are visible.
pause
