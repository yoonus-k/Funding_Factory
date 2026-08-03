"""Chart layer for the WWA dashboard.

Colour assignments here are not decorative. Each palette does one job:

  STAGE    ordinal blue ramp  -- pipeline progression (ordered, so a ramp, not a rainbow)
  STATUS   fixed status hues  -- account outcome; always paired with an icon/label
  SERIES   categorical slots  -- identity, assigned in fixed order, never cycled
  DIVERGING blue<->red + grey -- correlation (has polarity, so it diverges around 0)

All three were validated against the Streamlit dark surface (#0E1117) with the
palette validator; see docs/visualization_plan.md for the recorded results.
Re-run the validator before changing any hex here.
"""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go

# --- Surfaces & chrome ----------------------------------------------------
SURFACE = "#0E1117"
GRID = "#2c2c2a"
AXIS = "#383835"
INK = "#ffffff"
INK_MUTED = "#898781"

# --- Ordinal ramp: pipeline stages (light -> dark reads as progression) ---
STAGE = {
    "eval1": "#184f95",
    "eval2": "#2a78d6",
    "funded": "#5598e7",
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
    "funded": "●", "eval1": "●", "eval2": "●",
    "waiting_p2": "◌", "waiting_funded": "◌",
    "failed": "✕", "completed": "◆",
}

PHASE_LABEL = {"eval1": "Phase 1", "eval2": "Phase 2", "funded": "Funded"}


def style(fig: go.Figure, title: str = "", subtitle: str = "", height: int | None = None) -> go.Figure:
    """Recessive chrome, generous padding, one consistent look for every chart."""
    heading = title
    if subtitle:
        heading = f"{title}<br><span style='font-size:12px;color:{INK_MUTED}'>{subtitle}</span>"
    fig.update_layout(
        title=dict(text=heading, font=dict(size=16, color=INK), x=0, xanchor="left"),
        paper_bgcolor=SURFACE,
        plot_bgcolor=SURFACE,
        font=dict(color=INK, family='system-ui, -apple-system, "Segoe UI", sans-serif', size=12),
        margin=dict(l=60, r=30, t=70 if subtitle else 50, b=50),
        hoverlabel=dict(bgcolor="#1a1a19", font_size=12, bordercolor=AXIS),
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="right", x=1,
                    bgcolor="rgba(0,0,0,0)", font=dict(size=11)),
    )
    if height:
        fig.update_layout(height=height)
    fig.update_xaxes(gridcolor=GRID, zerolinecolor=AXIS, linecolor=AXIS,
                     tickfont=dict(color=INK_MUTED, size=11), title_font=dict(color=INK_MUTED, size=11))
    fig.update_yaxes(gridcolor=GRID, zerolinecolor=AXIS, linecolor=AXIS,
                     tickfont=dict(color=INK_MUTED, size=11), title_font=dict(color=INK_MUTED, size=11))
    return fig


