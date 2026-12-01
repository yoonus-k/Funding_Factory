@echo off
rem ===================================================================
rem  THE CONTROL CENTRE ON A BRAND NEW, EMPTY DATABASE.
rem
rem  This is the REHEARSAL box, not the local mirror of the live one.
rem  Double-click to start. CLOSE THIS WINDOW TO STOP IT.
rem
rem  Four things it does differently from "Local Dashboard.bat", and each
rem  one is here to stop a rehearsal touching something real:
rem
rem  1. A DATABASE OF ITS OWN -- storage\test\tradesync.db, created empty
rem     on first run. `Local Dashboard.bat` opens a COPY OF THE LIVE
rem     RECORD, and buying challenges or throwing the allocator switch in
rem     there would put rehearsal rows beside the real ones.
rem
rem  2. PORT 8082. 8080 is Apache (XAMPP) on this machine and 8081 is the
rem     local dashboard, so this one can run AT THE SAME TIME as both.
rem     uvicorn's refusal on a taken port is a permissions error that
rem     reads like something else entirely.
rem
rem  3. ITS OWN KEY, typed here and nowhere else. Windows already has
rem     TRADESYNC_DASHBOARD_KEY in the user environment set to the VPS key,
rem     and serve.py never overrides a real environment variable -- so
rem     without this line the rehearsal server would answer to the key
rem     that halts the live fleet.
rem
rem  4. --host 0.0.0.0 is OFF by default. Pass "lan" as an argument when
rem     the laptop needs to reach it:  "Test Dashboard (new DB).bat" lan
rem     That opens the port to your network, so do it on a network you
rem     control and close the window when you are done.
rem ===================================================================
title Trade Sync TEST dashboard (new DB) - close this window to stop
cd /d "%~dp0.."

set "TRADESYNC_DB=%CD%\storage\test\tradesync.db"
if not exist "%CD%\storage\test" mkdir "%CD%\storage\test"

rem  A key for the rehearsal and nothing else. Change it if you like; it
rem  guards a database with no money in it.
set "TRADESYNC_DASHBOARD_KEY=test-only-rehearsal-key"
set "TRADESYNC_MASTER_KEY=test-only-master-key"

set "BIND=127.0.0.1"
if /i "%~1"=="lan" set "BIND=0.0.0.0"

echo.
echo   ================================================================
echo    TEST DASHBOARD - a NEW, EMPTY database. Nothing here is live.
echo   ================================================================
echo.
echo    url       http://127.0.0.1:8082
echo    database  storage\test\tradesync.db
echo    key       test-only-rehearsal-key
echo.
if /i "%~1"=="lan" (
    echo    bound to 0.0.0.0 - reachable from the laptop on this network.
    echo    Find this PC's address with:  ipconfig ^| findstr /i "IPv4"
    echo    The laptop then uses  http://THAT-ADDRESS:8082
    echo.
    echo    Windows Firewall will block it until you allow the port once,
    echo    from an ADMIN PowerShell:
    echo.
    echo      New-NetFirewallRule -DisplayName "factory-test" ^
-Direction Inbound -LocalPort 8082 -Protocol TCP -Action Allow -Profile Private
    echo.
) else (
    echo    bound to 127.0.0.1 only. Run it as:
    echo       "Test Dashboard (new DB).bat" lan
    echo    to let the laptop reach it.
    echo.
)
echo    Delete storage\test\ to start over from nothing.
echo.
echo    Close this window to stop.
echo.

rem  Let the server create the schema before the browser asks for a page.
start "" http://127.0.0.1:8082
python serve.py --host %BIND% --port 8082

echo.
echo   The test dashboard has stopped.
pause
