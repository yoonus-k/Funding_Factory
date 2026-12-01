@echo off
rem ===================================================================
rem  ONE MORE PROP ACCOUNT ON THIS MACHINE.
rem
rem    "Prop Account.bat" 2      the second prop account
rem    "Prop Account.bat" 3      the third
rem
rem  Each slot gets its own window, its own config (agents\prop-N.yaml),
rem  its own settings, its own bus port and its own Start/Stop and log.
rem  One window per account is the design: they fail independently, so
rem  sharing a log pane between them makes the first question on any
rem  problem "which one is that about".
rem
rem  THE HEDGE ROLE IS NOT HERE. There is one hedge serving every lineage
rem  and it belongs to "Funding Factory.bat" (slot 1). A second window
rem  editing it would make the last save the one that decides whether it
rem  executes -- so slots 2+ have no hedge page at all.
rem
rem  Run "Funding Factory.bat" FIRST: it builds the environment, and it
rem  is where the hedge account and the control host are configured.
rem ===================================================================
cd /d "%~dp0.."

set "SLOT=%~1"
if not defined SLOT set "SLOT=2"

if not exist ".venv\Scripts\pythonw.exe" (
    echo.
    echo   The environment is not built yet.
    echo   Run "Funding Factory.bat" once first - it builds it and is
    echo   where the hedge account is set up.
    echo.
    pause
    exit /b 1
)

echo   Opening prop account %SLOT%...
start "" ".venv\Scripts\pythonw.exe" -m prop_hedge.setup_gui --slot %SLOT%
exit /b 0
