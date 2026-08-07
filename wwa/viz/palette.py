"""One palette, two rendering stacks.

Colour assignments here are not decorative. Each palette does one job:

  STAGE     ordinal blue ramp   -- pipeline progression (ordered, so a ramp, not a rainbow)
  STATUS    fixed status hues   -- account outcome; always paired with an icon/label
  SERIES    categorical slots   -- identity, assigned in fixed order, never cycled
  DIVERGING blue <-> red + grey -- correlation (has polarity, so it diverges around 0)

All were validated against the Streamlit dark surface (#0E1117) with the palette
validator; see docs/visualization_plan.md for the recorded results. Re-run it
before changing any hex.

This module is imported by BOTH `wwa.viz.charts` (Plotly) and
`wwa.viz.calendar` (Vega-Lite), so the two stacks cannot drift.
"""

from __future__ import annotations

from wwa.models.enums import Action, Marker, Phase, Status

# --- Surfaces & chrome ----------------------------------------------------
SURFACE = "#0E1117"
GRID = "#2c2c2a"
AXIS = "#383835"
INK = "#ffffff"
INK_MUTED = "#898781"

# --- Ordinal ramp: pipeline stages (light -> dark reads as progression) ---
STAGE = {
    Phase.EVAL1: "#184f95",
    Phase.EVAL2: "#2a78d6",
    Phase.FUNDED: "#5598e7",
    "paid": "#9ec5f4",
}

# --- Status palette (fixed, never themed; icon + label always accompany) ---
STATUS = {
    "good": "#0ca30c",
    "warning": "#fab219",
    "serious": "#ec835a",
    "critical": "#d03b3b",
}

# --- Categorical identity slots, in fixed order ---------------------------
SERIES = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181"]

# --- Sequential (magnitude) and diverging (polarity) scales ---------------
SEQUENTIAL = [[0.0, "#cde2fb"], [0.5, "#2a78d6"], [1.0, "#0d366b"]]
DIVERGING = [[0.0, "#2a78d6"], [0.5, "#383835"], [1.0, "#d03b3b"]]

STATUS_ICON = {
    Status.FUNDED: "●", Status.EVAL1: "●", Status.EVAL2: "●",
    Status.WAITING_P2: "◌", Status.WAITING_FUNDED: "◌",
    Status.FAILED: "✕", Status.COMPLETED: "◆",
}

PHASE_LABEL = dict(Phase.LABEL)

# What happened at one account-step. Status hues, so a grid cell reads without
# the legend. `pending` is the ladder: bought, paid for, not started yet.
ACTION_COLOR = {
    Action.WIN: STATUS["good"],
    Action.LOSS: STATUS["critical"],
    # Off duty is not a neutral state -- it is the mechanism the whole strategy
    # is named after, so it gets a hue you can find, not a grey.
    Action.REST: STATUS["serious"],
    Action.SKIP: INK_MUTED,
    # The two kinds of "seated but silent", deliberately distinguishable:
    # READY has passed and is standing by; PENDING is bought and not yet due.
    Action.READY: "#1f4657",
    Action.PENDING: "#5a6a86",
}
ACTION_LABEL = dict(Action.LABEL)

# How loud each state is allowed to be. Wins and losses are the data and stay at
# full strength; the standing states are context and recede. Without this a
# saturated fleet drew as a wall of "backup ready" with the trades lost inside
# it -- the chart said "the pipeline is full", which is true and useless.
ACTION_EMPHASIS = {
    Action.WIN: 1.0,
    Action.LOSS: 1.0,
    Action.REST: 0.62,
    Action.SKIP: 0.45,
    Action.READY: 0.30,
    # The reserved-seat run is the ladder's *waiting* half, and it recedes hard.
    # The ladder is legible from where the solid cells BEGIN -- a staircase of
    # left edges, as the field guide draws it. Drawn loud and full-height it did
    # the opposite: five accounts entering 25 trades apart became five bars all
    # starting at trade 0, and the staircase disappeared into them. It is a thin
    # dash now (see viz/calendar.py), so it says "reserved" without competing.
    Action.PENDING: 0.55,
}

# One-off events drawn ON TOP of a cell, never instead of it.
MARKER_COLOR = {
    Marker.LOCK: STATUS["good"],
    Marker.BIN: STATUS["critical"],
    Marker.PROMOTE: STAGE["paid"],
}
MARKER_GLYPH = dict(Marker.GLYPH)
MARKER_LABEL = dict(Marker.LABEL)
