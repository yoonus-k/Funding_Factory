@echo off
rem Stops the TEST dashboard (port 8082) when its window has been lost.
rem Normally you just close that window; this is for when it is gone and
rem the port is still held -- which looks exactly like "my fix did not
rem work", because the old process goes on serving the old code.
title Stop Trade Sync TEST dashboard
set "FOUND="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:8082 .*LISTENING"') do (
    taskkill /PID %%p /F >nul 2>&1
    if not errorlevel 1 (
        echo   stopped the test dashboard ^(pid %%p^)
        set "FOUND=1"
    )
)
if not defined FOUND echo   nothing was listening on 8082 -- it is already stopped.
rem A redirect-safe pause: `timeout` refuses to run without a console.
ping -n 4 127.0.0.1 >nul
