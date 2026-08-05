"""The Streamlit dashboard.

A thin renderer. Every number and every frame on this page comes from an engine
`get_*` method or from `wwa.viz`; nothing is derived here. That split is what
keeps the dashboard and the CLI from drifting into two different models, which
is exactly what happened the last time derivations lived in the UI.

Layout: `wwa.app.controls` owns the sidebar and hands back one `SimulationConfig`;
this module owns the page.
"""

from __future__ import annotations

import random

import pandas as pd
import streamlit as st

from wwa.app.controls import Controls
from wwa.app import controls as sidebar
from wwa.engine import WWASimulator
from wwa.models.enums import Action, Phase, Status
from wwa.store import RunStore
from wwa.viz import charts, palette
from wwa.viz.calendar import BAND_TITLE, readable_window, rotation_calendar

SESSION_DEFAULTS = {
    "simulator": None, "mc_results": None, "inspect_account": None,
    "grid_pick": None, "loaded_run": None,
}


@st.cache_resource
def get_store() -> RunStore:
    """One ledger per process. Cached because opening it runs the migration."""
    return RunStore()


# ===========================================================================
# Sections
# ===========================================================================
def transport(read_only: bool, panel: Controls) -> None:
    """Step / run / multi-sim controls, plus the run library."""
    st.sidebar.markdown("---")
    if read_only:
        st.sidebar.info("Viewing a stored run — read-only. Reset to start a new simulation.")
    else:
        col1, col2 = st.sidebar.columns(2)
        if col1.button("▶ Step 1"):
            st.session_state.simulator.step()
        if col2.button("▶▶ Step 10"):
            for _ in range(10):
                st.session_state.simulator.step()
        if st.sidebar.button("⏭ Run Complete Session"):
            st.session_state.simulator.run_all()

    if st.sidebar.button("📊 Run Multi-Sim (N times)", type="secondary"):
        run_batch(panel)


def run_batch(panel: Controls) -> None:
    rows = []
    progress_text = st.sidebar.empty()
    progress_bar = st.sidebar.progress(0)
    for i in range(panel.batch.runs):
        progress_text.text(f"Running iteration {i + 1}/{panel.batch.runs}...")
        sim = WWASimulator(panel.config(panel.batch.seed_base + i))
        sim.run_all()
        state, diag, funnel = sim.get_state(), sim.get_diagnostics(), sim.get_funnel()
        if panel.batch.save_to_ledger:
            get_store().save_run(
                sim, label=f"{panel.batch.label or 'multi-sim'} #{i + 1}",
                metrics={"net_equity": state["net_equity"],
                         "locked_payout_total": state["locked_payout_total"],
                         "avg_lifetime_overlap": diag["avg_lifetime_overlap"],
                         "paid_rate": funnel["paid_rate"]},
            )
        rows.append({
            "Run": i + 1,
            "Net Equity": state["net_equity"],
            "Locked Payouts": state["locked_payout_total"],
            "Bankroll": state["bankroll"],
            "Accts Purchased": funnel["entered"],
            "Accts Funded": funnel["passed_p2"],
            "Accts Blown": funnel["blown_p1"] + funnel["blown_p2"] + funnel["blown_funded"],
            "Accts Paid": funnel["paid_accounts"],
            "Paid Rate (%)": funnel["paid_rate"] * 100,
            "Lifetime Overlap": diag["avg_lifetime_overlap"],
            "Effective Accts": diag["effective_accounts"],
        })
        progress_bar.progress((i + 1) / panel.batch.runs)
    st.session_state.mc_results = pd.DataFrame(rows)
    progress_text.text("Multi-Sim Complete!")
    progress_bar.empty()


