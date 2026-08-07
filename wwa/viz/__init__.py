"""Rendering. Two stacks, one palette.

`wwa.viz.calendar` is Vega-Lite (Altair); `wwa.viz.charts` is Plotly. The split
is deliberate -- see those module docstrings for why the calendar could not stay
on Plotly and what it costs (Streamlit will not accept a selection on a layered
Altair chart, so the calendar cannot be a click target).

The calendar *function* is not re-exported here: `rotation_calendar` lives in a
module of its own so importing this package does not drag Altair in behind
Plotly. Use `from wwa.viz.calendar import rotation_calendar`.

Importing this pulls in Plotly and Altair. The engine must stay importable
without them, so nothing in `wwa.engine` may import this package.
"""

from wwa.viz import charts, palette
from wwa.viz.palette import (
    ACTION_COLOR, ACTION_LABEL, AXIS, DIVERGING, GRID, INK, INK_MUTED, PHASE_LABEL,
    SEQUENTIAL, SERIES, STAGE, STATUS, STATUS_ICON, SURFACE,
)

__all__ = ["charts", "palette",
           "ACTION_COLOR", "ACTION_LABEL", "AXIS", "DIVERGING", "GRID", "INK",
           "INK_MUTED", "PHASE_LABEL", "SEQUENTIAL", "SERIES", "STAGE", "STATUS",
           "STATUS_ICON", "SURFACE"]
