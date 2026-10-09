"""Funding Factory — setup and control, as a window.

    python -m prop_hedge.setup_gui

The window itself now lives in `prop_hedge.gui`, which is four files instead of
one: tokens, widgets, the system layer, and the window. See
`docs/gui_refactor_plan.md` for why.

This module stays because two things point at it by name — `Funding Factory
Setup.bat` and the `prop-hedge-setup` console script — and because the names it
exported are a usable API for a one-off script that wants to probe a terminal
without opening a window.
"""

from __future__ import annotations

import sys

from .gui.app import App, main
from .gui.system import (AGENTS, DEFAULT_CONTROL, HEDGE_PORT, LOCAL_POLL_MS,
                         ONLINE_POLL_MS, PROP_PORT, REPO, Agent, api,
                         find_terminals, probe, stored_secret)

__all__ = ["App", "main", "Agent", "api", "probe", "find_terminals",
           "stored_secret", "REPO", "AGENTS", "DEFAULT_CONTROL",
           "HEDGE_PORT", "PROP_PORT", "LOCAL_POLL_MS", "ONLINE_POLL_MS"]


if __name__ == "__main__":
    sys.exit(main())
