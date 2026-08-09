"""The live fleet, drawn by the simulator's own chart code.

**The rotation calendar the control centre shows is not a second
implementation.** `LiveView` subclasses `RunView` subclasses `WWASimulator`, so
`get_calendar()` returns the same frames for a real fleet as for a simulated
one; `wwa.viz.calendar.rotation_calendar` turns those into the same Vega-Lite
spec Streamlit renders; this module serves that spec as JSON and the browser
hands it to vega-embed. Nothing about the ladder, the duty cycle or the cell
colours is expressed twice.

The alternative was drawing seats and cells in JavaScript from a bespoke
endpoint. It would have been less code today and a guaranteed divergence by the
second change -- this repository has already shipped one duplicated model and
spent a rebuild removing it.

**Why this is a separate module from `api.py`.** Building a `LiveView` reads the
whole database and materialises frames. That is fine at a few hundred signals
and ruinous at every request, so the spec is cached against a cheap `version()`
-- the pair (last signal seq, last execution id, open alert count) -- and only
rebuilt when one of those moves. `version()` is two `MAX()` lookups and a
`COUNT`, which is what the browser polls.
"""

from __future__ import annotations

import sqlite3
import threading

from .db import DB_PATH

# The spec is expensive; the version is not. One entry, because there is one
# fleet. Guarded by a lock: uvicorn serves requests from a thread pool and two
# concurrent misses would otherwise both build.
_LOCK = threading.Lock()
_CACHE: dict = {"version": None, "spec": None, "summary": None}


def version(conn: sqlite3.Connection) -> dict:
    """What the browser polls: has anything happened since it last drew?

    Three counters, chosen because between them they move on every event that
    changes the picture:

    - `signals` -- a new signal, so a new column on the calendar
    - `execution` / `closes` -- a fill, or an SL/TP hit, so a cell's outcome
    - `alerts` -- a safety condition raised or cleared, so the banner

    A floating position that has merely *moved* changes none of them, which is
    deliberate: an open trade's P&L is redrawn from `/dashboard/data` on the
    fast poll, and rebuilding a 20,000-cell chart because a price ticked would
    make the page unusable for the sake of a number that is already on it.
    """
    def scalar(query: str, default=0):
        try:
            row = conn.execute(query).fetchone()
        except sqlite3.OperationalError:
            return default          # the table is not there yet -- a fresh box
        return (row[0] if row and row[0] is not None else default)

    # COUNT, not MAX(seq). The first signal a fleet ever takes is seq 0, and
    # `MAX(seq)` over an empty table also reads 0 -- so the version did not move
    # when the very first trade arrived, and the page sat on an empty chart
    # through the one event most worth watching. A count is unambiguous and
    # monotonic; `seq` is still reported because it is the number the operator
    # reads, but it is not what the comparison rests on.
    return {
        "signals": scalar("SELECT COUNT(*) FROM signal"),
        "seq": scalar("SELECT MAX(seq) FROM signal", None),
        "execution": scalar("SELECT COUNT(*) FROM execution"),
        "closes": scalar("SELECT COUNT(*) FROM execution_close"),
        "alerts": scalar("SELECT COUNT(*) FROM alert WHERE cleared_at IS NULL"),
    }


def _json_safe(value):
    """Replace NaN and infinity with null, recursively.

    Pandas produces NaN for "no value" all over these frames -- an unoccupied
    seat has no R, a fleet with one account has no pairwise overlap -- and JSON
    has no spelling for it. Starlette's encoder does not either: it raises
    `ValueError: Out of range float values are not JSON compliant`, so a single
    empty seat took the whole endpoint down with a 500. Vega-Lite reads null as
    a missing value and skips the mark, which is exactly what NaN meant.
    """
    import math
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _build(path, width: int, row_height: int, pipeline_first: bool) -> dict:
    """Materialise the fleet and hand it to the simulator's chart function."""
    from wwa.store.live import LiveView
    from wwa.viz.calendar import readable_window, rotation_calendar

    fleet = LiveView.open(path)
    calendar = fleet.get_calendar()
    total = calendar["total_steps"]

    # The window follows the RUN, not the horizon: `drawn_to` is the last trade
    # with anything on it, including a seat reserved for a rung that has not
    # come up yet. Without it a fleet three signals old draws a mostly empty
    # chart and the ladder is a few pixels at the far left.
    cells = calendar["cells"]
    seating = calendar["seating"]
    drawn_to = 0
    if len(seating):
        drawn_to = max(drawn_to, int(seating["to_step"].max()))
    if len(cells):
        drawn_to = max(drawn_to, int(cells["step"].max()))

    cursor = max(total - 1, 0)
    window = readable_window(total, cursor, width=width, drawn_to=drawn_to)
    chart = rotation_calendar(calendar, cursor=cursor, window=window,
                              pipeline_first=pipeline_first, width=width,
                              row_height=row_height)

    diagnostics = fleet.get_diagnostics()
    funnel = fleet.get_funnel()
    return _json_safe({
        "spec": chart.to_dict(),
        "summary": {
            "steps": total,
            "window": list(window),
            "seats": calendar["seats"],
            "cells": int(len(cells)),
            "avg_lifetime_overlap": diagnostics.get("avg_lifetime_overlap"),
            "effective_accounts": diagnostics.get("effective_accounts"),
            "realized_r_per_trade": diagnostics.get("realized_r_per_trade"),
            "funnel": {k: v for k, v in funnel.items()
                       if isinstance(v, (int, float, bool))},
            "conserved": funnel.get("conserved", True),
            "source": fleet.meta.get("fetched_from", str(path or DB_PATH)),
        },
    })


def calendar_spec(conn: sqlite3.Connection, *, width: int = 1100,
                  row_height: int = 22, pipeline_first: bool = False,
                  path=None) -> dict:
    """The Vega-Lite spec for the live rotation calendar, cached by version.

    `conn` is used only to read the version -- the build opens its own
    connection through `LiveView`, because it needs the whole file and pandas
    reads it by path.
    """
    key = (tuple(sorted(version(conn).items())), width, row_height, pipeline_first)
    with _LOCK:
        if _CACHE["version"] == key and _CACHE["spec"] is not None:
            return {"cached": True, "spec": _CACHE["spec"], "summary": _CACHE["summary"]}

    built = _build(path or DB_PATH, width, row_height, pipeline_first)
    with _LOCK:
        _CACHE.update(version=key, spec=built["spec"], summary=built["summary"])
    return {"cached": False, **built}


def invalidate() -> None:
    """Drop the cached spec. Called after any control write that changes seats.

    Seating and promotion change the chart without necessarily moving `seq` --
    a seat reserved for a future rung is drawn before it trades -- so a write
    that touches `occupancy` has to say so rather than wait to be noticed.
    """
    with _LOCK:
        _CACHE.update(version=None, spec=None, summary=None)