# =========================================================================
# L1 - Lifecycle funnel
# =========================================================================
def funnel_sankey(funnel: dict) -> go.Figure:
    """Cumulative account flow. Every account purchased lands on exactly one
    path, so the diagram conserves -- blown accounts are sinks, never dropped."""
    labels = ["Purchased", "Phase 1", "Phase 2", "Funded Fleet",
              "Blown in P1", "Blown in P2", "Blown while Funded",
              "Still Running", "Completed"]
    colors = [STAGE["eval1"], STAGE["eval1"], STAGE["eval2"], STAGE["funded"],
              STATUS["critical"], STATUS["critical"], STATUS["critical"],
              STATUS["warning"], STAGE["paid"]]

    raw = [
        (0, 1, funnel["entered"], "purchased"),
        (1, 4, funnel["blown_p1"], "blown"),
        (1, 2, funnel["passed_p1"], "passed"),
        (1, 7, funnel["active_p1"], "running"),
        (2, 5, funnel["blown_p2"], "blown"),
        (2, 3, funnel["passed_p2"], "passed"),
        (2, 7, funnel["active_p2"], "running"),
        (3, 6, funnel["blown_funded"], "blown"),
        (3, 8, funnel["completed"], "completed"),
        (3, 7, funnel["active_funded"], "running"),
    ]
    link_color = {
        "purchased": "rgba(57,135,229,0.35)", "passed": "rgba(85,152,231,0.40)",
        "blown": "rgba(208,59,59,0.40)", "running": "rgba(250,178,25,0.35)",
        "completed": "rgba(158,197,244,0.40)",
    }
    src, tgt, val, col = [], [], [], []
    for s, t, v, kind in raw:
        if v > 0:
            src.append(s); tgt.append(t); val.append(v); col.append(link_color[kind])

    # Failure sinks sit just right of the stage they drop out of, so the chart
    # reads as attrition down a funnel rather than as events after the fleet.
    node_x = [0.02, 0.20, 0.44, 0.68, 0.32, 0.56, 0.99, 0.99, 0.99]
    node_y = [0.28, 0.28, 0.32, 0.36, 0.88, 0.88, 0.86, 0.55, 0.20]

    fig = go.Figure(go.Sankey(
        arrangement="snap",
        node=dict(pad=24, thickness=18, label=labels, color=colors,
                  x=node_x, y=node_y,
                  line=dict(color=SURFACE, width=2),
                  hovertemplate="<b>%{label}</b><br>%{value} accounts<extra></extra>"),
        link=dict(source=src, target=tgt, value=val, color=col,
                  hovertemplate="%{source.label} → %{target.label}<br><b>%{value} accounts</b><extra></extra>"),
    ))
    return style(
        fig,
        "Account Lifecycle Funnel",
        f"Where all {funnel['entered']} purchased accounts ended up — failures included, nothing hidden",
        height=430,
    )


def funnel_table(funnel: dict) -> pd.DataFrame:
    """The table twin of the funnel — every value readable without hover."""
    return pd.DataFrame([
        {"Stage": "Purchased", "Reached": funnel["entered"], "Passed": funnel["passed_p1"],
         "Blown": funnel["blown_p1"], "Still in stage": funnel["active_p1"],
         "Pass rate": f"{funnel['pass_rate_p1']:.1%}"},
        {"Stage": "Phase 2", "Reached": funnel["passed_p1"], "Passed": funnel["passed_p2"],
         "Blown": funnel["blown_p2"], "Still in stage": funnel["active_p2"],
         "Pass rate": f"{funnel['pass_rate_p2']:.1%}"},
        {"Stage": "Funded", "Reached": funnel["passed_p2"], "Passed": funnel["paid_accounts"],
         "Blown": funnel["blown_funded"], "Still in stage": funnel["active_funded"],
         "Pass rate": f"{funnel['paid_rate']:.1%} of all purchased ever paid"},
    ])


# =========================================================================
# L2b - Tier Grid: the whole machine, banded by pipeline stage
# =========================================================================
BAND_GAP = 0.9           # blank lanes between tier bands
BOX_HEIGHT = 0.68        # bar thickness, in lane units
DIM = 0.35               # opacity of boxes not crossing the cursor
TRADE_MARK_BUDGET = 200  # above this many boxes, per-trade marks are dropped


def _band_geometry(lanes: dict) -> tuple[dict, dict, float]:
    """Lay the three tier bands out top-to-bottom.

    y runs negative downward so Phase 1 sits at the top and an account visibly
    falls down the page as it progresses. Bands are sized by their own lane
    count, so a band's height *is* how parallel that stage is.
    """
    row_of, band_span = {}, {}
    cursor = 0.0
    for tier in ["eval1", "eval2", "funded"]:
        count = max(int(lanes.get(tier, 0)), 1)
        for lane in range(count):
            row_of[(tier, lane)] = -(cursor + lane + 0.5)
        band_span[tier] = (-cursor, -(cursor + count))
        cursor += count + BAND_GAP
    return row_of, band_span, cursor - BAND_GAP