def run_library(read_only: bool) -> None:
    with st.sidebar.expander("💾 Run Library", expanded=False):
        st.caption("Runs are computed in memory and saved here on demand. Simulated and "
                   "live runs share one schema, so the same charts render either.")
        store = get_store()
        label = st.text_input("Label for this run", value="", placeholder="e.g. caps 3/3 baseline")
        if st.button("💾 Save current run", disabled=read_only, use_container_width=True):
            sim = st.session_state.simulator
            state, diag = sim.get_state(), sim.get_diagnostics()
            saved = store.save_run(sim, label=label or None, metrics={
                "net_equity": state["net_equity"],
                "locked_payout_total": state["locked_payout_total"],
                "bankroll": state["bankroll"],
                "avg_lifetime_overlap": diag["avg_lifetime_overlap"],
                "realized_r_per_trade": diag["realized_r_per_trade"]})
            st.success(f"Saved {saved[:8]}")

        catalogue = store.list_runs(limit=100)
        if catalogue.empty:
            st.caption("Nothing saved yet.")
            return

        def describe(run_id: str) -> str:
            row = catalogue.loc[catalogue["run_id"] == run_id].iloc[0]
            name = row["label"] or row["run_id"][:8]
            return f"{name} · seed {row['seed']} · {row['events']} events · {row['created_at'][:16]}"

        picked = st.selectbox("Stored runs", catalogue["run_id"].tolist(),
                              format_func=describe, label_visibility="collapsed")
        load_col, drop_col = st.columns(2)
        if load_col.button("📂 Load", use_container_width=True):
            st.session_state.simulator = store.load_run(picked)
            st.session_state.loaded_run = describe(picked)
            st.session_state.inspect_account = None
            st.session_state.grid_pick = None
            st.session_state.pop("cursor", None)
            st.rerun()
        if drop_col.button("🗑 Delete", use_container_width=True):
            store.delete_run(picked)
            st.rerun()


def command_deck(sim, panel: Controls, state, funnel, diag, read_only: bool) -> None:
    st.title(f"WWA Simulator — step {state['current_step']} / {state['total_steps']}")

    if read_only:
        st.info(f"📂 Stored run: **{st.session_state.loaded_run}** — every chart below is "
                "rebuilt from the ledger by the same engine methods that render a live run.")
        dropped = getattr(sim, "meta", {}).get("unknown_config_fields") or []
        if dropped:
            st.warning("This run was saved by a newer build. Config fields this code cannot "
                       f"model were dropped: {', '.join(dropped)}. Comparisons against it may "
                       "not be like-for-like.")

    blown = funnel["blown_p1"] + funnel["blown_p2"] + funnel["blown_funded"]
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Net Equity", f"${state['net_equity']:,.0f}",
              help="Note: double-counts payouts (added to bankroll AND locked total).")
    k2.metric("Locked Payouts", f"${state['locked_payout_total']:,.0f}")
    k3.metric("Fee Bankroll", f"${state['bankroll']:,.0f}")
    k4.metric("Accounts Paid / Bought", f"{funnel['paid_accounts']} / {funnel['entered']}",
              delta=f"{blown} blown", delta_color="inverse")

    accounts = state["accounts"]
    config = sim.config
    live = {phase: sum(1 for a in accounts if a.status == phase) for phase in Phase.ORDER}
    pending = sum(1 for a in accounts if a.pending(state["current_step"]))
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Phase 1", f"{live[Phase.EVAL1]} / {config.max_concurrent_p1}",
              delta=f"{pending} waiting to start" if pending else None, delta_color="off",
              help="Evaluations holding a slot. Bankroll can bind before this cap does. "
                   "Accounts bought but not yet started are counted here and shown as "
                   "rails on the grid.")
    c2.metric("Phase 2", f"{live[Phase.EVAL2]} / {config.max_concurrent_p2}")
    c3.metric("Funded Fleet", f"{live[Phase.FUNDED]} / {config.max_concurrent_funded}")
    c4.metric("Queues (P2 / Funded)",
              f"{state['p2_waiting_count']} / {state['funded_waiting_count']}",
              help=f"Passed accounts waiting for a slot. Buffer caps: "
                   f"{config.p2_buffer_cap} / {config.funded_buffer_cap}.")

    if not funnel["conserved"]:
        st.error(f"Funnel conservation check FAILED: {funnel['conservation_detail']}. "
                 "The lifecycle chart may be wrong.")

    health_check(diag)


