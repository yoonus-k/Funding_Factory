"""The Rotation Calendar, built on Vega-Lite (Altair).

Three level bands, one row per seat, **one cell per trade**.

    FUNDED
     S1   ####-###  #-####-@  ........  ##-###-#
     S2   ........  ##-##-##  #-######  ##-#-##x
     S3   ........  ........  #-###-##  ###-####

Five things it is, each of which was wrong in a version before it:

**The x axis is trades.** Not weeks, not days -- the model has no such unit. An
earlier version ticked and labelled this axis in weeks while the config was
*also* stated in weeks and the engine counted trades: three denominations for
one quantity, and a chart that could not agree with the settings that produced
it.

**Three bands, drawn identically.** P1, P2 and FUNDED are the same structure
with different numbers, so nothing about how a band is drawn depends on which
one it is. They used to be labelled TIER 3 PIPELINE / TIER 2 BACKUP / TIER 1
ACTIVE, which named three roles and hid the fact that they are one machine.

**Rows are seats, not packed intervals.** The previous grid assigned rows by
greedy first-fit packing, so a row meant nothing and an account jumped rows
between renders. The row is the seat; the account is whoever is sitting in it. A
band draws exactly `seats_for(phase)` rows whether or not anyone has sat in one.

**The staircase is the ladder.** Nothing is drawn before an account's first
cell. Every level ladders its entrants, so every band opens on a cascade and
keeps cascading as seats turn over -- and that cascade is the *data*, not a
decoration. An earlier version drew the wait as a long grey "rail" bar, which
was really an apology for the ladder barely existing in the model.

**A cell is one trade.** Always the same size, so density reads the same at any
run length. Bars sized by duration fail at both ends: over 9 trades they stretch
into slabs, over 900 they collapse into hairlines. The cost of a fixed cell is
that the run has to fit -- see `readable_window`.

Markers (lock, bin, promotion) are drawn *over* a cell rather than recolouring
it: a lock only ever lands on a winning trade and a bin on a losing one, so
replacing the colour would destroy the win/loss reading, which is the one thing
that has to stay legible everywhere.

Palette comes from `tradesync.viz.palette`, shared with the Plotly charts.
"""

from __future__ import annotations

import altair as alt
import pandas as pd

from tradesync.models.enums import Action, Marker, Phase, Reason
from tradesync.viz.palette import (
    ACTION_COLOR, ACTION_EMPHASIS, ACTION_LABEL, AXIS, CELL_BLOWN, CELL_LOCKED,
    GHOST_BY_DESIGN, GHOST_FAULT, GHOST_OFF, GHOST_ON, GHOST_STROKE,
    GRID, INK, INK_MUTED, MARKER_COLOR, MARKER_GLYPH, MARKER_LABEL, PHASE_LABEL,
    STATUS, SURFACE,
)

# Funded first: it is the money, so it is what the eye should land on, and
# accounts then rise up the page as they progress. The band titles are the level
# names and nothing else -- no roles, no tier numbers.
BAND_ORDER = (Phase.FUNDED, Phase.EVAL2, Phase.EVAL1)
BAND_TITLE = {
    Phase.FUNDED: "FUNDED",
    Phase.EVAL2: "P2",
    Phase.EVAL1: "P1",
}
BAND_FILL = {Phase.FUNDED: "#151a23", Phase.EVAL2: SURFACE, Phase.EVAL1: "#151a23"}

ROW_H = 24            # pixels per seat row; the calendar owns the page now
BAND_PAD = 0.8        # blank rows between level bands
CELL_INSET = 0.14     # vertical gap above and below a cell, in row units
CELL_GAP = 0.06       # horizontal gap between adjacent cells, in trade units
SEAT_ROW_FILL = "#0b0e14"

