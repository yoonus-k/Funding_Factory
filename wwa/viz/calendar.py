"""The Rotation Calendar, built on Vega-Lite (Altair).

This is the field guide's own chart -- `ROTATION CALENDAR (5 ACCOUNTS x 10
WEEKS)`, p3 -- drawn at the granularity of a trade instead of a week.

    TIER 1 · ACTIVE
     S1   ■■□■■■□■  ■□■■■■□◆  ▪▪▪▪▪▪▪▪  ■■□■■■□■
     S2   ········  ■■□■■□■■  ■□■■■■■■  ■■□■□■■✕
     S3   ········  ········  ■□■■■□■■  ■■■□■■■■

Three things it is, each of which was wrong in the version before it:

**Rows are seats, not packed intervals.** The previous grid assigned rows by
greedy first-fit packing, so a row meant nothing, an account jumped rows between
renders, and there was no way to say what the guide's calendar says on every
line: the row is the seat, the account is whoever is sitting in it. A tier draws
exactly `seats_for(tier)` rows whether or not they are occupied.

**The staircase is the ladder.** Nothing is drawn before an account's first
cell. The cascade you see at the top-left of each band is the one-week entry
offset, and it is the *data*, not a decoration. An earlier version drew the
purchase-to-start wait as a long grey "rail" bar, which appears nowhere in the
guide, dominated the canvas, and was really an apology for the ladder not being
visible in the model at all.

**A cell is one trade.** Always the same size, so density reads the same at any
run length. Bars sized by duration fail at both ends: over 9 steps they stretch
into slabs, over 900 they collapse into hairlines. The cost of a fixed cell is
that the run has to fit -- see `readable_window`.

Markers (lock, bin, promotion) are drawn *over* a cell rather than recolouring
it: a lock only ever lands on a winning trade and a bin on a losing one, so
replacing the colour would destroy the win/loss reading, which is the one thing
that has to stay legible everywhere.

Palette comes from `wwa.viz.palette`, shared with the Plotly charts.
"""

from __future__ import annotations

import altair as alt
import pandas as pd

from wwa.models.enums import Action, Phase
from wwa.viz.palette import (
    ACTION_COLOR, ACTION_EMPHASIS, ACTION_LABEL, AXIS, GRID, INK, INK_MUTED,
    MARKER_COLOR, MARKER_GLYPH, MARKER_LABEL, PHASE_LABEL, STATUS, SURFACE,
)

# Tier 1 first, as the guide lists them: the funded fleet is the money, so it is
# what the eye should land on. Accounts then rise up the page as they progress.
BAND_ORDER = (Phase.FUNDED, Phase.EVAL2, Phase.EVAL1)
BAND_TITLE = {
    Phase.FUNDED: "TIER 1 · ACTIVE",
    Phase.EVAL2: "TIER 2 · BACKUP",
    Phase.EVAL1: "TIER 3 · PIPELINE",
}
BAND_FILL = {Phase.FUNDED: "#151a23", Phase.EVAL2: SURFACE, Phase.EVAL1: "#151a23"}

ROW_H = 20            # pixels per seat row
BAND_PAD = 0.8        # blank rows between tier bands
CELL_INSET = 0.14     # vertical gap above and below a cell, in row units
CELL_GAP = 0.06       # horizontal gap between adjacent cells, in step units
SEAT_ROW_FILL = "#0b0e14"

# A cell needs a few pixels to read as a cell. Past this many steps the chart
# scrolls rather than squashing -- the grain is one trade by design.
MIN_CELL_PX = 4.0

LEGEND_ORDER = [Action.WIN, Action.LOSS, Action.REST, Action.SKIP,
                Action.READY, Action.PENDING]
LEGEND_EXPR = ("{" + ",".join(f"'{key}':'{ACTION_LABEL[key]}'" for key in LEGEND_ORDER)
               + "}[datum.label]")


