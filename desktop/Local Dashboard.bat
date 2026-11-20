@echo off
rem ===================================================================
rem  THE CONTROL CENTRE, ON THIS PC, AGAINST A COPY OF THE LIVE DATABASE.
rem
rem  Double-click to start. CLOSE THIS WINDOW TO STOP IT.
rem
rem  Two things this file exists to get right, both of which bite silently:
rem
rem  PORT 8081, not 8080. Apache (XAMPP) already listens on 8080 on this
rem  machine, and uvicorn's refusal is a permissions error that reads like
rem  something else entirely.
rem
rem  THE KEY. local.env keeps a LOCAL dashboard key, separate from the VPS
rem  one on purpose -- a key that opens both is one mistake away from
rem  driving the wrong fleet. But Windows already has TRADESYNC_DASHBOARD_KEY in
rem  the user environment, set to the VPS key, and serve.py never overrides
rem  a real environment variable. So the local server would answer to the
rem  VPS key unless it is set here, from the file, before python starts.
rem ===================================================================
title Trade Sync local dashboard - close this window to stop
REM  ..  because this file lives in desktop/ and everything it
REM  runs -- .venv, serve.py, the package -- is in the repo root.
cd /d "%~dp0.."

set "KEY="
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"TRADESYNC_DASHBOARD_KEY=" local.env`) do set "KEY=%%b"
if not defined KEY (
    echo.
    echo   Could not find TRADESYNC_DASHBOARD_KEY in local.env
    echo.
    pause
    exit /b 1
)
set "TRADESYNC_DASHBOARD_KEY=%KEY%"

echo.
echo   http://127.0.0.1:8081
echo   database: tradesync\live\tradesync.db   ^(a copy -- the VPS is untouched^)
echo   key:      the TRADESYNC_DASHBOARD_KEY line in local.env
echo.
echo   Close this window to stop the dashboard.
echo.

start "" http://127.0.0.1:8081
python serve.py --port 8081

echo.
echo   The dashboard has stopped.
pause