def tier_grid(grid: dict, trades: pd.DataFrame, cursor: int | None = None,
              show_trades: bool = True, step_slice: pd.DataFrame | None = None) -> go.Figure:
    """The three-tier grid: bands are the pipeline stages, boxes are accounts.

    Each box is one stretch of active trading by one account inside one tier,
    packed into a lane so nothing overlaps. Because deployment is staggered,
    each later account finds the earlier lanes busy and drops to a new one --
    which is what draws the cascade.

    `cursor` marks a step: the column is highlighted, boxes crossing it stay at
    full opacity and everything else recedes.
    """
    fig = go.Figure()
    boxes = grid.get("boxes")
    if boxes is None or boxes.empty:
        return style(fig, "Tier Grid", "No trading activity yet")

    lanes = grid.get("lanes", {})
    row_of, band_span, total_lanes = _band_geometry(lanes)

    x_lo = float(boxes["start"].min()) - 2
    x_hi = float(boxes["end"].max()) + 2
    if cursor is not None:
        x_hi = max(x_hi, float(cursor) + 2)

    def is_live(row) -> bool:
        return cursor is not None and row.start <= cursor <= row.end

    # --- Band backgrounds and separators ---------------------------------
    for index, tier in enumerate(["eval1", "eval2", "funded"]):
        top, bottom = band_span[tier]
        if index % 2 == 0:
            fig.add_hrect(y0=bottom, y1=top, fillcolor="#161a22", opacity=1.0,
                          line_width=0, layer="below")
        if index:
            fig.add_hline(y=top + BAND_GAP / 2, line=dict(color=AXIS, width=1))

    # --- The cursor column: the "active part" ----------------------------
    if cursor is not None:
        fig.add_vrect(x0=cursor - 0.5, x1=cursor + 0.5, fillcolor=STATUS["good"],
                      opacity=0.28, line=dict(color=STATUS["good"], width=1), layer="below")
        fig.add_vline(x=cursor, line=dict(color=STATUS["good"], width=1, dash="dot"))

    # Legend entries are drawn separately: the real bars carry a per-box border
    # colour for the outcome, which would otherwise leak into the swatch and
    # make "Phase 1" look like it means "blown".
    for tier in ["eval1", "eval2", "funded"]:
        fig.add_trace(go.Bar(
            x=[None], y=[None], name=PHASE_LABEL[tier], orientation="h",
            marker=dict(color=STAGE[tier], line=dict(color=SURFACE, width=2)),
            hoverinfo="skip", showlegend=True,
        ))

    hover = (
        "<b>A%{customdata[0]}</b> · %{customdata[1]} · steps %{customdata[2]} → %{customdata[3]}"
        " (%{customdata[4]} steps)<br>"
        "<span style='color:#898781'>────────────────────────</span><br>"
        "Trades   %{customdata[5]} (%{customdata[6]}W / %{customdata[7]}L, %{customdata[8]:.0%})<br>"
        "Realised %{customdata[9]:+.2f} R / trade<br>"
        "Balance  $%{customdata[10]:,.0f} → $%{customdata[11]:,.0f}<br>"
        "Target   %{customdata[12]:.0f}% of the way there<br>"
        "Max DD   %{customdata[13]:.1f}%<br>"
        "Payout   $%{customdata[14]:,.0f} locked here<br>"
        "Regime   %{customdata[15]}<br>"
        "Ended    %{customdata[16]}<extra></extra>"
    )
    hover_cols = ["account_id", "tier_label", "start", "end", "span", "trades", "wins",
                  "losses", "win_rate", "r_per_trade", "balance_start", "balance_end",
                  "pct_of_target", "max_dd_pct", "payout", "regime_mix", "ended"]

    show_marks = show_trades and len(boxes) <= TRADE_MARK_BUDGET
    y_lookup = {}

    for tier in ["eval1", "eval2", "funded"]:
        part = boxes[boxes["phase"] == tier].copy()
        if part.empty:
            continue
        part["y"] = [row_of[(tier, lane)] for lane in part["lane"]]
        part["span"] = part["end"] - part["start"] + 1
        part["tier_label"] = PHASE_LABEL[tier]
        for record in part.itertuples():
            y_lookup.setdefault(record.account_id, []).append((record.start, record.end, record.y))

        live = [is_live(record) for record in part.itertuples()]
        # Opacity carries "live at the cursor"; the border carries the outcome.
        # Two channels, two jobs -- neither has to be read through the other.
        edge = [STATUS["critical"] if outcome == "blown"
                else STATUS["good"] if payout > 0
                else SURFACE
                for outcome, payout in zip(part["ended"], part["payout"])]

        fig.add_trace(go.Bar(
            y=part["y"], x=part["span"], base=part["start"] - 0.5,
            orientation="h", name=PHASE_LABEL[tier], width=BOX_HEIGHT,
            showlegend=False,
            marker=dict(color=STAGE[tier], line=dict(color=edge, width=2),
                        opacity=[1.0 if flag else DIM for flag in live]),
            text=[f"A{a}" for a in part["account_id"]],
            textposition="inside", insidetextanchor="start", constraintext="inside",
            textfont=dict(size=9, color=INK),
            customdata=part[hover_cols].to_numpy(),
            hovertemplate=hover,
        ))

        # Progress-to-target underline: how far into this tier's target the
        # account got. Turns a duration box into a status widget.
        progress = (part["pct_of_target"].clip(lower=0, upper=100) / 100.0) * part["span"]
        fig.add_trace(go.Bar(
            y=part["y"], x=progress, base=part["start"] - 0.5,
            orientation="h", showlegend=False, hoverinfo="skip",
            width=BOX_HEIGHT * 0.18, offset=-BOX_HEIGHT / 2,
            marker=dict(color=STAGE["paid"], line=dict(width=0),
                        opacity=[0.95 if flag else DIM for flag in live]),
        ))

    def y_for(account_id, step):
        """Which box does this trade fall inside? An account has at most a
        handful of boxes, so this stays cheap even on long runs."""
        for start, end, y in y_lookup.get(account_id, ()):
            if start <= step <= end:
                return y
        return None

    # --- Individual trades inside the boxes ------------------------------
    if show_marks and not trades.empty:
        taken = trades[trades["was_trade_taken"]]
        for is_win, colour, name in [
            (True, STATUS["good"], "Winning trade"),
            (False, STATUS["critical"], "Losing trade"),
        ]:
            part = taken[taken["win"] == is_win]
            if part.empty:
                continue
            xs, ys, custom = [], [], []
            for record in part.itertuples():
                y = y_for(record.account_id, record.step)
                if y is None:
                    continue
                xs.append(record.step)
                ys.append(y)
                custom.append([record.account_id, record.rr, record.pnl,
                               record.raw_balance_after, record.regime])
            if not xs:
                continue
            fig.add_trace(go.Scatter(
                x=xs, y=ys, mode="markers", name=name,
                marker=dict(symbol="square", size=4, color=colour, opacity=0.9,
                            line=dict(width=0)),
                customdata=custom,
                hovertemplate=("<b>A%{customdata[0]}</b> · step %{x}<br>"
                               + ("WIN" if is_win else "LOSS") +
                               " · %{customdata[1]:.2f}R<br>P&L $%{customdata[2]:,.0f}"
                               "<br>balance $%{customdata[3]:,.0f}"
                               "<br>regime: %{customdata[4]}<extra></extra>"),
            ))

    # --- Milestones ------------------------------------------------------
    if not trades.empty:
        for subset, symbol, size, colour, name, template in [
            (trades[trades["locked_payout"] > 0], "triangle-up", 11, STATUS["good"], "Payout locked",
             "<b>A%{customdata[0]}</b><br>Locked $%{customdata[1]:,.0f}<extra></extra>"),
            (trades[trades["reason"] == "failed_drawdown"], "x", 12, STATUS["critical"], "Blown",
             "<b>A%{customdata[0]}</b> blown<br>at $%{customdata[1]:,.0f}<extra></extra>"),
        ]:
            if subset.empty:
                continue
            value_col = "locked_payout" if name == "Payout locked" else "raw_balance_after"
            xs, ys, custom = [], [], []
            for record in subset.itertuples():
                y = y_for(record.account_id, record.step)
                if y is None:
                    continue
                xs.append(record.step)
                ys.append(y)
                custom.append([record.account_id, getattr(record, value_col)])
            if not xs:
                continue
            fig.add_trace(go.Scatter(
                x=xs, y=ys, mode="markers", name=name,
                marker=dict(symbol=symbol, size=size, color=colour,
                            line=dict(color=SURFACE, width=1.5)),
                customdata=custom, hovertemplate=template,
            ))

    band_centre = {tier: (top + bottom) / 2 for tier, (top, bottom) in band_span.items()}
    fig.update_layout(
        barmode="overlay", bargap=0,
        yaxis=dict(
            tickmode="array",
            tickvals=[band_centre[t] for t in ["eval1", "eval2", "funded"]],
            ticktext=[f"<b>{PHASE_LABEL[t].upper()}</b>" for t in ["eval1", "eval2", "funded"]],
            range=[-total_lanes - 0.4, 0.4], showgrid=False, zeroline=False,
        ),
        xaxis=dict(range=[x_lo, x_hi]),
    )
    fig.update_xaxes(title_text="Trade step  →")

    live_count = 0 if step_slice is None else int((step_slice["action"] == "trade").sum())
    subtitle = (f"{int(boxes['trades'].sum()):,} trades in {len(boxes)} blocks · "
                "bands are the pipeline stages; each box is one account trading inside one stage")
    if cursor is not None:
        subtitle = f"Step {cursor} — {live_count} account(s) trading · " + subtitle
    if not show_marks and show_trades:
        subtitle += " · per-trade marks hidden at this density"

    return style(fig, "Tier Grid — the whole machine", subtitle,
                 height=int(max(430, 26 * total_lanes + 190)))