def health_check(diag) -> None:
    st.markdown("#### 🔀 Revolving Door Health Check")
    overlap = diag["avg_lifetime_overlap"]
    eff_n = diag["effective_accounts"]
    corr = diag["avg_pairwise_correlation"]

    d1, d2, d3, d4 = st.columns(4)
    d1.metric("Lifetime Overlap", "n/a" if pd.isna(overlap) else f"{overlap:.1%}",
              help="Share of the average account's trading life spent live alongside another "
                   "account. Co-live accounts take the SAME trade, so this — not return "
                   "correlation — is what decides whether the fleet is diversified.")
    d2.metric("Effective Accounts",
              "n/a" if pd.isna(eff_n) else f"{eff_n:.1f} of {diag['compared_accounts']}",
              help="Derived from lifetime overlap. 1.0 means the fleet behaves as one account.")
    d3.metric("Accounts per Trade", f"{diag['avg_concurrent_accounts']:.1f}",
              help="Mean accounts taking the SAME trade at the same step. Deployment stagger = "
                   f"{diag['stagger_trades']} trades.")
    d4.metric("Realized Edge",
              "n/a" if pd.isna(diag["realized_r_per_trade"]) else f"{diag['realized_r_per_trade']:+.3f} R",
              help="Actual per-trade expectancy in R. Check it against the profile label "
                   "before trusting any payout figure.")

    if not pd.isna(overlap):
        if overlap > 0.6:
            st.error(f"Accounts overlap {overlap:.0%} of their lives (≈{eff_n:.1f} independent "
                     f"of {diag['compared_accounts']}). They take the same trades, so the fleet "
                     "is one account many times over. Buy fewer at once, or raise the stagger.")
        elif overlap > 0.3:
            st.warning(f"Accounts overlap {overlap:.0%} of their lives — partial "
                       "diversification. Raise the deployment stagger or lower the caps.")
        else:
            st.success(f"Accounts overlap only {overlap:.0%} of their lives across "
                       f"{diag['compared_accounts']} accounts (≈{eff_n:.1f} independent). The "
                       "fleet genuinely revolves — accounts take turns rather than clone.")

    if not pd.isna(corr) and corr < 0.8:
        st.error(f"Model invariant broken: co-live accounts agree only {corr:+.2f} of the time. "
                 "One trader placing one trade must give every live account the same result.")

    if not pd.isna(diag["realized_r_per_trade"]) and diag["realized_r_per_trade"] > 0.02:
        st.info(f"This trader's realized edge is {diag['realized_r_per_trade']:+.3f} R per trade "
                f"(win rate {diag['realized_win_rate']:.1%}) — a **profitable** trader. These "
                "payouts therefore do not demonstrate that structure alone extracts money. "
                "Lower win probability / R:R to test the zero-EV claim.")


