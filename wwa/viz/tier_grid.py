"""The Tier Grid, built on Vega-Lite (Altair).

Deliberately not Plotly, and deliberately not a Gantt chart.

The first version drew each stint as a variable-length bar. That fails at both
ends of the range: over 9 steps the bars stretch into slabs with a few dots
floating in them, and over 900 they collapse into hairlines. A bar chart's width
means duration, which is the one thing the x-axis already says.

This is a **cell grid**. The atom is one account at one step, always the same
size. A stint is a solid run of cells, so density is legible at any run length.
Colour inside a cell says what happened that step; the tinted backing behind a
run says which stage it belonged to.

Three things it draws, in the order they matter:

  rails   the deployment ladder -- an account bought at step 0 but scheduled to
          start at step 75 shows as a thin line from 0 to 74. Without this the
          opening stretch of a run looks like a single account and the ladder is
          invisible until it has already happened.
  boxes   one stretch of active trading by one account inside one stage.
  cells   one account-step, coloured by what happened.

The x-axis always spans the whole configured run (`total_steps`), not just the
steps taken so far, so stepping through fills a fixed canvas instead of
stretching two cells across the width of the screen.

Palette is imported from `wwa.viz.palette` so the two rendering stacks (this one
and Plotly) cannot drift.
"""

from __future__ import annotations

import altair as alt
import pandas as pd

from wwa.models.enums import Action, Phase
from wwa.viz.palette import (
    ACTION_COLOR, ACTION_LABEL, AXIS, GRID, INK, INK_MUTED, PHASE_LABEL, STAGE,
    STATUS, SURFACE,
)

TIERS = list(Phase.ORDER)

ROW_H = 22           # pixels per lane
BAND_PAD = 1.0       # blank rows between tier bands
CELL_INSET = 0.16    # vertical gap above/below a cell, in row units
RAIL_INSET = 0.42    # rails are thin: they are a schedule, not activity
DIM = 0.30           # stint backing opacity when not crossing the cursor
CELL_DIM = 0.72      # cell opacity when not crossing the cursor
RAIL_DIM = 0.55
LABEL_CLEARANCE = 4  # steps of clear space a label needs before its run

BAND_FILL = {Phase.EVAL1: "#151a23", Phase.EVAL2: SURFACE, Phase.FUNDED: "#151a23"}

# Legend order. `pending` is listed even when nothing on screen uses it, so the
# rails always have a key.
LEGEND_ORDER = [Action.WIN, Action.LOSS, Action.REST, Action.SKIP, Action.PENDING]
LEGEND_EXPR = ("{" + ",".join(f"'{key}':'{ACTION_LABEL[key]}'" for key in LEGEND_ORDER)
               + "}[datum.label]")


def _legend() -> alt.Legend:
    return alt.Legend(title=None, orient="top", direction="horizontal",
                      labelColor=INK, symbolType="square", labelExpr=LEGEND_EXPR)


def _action_scale() -> alt.Scale:
    return alt.Scale(domain=LEGEND_ORDER, range=[ACTION_COLOR[key] for key in LEGEND_ORDER])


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


def _opacity(frame: pd.DataFrame, cursor: int | None, lit: float, dim: float) -> list[float]:
    if cursor is None:
        return [lit] * len(frame)
    return [lit if start <= cursor <= end else dim
            for start, end in zip(frame["start"], frame["end"])]


