@echo off
REM The setup window. Everything the runbook asked you to do by hand.
cd /d "%~dp0"
if exist .venv\Scripts\python.exe (
    .venv\Scripts\python -m prop_hedge.setup_gui
) else (
    echo First run: building the environment...
    py -3 -m venv .venv
    .venv\Scripts\python -m pip install --upgrade pip -q
    .venv\Scripts\pip install -q MetaTrader5
    .venv\Scripts\pip install -q -e .
    .venv\Scripts\python -m prop_hedge.setup_gui
)