def readable_window(total_steps: int, cursor: int | None = None,
                    width: int = 1100) -> tuple[int, int]:
    """The widest step range that still draws cells you can see.

    Centred on the cursor where there is one, so stepping through a long run
    keeps the live edge in view instead of pinning to the start.
    """
    span = max(int(width / MIN_CELL_PX), 20)
    if total_steps <= span:
        return 0, max(int(total_steps) - 1, 0)
    if cursor is None:
        return 0, span - 1
    lo = max(0, int(cursor) - span // 2)
    lo = min(lo, int(total_steps) - span)
    return lo, lo + span - 1


def _geometry(seats: dict, order: tuple) -> tuple[dict, dict, float]:
    """Map (tier, seat) -> global row, and give each band its vertical extent.

    Every seat gets a row whether or not anyone has ever sat in it: an empty
    row is information (that tier has spare capacity), and a band that changes
    height as the run proceeds makes the whole chart jump.
    """
    row_of, extent = {}, {}
    cursor = 0.0
    for tier in order:
        count = max(int(seats.get(tier, 0)), 1)
        for seat in range(count):
            row_of[(tier, seat)] = cursor + seat
        extent[tier] = (cursor, cursor + count)
        cursor += count + BAND_PAD
    return row_of, extent, cursor - BAND_PAD


def _week_ticks(lo: int, hi: int, per_week: int, target: int = 12) -> list[int]:
    """Tick every week, thinned to roughly `target` labels on wide windows."""
    per_week = max(int(per_week), 1)
    first = (int(lo) // per_week) * per_week
    weeks = list(range(first, int(hi) + 1, per_week))
    stride = max(1, round(len(weeks) / target)) if weeks else 1
    return [week for index, week in enumerate(weeks) if index % stride == 0]


def _tier_axis(extent: dict, order: tuple) -> alt.Axis:
    """Name each band at its centre. Seats are labelled separately, inside."""
    values, cases = [], []
    for tier in order:
        top, bottom = extent[tier]
        centre = (top + bottom) / 2
        values.append(centre)
        cases.append(f"datum.value === {centre} ? '{BAND_TITLE[tier]}' : ")
    return alt.Axis(values=values, labelExpr="".join(cases) + "''",
                    title=None, domain=False, ticks=False, grid=False,
                    labelColor=INK, labelFontSize=10, labelFontWeight="bold",
                    labelPadding=10, labelAlign="right")


def rotation_calendar(calendar: dict, cursor: int | None = None,
                      window: tuple[int, int] | None = None,
                      pipeline_first: bool = False,
                      width: int = 1100) -> alt.LayerChart | alt.Chart:
    """One row per seat, one column per trade, three tier bands."""
    cells = calendar.get("cells")
    seating = calendar.get("seating")
    seats = calendar.get("seats", {})
    per_week = max(int(calendar.get("steps_per_week") or 1), 1)
    order = tuple(reversed(BAND_ORDER)) if pipeline_first else BAND_ORDER

    row_of, extent, total_rows = _geometry(seats, order)
    lo, hi = window if window else calendar.get("window", (0, max(calendar.get("total_steps", 1) - 1, 0)))
    lo, hi = int(lo), int(hi)

    has_cells = cells is not None and not cells.empty
    if has_cells:
        cells = cells[(cells["step"] >= lo) & (cells["step"] <= hi)].copy()
        has_cells = not cells.empty

    # A left gutter for the seat labels. It runs the domain into negative step
    # numbers, which are a layout artefact and must never reach the axis --
    # hence explicit tick values below.
    gutter = max((hi - lo + 1) * 0.035, 2.0)
    x_scale = alt.Scale(domain=[lo - 0.5 - gutter, hi + 0.5], nice=False)
    y_scale = alt.Scale(domain=[total_rows, 0], nice=False)
    height = int(total_rows * ROW_H + 26)

    # Vega-Lite resolves layered axes as "shared" and merges them, so a later
    # layer carrying axis=None wins and every axis disappears. Exactly one layer
    # declares them; the rest omit `axis` entirely.
    axis_x = alt.X("x0:Q", scale=x_scale, axis=alt.Axis(
        title="Trading week  →", grid=True, gridColor=GRID, gridOpacity=0.5,
        gridDash=[2, 2], domainColor=AXIS, tickColor=AXIS,
        labelColor=INK_MUTED, titleColor=INK_MUTED, labelFontSize=10, titleFontSize=11,
        values=_week_ticks(lo, hi, per_week),
        labelExpr=f"'W' + (round(datum.value / {per_week}) + 1)"))
    axis_y = alt.Y("y0:Q", scale=y_scale, axis=_tier_axis(extent, order))
    plain_x = alt.X("x0:Q", scale=x_scale)
    plain_y = alt.Y("y0:Q", scale=y_scale)

    layers = []

    # 1. Tier bands. This layer carries the axes. ------------------------
    layers.append(
        alt.Chart(pd.DataFrame([
            {"y0": extent[tier][0], "y1": extent[tier][1],
             "x0": lo - 0.5 - gutter, "x1": hi + 0.5, "fill": BAND_FILL[tier]}
            for tier in order
        ])).mark_rect().encode(
            x=axis_x, x2="x1:Q", y=axis_y, y2="y1:Q",
            color=alt.Color("fill:N", scale=None, legend=None),
        )
    )

    # 2. Seat rows: every seat, occupied or not. --------------------------
    seat_rows = pd.DataFrame([
        {"tier": tier, "seat": seat, "row": row_of[(tier, seat)],
         "y0": row_of[(tier, seat)] + CELL_INSET,
         "y1": row_of[(tier, seat)] + 1 - CELL_INSET,
         "x0": lo - 0.5, "x1": hi + 0.5,
         "label": f"S{seat + 1}", "tier_label": BAND_TITLE[tier]}
        for tier in order for seat in range(max(int(seats.get(tier, 0)), 1))
    ])
    layers.append(
        alt.Chart(seat_rows).mark_rect(fill=SEAT_ROW_FILL, fillOpacity=0.55).encode(
            x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
            tooltip=[alt.Tooltip("tier_label:N", title="Tier"),
                     alt.Tooltip("label:N", title="Seat")],
        )
    )

    # 3. Cursor wash, under the content so cells keep their true colour. ---
    cursor_frame = None
    if cursor is not None and lo <= cursor <= hi:
        cursor_frame = pd.DataFrame([{"x0": cursor - 0.5, "x1": cursor + 0.5,
                                      "y0": 0.0, "y1": total_rows, "step": cursor,
                                      "week": cursor // per_week + 1}])
        layers.append(
            alt.Chart(cursor_frame).mark_rect(fill=STATUS["good"], fillOpacity=0.07).encode(
                x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q")
        )

    # 4. The cells. -------------------------------------------------------
    if has_cells:
        cells["row"] = [row_of[(tier, seat)] for tier, seat in zip(cells["tier"], cells["seat"])]
        cells["x0"] = cells["step"] - 0.5 + CELL_GAP
        cells["x1"] = cells["step"] + 0.5 - CELL_GAP
        cells["y0"] = cells["row"] + CELL_INSET
        cells["y1"] = cells["row"] + 1 - CELL_INSET
        cells["account"] = "A" + cells["account_id"].astype(str)
        cells["tier_label"] = cells["tier"].map(PHASE_LABEL)
        cells["outcome"] = cells["action"].map(ACTION_LABEL)
        cells["week"] = cells["step"] // per_week + 1
        cells["emphasis"] = cells["action"].map(ACTION_EMPHASIS).fillna(1.0)

        present = [key for key in LEGEND_ORDER if key in set(cells["action"])]
        layers.append(
            alt.Chart(cells).mark_rect().encode(
                x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
                fillOpacity=alt.FillOpacity("emphasis:Q", scale=None, legend=None),
                color=alt.Color("action:N", scale=alt.Scale(
                    domain=present, range=[ACTION_COLOR[key] for key in present]),
                    legend=alt.Legend(title=None, orient="top", direction="horizontal",
                                      labelColor=INK, symbolType="square",
                                      labelExpr=LEGEND_EXPR)),
                tooltip=[
                    alt.Tooltip("account:N", title="Account"),
                    alt.Tooltip("tier_label:N", title="Tier"),
                    alt.Tooltip("seat:Q", title="Seat"),
                    alt.Tooltip("week:Q", title="Week"),
                    alt.Tooltip("step:Q", title="Step"),
                    alt.Tooltip("outcome:N", title="Outcome"),
                    alt.Tooltip("rr:Q", title="R", format=".2f"),
                    alt.Tooltip("pnl:Q", title="P&L", format="+$,.0f"),
                    alt.Tooltip("balance:Q", title="Balance", format="$,.0f"),
                    alt.Tooltip("pct_of_target:Q", title="% of tier target", format=".0f"),
                    alt.Tooltip("regime:N", title="Regime"),
                ],
            )
        )

        # 5. Markers, over the cell rather than instead of it. ------------
        marks = cells[cells["marker"].notna()].copy()
        if not marks.empty:
            marks["glyph"] = marks["marker"].map(MARKER_GLYPH)
            marks["mark_colour"] = marks["marker"].map(MARKER_COLOR)
            marks["mark_label"] = marks["marker"].map(MARKER_LABEL)
            marks["mx"] = marks["step"]
            marks["my"] = marks["row"] + 0.5
            layers.append(
                alt.Chart(marks).mark_text(
                    baseline="middle", align="center", fontSize=9, fontWeight="bold",
                ).encode(
                    x=alt.X("mx:Q", scale=x_scale), y=alt.Y("my:Q", scale=y_scale),
                    text="glyph:N",
                    color=alt.Color("mark_colour:N", scale=None, legend=None),
                    tooltip=[alt.Tooltip("account:N", title="Account"),
                             alt.Tooltip("mark_label:N", title="Event"),
                             alt.Tooltip("week:Q", title="Week"),
                             alt.Tooltip("step:Q", title="Step"),
                             alt.Tooltip("balance:Q", title="Balance", format="$,.0f")],
                )
            )

    # 6. Occupant names, at the left edge of each tenancy. -----------------
    if seating is not None and not seating.empty:
        tenants = seating[(seating["to_step"] >= lo) & (seating["from_step"] <= hi)].copy()
        # Only where there is room to read it: a seat that turns over every few
        # steps would otherwise stack unreadable labels on top of each other.
        tenants["span"] = tenants["to_step"] - tenants["from_step"] + 1
        tenants = tenants[tenants["span"] >= max(per_week // 4, 3)]
        if not tenants.empty:
            tenants["row"] = [row_of[(tier, seat)]
                              for tier, seat in zip(tenants["tier"], tenants["seat"])]
            tenants["lx"] = tenants["from_step"].clip(lower=lo) - 0.4
            tenants["ly"] = tenants["row"] + 0.5
            tenants["name"] = "A" + tenants["account_id"].astype(str)
            layers.append(
                alt.Chart(tenants).mark_text(
                    align="left", baseline="middle", fontSize=8, dx=1, dy=-6,
                    color=INK, opacity=0.75,
                ).encode(
                    x=alt.X("lx:Q", scale=x_scale), y=alt.Y("ly:Q", scale=y_scale),
                    text="name:N",
                    tooltip=[alt.Tooltip("row_label:N", title="Seat · account"),
                             alt.Tooltip("from_step:Q", title="Seated at step"),
                             alt.Tooltip("to_step:Q", title="Left at step"),
                             alt.Tooltip("exit_reason:N", title="Left because")],
                )
            )

    # 7. Seat labels in the gutter. ---------------------------------------
    gutter_labels = seat_rows.assign(gx=lo - 0.7, gy=seat_rows["row"] + 0.5)
    layers.append(
        alt.Chart(gutter_labels).mark_text(
            align="right", baseline="middle", fontSize=9, color=INK_MUTED,
        ).encode(x=alt.X("gx:Q", scale=x_scale), y=alt.Y("gy:Q", scale=y_scale),
                 text="label:N")
    )

    # 8. Cursor outline, on top so the column stays findable. --------------
    if cursor_frame is not None:
        layers.append(
            alt.Chart(cursor_frame).mark_rect(
                fill=None, stroke=STATUS["good"], strokeWidth=1.5, strokeOpacity=0.95,
            ).encode(
                x=alt.X("x0:Q", scale=x_scale), x2="x1:Q",
                y=alt.Y("y0:Q", scale=y_scale), y2="y1:Q",
                tooltip=[alt.Tooltip("step:Q", title="Cursor at step"),
                         alt.Tooltip("week:Q", title="Week")],
            )
        )

    return _theme(
        alt.layer(*layers)
        .properties(width=width, height=height)
        .resolve_scale(color="independent", stroke="independent",
                       fillOpacity="independent", opacity="independent")
    )


def placeholder(message: str, width: int = 1100) -> alt.Chart:
    return _theme(
        alt.Chart(pd.DataFrame([{"x": 0, "y": 0, "t": message}]))
        .mark_text(color=INK_MUTED, fontSize=13)
        .encode(x=alt.X("x:Q", axis=None), y=alt.Y("y:Q", axis=None), text="t:N")
        .properties(width=width, height=160)
    )


def _theme(chart):
    """One dark look, matching the Plotly charts on the same page."""
    return (chart
            .configure(background=SURFACE)
            .configure_view(stroke=None, fill=SURFACE)
            .configure_axis(labelColor=INK_MUTED, titleColor=INK_MUTED,
                            domainColor=AXIS, tickColor=AXIS,
                            gridColor=GRID, gridOpacity=0.4,
                            labelFont='system-ui, -apple-system, "Segoe UI", sans-serif',
                            titleFont='system-ui, -apple-system, "Segoe UI", sans-serif')
            .configure_legend(labelColor=INK, titleColor=INK_MUTED, labelFontSize=11,
                              symbolStrokeWidth=0, padding=0, offset=6)
            .configure_text(font='system-ui, -apple-system, "Segoe UI", sans-serif'))
