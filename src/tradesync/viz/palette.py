"""One palette, two rendering stacks.

Colour assignments here are not decorative. Each palette does one job:

  STAGE     ordinal blue ramp   -- pipeline progression (ordered, so a ramp, not a rainbow)
  STATUS    fixed status hues   -- account outcome; always paired with an icon/label
  SERIES    categorical slots   -- identity, assigned in fixed order, never cycled
  DIVERGING blue <-> red + grey -- correlation (has polarity, so it diverges around 0)

All were validated against the Streamlit dark surface (#0E1117) with the palette
validator; see docs/plans/simulator/visualization_plan.md for the recorded results. Re-run it
before changing any hex.

This module is imported by BOTH `tradesync.viz.charts` (Plotly) and
`tradesync.viz.calendar` (Vega-Lite), so the two stacks cannot drift.
"""

from __future__ import annotations

from tradesync.models.enums import Action, Marker, Phase, Status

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

# --- The two cells that end something --------------------------------------
# A payout lock and a blow-up are not just a win and a loss: one is money out of
# the machine, the other is an account dying. They are the events you scan the
# calendar FOR, so they get their own fill and their own legend entry rather
# than a glyph alone.
#
# **Same hue, deeper shade.** The fill still has to answer "did this trade win?"
# first -- see the calendar's marker rule -- so a lock stays green and a blow-up
# stays red, and only the shade moves. Measured against the #0E1117 surface:
# the lock fill is dE 29.8 from the win green and the bin fill dE 21.9 from the
# loss red, which is what makes them readable side by side, and dE 85 / dE 36
# from the off-duty orange, which is what stops a dead account reading as a
# resting one. Their contrast against the surface is lower than the palette's
# usual 3:1 floor (2.80:1 and 2.19:1) and that is the deliberate trade: these
# cells are never read against the background, only against the cells beside
# them, and "terminal" is the one thing a deeper shade says for free.
CELL_LOCKED = "locked"
CELL_BLOWN = "blown"

ACTION_COLOR[CELL_LOCKED] = "#076b07"
ACTION_COLOR[CELL_BLOWN] = "#8f2323"
ACTION_LABEL[CELL_LOCKED] = "Payout locked"
ACTION_LABEL[CELL_BLOWN] = "Account blown"
ACTION_EMPHASIS[CELL_LOCKED] = 1.0
ACTION_EMPHASIS[CELL_BLOWN] = 1.0

# One-off events drawn ON TOP of a cell, never instead of it.
#
# **Ink, not the status hue.** Lock was `STATUS["good"]` on a win cell and bin
# was `STATUS["critical"]` on a loss cell -- each glyph drawn in exactly the
# colour of the fill underneath it, so the two markers that matter most were
# invisible and only the promotion triangle ever showed. On the deeper lock and
# bin fills above, ink is what reads.
MARKER_COLOR = {
    Marker.LOCK: INK,
    Marker.BIN: INK,
    Marker.PROMOTE: STAGE["paid"],
}

# --- The ghost column: the NEXT trade, before it has happened ---------------
#
# **Grey, and grey on purpose.** Every other fill on this calendar is a hue that
# means something -- green won, red lost, orange rested, blue is waiting on a
# rung. The ghost column has no outcome to report: it says who WOULD take the
# next signal if it arrived now. Giving it any of those hues would put a fact
# and a prediction in the same visual vocabulary, and the one thing this column
# must never do is read as a trade that happened.
#
# So the split is by lightness rather than by hue, which is exactly what the
# column has to say -- on, or not on:
#
#   GHOST_ON    light  -- routed: this seat takes the next trade
#   GHOST_OFF   dark   -- resting: its duty cycle has it off
#   GHOST_FAULT amber stroke over the dark fill
#
# The third one is not decoration. Resting is the mechanism working; a stale
# terminal, an unbound node or an account near its fail line is the fleet being
# BROKEN, and both draw as "not trading". Rendering them identically would hide
# the difference between four-of-five by design and four-of-five because a VPS
# terminal died -- which is the single most expensive thing this page could get
# wrong. The fill stays dark so the column still reads on/off at a glance; the
# stroke is what you notice when you look twice.
# GHOST_ON is deliberately LIGHTER than any fill on the calendar, and that is
# what keeps it separable from `Action.SKIP` (#898781). Those two are the pair
# most at risk of being confused -- both grey, both "this seat is not showing
# you a trade" -- and they mean opposite things in time: a skip already
# happened, a ghost has not happened yet. Cool against the skip's warm grey, and
# lighter than it, so the difference survives a glance at a fleet whose history
# is mostly skips.
GHOST_ON = "#b3bdcb"
GHOST_OFF = "#39404d"
GHOST_STROKE = "#7f8899"
GHOST_FAULT = STATUS["warning"]

# Which skip reasons are the machine working as designed, and which are a fault.
# Anything not named here is treated as a fault: a verdict this map has not
# heard of is exactly the one worth a second look, and failing safe means
# drawing attention rather than swallowing it.
GHOST_BY_DESIGN = frozenset({"resting", "pending_ladder", "not_seated",
                             "account_closed", "fleet_risk_cap",
                             # A restricted release. Sitting one out is the guard
                             # working, not a terminal that has stopped
                             # answering, and drawing it amber would make the one
                             # thing you WANT to happen look like a failure.
                             "news_blackout"})
MARKER_GLYPH = dict(Marker.GLYPH)
MARKER_LABEL = dict(Marker.LABEL)
