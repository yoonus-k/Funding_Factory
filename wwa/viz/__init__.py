"""Rendering. Two stacks, one palette.

`wwa.viz.calendar` is Vega-Lite (Altair); `wwa.viz.charts` is Plotly. The split
is deliberate -- see those module docstrings for why the calendar could not stay
on Plotly and what it costs (Streamlit will not accept a selection on a layered
Altair chart, so the calendar cannot be a click target).

The calendar *function* is not re-exported here: `rotation_calendar` lives in a
module of its own so importing this package does not drag Altair in behind
Plotly. Use `from wwa.viz.calendar import rotation_calendar`.

**`charts` is resolved lazily, and that is load-bearing now.** Importing a
submodule executes this file first, so an eager `from wwa.viz import charts`
here meant `import wwa.viz.calendar` pulled Plotly in behind Altair -- the exact
symmetry of the problem the paragraph above describes, in the other direction.
It went unnoticed while the only caller was a Streamlit page that wanted both.
It stopped being free when `wwa/live/` started serving the calendar spec from
the VPS: the server needs Altair and has no use for Plotly, and the whole reason
the chart is built server-side is to avoid a second implementation of it. Both
`from wwa.viz import charts` and `wwa.viz.charts` still work and still import
Plotly -- for the caller that asked, when it asks.

The engine must stay importable without either, so nothing in `wwa.engine` may
import this package.
"""

from wwa.viz import palette
from wwa.viz.palette import (
    ACTION_COLOR, ACTION_LABEL, AXIS, DIVERGING, GRID, INK, INK_MUTED, PHASE_LABEL,
    SEQUENTIAL, SERIES, STAGE, STATUS, STATUS_ICON, SURFACE,
)


def __getattr__(name: str):
    """PEP 562 lazy attribute: `wwa.viz.charts` imports Plotly on first touch.

    `import_module`, not `from wwa.viz import charts` -- the `from` form asks
    this package for the attribute, which lands back here, which asks again.
    """
    if name == "charts":
        import importlib
        globals()["charts"] = module = importlib.import_module("wwa.viz.charts")
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["charts", "palette",
           "ACTION_COLOR", "ACTION_LABEL", "AXIS", "DIVERGING", "GRID", "INK",
           "INK_MUTED", "PHASE_LABEL", "SEQUENTIAL", "SERIES", "STAGE", "STATUS",
           "STATUS_ICON", "SURFACE"]