# =========================================================================
# L3 - Money
# =========================================================================
def money_waterfall(cash: pd.DataFrame, starting_bankroll: float) -> go.Figure:
    fees = float(-cash.loc[cash["event"] == "eval_fee_paid", "amount"].sum()) if not cash.empty else 0.0
    payouts = float(cash.loc[cash["event"] == "payout_locked", "amount"].sum()) if not cash.empty else 0.0
    ending = starting_bankroll - fees + payouts
    fig = go.Figure(go.Waterfall(
        orientation="v",
        measure=["absolute", "relative", "relative", "total"],
        x=["Starting bankroll", "Evaluation fees", "Payouts locked", "Ending bankroll"],
        y=[starting_bankroll, -fees, payouts, ending],
        text=[f"${starting_bankroll:,.0f}", f"−${fees:,.0f}", f"+${payouts:,.0f}", f"${ending:,.0f}"],
        textposition="outside",
        connector=dict(line=dict(color=AXIS, width=1)),
        increasing=dict(marker=dict(color=STATUS["good"])),
        decreasing=dict(marker=dict(color=STATUS["critical"])),
        totals=dict(marker=dict(color=STAGE["funded"])),
        hovertemplate="<b>%{x}</b><br>$%{y:,.0f}<extra></extra>",
    ))
    fig.update_yaxes(title_text="USD")
    return style(fig, "Where the Cash Went",
                 f"{int((cash['event'] == 'eval_fee_paid').sum()) if not cash.empty else 0} evaluations bought · "
                 f"{int((cash['event'] == 'payout_locked').sum()) if not cash.empty else 0} payouts locked",
                 height=380)


