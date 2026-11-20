@echo off
rem Stops the local dashboard when the window it was started in is gone.
rem Normally you just close that window; this is for when it has been lost.
title Stop Trade Sync local dashboard
set "FOUND="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:8081 .*LISTENING"') do (
    taskkill /PID %%p /F >nul 2>&1
    if not errorlevel 1 (
        echo   stopped the dashboard ^(pid %%p^)
        set "FOUND=1"
    )
)
if not defined FOUND echo   nothing was listening on 8081 -- it is already stopped.
rem A redirect-safe pause: `timeout` refuses to run when stdin is not a
rem console and prints an error instead of waiting.
ping -n 4 127.0.0.1 >nul
