@echo off
setlocal enabledelayedexpansion
rem ===================================================================
rem  THE CONTROL CENTRE ON ITS OWN DATABASE, REACHABLE FROM THE NETWORK.
rem
rem  This is the REHEARSAL box, not the local mirror of the live one.
rem  Double-click to start. CLOSE THIS WINDOW TO STOP IT.
rem
rem  **IT KEEPS WHAT IS ALREADY THERE.** "new DB" names the database it
rem  uses -- one of its own, created empty on first run -- not something
rem  it does on every start. Nothing here deletes anything. To start
rem  over from nothing, delete storage\test\ yourself.
rem
rem  Four things it does differently from "Local Dashboard.bat", each one
rem  here to stop a rehearsal touching something real:
rem
rem  1. A DATABASE OF ITS OWN -- storage\test\tradesync.db.
rem     `Local Dashboard.bat` opens a COPY OF THE LIVE RECORD, and buying
rem     challenges or throwing the allocator switch in there would put
rem     rehearsal rows beside the real ones.
rem
rem  2. PORT 8082. 8080 is Apache (XAMPP) on this machine and 8081 is the
rem     local dashboard, so this one runs AT THE SAME TIME as both.
rem
rem  3. ITS OWN KEY, typed here and nowhere else. Windows already has
rem     TRADESYNC_DASHBOARD_KEY in the user environment set to the VPS key,
rem     and serve.py never overrides a real environment variable -- so
rem     without this line the rehearsal server would answer to the key
rem     that halts the live fleet.
rem
rem  4. **IT BINDS TO THE NETWORK BY DEFAULT**, prints the address the
rem     other machine should use, and opens the firewall port itself.
rem     It used to need `"Test Dashboard (new DB).bat" lan` typed at a
rem     prompt, an `ipconfig` to find the address and an elevated
rem     PowerShell for the firewall rule -- three commands standing
rem     between a double-click and a second machine reaching it, when
rem     reaching it from a second machine is the entire reason this
rem     file exists. Multi-hedge is rehearsed across two PCs.
rem
rem     The trade is real: the port is open to every machine on this
rem     network. It guards a database with no money in it, behind a key
rem     that is written in this file, and the window closes it. Run it
rem     on a network you control. Pass "local" to bind 127.0.0.1 only.
rem ===================================================================
title Trade Sync TEST dashboard - close this window to stop
cd /d "%~dp0.."

set "TRADESYNC_DB=%CD%\storage\test\tradesync.db"
if not exist "%CD%\storage\test" mkdir "%CD%\storage\test"

rem  A key for the rehearsal and nothing else. Change it if you like; it
rem  guards a database with no money in it.
set "TRADESYNC_DASHBOARD_KEY=test-only-rehearsal-key"
set "TRADESYNC_MASTER_KEY=test-only-master-key"

set "PORT=8082"
set "RULE=Trade Sync test dashboard %PORT%"

rem  Network by default; "local" is the opt-out.
set "BIND=0.0.0.0"
if /i "%~1"=="local" set "BIND=127.0.0.1"

rem -------------------------------------------------------------------
rem  **A PORT ALREADY IN USE IS THE WORST FAILURE THIS CAN HAVE**, because
rem  it does not look like one: the new server exits with errno 10048 and
rem  the OLD process -- running whatever code it started with -- keeps
rem  answering the browser. Every fix you deploy then appears not to
rem  work. That is not hypothetical: a two-hour-old server on this port
rem  returned 404 for a route that was deployed and working, and the
rem  hunt went to the VPS before it came back here.
rem -------------------------------------------------------------------
set "HELD="
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*:%PORT% .*LISTENING"') do set "HELD=%%p"
if defined HELD (
    echo.
    echo   PORT %PORT% IS ALREADY IN USE by process !HELD!.
    echo.
    echo   That process keeps serving the page, with whatever code it was
    echo   started with -- so a fix you just made will look like it did
    echo   not work. Stop it first.
    echo.
    choice /c YN /m "   Stop process !HELD! now"
    if errorlevel 2 (
        echo   Left alone. Nothing started.
        pause
        exit /b 1
    )
    taskkill /PID !HELD! /F >nul 2>&1
    echo   stopped !HELD!.
)

rem -------------------------------------------------------------------
rem  The firewall rule, once. Windows blocks the port silently otherwise
rem  and the other machine simply times out -- which reads as "the
rem  server is not running" rather than as "the packet never arrived".
rem  Adding it needs admin, so this is the one UAC prompt, and it only
rem  appears when the rule is actually missing.
rem -------------------------------------------------------------------
if /i not "%BIND%"=="127.0.0.1" (
    netsh advfirewall firewall show rule name="%RULE%" >nul 2>&1
    if errorlevel 1 (
        echo.
        echo   Opening port %PORT% in Windows Firewall ^(private networks^).
        echo   Approve the prompt. This happens once.
        powershell -NoProfile -Command "Start-Process -Verb RunAs -WindowStyle Hidden -Wait -FilePath netsh -ArgumentList 'advfirewall','firewall','add','rule','name=%RULE%','dir=in','action=allow','protocol=TCP','localport=%PORT%','profile=private'" >nul 2>&1
        netsh advfirewall firewall show rule name="%RULE%" >nul 2>&1
        if errorlevel 1 (
            echo   NOT ADDED - the other machine will not reach this until
            echo   it is. Re-run and approve, or add it by hand.
        ) else (
            echo   done.
        )
    )
)

rem -------------------------------------------------------------------
rem  The address the OTHER machine types. Printing 0.0.0.0 would be
rem  printing the bind, which is not an address anything can open.
rem  Picked by lowest interface metric, which is the one Windows itself
rem  routes over -- a machine with Wi-Fi, Ethernet and a VPN has several
rem  and only one of them is the one in use.
rem
rem  **THE PIPES ARE NOT ESCAPED AND THE LINE IS NOT BROKEN.** Inside the
rem  backticks of `for /f usebackq` the pipe already sits inside a quoted
rem  argument, so `^|` reaches PowerShell as a literal caret and
rem  Where-Object is handed `^` as a positional parameter. A `^` line
rem  continuation in the same place compounds it. Both were tried; this
rem  is the form that returns an address.
rem -------------------------------------------------------------------
set "LANIP="
if /i not "%BIND%"=="127.0.0.1" (
    for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | Sort-Object InterfaceMetric | Select-Object -First 1).IPAddress"`) do set "LANIP=%%i"
)

echo.
echo   ================================================================
echo    TEST DASHBOARD - its own database. Nothing here is live.
echo   ================================================================
echo.
echo    on this PC    http://127.0.0.1:%PORT%
if defined LANIP (
    echo    other machines http://!LANIP!:%PORT%
) else (
    if /i not "%BIND%"=="127.0.0.1" echo    other machines could not read this PC's address - run ipconfig
)
echo    key           test-only-rehearsal-key
echo    database      storage\test\tradesync.db
echo.
if /i "%BIND%"=="127.0.0.1" (
    echo    LOCAL ONLY - nothing else on the network can reach it.
    echo    Run it with no argument to open it to the network.
) else (
    echo    Open to this network while this window is up. Closing the
    echo    window closes it. The firewall rule stays; remove it with:
    echo      netsh advfirewall firewall delete rule name="%RULE%"
)
echo.
echo    Delete storage\test\ to start over from nothing.
echo    CLOSE THIS WINDOW TO STOP.
echo.

rem  Let the server create the schema before the browser asks for a page.
start "" http://127.0.0.1:%PORT%
python serve.py --host %BIND% --port %PORT%

echo.
echo   The test dashboard has stopped.
pause