def equity_curves(equity: pd.DataFrame) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=equity["step"], y=equity["net_equity"], mode="lines",
                             name="Net equity", line=dict(color=SERIES[0], width=2)))
    fig.add_trace(go.Scatter(x=equity["step"], y=equity["locked_payout_total"], mode="lines",
                             name="Locked payouts", line=dict(color=SERIES[2], width=2)))
    fig.add_trace(go.Scatter(x=equity["step"], y=equity["bankroll"], mode="lines",
                             name="Fee bankroll", line=dict(color=SERIES[3], width=2)))
    fig.update_layout(hovermode="x unified")
    fig.update_xaxes(title_text="Trade step")
    fig.update_yaxes(title_text="USD")
    return style(fig, "System Equity",
                 "Note: net equity double-counts each payout (added to bankroll AND to locked total)",
                 height=400)


# =========================================================================
# L4 - Market & diversification
# =========================================================================
def market_windows(trades: pd.DataFrame, highlight: int | None = None, max_accounts: int = 25) -> go.Figure:
    """Which slice of the shared trade stream each account reads. Parallel
    offset lines ARE the staggering; one merged line means copy-trading."""
    fig = go.Figure()
    if trades.empty:
        return style(fig, "Market Windows", "No trades yet")
    keep = sorted(trades["account_id"].unique())[-max_accounts:]
    for account_id in keep:
        part = trades[trades["account_id"] == account_id]
        selected = highlight is not None and account_id == highlight
        fig.add_trace(go.Scatter(
            x=part["step"], y=part["stream_index"], mode="lines",
            name=f"A{account_id}", showlegend=False,
            line=dict(color=SERIES[1] if selected else SERIES[0], width=3 if selected else 1.5),
            opacity=1.0 if selected else 0.45,
            hovertemplate=f"<b>A{account_id}</b><br>step %{{x}} → stream #%{{y}}<extra></extra>",
        ))
    fig.update_xaxes(title_text="Trade step (calendar time)")
    fig.update_yaxes(title_text="Position in trader's trade stream")
    return style(fig, "Market Windows per Account",
                 "Separated lines = accounts facing different market conditions. One merged line = copy-trading.",
                 height=420)