def calendar_tab(sim, panel: Controls, state) -> None:
    calendar = sim.get_calendar()
    cells, seating = calendar["cells"], calendar["seating"]
    if seating.empty:
        st.info("No accounts yet — step the simulation.")
        return

    last_step = max(int(state["current_step"]) - 1, 0)
    # Buttons write the cursor; the slider is rendered from it and has no key of
    # its own, so the two controls can never fight over ownership.
    st.session_state.cursor = min(st.session_state.get("cursor", last_step), last_step)
    b1, b2, b3, b4, rail = st.columns([1, 1, 1, 1, 8])
    if b1.button("⏮", help="First step"):
        st.session_state.cursor = 0
    if b2.button("◀", help="Back one step"):
        st.session_state.cursor = max(0, st.session_state.cursor - 1)
    if b3.button("▶", help="Forward one step"):
        st.session_state.cursor = min(last_step, st.session_state.cursor + 1)
    if b4.button("⏭", help="Latest step"):
        st.session_state.cursor = last_step
    if last_step > 0:
        st.session_state.cursor = rail.slider(
            "Step cursor", min_value=0, max_value=last_step, value=st.session_state.cursor,
            help="Highlights one column. Runs crossing it stay lit; everything else recedes.")
    cursor = int(st.session_state.cursor)

    step_slice = sim.get_step_slice(cursor)
    trading = int((step_slice["action"] == Action.TRADE).sum()) if not step_slice.empty else 0
    waiting = int((step_slice["action"] == Action.PENDING).sum()) if not step_slice.empty else 0
    duty = sim.get_duty(cursor)
    per_week = calendar["steps_per_week"]
    st.caption(
        f"**Week {cursor // per_week + 1}, step {cursor}** — {trading} account(s) trading, "
        f"{waiting} bought and waiting to start · Tier 1: "
        f"{len(duty['trading'])} of {len(duty['occupied'])} seats on duty, "
        f"{len(duty['resting'])} resting")

    # The cell grain is one trade, so a long run is scrolled, not squashed.
    window = readable_window(calendar["total_steps"], cursor)
    if window != (0, calendar["total_steps"] - 1):
        st.caption(f"Showing steps {window[0]}–{window[1]} of {calendar['total_steps']}; "
                   "the window follows the cursor.")
    st.altair_chart(
        rotation_calendar(calendar, cursor=cursor, window=window,
                          pipeline_first=panel.display.pipeline_first),
        use_container_width=True, key="rotation_calendar_chart")

    left, right = st.columns([2, 3])
    with left:
        st.markdown(f"**Live at step {cursor}** — select a row to trace that account")
        if step_slice.empty:
            st.caption("Nothing was trading at this step.")
        else:
            view = step_slice.copy()
            view["account"] = "A" + view["account_id"].astype(str)
            view["tier"] = view["tier"].map(palette.PHASE_LABEL).fillna(view["tier"])
            view["action"] = view["action"].map(Action.LABEL).fillna(view["action"])
            view["balance"] = view["balance"].map("${:,.0f}".format)
            view["pnl"] = view["pnl"].map("{:+,.0f}".format)
            view["pct_of_target"] = view["pct_of_target"].map("{:.0f}%".format)
            # Row selection is the drill-down: Streamlit rejects on_select for
            # layered Altair charts, so the grid itself cannot be the click target.
            picked = st.dataframe(
                view[["account", "tier", "action", "pnl", "balance", "pct_of_target", "regime"]]
                .rename(columns={"pct_of_target": "of target", "pnl": "P&L", "regime": "note"}),
                use_container_width=True, hide_index=True, height=240,
                key="step_slice_table", on_select="rerun", selection_mode="single-row")
            rows = (picked.get("selection", {}) or {}).get("rows", []) if isinstance(picked, dict) else []
            if rows:
                chosen = int(step_slice.iloc[rows[0]]["account_id"])
                # Apply only on change, so a stale selection cannot override the
                # Inspector's own dropdown on every rerun.
                if chosen != st.session_state.grid_pick:
                    st.session_state.grid_pick = chosen
                    st.session_state.inspect_account = chosen
                    st.rerun()
    with right:
        st.caption(
            "**A row is a seat, not an account.** Each tier holds a fixed number of seats; when "
            "an account is binned the row goes quiet until a replacement is seated in it. The "
            "staircase down the left of each band is the deployment ladder — one week between "
            "entries — and the duty phase comes from the *seat*, so the seats rest in turn "
            "rather than the whole fleet resting together. An account that progresses reappears "
            "in the band above. ◆ locked a payout · ✕ binned · ▲ passed to the next tier."
        )
        seats = calendar["seats"]
        st.caption("Seats — " + " · ".join(
            f"{BAND_TITLE[t]}: {seats.get(t, 0)}" for t in Phase.ORDER) +
            ". Every seat draws a row whether or not anyone is in it.")

        if duty["occupied"]:
            st.caption(
                f"**Revolving door at step {cursor}** — on duty: "
                + ", ".join(f"S{i + 1}" for i in duty["trading"]) +
                (" · resting: " + ", ".join(f"S{i + 1}" for i in duty["resting"])
                 if duty["resting"] else " · nobody resting"))

        turnover = seating.groupby("tier").size().to_dict()
        with st.expander("🪑 Seat history — who sat where", expanded=False):
            st.caption(" · ".join(f"{palette.PHASE_LABEL[t]}: {turnover.get(t, 0)} tenancies"
                                  for t in Phase.ORDER))
            st.dataframe(
                seating[["tier", "seat", "account_id", "from_step", "to_step", "exit_reason"]]
                .rename(columns={"account_id": "account", "from_step": "seated at",
                                 "to_step": "left at", "exit_reason": "left because"}),
                use_container_width=True, hide_index=True, height=260)

        ids = sorted(seating["account_id"].unique().tolist())
        if ids:
            default = (ids.index(st.session_state.inspect_account)
                       if st.session_state.inspect_account in ids else 0)
            traced = st.selectbox("Trace an account", ids, index=default,
                                  format_func=lambda value: f"A{value}", key="trace_pick")
            if traced != st.session_state.inspect_account:
                st.session_state.inspect_account = int(traced)

    if st.session_state.inspect_account is not None:
        chosen_id = int(st.session_state.inspect_account)
        with st.expander(f"🔬 A{chosen_id} — full trace", expanded=True):
            trace = sim.get_account_trace(chosen_id)
            if trace["account"] is None or trace["trades"].empty:
                st.caption(f"A{chosen_id} has not traded yet.")
            else:
                st.plotly_chart(charts.account_balance(trace, sim.config),
                                use_container_width=True, key="inline_account_balance")
                if not trace["transitions"].empty:
                    st.dataframe(
                        trace["transitions"][["step", "phase_at_trade", "status_before",
                                              "status_after", "reason", "pnl", "raw_balance_after"]],
                        use_container_width=True, hide_index=True)


