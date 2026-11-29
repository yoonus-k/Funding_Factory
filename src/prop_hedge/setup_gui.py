"""Funding Factory — setup and control, as a window.

    python -m prop_hedge.setup_gui

The window itself now lives in `prop_hedge.gui`, which is four files instead of
one: tokens, widgets, the system layer, and the window. See
`docs/plans/factory/gui_refactor_plan.md` for why.

This module stays because two things point at it by name — `Funding
Factory.bat` and the `prop-hedge-setup` console script — and because the names it
exported are a usable API for a one-off script that wants to probe a terminal
without opening a window.
"""

from __future__ import annotations

import sys

# RUNNING THIS FILE DIRECTLY HAS TO WORK, because it is the obvious thing to
# try: `python prop_hedge\setup_gui.py` is what anyone types when they see a
# file called setup_gui. Python gives that script no package, so the relative
# imports below raise "attempted relative import with no known parent package"
# -- an error that names a cause nobody outside the language would guess from a
# window that simply did not open.
#
# Putting the repository root on the path and re-entering through the package
# costs four lines and removes the trap. `python -m prop_hedge.setup_gui` and
# the launcher still take the normal route.
if __package__ in (None, ""):
    import os
    import runpy
    from pathlib import Path as _Path

    _repo = _Path(__file__).resolve().parents[1]

    sys.path.insert(0, str(_repo))

    # And land in the project's OWN interpreter while we are at it. The one that
    # ran this file is whatever `python` means on the PATH, and that one has no
    # MetaTrader5 -- so the window would open and then fail every terminal probe
    # with an import error, which looks like a broken terminal rather than the
    # wrong interpreter. The .venv is where the dependencies live.
    #
    # PYTHONPATH, not the working directory. `-m prop_hedge.setup_gui` resolves
    # the package off sys.path, and a bare re-exec inherits the CWD instead --
    # so running the file from inside `prop_hedge\` re-entered an interpreter
    # that could not see the package at all. pythonw.exe has no console, so the
    # ModuleNotFoundError went nowhere: the command simply did nothing.
    #
    # The env marker, not a path comparison, is what makes the hop at most one.
    # Comparing sys.prefix to the venv directory is the common case and is kept
    # to avoid a pointless exec, but it is string equality against a Windows
    # path -- case, 8.3 names and symlinks all make it answerable both ways, and
    # the failure mode of getting it wrong is an infinite exec loop.
    _venv = _repo / ".venv" / "Scripts" / "pythonw.exe"
    if (_venv.exists() and not os.environ.get("PH_RELAUNCHED")
            and _Path(sys.prefix) != _repo / ".venv"):
        os.environ["PH_RELAUNCHED"] = "1"
        os.environ["PYTHONPATH"] = os.pathsep.join(
            [str(_repo)] + [p for p in [os.environ.get("PYTHONPATH")] if p])
        try:
            os.execv(str(_venv), [str(_venv), "-m", "prop_hedge.setup_gui"])
        except OSError:
            pass        # fall through and run in this interpreter instead

    sys.exit(runpy.run_module("prop_hedge.setup_gui", run_name="__main__")
             and 0)

from .gui.app import App, main
from .gui.system import (AGENTS, DEFAULT_CONTROL, HEDGE_PORT, LOCAL_POLL_MS,
                         ONLINE_POLL_MS, PROP_PORT, REPO, Agent, api,
                         find_terminals, probe, stored_secret)

__all__ = ["App", "main", "Agent", "api", "probe", "find_terminals",
           "stored_secret", "REPO", "AGENTS", "DEFAULT_CONTROL",
           "HEDGE_PORT", "PROP_PORT", "LOCAL_POLL_MS", "ONLINE_POLL_MS"]


if __name__ == "__main__":
    sys.exit(main())