def correlation_heatmap(matrix: pd.DataFrame) -> go.Figure:
    fig = go.Figure()
    if matrix.empty:
        return style(fig, "Fleet Correlation", "Not enough overlapping history yet")
    labels = [f"A{c}" for c in matrix.columns]
    fig.add_trace(go.Heatmap(
        z=matrix.to_numpy(), x=labels, y=labels,
        colorscale=DIVERGING, zmid=0, zmin=-1, zmax=1,
        colorbar=dict(title=dict(text="corr", font=dict(color=INK_MUTED, size=11)),
                      tickfont=dict(color=INK_MUTED, size=10), outlinewidth=0),
        hovertemplate="%{y} vs %{x}<br><b>%{z:.2f}</b><extra></extra>",
        xgap=2, ygap=2,
    ))
    return style(fig, "Fleet Correlation Matrix",
                 "Red = accounts moving together (bad). Grey = independent variance cycles (good).",
                 height=460)


def regime_ribbon(trades: pd.DataFrame) -> go.Figure:
    """Market regime over time as a thin ordered band."""
    fig = go.Figure()
    if trades.empty:
        return style(fig, "Market Regime", "No trades yet")
    order = ["chop", "volatile", "clean", "trend"]
    per_step = trades.groupby("step")["regime"].first()
    codes = [order.index(r) if r in order else 0 for r in per_step]
    fig.add_trace(go.Heatmap(
        z=[codes], x=list(per_step.index), y=["regime"],
        colorscale=SEQUENTIAL, showscale=True,
        colorbar=dict(tickvals=list(range(len(order))), ticktext=order,
                      tickfont=dict(color=INK_MUTED, size=10), outlinewidth=0),
        hovertemplate="step %{x}<extra></extra>",
    ))
    fig.update_yaxes(showticklabels=False)
    fig.update_xaxes(title_text="Trade step")
    return style(fig, "Market Regime Over Time",
                 "The hidden regime driving the shared trade stream", height=180)