def funnel_tab(funnel) -> None:
    if funnel["entered"] == 0:
        st.info("No accounts purchased yet — step the simulation.")
        return
    blown = funnel["blown_p1"] + funnel["blown_p2"] + funnel["blown_funded"]
    st.plotly_chart(charts.funnel_sankey(funnel), use_container_width=True)
    st.markdown("##### Stage-by-stage (the table twin)")
    st.dataframe(charts.funnel_table(funnel), use_container_width=True, hide_index=True)
    st.caption(
        f"Of {funnel['entered']} accounts purchased, {funnel['paid_accounts']} ever locked a "
        f"payout ({funnel['paid_rate']:.1%}) and {blown} blew up. Conservation check: "
        f"{'✅ passed' if funnel['conserved'] else '❌ FAILED'}.")


def money_tab(cash_df, equity_df, starting_bankroll: float) -> None:
    if cash_df.empty:
        st.info("No cash movements yet.")
    else:
        st.plotly_chart(charts.money_waterfall(cash_df, starting_bankroll),
                        use_container_width=True)
    if not equity_df.empty:
        st.plotly_chart(charts.equity_curves(equity_df), use_container_width=True)


def distribution_tab() -> None:
    if st.session_state.mc_results is None:
        st.info("Run a Multi-Sim from the sidebar to see the outcome distribution across N runs.")
        return
    frame = st.session_state.mc_results
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Median Payouts", f"${frame['Locked Payouts'].median():,.0f}")
    m2.metric("5th Percentile", f"${frame['Locked Payouts'].quantile(0.05):,.0f}",
              help="The staggering shows up here, not in the median.")
    m3.metric("95th Percentile", f"${frame['Locked Payouts'].quantile(0.95):,.0f}")
    m4.metric("Runs paying $0", f"{int((frame['Locked Payouts'] <= 0).sum())} / {len(frame)}",
              help="The number that decides whether the ladder is doing its job.")
    st.plotly_chart(charts.outcome_distribution(frame["Locked Payouts"], "Locked Payouts"),
                    use_container_width=True)
    st.dataframe(frame.sort_values("Locked Payouts", ascending=False),
                 use_container_width=True, hide_index=True)


