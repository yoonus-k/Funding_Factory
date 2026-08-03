"""The Tier Grid, built on Vega-Lite (Altair).

Deliberately not Plotly, and deliberately not a Gantt chart.

The first version drew each stint as a variable-length bar. That fails at both
ends of the range: over 9 steps the bars stretch into slabs with a few dots
floating in them, and over 900 they collapse into hairlines. A bar chart's
width means duration, which is the one thing the x-axis already says.

This is a **cell grid**. The atom is one account at one step, always the same
size. A stint is a solid run of cells, so density is legible at any run length:
9 steps gives 9 fat columns, 900 gives 900 thin ones, and the layout logic does
not change. Colour inside a cell says what happened that step; the tinted
backing behind a run says which stage it belonged to.

Palette is imported from viz so the two rendering stacks cannot drift.
"""

from __future__ import annotations

import altair as alt
import pandas as pd

from viz import AXIS, GRID, INK, INK_MUTED, PHASE_LABEL, STAGE, STATUS, SURFACE

TIERS = ["eval1", "eval2", "funded"]

ROW_H = 22          # pixels per lane
BAND_PAD = 1.0      # blank rows between tier bands
CELL_INSET = 0.16   # vertical gap above/below a cell, in row units
DIM = 0.30           # stint backing opacity when not crossing the cursor
CELL_DIM = 0.72      # cell opacity when not crossing the cursor
LABEL_CLEARANCE = 4  # steps of clear space a label needs before its box

# What happened at one step. Status hues, so a cell reads without the legend.
ACTION_COLOR = {
    "win": STATUS["good"],
    "loss": STATUS["critical"],
    "rest": STATUS["serious"],
    "skip": INK_MUTED,
}
ACTION_LABEL = {"win": "Win", "loss": "Loss", "rest": "Resting", "skip": "Skipped"}
BAND_FILL = {"eval1": "#151a23", "eval2": SURFACE, "funded": "#151a23"}


def _geometry(lanes: dict) -> tuple[dict, dict, float]:
    """Map (tier, lane) -> global row, top-to-bottom, and give each band its
    vertical extent. A band is exactly as tall as the number of lanes it needs,
    so band height *is* how parallel that stage runs."""
    row_of, extent = {}, {}
    cursor = 0.0
    for tier in TIERS:
        count = max(int(lanes.get(tier, 0)), 1)
        for lane in range(count):
            row_of[(tier, lane)] = cursor + lane
        extent[tier] = (cursor, cursor + count)
        cursor += count + BAND_PAD
    return row_of, extent, cursor - BAND_PAD


def _step_ticks(last_step: int, target: int = 10) -> list[int]:
    """Integer ticks from 0 to the last step, on a 1/2/5/10 progression."""
    if last_step <= 0:
        return [0]
    raw = last_step / target
    magnitude = 10 ** max(0, len(str(int(raw))) - 1) if raw >= 1 else 1
    for multiple in (1, 2, 5, 10):
        stride = multiple * magnitude
        if stride >= raw:
            break
    return list(range(0, last_step + 1, int(stride)))


def _tier_axis(extent: dict) -> alt.Axis:
    """Label each band at its centre instead of numbering rows."""
    values, cases = [], []
    for tier in TIERS:
        top, bottom = extent[tier]
        centre = (top + bottom) / 2
        values.append(centre)
        cases.append(f"datum.value === {centre} ? '{PHASE_LABEL[tier].upper()}' : ")
    return alt.Axis(values=values, labelExpr="".join(cases) + "''",
                    title=None, domain=False, ticks=False, grid=False,
                    labelColor=INK, labelFontSize=11, labelFontWeight="bold",
                    labelPadding=8)