# =========================================================================
# L5 - Account inspector
# =========================================================================
def account_balance(trace: dict, config) -> go.Figure:
    account = trace["account"]
    trades = trace["taken"] if "taken" in trace else pd.DataFrame()
    fig = go.Figure()
    if account is None or trades.empty:
        return style(fig, "Account Balance", "No trades for this account yet")

    # One line per phase. The balance RESETS on every phase change, so a single
    # connected line would imply trades across the gap that never happened, and
    # each phase has its own pass/fail thresholds.
    thresholds = {
        "eval1": (config.eval_start_balance, config.eval_p1_target_pct, config.eval_fail_pct, "P1 target"),
        "eval2": (config.eval_start_balance, config.eval_p2_target_pct, config.eval_fail_pct, "P2 target"),
        "funded": (config.funded_start_balance, config.funded_lock_pct, config.funded_fail_pct, "Payout lock"),
    }
    phase_runs, current, start_idx = [], None, 0
    phases = list(trades["phase_at_trade"])
    for idx, phase in enumerate(phases):
        if phase != current:
            if current is not None:
                phase_runs.append((current, start_idx, idx))
            current, start_idx = phase, idx
    if current is not None:
        phase_runs.append((current, start_idx, len(phases)))

    first = True
    for phase, lo, hi in phase_runs:
        part = trades.iloc[lo:hi]
        # raw_balance_after: the balance actually reached, before any pass or
        # payout-lock reset -- otherwise the spike that triggered the event is
        # invisible and the curve appears to pass below its own target.
        fig.add_trace(go.Scatter(
            x=part["step"], y=part["raw_balance_after"], mode="lines",
            name="Balance", legendgroup="balance", showlegend=first,
            line=dict(color=SERIES[0], width=2),
            hovertemplate=f"{PHASE_LABEL.get(phase, phase)}<br>step %{{x}}<br><b>$%{{y:,.0f}}</b><extra></extra>",
        ))
        first = False

        base, target_pct, fail_pct, target_label = thresholds.get(phase, thresholds["funded"])
        x0, x1 = float(part["step"].min()), float(part["step"].max())
        for value, colour, text in [
            (base, AXIS, "Start"),
            (base * (1 + target_pct / 100), STATUS["good"], target_label),
            (base * (1 - fail_pct / 100), STATUS["critical"], "Blow-up"),
        ]:
            fig.add_shape(type="line", x0=x0, x1=x1, y0=value, y1=value,
                          line=dict(color=colour, width=1, dash="dot"))
        fig.add_annotation(x=x1, y=base * (1 + target_pct / 100), text=target_label,
                           showarrow=False, xanchor="left", font=dict(color=STATUS["good"], size=10))

    payouts = trace["payouts"]
    if not payouts.empty:
        fig.add_trace(go.Scatter(
            x=payouts["step"], y=payouts["balance_before"], mode="markers", name="Payout locked",
            marker=dict(symbol="triangle-up", size=11, color=STATUS["good"],
                        line=dict(color=SURFACE, width=2)),
            customdata=payouts[["locked_payout"]].to_numpy(),
            hovertemplate="Locked <b>$%{customdata[0]:,.0f}</b><extra></extra>",
        ))
    transitions = trace["transitions"]
    if not transitions.empty:
        fig.add_trace(go.Scatter(
            x=transitions["step"], y=transitions["raw_balance_after"], mode="markers", name="Phase change",
            marker=dict(symbol="diamond", size=10, color=STATUS["warning"],
                        line=dict(color=SURFACE, width=2)),
            customdata=transitions[["reason"]].to_numpy(),
            hovertemplate="<b>%{customdata[0]}</b> at step %{x}<extra></extra>",
        ))

    fig.update_xaxes(title_text="Trade step")
    fig.update_yaxes(title_text="Balance (USD)")
    icon = STATUS_ICON.get(account.status, "●")
    return style(fig, f"Account A{account.account_id} — {icon} {account.status}",
                 f"{PHASE_LABEL.get(account.phase, account.phase)} · {account.trade_count} trades · "
                 f"market window offset {account.stream_offset} · ${account.total_payout:,.0f} paid out · "
                 "line breaks where the phase changed and the balance reset",
                 height=420)


# =========================================================================
# L7 - Distribution
# =========================================================================
def outcome_distribution(values: pd.Series, label: str) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(go.Histogram(x=values, nbinsx=24, marker=dict(color=SERIES[0],
                               line=dict(color=SURFACE, width=2)), name=label))
    for q, colour, name in [(0.05, STATUS["critical"], "p05"), (0.5, INK, "median"), (0.95, STATUS["good"], "p95")]:
        fig.add_vline(x=float(values.quantile(q)), line=dict(color=colour, width=1, dash="dot"),
                      annotation_text=name, annotation_font_color=colour)
    fig.update_xaxes(title_text=label)
    fig.update_yaxes(title_text="Runs")
    return style(fig, f"Distribution of {label}",
                 "The staggering shows up in the tail (p05), not the median — watch the left edge",
                 height=380)