# A cell needs a few pixels to read as a cell. Past this many trades the chart
# scrolls rather than squashing -- the grain is one trade by design.
MIN_CELL_PX = 4.0
# ...and it needs company. Never draw fewer than this many columns, or a two-
# trade run renders as two enormous slabs.
MIN_SPAN = 40
# The other end of the same rule. MIN_CELL_PX stops a long run squashing; this
# stops a SHORT one bloating -- a fleet one signal old drew that signal as a
# 550px slab spanning half the canvas. A cell is one trade, and a trade the
# width of a hand says nothing a 60px cell does not.
#
# It is a cap on cell WIDTH rather than a second minimum column count, because
# the two failure modes are not symmetric in columns: MIN_SPAN's 40 columns is
# right when a 250-trade run has done 5 (there is a horizon to imply) and wrong
# when the run is 2 long (95% of the chart is then empty canvas and the ladder
# is a smudge at the left edge, which is the defect MIN_SPAN was added to fix,
# reintroduced from the other side).
MAX_CELL_PX = 64.0

# The chart is pannable, so it has to carry more than it shows: this many
# window-widths of run on each side of the view. Beyond that, `CELL_BUDGET` caps
# how many rects may be serialised into one spec.
PAN_MARGIN = 3.0
CELL_BUDGET = 20_000

# Altair refuses to serialise a frame over 5000 rows by default -- a guard
# against accidentally inlining a huge dataset, which is a real risk in a
# notebook and not one here: `_draw_range` already caps the cell count at
# CELL_BUDGET exactly, and that cap is the one that should decide. Two limits
# for one quantity is how you get a chart that silently raises instead of
# drawing.
alt.data_transformers.enable("default", max_rows=CELL_BUDGET)

# A lock sits next to the win it was taken out of and a blow-up next to the loss
# that caused it, so the legend reads as four outcomes in two pairs rather than
# six unrelated swatches.
LEGEND_ORDER = [Action.WIN, CELL_LOCKED, Action.LOSS, CELL_BLOWN,
                Action.REST, Action.SKIP, Action.READY, Action.PENDING]

# Which marker deepens its cell's fill. A promotion does NOT: it is a move, not
# an outcome -- the trade under it was an ordinary win and the account is alive
# and better off, so it stays a glyph over a full-strength win cell. Locking and
# blowing out are terminal for that stint, which is what the shade says.
KIND_OF_MARKER = {Marker.LOCK: CELL_LOCKED, Marker.BIN: CELL_BLOWN}
LEGEND_EXPR = ("{" + ",".join(f"'{key}':'{ACTION_LABEL[key]}'" for key in LEGEND_ORDER)
               + "}[datum.label]")

# Tick spacings the eye reads as round numbers. The axis counts trades, so these
# are trade counts -- picked to give roughly `target` labels at any zoom.
TICK_STEPS = (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 5000)

# The ghost column is inset harder than a real cell and drawn hollow-ish, so it
# reads as a plan rather than a record even before you notice it is grey.
GHOST_INSET = 0.26
GHOST_DASH = [3, 2]


