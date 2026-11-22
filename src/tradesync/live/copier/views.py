"""The live fleet, drawn by the simulator's own chart code.

**The rotation calendar the control centre shows is not a second
implementation.** `LiveView` subclasses `RunView` subclasses `Simulator`, so
`get_calendar()` returns the same frames for a real fleet as for a simulated
one; `tradesync.viz.calendar.rotation_calendar` turns those into the same Vega-Lite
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

from tradesync.live.db import DB_PATH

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
        # THE BADGE ON THE GUARDRAILS TAB. Alerts moved one click deeper when
        # Safety, News and Channel merged, which is only safe if an open
        # critical still pulls you there from wherever you are. This endpoint
        # is already polled on every tab every 4 seconds, and the count is one
        # more scalar over the same rows the line above counts -- a second
        # fetch for it would be a second fetch on every tick of every tab.
        "alerts_critical": scalar(
            "SELECT COUNT(*) FROM alert "
            "WHERE cleared_at IS NULL AND severity='critical'"),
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


def forecast_frame(conn: sqlite3.Connection):
    """The ghost column's data: one row per seated account, for the next signal.

    `router.forecast` is `route` without the INSERT -- the real verdicts, taken
    against the sequence number nothing has claimed yet. Everything here is a
    rename into the columns `tradesync.viz.calendar` draws.

    Returns `(frame, summary)`, or `(None, None)` when there is nothing to
    forecast. A fleet with no policy, no accounts or no seats is the normal
    state on day one and must not take the calendar down with it -- the chart
    is the thing the operator needs in order to FIX that, so it renders without
    a ghost rather than not at all.
    """
    import pandas as pd

    from tradesync.viz.palette import GHOST_BY_DESIGN

    from tradesync.live.copier import router

    try:
        data = router.forecast(conn)
    except Exception:                                   # noqa: BLE001
        return None, None

    rows = [v for v in data["verdicts"] if v.get("seat_index") is not None]
    if not rows:
        return None, None

    # `why` is supplied rather than left to the chart, so the cell's tooltip and
    # the caption above it use ONE wording. `tradesync/viz/` cannot import `tradesync/live/`
    # -- the dependency runs the other way and must keep doing so -- so the live
    # vocabulary has to travel as data, and this is the column it travels in.
    frame = pd.DataFrame([{
        "phase": v["phase"], "seat": int(v["seat_index"]), "step": data["seq"],
        "account_id": v["account_id"], "will_trade": v["decision"] == "copy",
        "reason": v["reason"], "why": router.reason_label(v["reason"]),
        "risk_pct": v.get("computed_risk_pct"),
    } for v in rows])

    # The by-design / fault split is decided HERE, once, and shipped as words.
    # The page needs it to colour its caption, the chart needs it to colour a
    # stroke, and a copy of the list in JavaScript would be a third place for a
    # new router verdict to be forgotten -- at which point a dead terminal
    # renders as an ordinary rest and the panel lies quietly.
    faults = [{"reason": reason, "count": count,
               "label": router.reason_label(reason)}
              for reason, count in sorted(data["reasons"].items(),
                                          key=lambda kv: (-kv[1], kv[0]))
              if reason != router.COPY_ON_DUTY and reason not in GHOST_BY_DESIGN]

    summary = {"seq": data["seq"], "copy": data["copy"], "skip": data["skip"],
               "seated": len(rows), "reasons": data["reasons"],
               "faults": faults, "halted": data["halted"]}
    return frame, summary


def _forecast_key(summary) -> tuple:
    """What has to change before the cached chart is wrong.

    The version counters cannot cover this. They move when a signal, an
    execution or an alert arrives; the ghost column moves when a TERMINAL GOES
    QUIET, which is the passage of time and nothing else. Cached against
    `version()` alone, the page would keep drawing "all five will copy" for as
    long as nothing traded -- and a fleet where nothing is trading is exactly
    when you are staring at this column asking why.

    So the verdicts themselves are part of the key. Computing them is one query
    over a handful of accounts, next to a rebuild that reads the whole database
    and materialises frames, so the cheap thing guards the expensive one.
    """
    if not summary:
        return ()
    return (summary["seq"], summary["copy"], summary["skip"],
            tuple(sorted(summary["reasons"].items())))


def _build(path, width: int, row_height: int, pipeline_first: bool,
           forecast=None, forecast_summary=None) -> dict:
    """Materialise the fleet and hand it to the simulator's chart function."""
    from tradesync.store.live import LiveView
    from tradesync.viz.calendar import readable_window, rotation_calendar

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
    # The ghost sits at `total`, one trade PAST the end of the run, and
    # `readable_window` deliberately cannot reach it: `drawn_to` may only narrow
    # the window, because the horizon is not data until it happens. That rule is
    # right for history and wrong for exactly one column, so the widening is
    # here rather than inside it. `rotation_calendar` widens its own domain the
    # same way; this half is what the page REPORTS, and a note reading "showing
    # trades 0-0" under a chart with a column at trade 1 is the kind of small
    # lie that makes an operator distrust the whole panel.
    if forecast is not None and not forecast.empty:
        window = (window[0], max(window[1], int(forecast["step"].iloc[0])))
    chart = rotation_calendar(calendar, cursor=cursor, window=window,
                              pipeline_first=pipeline_first, width=width,
                              row_height=row_height, forecast=forecast)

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
            "forecast": forecast_summary,
        },
    })


def calendar_spec(conn: sqlite3.Connection, *, width: int = 1100,
                  row_height: int = 22, pipeline_first: bool = False,
                  path=None) -> dict:
    """The Vega-Lite spec for the live rotation calendar, cached by version.

    `conn` is used only to read the version -- the build opens its own
    connection through `LiveView`, because it needs the whole file and pandas
    reads it by path. The forecast is the exception: it is a cheap query on
    THIS connection, and it is part of the cache key rather than of the build,
    because it changes without any of the version counters moving.
    """
    forecast, forecast_summary = forecast_frame(conn)
    key = (tuple(sorted(version(conn).items())), width, row_height, pipeline_first,
           _forecast_key(forecast_summary))
    with _LOCK:
        if _CACHE["version"] == key and _CACHE["spec"] is not None:
            return {"cached": True, "spec": _CACHE["spec"], "summary": _CACHE["summary"]}

    built = _build(path or DB_PATH, width, row_height, pipeline_first,
                   forecast=forecast, forecast_summary=forecast_summary)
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
