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

if not exist ".venv\Scripts\python.exe" goto :build

REM pythonw, not python: the window is the program, and a console behind it
REM is a second taskbar entry that does nothing and can be closed by mistake,
REM taking the agents with it. `start ""` lets this script exit immediately.
start "" ".venv\Scripts\pythonw.exe" -m prop_hedge.setup_gui
exit /b 0

:build
echo.
echo   First run - building the environment. This happens once.
echo.
py -3 -m venv .venv || goto :nopython
.venv\Scripts\python -m pip install --upgrade pip -q
.venv\Scripts\pip install -q -e ".[agent]"
if errorlevel 1 goto :failed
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
echo   The install failed - the message above says why. The usual cause is
echo   no internet connection on first run.
echo.
pause
exit /b 1