def readable_window(total_steps: int, cursor: int | None = None,
                    width: int = 1100, drawn_to: int | None = None,
                    cell_px: float = MIN_CELL_PX) -> tuple[int, int]:
    """The widest trade range that still draws cells you can see.

    `drawn_to` is the last trade that has anything on it -- pass it and the
    window follows the run instead of reserving the whole horizon. Without it a
    freshly-started run drew 250 columns of which two were occupied, so the
    ladder's opening cascade was a few pixels wide at the far left and the
    honest answer to "where is the ladder?" was "off the left edge of a mostly
    empty chart". The horizon is not data until it happens.

    Beyond that the window is centred on the cursor, so stepping through a long
    run keeps the live edge in view instead of pinning to the start.

    `cell_px` is how many pixels a cell is worth -- the page's "box width"
    control. It is the honest handle on this chart: the cell grain is one trade,
    so asking for wider boxes is asking for fewer trades on screen, and there is
    no third option.
    """
    span = max(int(width / max(float(cell_px), 1.0)), 20)
    last = int(total_steps) - 1
    if drawn_to is not None:
        last = min(last, max(int(drawn_to), MIN_SPAN - 1))
    if cursor is not None:
        last = max(last, int(cursor))
    # Widen until a cell is no fatter than MAX_CELL_PX. Nothing above this line
    # can do it: both branches clamp to `total_steps - 1`, so a run shorter than
    # the floor kept its slabs -- and a run that short is the only case that has
    # them. Applied last, so it can only ever ADD columns to the right.
    last = max(last, int(width / MAX_CELL_PX) - 1, 0)
    if last + 1 <= span:
        return 0, last
    if cursor is None:
        return 0, span - 1
    lo = max(0, int(cursor) - span // 2)
    lo = min(lo, last + 1 - span)
    return lo, lo + span - 1


def _draw_range(lo: int, hi: int, total_steps: int, cells) -> tuple[int, int]:
    """How much of the run to materialise, given a view starting at [lo, hi].

    Pan is a client-side scale transform: Vega shows what is already in the
    spec and cannot ask for more, so dragging past the last drawn trade lands
    on genuinely empty canvas. The window therefore decides where the view
    *starts*; this decides what exists to be panned onto.

    Both bounds matter. `PAN_MARGIN` buys room on each side; `CELL_BUDGET` caps
    it, because on a 5000-trade run "just draw everything" is tens of thousands
    of rects serialised into the page. The window itself is never sacrificed --
    a chart that cannot draw its own opening view is worse than one that runs
    out of room to scroll.
    """
    span = max(hi - lo + 1, 1)
    last = max(total_steps - 1, hi)
    reach = int(span * PAN_MARGIN)
    if cells is None or cells.empty:
        return max(0, lo - reach), min(last, hi + reach)

    # Exact, not estimated. Rows per trade is wildly uneven -- a level fills up
    # over the run and empties when accounts blow out -- so an average would
    # overshoot the budget on the busy stretch, which is the one you are looking
    # at. Cumulative counts make "how far can I reach" a lookup.
    total = cells["step"].value_counts().reindex(range(0, last + 1), fill_value=0)
    cum = total.cumsum().to_numpy()

    def drawn(a: int, b: int) -> int:
        return int(cum[b] - (cum[a - 1] if a > 0 else 0))

    low, high = 0, reach
    while low < high:                       # largest symmetric reach that fits
        mid = (low + high + 1) // 2
        if drawn(max(0, lo - mid), min(last, hi + mid)) <= CELL_BUDGET:
            low = mid
        else:
            high = mid - 1
    return max(0, lo - low), min(last, hi + low)


def _geometry(seats: dict, order: tuple) -> tuple[dict, dict, float]:
    """Map (phase, seat) -> global row, and give each band its vertical extent.

    Every seat gets a row whether or not anyone has ever sat in it: an empty row
    is information (that level has spare capacity), and a band that changes
    height as the run proceeds makes the whole chart jump.
    """
    row_of, extent = {}, {}
    cursor = 0.0
    for phase in order:
        count = max(int(seats.get(phase, 0)), 0)
        for seat in range(count):
            row_of[(phase, seat)] = cursor + seat
        extent[phase] = (cursor, cursor + count)
        cursor += count + BAND_PAD
    return row_of, extent, cursor - BAND_PAD


def _trade_ticks(lo: int, hi: int, target: int = 12, until: int | None = None) -> list[int]:
    """Tick on round trade counts, roughly `target` of them.

    Explicit values rather than Vega's own choice, because the left gutter runs
    the x domain into negative numbers and a negative trade number on the axis
    is a layout artefact leaking into the data.

    `until` extends the list past the window at the same stride. The chart's
    scales are pannable, so a tick list that stopped at `hi` would leave the
    axis blank the moment you dragged sideways; values outside the domain are
    simply not drawn, so carrying them costs nothing.
    """
    span = max(int(hi) - int(lo), 1)
    stride = next((s for s in TICK_STEPS if span / s <= target), TICK_STEPS[-1])
    first = ((int(lo) + stride - 1) // stride) * stride
    return list(range(first, max(int(hi), int(until or hi)) + 1, stride))


def _band_axis(extent: dict, order: tuple) -> alt.Axis:
    """Name each band at its centre. Seats are labelled separately, inside."""
    values, cases = [], []
    for phase in order:
        top, bottom = extent[phase]
        centre = (top + bottom) / 2
        values.append(centre)
        cases.append(f"datum.value === {centre} ? '{BAND_TITLE[phase]}' : ")
    return alt.Axis(values=values, labelExpr="".join(cases) + "''",
                    title=None, domain=False, ticks=False, grid=False,
                    labelColor=INK, labelFontSize=11, labelFontWeight="bold",
                    labelPadding=10, labelAlign="right")


def rotation_calendar(calendar: dict, cursor: int | None = None,
                      window: tuple[int, int] | None = None,
                      pipeline_first: bool = False,
                      width: int = 1100, row_height: int = ROW_H,
                      pan_zoom: bool = True,
                      forecast: pd.DataFrame | None = None) -> alt.LayerChart | alt.Chart:
    """One row per seat, one column per trade, three level bands.

    `row_height` is the page's "row height" control -- taller rows, taller
    boxes. `pan_zoom` binds an interval selection to the shared x/y scales, so
    the chart can be dragged and wheel-zoomed in place.

    **The window and the drawn range are two different things.** `window` is
    where the view *starts*; `_draw_range` is what is materialised into the
    spec, and it is wider, because panning past the last drawn trade shows an
    empty chart -- the data is not there to reveal. Vega cannot fetch more.

    `forecast` draws the GHOST COLUMN -- one grey cell per seat at the trade
    that has not happened yet, saying who would take it. Columns:
    `phase`, `seat`, `step`, `account_id`, `will_trade`, `reason`. It is
    optional and defaults to off, so the simulator's own calendar is unchanged:
    there, the next step is one `run_all()` away and the question does not
    arise. Live, it is the whole question -- the fleet sits idle between the
    trader's signals, and "who is up next" was previously answerable only by
    reading five duty offsets against a signal counter by hand.
    """
    cells = calendar.get("cells")
    seating = calendar.get("seating")
    seats = calendar.get("seats", {})
    order = tuple(reversed(BAND_ORDER)) if pipeline_first else BAND_ORDER
    # A level configured to zero seats is one this ladder does not run, so it
    # gets no band, no title and no gap. Nothing changes for a configuration
    # that gives every level seats, which is every simulator run.
    order = tuple(p for p in order if int(seats.get(p, 0)) > 0) or order
    total_steps = int(calendar.get("total_steps", 1))

    has_forecast = forecast is not None and not forecast.empty
    ghost_step = int(forecast["step"].iloc[0]) if has_forecast else None

    row_of, extent, total_rows = _geometry(seats, order)
    lo, hi = window if window else calendar.get("window", (0, max(total_steps - 1, 0)))
    lo, hi = int(lo), int(hi)
    # The ghost sits one trade PAST the end of the run, so every bound computed
    # from `total_steps` excludes it -- the window, the drawn range and the tick
    # list all stop at the last trade that happened. Widening here rather than
    # asking each caller to do it keeps "the forecast is visible" a property of
    # the chart instead of something three call sites have to remember.
    if ghost_step is not None:
        hi = max(hi, ghost_step)
    dlo, dhi = _draw_range(lo, hi, total_steps, cells) if pan_zoom else (lo, hi)
    if ghost_step is not None:
        dhi = max(dhi, ghost_step)

    has_cells = cells is not None and not cells.empty
    if has_cells:
        cells = cells[(cells["step"] >= dlo) & (cells["step"] <= dhi)].copy()
        has_cells = not cells.empty

    # A left gutter for the seat labels. It runs the domain into negative trade
    # numbers, which are a layout artefact and must never reach the axis --
    # hence explicit tick values.
    gutter = max((hi - lo + 1) * 0.035, 2.0)
    # A right margin only when there is a ghost. Without it the forecast column
    # ends exactly on the domain edge and reads as clipped -- as though the
    # chart were cut off mid-plan rather than showing the whole of it.
    x_scale = alt.Scale(domain=[lo - 0.5 - gutter,
                                hi + (1.0 if ghost_step is not None else 0.5)],
                        nice=False)
    y_scale = alt.Scale(domain=[total_rows, 0], nice=False)
    height = int(total_rows * max(int(row_height), 8) + 26)

    # Vega-Lite resolves layered axes as "shared" and merges them, so a later
    # layer carrying axis=None wins and every axis disappears. Exactly one layer
    # declares them; the rest omit `axis` entirely.
    axis_x = alt.X("x0:Q", scale=x_scale, axis=alt.Axis(
        title="Trade  →", grid=True, gridColor=GRID, gridOpacity=0.5,
        gridDash=[2, 2], domainColor=AXIS, tickColor=AXIS,
        labelColor=INK_MUTED, titleColor=INK_MUTED, labelFontSize=10, titleFontSize=11,
        values=_trade_ticks(lo, hi, until=max(
            int(calendar.get("total_steps", hi + 1)) - 1, ghost_step or 0)),
        format="d"))
    axis_y = alt.Y("y0:Q", scale=y_scale, axis=_band_axis(extent, order))
    plain_x = alt.X("x0:Q", scale=x_scale)
    plain_y = alt.Y("y0:Q", scale=y_scale)

    layers = []

    # 1. Level bands. This layer carries the axes -- and the pan/zoom. -----
    # The layer's x and y scales resolve as shared (only colour and the opacity
    # channels are independent, below), so binding scales on this one unit pans
    # and zooms every layer with it. Bind it here rather than on the cells: this
    # layer always exists, and a run with no cells yet still has to be draggable.
    bands = alt.Chart(pd.DataFrame([
        {"y0": extent[phase][0], "y1": extent[phase][1],
         "x0": min(lo - 0.5 - gutter, dlo - 0.5), "x1": dhi + 0.5,
         "fill": BAND_FILL[phase]}
        for phase in order
    ])).mark_rect().encode(
        x=axis_x, x2="x1:Q", y=axis_y, y2="y1:Q",
        color=alt.Color("fill:N", scale=None, legend=None),
    )
    if pan_zoom:
        bands = bands.add_params(
            alt.selection_interval(bind="scales", encodings=["x", "y"]))
    layers.append(bands)

    # 2. Seat rows: every seat, occupied or not. --------------------------
    seat_rows = pd.DataFrame([
        {"phase": phase, "seat": seat, "row": row_of[(phase, seat)],
         "y0": row_of[(phase, seat)] + CELL_INSET,
         "y1": row_of[(phase, seat)] + 1 - CELL_INSET,
         "x0": dlo - 0.5, "x1": dhi + 0.5,
         "label": f"S{seat + 1}", "band": BAND_TITLE[phase]}
        for phase in order for seat in range(max(int(seats.get(phase, 0)), 0))
    ])
    layers.append(
        alt.Chart(seat_rows).mark_rect(fill=SEAT_ROW_FILL, fillOpacity=0.55).encode(
            x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
            tooltip=[alt.Tooltip("band:N", title="Level"),
                     alt.Tooltip("label:N", title="Seat")],
        )
    )

    # 3. Cursor wash, under the content so cells keep their true colour. ---
    cursor_frame = None
    if cursor is not None and lo <= cursor <= hi:
        cursor_frame = pd.DataFrame([{"x0": cursor - 0.5, "x1": cursor + 0.5,
                                      "y0": 0.0, "y1": total_rows, "step": cursor}])
        layers.append(
            alt.Chart(cursor_frame).mark_rect(fill=STATUS["good"], fillOpacity=0.07).encode(
                x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q")
        )

    # 4. The cells. -------------------------------------------------------
    if has_cells:
        cells["row"] = [row_of[(phase, seat)] for phase, seat in zip(cells["phase"], cells["seat"])]
        cells["x0"] = cells["step"] - 0.5 + CELL_GAP
        cells["x1"] = cells["step"] + 0.5 - CELL_GAP
        cells["y0"] = cells["row"] + CELL_INSET
        cells["y1"] = cells["row"] + 1 - CELL_INSET
        # A seat waiting for its rung draws as a THIN DASH, not a full cell --
        # the guide's calendar puts "–" in the weeks before an account starts,
        # and that is not decoration. Filling those steps with full-height
        # blocks made five accounts entering 25 trades apart read as five bars
        # all starting at trade 0 with different right edges: the exact opposite
        # of a staircase, and the reason "where is the ladder?" kept being the
        # right question. The staircase is where the SOLID cells begin.
        waiting = cells["action"] == Action.PENDING
        cells.loc[waiting, "y0"] = cells.loc[waiting, "row"] + 0.46
        cells.loc[waiting, "y1"] = cells.loc[waiting, "row"] + 0.54
        cells["account"] = "A" + cells["account_id"].astype(str)
        cells["band"] = cells["phase"].map(PHASE_LABEL)
        # A lock or a bin deepens the fill of the cell it lands on; everything
        # else draws as its action. `action` itself is left alone -- it is the
        # engine's word for what the account did, and the step slice, the trade
        # log and `checks/grid.py` all read it. This is a drawing decision, so
        # it lives here and nowhere upstream.
        cells["cell_kind"] = cells["action"].where(
            ~cells["marker"].isin(list(KIND_OF_MARKER)),
            cells["marker"].map(KIND_OF_MARKER))
        cells["outcome"] = cells["cell_kind"].map(ACTION_LABEL)
        cells["emphasis"] = cells["cell_kind"].map(ACTION_EMPHASIS).fillna(1.0)
        # ONE cell, ONE tooltip. The marker layer used to carry a shorter
        # tooltip of its own, so hovering a locked win gave "Event: payout
        # locked" and no R or P&L, while hovering two pixels away gave the R and
        # P&L and no event -- one cell answering two different questions
        # depending on where the pointer landed. Both layers now show the same
        # fields, and the event is one of them.
        cells["event"] = cells["marker"].map(MARKER_LABEL)
        # `Outcome` says WHAT the cell is and every skip says the same thing;
        # `Why` says which kind of skip. Unknown words are shown rather than
        # blanked -- live, the router's vocabulary is its own and a verdict this
        # map has not heard of is exactly the one worth reading.
        cells["why"] = [Reason.WHY.get(value, str(value or "").replace("_", " "))
                        for value in cells["reason"]]
        tooltip = [
            alt.Tooltip("account:N", title="Account"),
            alt.Tooltip("band:N", title="Level"),
            alt.Tooltip("seat:Q", title="Seat"),
            alt.Tooltip("step:Q", title="Trade"),
            alt.Tooltip("outcome:N", title="Outcome"),
            alt.Tooltip("why:N", title="Why"),
            alt.Tooltip("event:N", title="Event"),
            alt.Tooltip("rr:Q", title="R", format=".2f"),
            alt.Tooltip("pnl:Q", title="P&L", format="+$,.0f"),
            alt.Tooltip("balance:Q", title="Balance", format="$,.0f"),
            alt.Tooltip("pct_of_target:Q", title="% of level target", format=".0f"),
            alt.Tooltip("regime:N", title="Regime"),
        ]

        present = [key for key in LEGEND_ORDER if key in set(cells["cell_kind"])]
        layers.append(
            alt.Chart(cells).mark_rect().encode(
                x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
                fillOpacity=alt.FillOpacity("emphasis:Q", scale=None, legend=None),
                color=alt.Color("cell_kind:N", scale=alt.Scale(
                    domain=present, range=[ACTION_COLOR[key] for key in present]),
                    legend=alt.Legend(title=None, orient="top", direction="horizontal",
                                      labelColor=INK, symbolType="square",
                                      labelExpr=LEGEND_EXPR)),
                tooltip=tooltip,
            )
        )

        # 5. Markers, over the cell rather than instead of it. ------------
        marks = cells[cells["marker"].notna()].copy()
        if not marks.empty:
            marks["glyph"] = marks["marker"].map(MARKER_GLYPH)
            marks["mark_colour"] = marks["marker"].map(MARKER_COLOR)
            marks["mx"] = marks["step"]
            marks["my"] = marks["row"] + 0.5
            layers.append(
                alt.Chart(marks).mark_text(
                    baseline="middle", align="center", fontSize=9, fontWeight="bold",
                ).encode(
                    x=alt.X("mx:Q", scale=x_scale), y=alt.Y("my:Q", scale=y_scale),
                    text="glyph:N",
                    color=alt.Color("mark_colour:N", scale=None, legend=None),
                    tooltip=tooltip,
                )
            )

    # 5b. The ghost column -- the next trade, before it happens. -----------
    # Drawn from the router's own verdicts, so this is not a prediction of what
    # the fleet will decide: it IS the decision, taken against the next sequence
    # number and simply not yet attached to a signal.
    if has_forecast:
        ghost = forecast[[(phase, seat) in row_of for phase, seat
                          in zip(forecast["phase"], forecast["seat"])]].copy()
    if has_forecast and not ghost.empty:
        ghost["row"] = [row_of[(phase, seat)]
                        for phase, seat in zip(ghost["phase"], ghost["seat"])]
        ghost["x0"] = ghost["step"] - 0.5 + CELL_GAP
        ghost["x1"] = ghost["step"] + 0.5 - CELL_GAP
        ghost["y0"] = ghost["row"] + GHOST_INSET
        ghost["y1"] = ghost["row"] + 1 - GHOST_INSET
        ghost["fill"] = [GHOST_ON if will else GHOST_OFF for will in ghost["will_trade"]]
        # Amber only where "not trading" is a FAULT rather than the duty cycle.
        # See GHOST_BY_DESIGN: resting is the machine working, a stale terminal
        # is not, and both otherwise draw as an identical dark box.
        ghost["stroke"] = [
            GHOST_STROKE if will or reason in GHOST_BY_DESIGN else GHOST_FAULT
            for will, reason in zip(ghost["will_trade"], ghost["reason"])]
        ghost["verdict"] = ["Will copy" if will else "Will sit out"
                            for will in ghost["will_trade"]]
        # The caller may supply its own wording, and live it does: `tradesync/viz/`
        # must not import `tradesync/live/`, so the router's vocabulary reaches this
        # chart as a column or not at all. Overwriting it here would give the
        # cell's tooltip and the caption above the chart two different words for
        # one verdict.
        if "why" not in ghost.columns:
            ghost["why"] = [Reason.WHY.get(value, str(value or "").replace("_", " "))
                            for value in ghost["reason"]]
        ghost["account"] = "A" + ghost["account_id"].astype(str)
        ghost["band"] = ghost["phase"].map(PHASE_LABEL)

        # No divider rule between the record and the plan. There was one, and it
        # never appeared on a single render: the cursor sits on the last trade
        # that happened and the ghost is the very next column, so the rule at
        # `ghost_step - 0.5` lands exactly under the cursor's own outline, which
        # is drawn later and on top. The green outline already says "history
        # ends here"; a second separator would only have shown itself on a chart
        # where it was not needed.
        layers.append(
            alt.Chart(ghost).mark_rect(
                fillOpacity=0.55, strokeWidth=1, strokeDash=GHOST_DASH,
            ).encode(
                x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
                color=alt.Color("fill:N", scale=None, legend=None),
                stroke=alt.Stroke("stroke:N", scale=None, legend=None),
                tooltip=[alt.Tooltip("account:N", title="Account"),
                         alt.Tooltip("band:N", title="Level"),
                         alt.Tooltip("seat:Q", title="Seat"),
                         alt.Tooltip("step:Q", title="Next trade"),
                         alt.Tooltip("verdict:N", title="Verdict"),
                         alt.Tooltip("why:N", title="Why"),
                         alt.Tooltip("risk_pct:Q", title="Risk %", format=".2f")],
            )
        )

    # 6. Occupant names, at the left edge of each tenancy. -----------------
    if seating is not None and not seating.empty:
        tenants = seating[(seating["to_step"] >= dlo) & (seating["from_step"] <= dhi)].copy()
        # Only where there is room to read it: a seat that turns over every few
        # trades would otherwise stack unreadable labels on top of each other.
        tenants["span"] = tenants["to_step"] - tenants["from_step"] + 1
        tenants = tenants[tenants["span"] >= max((hi - lo + 1) // 40, 3)]
        if not tenants.empty:
            tenants["row"] = [row_of[(phase, seat)]
                              for phase, seat in zip(tenants["phase"], tenants["seat"])]
            tenants["lx"] = tenants["from_step"].clip(lower=dlo) - 0.4
            tenants["ly"] = tenants["row"] + 0.5
            tenants["name"] = "A" + tenants["account_id"].astype(str)
            layers.append(
                alt.Chart(tenants).mark_text(
                    align="left", baseline="middle", fontSize=8, dx=1, dy=-6,
                    color=INK, opacity=0.75,
                ).encode(
                    x=alt.X("lx:Q", scale=x_scale), y=alt.Y("ly:Q", scale=y_scale),
                    text="name:N",
                    tooltip=[alt.Tooltip("row_label:N", title="Seat / account"),
                             alt.Tooltip("from_step:Q", title="Seated at trade"),
                             alt.Tooltip("to_step:Q", title="Left at trade"),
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
                tooltip=[alt.Tooltip("step:Q", title="Cursor at trade")],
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
