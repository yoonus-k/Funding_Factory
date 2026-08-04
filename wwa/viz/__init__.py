"""Rendering. Two stacks, one palette.

`wwa.viz.tier_grid` is Vega-Lite (Altair); `wwa.viz.charts` is Plotly. The split
is deliberate -- see those module docstrings for why the grid could not stay on
Plotly and what it costs (Streamlit will not accept a selection on a layered
Altair chart, so the grid cannot be a click target).

The tier-grid *function* is not re-exported here: it shares a name with its
module, and binding it would shadow `wwa.viz.tier_grid` for anything importing
the module. Use `from wwa.viz.tier_grid import tier_grid`.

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
