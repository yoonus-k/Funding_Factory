@echo off
rem ===================================================================
rem  THE AGENTS, AGAINST THE TEST DASHBOARD, ON DEMO ACCOUNTS.
rem
rem  Real MT5 terminals, real connections, real orders -- on DEMO
rem  accounts, against a test database on port 8082. Nothing here can
rem  reach the live record or the VPS.
rem
rem  BEFORE YOU RUN THIS:
rem    1. "Test Dashboard (new DB).bat" is running.
rem    2. You bought at least one challenge on it, and you know the
rem       account id it gave you.
rem    3. agents\test\*.yaml are filled in -- terminal_path, login,
rem       server, watch_symbol, lineage_id. See agents\test\README.md.
rem    4. EACH AGENT HAS ITS OWN MT5 INSTALLATION, started by hand and
rem       logged into its demo account. Two agents sharing one terminal
rem       path log each other out: mt5.initialize(login=...) SWITCHES
rem       the terminal's account, it does not just authenticate.
rem    5. The passwords are in this window's environment, below.
rem
rem  It opens one window per agent. Close a window to stop that agent.
rem ===================================================================
title Trade Sync TEST agents - launcher
cd /d "%~dp0.."

rem  ---- the rehearsal key, and the demo passwords -------------------
rem  The agents read each from the env var their config NAMES. Nothing
rem  is written to a file. Fill these in, or set them with `setx` once.
set "PH_TEST_KEY=test-only-rehearsal-key"
if not defined PH_TEST_PROP_1_PASSWORD set "PH_TEST_PROP_1_PASSWORD="
if not defined PH_TEST_PROP_2_PASSWORD set "PH_TEST_PROP_2_PASSWORD="
if not defined PH_TEST_HEDGE_PASSWORD  set "PH_TEST_HEDGE_PASSWORD="

if not exist "storage\test\tradesync.db" (
    echo.
    echo   storage\test\tradesync.db does not exist yet.
    echo   Run "Test Dashboard (new DB).bat" first, and buy a challenge
    echo   on it -- an agent with no lineage to follow stands down and
    echo   says so, which looks like a failure and is not.
    echo.
    pause
    exit /b 1
)

if not defined PH_TEST_HEDGE_PASSWORD (
    echo.
    echo   No demo passwords in this environment.
    echo.
    echo   Set them in THIS window before running, or once with setx:
    echo       setx PH_TEST_PROP_1_PASSWORD "..."
    echo       setx PH_TEST_PROP_2_PASSWORD "..."
    echo       setx PH_TEST_HEDGE_PASSWORD  "..."
    echo.
    echo   A terminal you already logged in by hand may still work --
    echo   set attach_only: true in the config for that. Continuing.
    echo.
    pause
)

echo.
echo   Starting agents against http://127.0.0.1:8082
echo.
echo   Start ONE prop agent first and watch it find its lineage before
echo   adding the second. Two at once hides which one is misconfigured.
echo.

start "test-prop-1" cmd /k "set PH_TEST_KEY=%PH_TEST_KEY%&& set PH_TEST_PROP_1_PASSWORD=%PH_TEST_PROP_1_PASSWORD%&& python -m prop_hedge --config agents\test\prop-1.yaml --log-level INFO"
start "test-hedge"  cmd /k "set PH_TEST_KEY=%PH_TEST_KEY%&& set PH_TEST_HEDGE_PASSWORD=%PH_TEST_HEDGE_PASSWORD%&& python -m prop_hedge --config agents\test\hedge.yaml --log-level INFO"

echo   Two windows opened: test-prop-1 and test-hedge.
echo.
echo   Once BOTH are online on the Factory tab and a prop trade has
echo   paired correctly, start the second prop account with:
echo.
echo       "Test Agents.bat" second
echo.
if /i "%~1"=="second" (
    start "test-prop-2" cmd /k "set PH_TEST_KEY=%PH_TEST_KEY%&& set PH_TEST_PROP_2_PASSWORD=%PH_TEST_PROP_2_PASSWORD%&& python -m prop_hedge --config agents\test\prop-2.yaml --log-level INFO"
    echo   test-prop-2 started as well.
    echo.
)
pause