def tier_grid(grid: dict, cursor: int | None = None, show_trades: bool = True,
              width: int = 1100) -> alt.LayerChart | alt.Chart:
    """Three tier bands, accounts as runs of cells, one column per step."""
    boxes, cells = grid.get("boxes"), grid.get("cells")
    if boxes is None or boxes.empty:
        return _placeholder("No trading activity yet — step the simulation.", width)

    row_of, extent, total_rows = _geometry(grid.get("lanes", {}))

    boxes = boxes.copy()
    boxes["row"] = [row_of[(phase, lane)] for phase, lane in zip(boxes["phase"], boxes["lane"])]
    boxes["tier"] = boxes["phase"].map(PHASE_LABEL)
    boxes["x0"] = boxes["start"] - 0.5
    boxes["x1"] = boxes["end"] + 0.5
    boxes["y0"] = boxes["row"]
    boxes["y1"] = boxes["row"] + 1
    boxes["label"] = "A" + boxes["account_id"].astype(str)
    boxes["span"] = boxes["end"] - boxes["start"] + 1
    boxes["win_pct"] = (boxes["win_rate"] * 100).round(0)
    if cursor is None:
        boxes["opacity"] = 1.0
    else:
        crossing = (boxes["start"] <= cursor) & (boxes["end"] >= cursor)
        boxes["opacity"] = crossing.map({True: 1.0, False: DIM})

    step_lo = float(boxes["x0"].min())
    step_hi = float(boxes["x1"].max())
    if cursor is not None:
        step_lo, step_hi = min(step_lo, cursor - 0.5), max(step_hi, cursor + 0.5)
    # A gutter either side: labels sit beside the grid on the left, and the
    # last box is not clipped by the plot edge on the right.
    gutter = max((step_hi - step_lo) * 0.03, 2.0)
    last_step = int(step_hi)
    step_lo -= gutter
    step_hi += gutter * 0.25
    x_scale = alt.Scale(domain=[step_lo, step_hi], nice=False)
    y_scale = alt.Scale(domain=[total_rows, 0], nice=False)
    height = int(total_rows * ROW_H + 24)

    # Vega-Lite resolves layered axes as "shared" and merges them, so a later
    # layer carrying axis=None wins and the axes vanish. Exactly one layer
    # declares them; every other layer omits `axis` entirely.
    # Ticks are placed explicitly: the gutter runs into negative step numbers,
    # which are an artefact of the layout and must never appear on the axis.
    axis_x = alt.X("x0:Q", scale=x_scale, axis=alt.Axis(
        title="Trade step  →", grid=True, gridColor=GRID, gridOpacity=0.45,
        domainColor=AXIS, tickColor=AXIS, labelColor=INK_MUTED, titleColor=INK_MUTED,
        labelFontSize=11, titleFontSize=11, format="d", values=_step_ticks(last_step)))
    axis_y = alt.Y("y0:Q", scale=y_scale, axis=_tier_axis(extent))
    plain_x = alt.X("x0:Q", scale=x_scale)
    plain_y = alt.Y("y0:Q", scale=y_scale)

    layers = []

    # 1. Tier bands (this layer carries the axes) -------------------------
    band_frame = pd.DataFrame([
        {"tier": PHASE_LABEL[tier], "y0": extent[tier][0], "y1": extent[tier][1],
         "x0": step_lo, "x1": step_hi, "fill": BAND_FILL[tier]}
        for tier in TIERS
    ])
    layers.append(
        alt.Chart(band_frame).mark_rect().encode(
            x=axis_x, x2="x1:Q", y=axis_y, y2="y1:Q",
            color=alt.Color("fill:N", scale=None, legend=None),
        )
    )

    # 2. Cursor wash, under the content so cells keep their true colour ---
    cursor_frame = None
    if cursor is not None:
        cursor_frame = pd.DataFrame([{"x0": cursor - 0.5, "x1": cursor + 0.5,
                                      "y0": 0.0, "y1": total_rows, "step": cursor}])
        layers.append(
            alt.Chart(cursor_frame).mark_rect(
                fill=STATUS["good"], fillOpacity=0.05,
            ).encode(x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q")
        )

    # 3. Stint backing: which stage this run of cells belongs to ----------
    stint_tooltip = [
        alt.Tooltip("label:N", title="Account"),
        alt.Tooltip("tier:N", title="Stage"),
        alt.Tooltip("start:Q", title="From step"),
        alt.Tooltip("end:Q", title="To step"),
        alt.Tooltip("span:Q", title="Duration (steps)"),
        alt.Tooltip("trades:Q", title="Trades"),
        alt.Tooltip("wins:Q", title="Wins"),
        alt.Tooltip("losses:Q", title="Losses"),
        alt.Tooltip("win_pct:Q", title="Win rate %", format=".0f"),
        alt.Tooltip("r_per_trade:Q", title="R / trade", format="+.2f"),
        alt.Tooltip("balance_start:Q", title="Balance from", format="$,.0f"),
        alt.Tooltip("balance_end:Q", title="Balance to", format="$,.0f"),
        alt.Tooltip("pct_of_target:Q", title="% of stage target", format=".0f"),
        alt.Tooltip("max_dd_pct:Q", title="Max drawdown %", format=".1f"),
        alt.Tooltip("payout:Q", title="Locked here", format="$,.0f"),
        alt.Tooltip("regime_mix:N", title="Regime"),
        alt.Tooltip("ended:N", title="Ended"),
    ]
    stints = alt.Chart(boxes).mark_rect(cornerRadius=2).encode(
        x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
        color=alt.Color("phase:N", scale=alt.Scale(
            domain=TIERS, range=[STAGE[t] for t in TIERS]), legend=None),
        fillOpacity=alt.FillOpacity("opacity:Q", scale=None, legend=None),
        stroke=alt.Stroke("ended:N", scale=alt.Scale(
            domain=["blown", "payout locked", "paid out and closed",
                    "passed to Phase 2", "passed to Funded", "running"],
            range=[STATUS["critical"], STATUS["good"], STATUS["good"],
                   STAGE["paid"], STAGE["paid"], AXIS]), legend=None),
        strokeWidth=alt.value(1.2),
        tooltip=stint_tooltip,
    )
    layers.append(stints)

    # 4. The cells themselves --------------------------------------------
    # No Vega selection here: Streamlit 1.44 rejects `on_select` on a layered
    # ("multi-view") Altair chart, and this grid is necessarily layered. The
    # drill-down is driven from the controls beside the chart instead.
    if show_trades and cells is not None and not cells.empty:
        # Join on box_id: a cell dims with its own stint, not with a guess made
        # from overlapping step ranges.
        cell_frame = cells.merge(boxes[["box_id", "row", "opacity"]], on="box_id", how="inner")
        # Cells are the data. The stint backing carries the "live" cue by going
        # dim; dimming the cells to match would cost the win/loss reading over
        # most of the chart, which is the one thing that must stay legible.
        cell_frame["opacity"] = cell_frame["opacity"].map(
            lambda value: 0.95 if value == 1.0 else CELL_DIM)
        cell_frame["x0"] = cell_frame["step"] - 0.42
        cell_frame["x1"] = cell_frame["step"] + 0.42
        cell_frame["y0"] = cell_frame["row"] + CELL_INSET
        cell_frame["y1"] = cell_frame["row"] + 1 - CELL_INSET
        cell_frame["label"] = "A" + cell_frame["account_id"].astype(str)
        cell_frame["tier"] = cell_frame["phase"].map(PHASE_LABEL)
        cell_frame["outcome"] = cell_frame["action"].map(ACTION_LABEL)

        layers.append(
            alt.Chart(cell_frame).mark_rect(cornerRadius=1).encode(
                x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
                color=alt.Color("action:N", scale=alt.Scale(
                    domain=list(ACTION_COLOR), range=list(ACTION_COLOR.values())),
                    legend=alt.Legend(title=None, orient="top", direction="horizontal",
                                      labelColor=INK, symbolType="square",
                                      labelExpr="{'win':'Win','loss':'Loss',"
                                                "'rest':'Resting','skip':'Skipped'}[datum.label]")),
                fillOpacity=alt.FillOpacity("opacity:Q", scale=None, legend=None),
                tooltip=[
                    alt.Tooltip("label:N", title="Account"),
                    alt.Tooltip("tier:N", title="Stage"),
                    alt.Tooltip("step:Q", title="Step"),
                    alt.Tooltip("outcome:N", title="Outcome"),
                    alt.Tooltip("rr:Q", title="R", format=".2f"),
                    alt.Tooltip("pnl:Q", title="P&L", format="+$,.0f"),
                    alt.Tooltip("balance:Q", title="Balance", format="$,.0f"),
                    alt.Tooltip("pct_of_target:Q", title="% of stage target", format=".0f"),
                    alt.Tooltip("regime:N", title="Regime"),
                ],
            )
        )

    # 5. Milestones -------------------------------------------------------
    milestones = boxes[(boxes["payout"] > 0) | (boxes["ended"] == "blown")].copy()
    if not milestones.empty:
        milestones["mark"] = milestones.apply(
            lambda row: "✕" if row["ended"] == "blown" else "▲", axis=1)
        milestones["mark_colour"] = milestones["ended"].map(
            lambda value: STATUS["critical"] if value == "blown" else STATUS["good"])
        milestones["mx"] = milestones["end"] + 0.5
        milestones["my"] = milestones["row"] + 0.5
        # Drawn *inside* the box's right edge. Outside, it lands in the gutter
        # the next box's label uses, and the two collide.
        layers.append(
            alt.Chart(milestones).mark_text(
                align="right", baseline="middle", dx=-2, fontSize=11, fontWeight="bold",
            ).encode(
                x=alt.X("mx:Q", scale=x_scale), y=alt.Y("my:Q", scale=y_scale),
                text="mark:N",
                color=alt.Color("mark_colour:N", scale=None, legend=None),
                tooltip=stint_tooltip,
            )
        )

    # 6. Account labels, in the gutter to the left of each box ------------
    # Suppressed where the box before it in the same lane is too close, so
    # labels never sit on top of data or on top of each other.
    labels = boxes.sort_values(["phase", "lane", "start"]).copy()
    previous_end = labels.groupby(["phase", "lane"])["end"].shift(1)
    clearance = labels["start"] - previous_end.fillna(-1e9)
    labels = labels[clearance >= LABEL_CLEARANCE]
    if not labels.empty:
        labels = labels.copy()
        labels["lx"] = labels["start"] - 0.5
        labels["ly"] = labels["row"] + 0.5
        layers.append(
            alt.Chart(labels).mark_text(
                align="right", baseline="middle", fontSize=9, dx=-4, color=INK,
            ).encode(
                x=alt.X("lx:Q", scale=x_scale), y=alt.Y("ly:Q", scale=y_scale),
                text="label:N",
                opacity=alt.Opacity("opacity:Q", scale=None, legend=None),
                tooltip=stint_tooltip,
            )
        )

    # 7. Cursor outline, on top of everything so the column stays findable
    if cursor_frame is not None:
        layers.append(
            alt.Chart(cursor_frame).mark_rect(
                fill=None, stroke=STATUS["good"], strokeWidth=1.5, strokeOpacity=0.95,
            ).encode(
                x=alt.X("x0:Q", scale=x_scale), x2="x1:Q",
                y=alt.Y("y0:Q", scale=y_scale), y2="y1:Q",
                tooltip=[alt.Tooltip("step:Q", title="Cursor at step")],
            )
        )

    return _theme(
        alt.layer(*layers)
        .properties(width=width, height=height)
        .resolve_scale(color="independent", stroke="independent",
                       fillOpacity="independent", opacity="independent")
    )


def _placeholder(message: str, width: int) -> alt.Chart:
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