def account_matrix(accounts) -> None:
    st.markdown("---")
    st.markdown("### Account Matrix")
    if not accounts:
        return
    frame = pd.DataFrame([a.__dict__ for a in accounts])
    frame["waited"] = frame["start_step"] - frame["purchased_step"]
    cols = ["account_id", "phase", "status", "purchased_step", "start_step", "waited",
            "rotation_offset", "trade_count", "balance", "locked_payout", "wins", "losses",
            "max_drawdown_pct"]
    st.dataframe(
        frame[cols].style.format({
            "balance": "${:,.2f}", "locked_payout": "${:,.2f}", "max_drawdown_pct": "{:.1%}"}),
        use_container_width=True, hide_index=True)


# ===========================================================================
# Page
# ===========================================================================
def main() -> None:
    st.set_page_config(page_title="WWA Simulator", layout="wide",
                       initial_sidebar_state="expanded")
    for key, default in SESSION_DEFAULTS.items():
        st.session_state.setdefault(key, default)

    panel = sidebar.render()

    def reset() -> None:
        # Interactive runs are deliberately NOT reproducible; only the Multi-Sim
        # path uses a deterministic seed.
        st.session_state.simulator = WWASimulator(panel.config(random.randint(1, 999999)))
        st.session_state.inspect_account = None
        st.session_state.grid_pick = None
        st.session_state.loaded_run = None

    if st.sidebar.button("🔄 Reset / Apply Settings", type="primary") \
            or st.session_state.simulator is None:
        reset()

    sim = st.session_state.simulator
    # A run read back from the ledger has no market stream behind it, so it
    # cannot be advanced. Guard the transport rather than letting step() raise.
    # Duck-typed, never isinstance: under some entry points the engine module can
    # load twice and an isinstance guard would quietly report False.
    read_only = getattr(sim, "read_only", False)

    transport(read_only, panel)
    run_library(read_only)

    state = sim.get_state()
    diag = sim.get_diagnostics()
    funnel = sim.get_funnel()
    trade_df = sim.get_trades()
    equity_df = pd.DataFrame([e.__dict__ for e in state["equity_events"]])
    cash_df = pd.DataFrame([c.__dict__ for c in state["cash_events"]])

    command_deck(sim, panel, state, funnel, diag, read_only)
    st.markdown("---")

    names = ["🗓 Rotation Calendar", "🔻 Lifecycle Funnel", "💵 Money", "📈 Distribution"]
    if panel.analyst:
        names += ["🔀 Market & Diversification", "🔬 Account Inspector", "📋 Trade Log"]
    tabs = st.tabs(names)

    with tabs[0]:
        calendar_tab(sim, panel, state)
    with tabs[1]:
        funnel_tab(funnel)
    with tabs[2]:
        money_tab(cash_df, equity_df, float(sim.config.initial_fee_bankroll))
    with tabs[3]:
        distribution_tab()

    if panel.analyst:
        with tabs[4]:
            diversification_tab(sim, trade_df)
        with tabs[5]:
            inspector_tab(sim, state["accounts"])
        with tabs[6]:
            trade_log_tab(trade_df)

    account_matrix(state["accounts"])