def tier_grid(grid: dict, cursor: int | None = None, show_trades: bool = True,
              width: int = 1100) -> alt.LayerChart | alt.Chart:
    """Three tier bands, accounts as runs of cells, one column per step."""
    boxes = grid.get("boxes")
    cells = grid.get("cells")
    rails = grid.get("rails")
    has_boxes = boxes is not None and not boxes.empty
    has_rails = rails is not None and not rails.empty
    if not has_boxes and not has_rails:
        return _placeholder("No accounts yet — step the simulation.", width)

    row_of, extent, total_rows = _geometry(grid.get("lanes", {}))

    if has_boxes:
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
        boxes["opacity"] = _opacity(boxes, cursor, 1.0, DIM)

    if has_rails:
        rails = rails.copy()
        rails["row"] = [row_of[(phase, lane)] for phase, lane in zip(rails["phase"], rails["lane"])]
        rails["tier"] = rails["phase"].map(PHASE_LABEL)
        rails["kind"] = Action.PENDING
        rails["x0"] = rails["start"] - 0.5
        rails["x1"] = rails["end"] + 0.5
        rails["y0"] = rails["row"] + RAIL_INSET
        rails["y1"] = rails["row"] + 1 - RAIL_INSET
        rails["label"] = "A" + rails["account_id"].astype(str)
        rails["opacity"] = _opacity(rails, cursor, 1.0, RAIL_DIM)

    # --- x domain: the WHOLE configured run, not just what has happened ----
    # A two-step run drawn over a two-step domain turns two cells into two
    # slabs. Anchoring to the configured horizon keeps a cell a cell, and the
    # run fills the canvas left to right as it goes.
    ends = [float(grid.get("total_steps") or 0)]
    if has_boxes:
        ends.append(float(boxes["end"].max()) + 1)
    if has_rails:
        ends.append(float(rails["end"].max()) + 1)
    step_lo, step_hi = -0.5, max(ends) + 0.5
    if cursor is not None:
        step_lo, step_hi = min(step_lo, cursor - 0.5), max(step_hi, cursor + 0.5)
    # A gutter either side: labels sit beside the grid on the left, and the last
    # box is not clipped by the plot edge on the right.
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

    # 3. Deployment rails: bought and paid for, waiting for its turn -------
    cells_drawn = bool(show_trades and has_boxes and cells is not None and not cells.empty)
    if has_rails:
        rail_tooltip = [
            alt.Tooltip("label:N", title="Account"),
            alt.Tooltip("purchased_step:Q", title="Bought at step"),
            alt.Tooltip("scheduled_start:Q", title="Starts trading at step"),
            alt.Tooltip("wait:Q", title="Waiting (steps)"),
            alt.Tooltip("started:N", title="Has started"),
        ]
        # The cells layer owns the legend when it exists; otherwise the rails do,
        # so a grid with nothing but rails on it is still readable.
        rail_colour = (alt.value(ACTION_COLOR[Action.PENDING]) if cells_drawn
                       else alt.Color("kind:N", scale=_action_scale(), legend=_legend()))
        layers.append(
            alt.Chart(rails).mark_rect(cornerRadius=1).encode(
                x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
                color=rail_colour,
                fillOpacity=alt.FillOpacity("opacity:Q", scale=None, legend=None),
                tooltip=rail_tooltip,
            )
        )
        # A tick at the scheduled start, so the eye lands on the moment the
        # account goes live rather than on the end of an anonymous line.
        starts = rails.assign(sx=rails["scheduled_start"] - 0.5, sy=rails["row"] + 0.5)
        layers.append(
            alt.Chart(starts).mark_text(
                align="left", baseline="middle", dx=1, fontSize=10,
                color=ACTION_COLOR[Action.PENDING],
            ).encode(
                x=alt.X("sx:Q", scale=x_scale), y=alt.Y("sy:Q", scale=y_scale),
                text=alt.value("▸"), tooltip=rail_tooltip,
            )
        )

    # 4. Stint backing: which stage this run of cells belongs to -----------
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
    if has_boxes:
        layers.append(
            alt.Chart(boxes).mark_rect(cornerRadius=2).encode(
                x=plain_x, x2="x1:Q", y=plain_y, y2="y1:Q",
                color=alt.Color("phase:N", scale=alt.Scale(
                    domain=TIERS, range=[STAGE[tier] for tier in TIERS]), legend=None),
                fillOpacity=alt.FillOpacity("opacity:Q", scale=None, legend=None),
                stroke=alt.Stroke("ended:N", scale=alt.Scale(
                    domain=["blown", "payout locked", "paid out and closed",
                            "passed to Phase 2", "passed to Funded", "running"],
                    range=[STATUS["critical"], STATUS["good"], STATUS["good"],
                           STAGE["paid"], STAGE["paid"], AXIS]), legend=None),
                strokeWidth=alt.value(1.2),
                tooltip=stint_tooltip,
            )
        )

    # 5. The cells themselves ---------------------------------------------
    # No Vega selection here: Streamlit 1.44 rejects `on_select` on a layered
    # ("multi-view") Altair chart, and this grid is necessarily layered. The
    # drill-down is driven from the controls beside the chart instead.
    if cells_drawn:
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
                color=alt.Color("action:N", scale=_action_scale(), legend=_legend()),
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

    # 6. Milestones -------------------------------------------------------
    if has_boxes:
        milestones = boxes[(boxes["payout"] > 0) | (boxes["ended"] == "blown")].copy()
        if not milestones.empty:
            milestones["mark"] = milestones["ended"].map(
                lambda value: "✕" if value == "blown" else "▲")
            milestones["mark_colour"] = milestones["ended"].map(
                lambda value: STATUS["critical"] if value == "blown" else STATUS["good"])
            milestones["mx"] = milestones["end"] + 0.5
            milestones["my"] = milestones["row"] + 0.5
            # Drawn *inside* the box's right edge. Outside, it lands in the
            # gutter the next box's label uses, and the two collide.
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

    # 7. Account labels, in the gutter to the left of each run -------------
    labels = _labels(boxes if has_boxes else None, rails if has_rails else None)
    if not labels.empty:
        layers.append(
            alt.Chart(labels).mark_text(
                align="right", baseline="middle", fontSize=9, dx=-4, color=INK,
            ).encode(
                x=alt.X("lx:Q", scale=x_scale), y=alt.Y("ly:Q", scale=y_scale),
                text="label:N",
                opacity=alt.Opacity("opacity:Q", scale=None, legend=None),
                tooltip=[alt.Tooltip("label:N", title="Account"),
                         alt.Tooltip("tier:N", title="Stage"),
                         alt.Tooltip("start:Q", title="From step")],
            )
        )

    # 8. Cursor outline, on top so the column stays findable ---------------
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


def _labels(boxes: pd.DataFrame | None, rails: pd.DataFrame | None) -> pd.DataFrame:
    """One label per run, suppressed where the run before it is too close.

    Rails and boxes are laid out together so a label lands at the left edge of
    whichever comes first: an account bought at step 0 is named at step 0, not
    at step 75 where it finally starts trading.
    """
    columns = ["phase", "tier", "lane", "row", "start", "end", "label", "opacity"]
    parts = [frame[columns] for frame in (boxes, rails)
             if frame is not None and not frame.empty]
    if not parts:
        return pd.DataFrame(columns=columns + ["lx", "ly"])

    units = pd.concat(parts, ignore_index=True).sort_values(["phase", "lane", "start"])
    previous_end = units.groupby(["phase", "lane"])["end"].shift(1)
    clearance = units["start"] - previous_end.fillna(-1e9)
    units = units[clearance >= LABEL_CLEARANCE].copy()
    units["lx"] = units["start"] - 0.5
    units["ly"] = units["row"] + 0.5
    return units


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
