"""Rendering. Two stacks, one palette.

`tradesync.viz.calendar` is Vega-Lite (Altair); `tradesync.viz.charts` is Plotly. The split
is deliberate -- see those module docstrings for why the calendar could not stay
on Plotly and what it costs (Streamlit will not accept a selection on a layered
Altair chart, so the calendar cannot be a click target).

The calendar *function* is not re-exported here: `rotation_calendar` lives in a
module of its own so importing this package does not drag Altair in behind
Plotly. Use `from tradesync.viz.calendar import rotation_calendar`.

**`charts` is resolved lazily, and that is load-bearing now.** Importing a
submodule executes this file first, so an eager `from tradesync.viz import charts`
here meant `import tradesync.viz.calendar` pulled Plotly in behind Altair -- the exact
symmetry of the problem the paragraph above describes, in the other direction.
It went unnoticed while the only caller was a Streamlit page that wanted both.
It stopped being free when `tradesync/live/` started serving the calendar spec from
the VPS: the server needs Altair and has no use for Plotly, and the whole reason
the chart is built server-side is to avoid a second implementation of it. Both
`from tradesync.viz import charts` and `tradesync.viz.charts` still work and still import
Plotly -- for the caller that asked, when it asks.

The engine must stay importable without either, so nothing in `tradesync.engine` may
import this package.
"""

from tradesync.viz import palette
from tradesync.viz.palette import (
    ACTION_COLOR, ACTION_LABEL, AXIS, DIVERGING, GRID, INK, INK_MUTED, PHASE_LABEL,
    SEQUENTIAL, SERIES, STAGE, STATUS, STATUS_ICON, SURFACE,
)


def __getattr__(name: str):
    """PEP 562 lazy attribute: `tradesync.viz.charts` imports Plotly on first touch.

    `import_module`, not `from tradesync.viz import charts` -- the `from` form asks
    this package for the attribute, which lands back here, which asks again.
    """
    if name == "charts":
        import importlib
        globals()["charts"] = module = importlib.import_module("tradesync.viz.charts")
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["charts", "palette",
           "ACTION_COLOR", "ACTION_LABEL", "AXIS", "DIVERGING", "GRID", "INK",
           "INK_MUTED", "PHASE_LABEL", "SEQUENTIAL", "SERIES", "STAGE", "STATUS",
           "STATUS_ICON", "SURFACE"]
