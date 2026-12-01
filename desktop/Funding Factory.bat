@echo off
REM ===================================================================
REM  Funding Factory - double-click this, or the desktop shortcut.
REM
REM  It opens the setup window, which is where everything else happens:
REM  the preflight, the two agents' Start/Stop, the logs.
REM
REM  WHY NOT `python prop_hedge\setup_gui.py`: a file run directly gets no
REM  package, so its relative imports fail with "attempted relative import
REM  with no known parent package". The module form below is the correct
REM  one. (setup_gui.py now re-enters through the package if you do run it
REM  directly, so that trap is gone either way.)
REM ===================================================================
REM  ..  because this file lives in desktop/ and everything it
REM  runs -- .venv, serve.py, the package -- is in the repo root.
cd /d "%~dp0.."

REM  **A VENV THAT EXISTS IS NOT A VENV THAT WORKS**, and this line used
REM  to assume it was. The first run picked whatever `py -3` meant --
REM  which on a machine with a brand-new Python is a version MetaTrader5
REM  has no wheel for -- so the install failed, the folder was left
REM  behind, and every run after that skipped straight to `pythonw`.
REM  `pythonw` has NO CONSOLE, so the import error went nowhere: the
REM  window appeared for an instant and vanished, for ever, with nothing
REM  to read. Check the thing that actually matters instead.
if not exist ".venv\Scripts\python.exe" goto :build
.venv\Scripts\python.exe -c "import MetaTrader5, prop_hedge" >nul 2>&1
if errorlevel 1 goto :repair

REM pythonw, not python: the window is the program, and a console behind it
REM is a second taskbar entry that does nothing and can be closed by mistake,
REM taking the agents with it. `start ""` lets this script exit immediately.
start "" ".venv\Scripts\pythonw.exe" -m prop_hedge.setup_gui
exit /b 0

:repair
echo.
echo   The environment is there but incomplete - the window would open
echo   and vanish. Rebuilding it.
echo.
rmdir /s /q .venv 2>nul

:build
echo.
echo   First run - building the environment. This happens once.
echo.
REM  **A VERSION MetaTrader5 ACTUALLY SHIPS A WHEEL FOR.** `py -3` is the
REM  NEWEST Python installed, and MT5 lags new releases by months -- so
REM  installing the latest Python is exactly what breaks this. Try the
REM  known-good versions first, newest last.
set "PYEXE="
for %%V in (3.12 3.11 3.13) do (
    if not defined PYEXE py -%%V -c "import sys" >nul 2>&1 && set "PYEXE=py -%%V"
)
if not defined PYEXE set "PYEXE=py -3"
echo   using %PYEXE%
%PYEXE% -m venv .venv || goto :nopython
.venv\Scripts\python -m pip install --upgrade pip -q
.venv\Scripts\pip install -q -e ".[agent]"
if errorlevel 1 goto :failed
REM  Prove it, rather than trusting an exit code: a partial install can
REM  still report success, and the symptom of finding out later is a
REM  window that disappears with no message.
.venv\Scripts\python.exe -c "import MetaTrader5, prop_hedge" || goto :failed
echo   Done. Opening the window...
start "" ".venv\Scripts\pythonw.exe" -m prop_hedge.setup_gui
exit /b 0

:nopython
echo.
echo   Python 3.11 or newer was not found. Install it from python.org,
echo   tick "Add python.exe to PATH", then run this again.
echo.
pause
exit /b 1

:failed
echo.
echo   The install failed - the message above says why.
echo.
echo   The two usual causes:
echo     * no internet on the first run;
echo     * a Python too NEW for MetaTrader5, which lags new releases by
echo       months. Install Python 3.12 from python.org, tick "Add
echo       python.exe to PATH", then run this again - it prefers 3.12.
echo.
pause
exit /b 1