def diversification_tab(sim, trade_df) -> None:
    if trade_df.empty:
        st.info("No trades yet.")
        return
    st.plotly_chart(charts.deployment_overlap(trade_df), use_container_width=True)
    st.plotly_chart(charts.regime_ribbon(trade_df), use_container_width=True)
    st.plotly_chart(charts.correlation_heatmap(sim.get_correlation_matrix()),
                    use_container_width=True)


def inspector_tab(sim, accounts) -> None:
    if not accounts:
        st.info("No accounts yet.")
        return
    ids = sorted(a.account_id for a in accounts)
    # Lookup rather than a generator: the stored selection can name an account
    # that no longer exists after a reset, and next() would raise.
    status_by_id = {a.account_id: a.status for a in accounts}

    def label(account_id: int) -> str:
        status = status_by_id.get(account_id, "unknown")
        return f"A{account_id} — {palette.STATUS_ICON.get(status, '●')} {status}"

    index = ids.index(st.session_state.inspect_account) \
        if st.session_state.inspect_account in ids else len(ids) - 1
    chosen = st.selectbox("Account to trace", ids, index=index, format_func=label)
    st.session_state.inspect_account = chosen
    trace = sim.get_account_trace(chosen)
    account = trace["account"]

    a1, a2, a3, a4 = st.columns(4)
    a1.metric("Balance", f"${account.balance:,.0f}")
    a2.metric("Total Paid Out", f"${account.total_payout:,.0f}")
    a3.metric("Record (W/L)", f"{account.wins} / {account.losses}")
    a4.metric("Max Drawdown", f"{account.max_drawdown_pct * 100:.1f}%")
    st.caption(f"Bought at step {account.purchased_step}, scheduled to start at "
               f"{account.start_step} — {account.wait_steps} step(s) on the shelf.")

    st.plotly_chart(charts.account_balance(trace, sim.config),
                    use_container_width=True, key="inspector_account_balance")

    st.markdown("##### State changes")
    transitions = trace["transitions"]
    if transitions.empty:
        st.caption("This account never changed state.")
    else:
        st.dataframe(
            transitions[["step", "status_before", "status_after", "reason", "pnl", "balance_after"]]
            .rename(columns={"status_before": "from", "status_after": "to"}),
            use_container_width=True, hide_index=True)

    st.markdown("##### Every trade this account took")
    if trace["trades"].empty:
        st.caption("This account has not traded yet.")
    else:
        cols = ["step", "phase", "was_trade_taken", "win", "rr", "risk_amount",
                "pnl", "balance_after", "reason", "regime"]
        st.dataframe(trace["trades"][cols].sort_values("step", ascending=False),
                     use_container_width=True, hide_index=True)


def trade_log_tab(trade_df) -> None:
    if trade_df.empty:
        st.info("No trades yet.")
        return
    f1, f2, f3 = st.columns(3)
    phases = sorted(trade_df["phase"].unique())
    reasons = sorted(trade_df["reason"].unique())
    phase_filter = f1.multiselect("Phase", phases, default=phases)
    reason_filter = f2.multiselect("Reason", reasons, default=reasons)
    top = max(int(trade_df["step"].max()), 1)
    lo, hi = f3.slider("Step range", 0, top, (0, top))
    view = trade_df[trade_df["phase"].isin(phase_filter)
                    & trade_df["reason"].isin(reason_filter)
                    & trade_df["step"].between(lo, hi)]
    st.caption(f"{len(view):,} of {len(trade_df):,} events — includes skipped and "
               "rotation-rest rows.")
    cols = ["step", "account_id", "phase", "was_trade_taken", "win", "rr", "risk_amount",
            "pnl", "balance_after", "locked_payout", "reason", "regime"]
    st.dataframe(view[cols].sort_values(["step", "account_id"], ascending=[False, True]),
                 use_container_width=True, hide_index=True)
    st.download_button("Download filtered log (CSV)", view.to_csv(index=False),
                       "wwa_trade_log.csv", "text/csv")


if __name__ == "__main__":
    main()
