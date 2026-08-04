import random
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

# Resolve the engine relative to this file so the dashboard runs from any cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import grid as gridviz   # the tier grid, built on Vega-Lite
import store
import viz               # every other chart, built on Plotly
from wwa_engine import WWASimulator, SimulationConfig

st.set_page_config(page_title="WWA Simulator", layout="wide", initial_sidebar_state="expanded")

# --- INITIALIZATION ---
for key, default in [("simulator", None), ("mc_results", None), ("inspect_account", None),
                     ("grid_pick", None), ("loaded_run", None)]:
    if key not in st.session_state:
        st.session_state[key] = default


@st.cache_resource
def get_store() -> store.RunStore:
    """One ledger per process. Cached because opening it runs the migration."""
    return store.RunStore()

# =========================================================================
# SIDEBAR
# =========================================================================
st.sidebar.title("WWA Simulator Cockpit")

mode = st.sidebar.radio(
    "View mode", ["Executive", "Analyst"], horizontal=True,
    help="Executive shows the headline flow. Analyst adds market windows, correlation, per-account tracing and the raw log.",
)
analyst = mode == "Analyst"

with st.sidebar.expander("Strategy Parameters", expanded=True):
    profile_sel = st.selectbox("Profile Focus", ["declining", "breakeven", "profitable", "rocket", "flatline"], index=0)
    win_prob = st.slider("Win Probability (%)", min_value=1.0, max_value=99.0, value=40.0, step=1.0) / 100.0
    rr_mean = st.slider("Reward:Risk Mean", min_value=0.5, max_value=5.0, value=2.0, step=0.1)

    st.markdown("##### Risk Management")
    p1_risk = st.slider("Phase 1 Risk (%)", min_value=0.1, max_value=5.0, value=2.0, step=0.1)
    p2_risk = st.slider("Phase 2 Risk (%)", min_value=0.1, max_value=5.0, value=1.0, step=0.1)
    funded_risk = st.slider("Funded Risk (%)", min_value=0.1, max_value=5.0, value=1.0, step=0.1)

with st.sidebar.expander("Architecture", expanded=False):
    initial_bankroll = st.number_input("Starting Bankroll", value=2500)
    eval_fee = st.number_input("Eval Fee Cost", value=500)
    funded_lock_pct = st.slider("Funded Lock Payout (%)", min_value=1.0, max_value=10.0, value=3.0, step=0.5)
    max_concurrent_funded = st.slider("Max Concurrent Funded", min_value=1, max_value=10, value=5)
    st.caption(
        "Evaluations run in parallel up to these caps. 1 / 1 is the original "
        "strictly-sequential factory — raising them widens throughput *and* "
        "eval-fee burn, so a low bankroll becomes the real constraint."
    )
    initial_accounts = st.slider(
        "Accounts bought at the start", min_value=1, max_value=10, value=5,
        help="Fees are paid together at step 0, but the accounts START on a ladder — "
             "one every 'Trades between deployments'. Owning five evaluations does not "
             "mean trading all five on day one; starting them together makes them one "
             "account wearing five hats, since co-live accounts share every trade.",
    )
    max_concurrent_p1 = st.slider("Max Concurrent Phase 1", min_value=1, max_value=10, value=5)
    max_concurrent_p2 = st.slider("Max Concurrent Phase 2", min_value=1, max_value=10, value=3)
    p2_buffer_cap = st.slider("Phase 2 buffer depth", min_value=1, max_value=20, value=5,
                              help="Accounts that passed P1 and are queued for a P2 slot.")
    funded_buffer_cap = st.slider("Funded buffer depth", min_value=1, max_value=20, value=5,
                                  help="Accounts that passed P2 and are queued for a funded slot.")
    rr_max = st.slider("Max R:R per trade", min_value=2.0, max_value=15.0, value=5.0, step=0.5,
                       help="Caps the fat tail. At 15 a single 2%-risk winner is +30% and can "
                           "clear a whole evaluation on one trade.")

with st.sidebar.expander("Revolving Door Deployment", expanded=True):
    st.caption(
        "The trader runs ONE trade stream, and **every account live on a step "
        "takes that step's trade** — same win, same R. Diversification can only "
        "come from accounts *not* overlapping: staggered deployment, so lifetimes "
        "cover different stretches of the run, and duty-cycle rotation, so co-live "
        "accounts sit out different steps."
    )
    stagger_enabled = st.checkbox("Stagger replacement deployments", value=True)
    stagger_trades = st.slider(
        "Trades between deployments", min_value=0, max_value=60, value=25, step=5,
        help="Minimum gap before the next replacement evaluation is bought. 0 = auto "
             "(one trading week). Off means replacements refill instantly and the whole "
             "fleet ends up on the same stretch of market.",
        disabled=not stagger_enabled,
    )
    use_rotation = st.checkbox("Duty-cycle rotation (4 ON / 1 OFF)", value=True)
    rot_on = st.slider("Trades ON", min_value=1, max_value=60, value=20, disabled=not use_rotation)
    rot_off = st.slider("Trades OFF", min_value=1, max_value=30, value=5, disabled=not use_rotation)
    exec_noise = st.slider(
        "Execution dispersion (R jitter)", min_value=0.0, max_value=0.5, value=0.05, step=0.01,
        help="Per-account fill slippage. Win/loss is always identical across co-live accounts — "
             "this only varies how much R a shared winner realises on each fill. Set 0 for "
             "perfect copies.",
    )

with st.sidebar.expander("Simulation Duration", expanded=False):
    total_cycles = st.number_input("Total Cycles", value=3, min_value=1, max_value=20)
    trades_per_cycle = st.number_input("Trades per Cycle", value=50, min_value=10, max_value=500)

with st.sidebar.expander("Monte Carlo Settings", expanded=False):
    mc_runs = st.number_input("Multi-Run Count (N)", value=10, min_value=2, max_value=200)
    mc_seed_base = st.number_input("Seed Base", value=42)
    save_batch = st.checkbox("Save each run to the ledger", value=False,
                             help="Persists all N runs so the batch can be reopened and compared later.")
    batch_label = st.text_input("Batch label", value="", disabled=not save_batch,
                                placeholder="e.g. caps 3/3, stagger 25")

with st.sidebar.expander("Display", expanded=False):
    max_lanes_per_band = st.slider("Max lanes per band", min_value=2, max_value=40, value=12,
                                   help="Rows within one tier. Boxes beyond this are counted, never silently dropped.")
    lane_pad = st.slider("Lane padding (steps)", min_value=0, max_value=10, value=2,
                         help="Clear space required between two boxes before they share a lane.")
    show_trades = st.checkbox("Show individual trades", value=True,
                              help="Draw every trade as a square inside its box. Auto-hidden at high density.")
    gap_threshold = st.slider("Gap threshold (trades)", min_value=1, max_value=40, value=10,
                              help="A pause longer than this splits a box, so buffer waits and rotation rests show as gaps.")


def build_config(seed: int) -> SimulationConfig:
    """Single source of truth for the config, shared by the live simulator and
    the multi-run batch so the two can never drift apart."""
    return SimulationConfig(
        profile=profile_sel, seed=seed, cycles=total_cycles, trades_per_cycle=trades_per_cycle, trades_per_day=5,
        max_concurrent_funded=max_concurrent_funded, accounts_per_rotation=12, initial_fee_bankroll=initial_bankroll, eval_fee=eval_fee,
        eval_start_balance=100000.0, eval_p1_target_pct=10.0, eval_p2_target_pct=5.0, eval_fail_pct=10.0,
        funded_start_balance=100000.0, funded_lock_pct=funded_lock_pct, funded_fail_pct=5.0,
        funded_risk_pct=funded_risk, eval_p1_risk_pct=p1_risk, eval_p2_risk_pct=p2_risk, loss_risk_multiplier=1.22, max_risk_pct=3.5,
        trade_acceptance=0.88, common_shock_std=0.03, idiosyncratic_shock_std=0.05,
        rr_mean=rr_mean, rr_std=0.75, rr_min=0.2, rr_max=rr_max, win_prob=win_prob, regime_switch_prob=0.02,
        profit_reset_after_lock=True, max_cycles_without_replacement=1,
        output_dir=Path("./artifacts/wwa_dashboard"), generate_sweep=False,
        sweep_rr_min=0.8, sweep_rr_max=5.0, sweep_rr_steps=10, sweep_win_min=0.25, sweep_win_max=0.7, sweep_win_steps=10,
        monte_carlo_runs=100, monte_carlo_trades=150, monte_carlo_accounts=10,
        stagger_enabled=stagger_enabled,
        stagger_trades=stagger_trades if stagger_enabled else 0,
        rotation_on_trades=rot_on if use_rotation else 0,
        rotation_off_trades=rot_off if use_rotation else 0,
        execution_noise_std=exec_noise,
        initial_accounts=initial_accounts,
        max_concurrent_p1=max_concurrent_p1,
        max_concurrent_p2=max_concurrent_p2,
        p2_buffer_cap=p2_buffer_cap,
        funded_buffer_cap=funded_buffer_cap,
    )


def init_simulator():
    st.session_state.simulator = WWASimulator(build_config(random.randint(1, 999999)))
    st.session_state.inspect_account = None
    st.session_state.grid_pick = None
    st.session_state.loaded_run = None


if st.sidebar.button("🔄 Reset / Apply Settings", type="primary") or st.session_state.simulator is None:
    init_simulator()

# A run read back from the ledger has no market stream behind it, so it cannot
# be advanced. Guard the transport rather than letting step() raise.
read_only = getattr(st.session_state.simulator, "read_only", False)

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
    mc_data = []
    progress_text = st.sidebar.empty()
    progress_bar = st.sidebar.progress(0)
    for i in range(mc_runs):
        progress_text.text(f"Running iteration {i+1}/{mc_runs}...")
        temp_sim = WWASimulator(build_config(mc_seed_base + i))
        temp_sim.run_all()
        s = temp_sim.get_state()
        diag = temp_sim.get_diagnostics()
        funnel = temp_sim.get_funnel()
        if save_batch:
            get_store().save_run(
                temp_sim, label=f"{batch_label or 'multi-sim'} #{i + 1}",
                metrics={"net_equity": s["net_equity"],
                         "locked_payout_total": s["locked_payout_total"],
                         "avg_pairwise_correlation": diag["avg_pairwise_correlation"],
                         "paid_rate": funnel["paid_rate"]},
            )
        mc_data.append({
            "Run": i + 1,
            "Net Equity": s["net_equity"],
            "Locked Payouts": s["locked_payout_total"],
            "Bankroll": s["bankroll"],
            "Accts Purchased": funnel["entered"],
            "Accts Funded": funnel["passed_p2"],
            "Accts Blown": funnel["blown_p1"] + funnel["blown_p2"] + funnel["blown_funded"],
            "Accts Paid": funnel["paid_accounts"],
            "Paid Rate (%)": funnel["paid_rate"] * 100,
            "Avg Correlation": diag["avg_pairwise_correlation"],
            "Effective Accts": diag["effective_accounts"],
        })
        progress_bar.progress((i + 1) / mc_runs)
    st.session_state.mc_results = pd.DataFrame(mc_data)
    progress_text.text("Multi-Sim Complete!")
    progress_bar.empty()

# --- Run library: the durable ledger --------------------------------------
with st.sidebar.expander("💾 Run Library", expanded=False):
    st.caption("Runs are computed in memory and saved here on demand. Simulated and "
               "live runs share one schema, so the same charts render either.")
    run_store = get_store()
    save_label = st.text_input("Label for this run", value="", placeholder="e.g. caps 3/3 baseline")
    if st.button("💾 Save current run", disabled=read_only, use_container_width=True):
        current = st.session_state.simulator
        current_state = current.get_state()
        current_diag = current.get_diagnostics()
        saved_id = run_store.save_run(
            current, label=save_label or None,
            metrics={"net_equity": current_state["net_equity"],
                     "locked_payout_total": current_state["locked_payout_total"],
                     "bankroll": current_state["bankroll"],
                     "avg_pairwise_correlation": current_diag["avg_pairwise_correlation"],
                     "realized_r_per_trade": current_diag["realized_r_per_trade"]},
        )
        st.success(f"Saved {saved_id[:8]}")

    catalogue = run_store.list_runs(limit=100)
    if catalogue.empty:
        st.caption("Nothing saved yet.")
    else:
        def describe(run_id: str) -> str:
            row = catalogue.loc[catalogue["run_id"] == run_id].iloc[0]
            name = row["label"] or row["run_id"][:8]
            return f"{name} · seed {row['seed']} · {row['events']} events · {row['created_at'][:16]}"

        picked_run = st.selectbox("Stored runs", catalogue["run_id"].tolist(),
                                  format_func=describe, label_visibility="collapsed")
        load_col, drop_col = st.columns(2)
        if load_col.button("📂 Load", use_container_width=True):
            st.session_state.simulator = run_store.load_run(picked_run)
            st.session_state.loaded_run = describe(picked_run)
            st.session_state.inspect_account = None
            st.session_state.grid_pick = None
            st.session_state.pop("cursor", None)
            st.rerun()
        if drop_col.button("🗑 Delete", use_container_width=True):
            run_store.delete_run(picked_run)
            st.rerun()

# =========================================================================
# DATA (engine caches these; the dashboard is a thin renderer)
# =========================================================================
sim = st.session_state.simulator
state_data = sim.get_state()
diag = sim.get_diagnostics()
funnel = sim.get_funnel()
trade_df = sim.get_trades()
equity_df = pd.DataFrame([e.__dict__ for e in state_data["equity_events"]])
cash_df = pd.DataFrame([c.__dict__ for c in state_data["cash_events"]])
accounts = state_data["accounts"]
accounts_df = pd.DataFrame([a.__dict__ for a in accounts])

# =========================================================================
# L0 - COMMAND DECK
# =========================================================================
st.title(f"WWA Simulator — step {state_data['current_step']} / {state_data['total_steps']}")

if read_only:
    st.info(f"📂 Stored run: **{st.session_state.loaded_run}** — every chart below is rebuilt "
            "from the ledger by the same engine methods that render a live run.")
    dropped = getattr(sim, "meta", {}).get("unknown_config_fields") or []
    if dropped:
        st.warning("This run was saved by a newer build. Config fields this code cannot model "
                   f"were dropped: {', '.join(dropped)}. Comparisons against it may not be like-for-like.")

blown_total = funnel["blown_p1"] + funnel["blown_p2"] + funnel["blown_funded"]
k1, k2, k3, k4 = st.columns(4)
k1.metric("Net Equity", f"${state_data['net_equity']:,.0f}",
          help="Note: double-counts payouts (added to bankroll AND locked total).")
k2.metric("Locked Payouts", f"${state_data['locked_payout_total']:,.0f}")
k3.metric("Fee Bankroll", f"${state_data['bankroll']:,.0f}")
k4.metric("Accounts Paid / Bought", f"{funnel['paid_accounts']} / {funnel['entered']}",
          delta=f"{blown_total} blown", delta_color="inverse")

# Capacity strip -- denominators are the configured concurrency caps.
p1_active = sum(1 for a in accounts if a.status == "eval1")
p2_active = sum(1 for a in accounts if a.status == "eval2")
funded_active = sum(1 for a in accounts if a.status == "funded")
c1, c2, c3, c4 = st.columns(4)
c1.metric("Phase 1", f"{p1_active} / {max_concurrent_p1}",
          help="Evaluations trading in parallel. Bankroll can bind before this cap does.")
c2.metric("Phase 2", f"{p2_active} / {max_concurrent_p2}")
c3.metric("Funded Fleet", f"{funded_active} / {max_concurrent_funded}")
c4.metric("Queues (P2 / Funded)", f"{state_data['p2_waiting_count']} / {state_data['funded_waiting_count']}",
          help=f"Passed accounts waiting for a slot. Buffer caps: {p2_buffer_cap} / {funded_buffer_cap}.")

if not funnel["conserved"]:
    st.error(f"Funnel conservation check FAILED: {funnel['conservation_detail']}. The lifecycle chart may be wrong.")

# --- Diversification health check ---
corr = diag["avg_pairwise_correlation"]
eff_n = diag["effective_accounts"]
with st.container():
    st.markdown("#### 🔀 Revolving Door Health Check")
    overlap = diag["avg_lifetime_overlap"]
    d1, d2, d3, d4 = st.columns(4)
    d1.metric("Lifetime Overlap", "n/a" if pd.isna(overlap) else f"{overlap:.1%}",
              help="Share of the average account's trading life spent live alongside another account. "
                   "Co-live accounts take the SAME trade, so this — not return correlation — is what "
                   "decides whether the fleet is diversified.")
    d2.metric("Effective Accounts", "n/a" if pd.isna(eff_n) else f"{eff_n:.1f} of {diag['compared_accounts']}",
              help="Derived from lifetime overlap. 1.0 means the fleet behaves as a single account.")
    d3.metric("Accounts per Trade", f"{diag['avg_concurrent_accounts']:.1f}",
              help="Mean accounts taking the SAME trade at the same step. Every account live on a "
                   f"step shares its outcome, so this drives correlation. Deployment stagger = "
                   f"{diag['stagger_trades']} trades.")
    d4.metric("Realized Edge", "n/a" if pd.isna(diag["realized_r_per_trade"]) else f"{diag['realized_r_per_trade']:+.3f} R",
              help="Actual per-trade expectancy in R. Check against the profile label before trusting any payout figure.")

    if not pd.isna(overlap):
        if overlap > 0.6:
            st.error(f"Accounts overlap {overlap:.0%} of their lives (≈{eff_n:.1f} independent of "
                     f"{diag['compared_accounts']}). They take the same trades, so the fleet is one "
                     "account many times over. Buy fewer at once, or raise the deployment stagger.")
        elif overlap > 0.3:
            st.warning(f"Accounts overlap {overlap:.0%} of their lives — partial diversification. "
                       "Raise the deployment stagger or lower the concurrency caps.")
        else:
            st.success(f"Accounts overlap only {overlap:.0%} of their lives across "
                       f"{diag['compared_accounts']} accounts (≈{eff_n:.1f} independent). The fleet "
                       "genuinely revolves — accounts take turns rather than clone each other.")

    if not pd.isna(corr) and corr < 0.8:
        st.error(f"Model invariant broken: co-live accounts agree only {corr:+.2f} of the time. "
                 "One trader placing one trade must give every live account the same result.")

    if not pd.isna(diag["realized_r_per_trade"]) and diag["realized_r_per_trade"] > 0.02:
        st.info(f"This trader's realized edge is {diag['realized_r_per_trade']:+.3f} R per trade "
                f"(win rate {diag['realized_win_rate']:.1%}) — a **profitable** trader. These payouts therefore do not "
                "demonstrate that structure alone extracts money. Lower win probability / R:R to test the zero-EV claim.")

st.markdown("---")

# =========================================================================
# TABS
# =========================================================================
tab_names = ["🏭 Tier Grid", "🔻 Lifecycle Funnel", "💵 Money", "📈 Distribution"]
if analyst:
    tab_names += ["🔀 Market & Diversification", "🔬 Account Inspector", "📋 Trade Log"]
tabs = st.tabs(tab_names)

# --- L2b: Tier grid — the whole machine -----------------------------------
with tabs[0]:
    grid_data = sim.get_tier_grid(gap_threshold=gap_threshold, pad=lane_pad,
                                  max_lanes_per_band=max_lanes_per_band)
    boxes = grid_data["boxes"]
    if boxes.empty:
        st.info("No trading activity yet — step the simulation.")
    else:
        last_step = max(int(state_data["current_step"]) - 1, 0)
        # Buttons write the cursor; the slider is rendered from it and has no key
        # of its own, so the two controls can never fight over ownership.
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
                "Step cursor", min_value=0, max_value=last_step,
                value=st.session_state.cursor,
                help="Highlights one column. Boxes crossing it stay lit; everything else recedes.",
            )
        cursor = int(st.session_state.cursor)

        step_slice = sim.get_step_slice(cursor)
        live_now = int((step_slice["action"] == "trade").sum()) if not step_slice.empty else 0
        st.caption(f"**Step {cursor}** — {live_now} account(s) trading · "
                   f"{int(grid_data['boxes']['trades'].sum()):,} trades in {len(grid_data['boxes'])} blocks")
        st.altair_chart(
            gridviz.tier_grid(grid_data, cursor=cursor, show_trades=show_trades),
            use_container_width=True, key="tier_grid_chart",
        )

        left, right = st.columns([2, 3])
        with left:
            st.markdown(f"**Live at step {cursor}** — select a row to trace that account")
            if step_slice.empty:
                st.caption("Nothing was trading at this step.")
            else:
                display = step_slice.copy()
                display["account"] = "A" + display["account_id"].astype(str)
                display["tier"] = display["tier"].map(viz.PHASE_LABEL).fillna(display["tier"])
                display["balance"] = display["balance"].map("${:,.0f}".format)
                display["pnl"] = display["pnl"].map("{:+,.0f}".format)
                display["pct_of_target"] = display["pct_of_target"].map("{:.0f}%".format)
                # Row selection is the drill-down: Streamlit rejects on_select
                # for layered Altair charts, so the grid itself cannot be the
                # click target.
                picked_rows = st.dataframe(
                    display[["account", "tier", "action", "pnl", "balance", "pct_of_target", "regime"]]
                    .rename(columns={"pct_of_target": "of target", "pnl": "P&L"}),
                    use_container_width=True, hide_index=True, height=240,
                    key="step_slice_table", on_select="rerun", selection_mode="single-row",
                )
                rows = (picked_rows.get("selection", {}) or {}).get("rows", []) \
                    if isinstance(picked_rows, dict) else []
                if rows:
                    chosen = int(step_slice.iloc[rows[0]]["account_id"])
                    # Apply only on change, so a stale selection cannot override
                    # the Inspector's own dropdown on every rerun.
                    if chosen != st.session_state.grid_pick:
                        st.session_state.grid_pick = chosen
                        st.session_state.inspect_account = chosen
                        st.rerun()
        with right:
            st.caption(
                "**Bands are the pipeline stages.** A box is one stretch of active trading by one "
                "account inside one stage — an account that progresses appears again in the band below, "
                "so you watch it fall down the page. Gaps are buffer waits and rotation rests. "
                "The light underline inside each box is progress toward that stage's target."
            )
            over = {tier: n for tier, n in grid_data["overflow"].items() if n}
            if over:
                st.warning("Lane cap hit — boxes not drawn: "
                           + ", ".join(f"{viz.PHASE_LABEL[t]} {n}" for t, n in over.items())
                           + ". Raise 'Max lanes per band' under Display.")
            st.caption("Lanes in use — "
                       + " · ".join(f"{viz.PHASE_LABEL[t]}: {grid_data['lanes'].get(t, 0)}"
                                    for t in ["eval1", "eval2", "funded"])
                       + ". A band's height is how parallel that stage actually is.")

            account_ids = sorted(boxes["account_id"].unique().tolist())
            default = (account_ids.index(st.session_state.inspect_account)
                       if st.session_state.inspect_account in account_ids else 0)
            traced = st.selectbox("Trace an account", account_ids, index=default,
                                  format_func=lambda value: f"A{value}", key="trace_pick")
            if traced != st.session_state.inspect_account:
                st.session_state.inspect_account = int(traced)

    if not boxes.empty and st.session_state.inspect_account is not None:
        chosen_id = int(st.session_state.inspect_account)
        with st.expander(f"🔬 A{chosen_id} — full trace", expanded=True):
            trace = sim.get_account_trace(chosen_id)
            if trace["account"] is None or trace["trades"].empty:
                st.caption(f"No trades recorded for A{chosen_id}.")
            else:
                st.plotly_chart(viz.account_balance(trace, sim.config),
                                use_container_width=True, key="inline_account_balance")
                if not trace["transitions"].empty:
                    st.dataframe(
                        trace["transitions"][["step", "phase_at_trade", "status_before",
                                              "status_after", "reason", "pnl", "raw_balance_after"]],
                        use_container_width=True, hide_index=True,
                    )

# --- L1: Lifecycle funnel -------------------------------------------------
with tabs[1]:
    if funnel["entered"] == 0:
        st.info("No accounts purchased yet — step the simulation.")
    else:
        st.plotly_chart(viz.funnel_sankey(funnel), use_container_width=True)
        st.markdown("##### Stage-by-stage (the table twin)")
        st.dataframe(viz.funnel_table(funnel), use_container_width=True, hide_index=True)
        st.caption(
            f"Of {funnel['entered']} accounts purchased, {funnel['paid_accounts']} ever locked a payout "
            f"({funnel['paid_rate']:.1%}) and {blown_total} blew up. Conservation check: "
            f"{'✅ passed' if funnel['conserved'] else '❌ FAILED'}."
        )

# --- L3: Money ------------------------------------------------------------
with tabs[2]:
    if cash_df.empty:
        st.info("No cash movements yet.")
    else:
        st.plotly_chart(viz.money_waterfall(cash_df, float(initial_bankroll)), use_container_width=True)
    if not equity_df.empty:
        st.plotly_chart(viz.equity_curves(equity_df), use_container_width=True)

# --- L7: Distribution -----------------------------------------------------
with tabs[3]:
    if st.session_state.mc_results is None:
        st.info("Run a Multi-Sim from the sidebar to see the outcome distribution across N runs.")
    else:
        mcdf = st.session_state.mc_results
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Median Payouts", f"${mcdf['Locked Payouts'].median():,.0f}")
        m2.metric("5th Percentile", f"${mcdf['Locked Payouts'].quantile(0.05):,.0f}",
                  help="The staggering shows up here, not in the median.")
        m3.metric("95th Percentile", f"${mcdf['Locked Payouts'].quantile(0.95):,.0f}")
        m4.metric("Median Correlation", f"{mcdf['Avg Correlation'].median():+.3f}")
        st.plotly_chart(viz.outcome_distribution(mcdf["Locked Payouts"], "Locked Payouts"),
                        use_container_width=True)
        st.dataframe(mcdf.sort_values("Locked Payouts", ascending=False),
                     use_container_width=True, hide_index=True)

if analyst:
    # --- L4: Market & diversification ------------------------------------
    with tabs[4]:
        if trade_df.empty:
            st.info("No trades yet.")
        else:
            st.plotly_chart(viz.deployment_overlap(trade_df), use_container_width=True)
            st.plotly_chart(viz.regime_ribbon(trade_df), use_container_width=True)
            st.plotly_chart(viz.correlation_heatmap(sim.get_correlation_matrix()), use_container_width=True)

    # --- L5: Account inspector -------------------------------------------
    with tabs[5]:
        if not accounts:
            st.info("No accounts yet.")
        else:
            ids = sorted(a.account_id for a in accounts)
            # Lookup rather than a generator: the stored selection can name an
            # account that no longer exists after a reset, and next() would raise.
            status_by_id = {a.account_id: a.status for a in accounts}

            def label_account(account_id: int) -> str:
                status = status_by_id.get(account_id, "unknown")
                return f"A{account_id} — {viz.STATUS_ICON.get(status, '●')} {status}"

            default_index = ids.index(st.session_state.inspect_account) if st.session_state.inspect_account in ids else len(ids) - 1
            chosen = st.selectbox("Account to trace", ids, index=default_index, format_func=label_account)
            st.session_state.inspect_account = chosen
            trace = sim.get_account_trace(chosen)
            account = trace["account"]

            a1, a2, a3, a4 = st.columns(4)
            a1.metric("Balance", f"${account.balance:,.0f}")
            a2.metric("Total Paid Out", f"${account.total_payout:,.0f}")
            a3.metric("Record (W/L)", f"{account.wins} / {account.losses}")
            a4.metric("Max Drawdown", f"{account.max_drawdown_pct * 100:.1f}%")

            st.plotly_chart(viz.account_balance(trace, sim.config),
                            use_container_width=True, key="inspector_account_balance")

            st.markdown("##### State changes")
            transitions = trace["transitions"]
            if transitions.empty:
                st.caption("This account never changed state.")
            else:
                st.dataframe(
                    transitions[["step", "status_before", "status_after", "reason", "pnl", "balance_after"]]
                    .rename(columns={"status_before": "from", "status_after": "to"}),
                    use_container_width=True, hide_index=True,
                )

            st.markdown("##### Every trade this account took")
            if trace["trades"].empty:
                st.caption("This account has not traded yet.")
            else:
                cols = ["step", "phase", "was_trade_taken", "win", "rr", "risk_amount",
                        "pnl", "balance_after", "reason", "regime", "stream_index"]
                st.dataframe(trace["trades"][cols].sort_values("step", ascending=False),
                             use_container_width=True, hide_index=True)

    # --- L6: Trade log ----------------------------------------------------
    with tabs[6]:
        if trade_df.empty:
            st.info("No trades yet.")
        else:
            f1, f2, f3 = st.columns(3)
            phase_filter = f1.multiselect("Phase", sorted(trade_df["phase"].unique()),
                                          default=sorted(trade_df["phase"].unique()))
            reason_filter = f2.multiselect("Reason", sorted(trade_df["reason"].unique()),
                                           default=sorted(trade_df["reason"].unique()))
            step_lo, step_hi = f3.slider("Step range", 0, max(int(trade_df["step"].max()), 1),
                                         (0, max(int(trade_df["step"].max()), 1)))
            view = trade_df[
                trade_df["phase"].isin(phase_filter)
                & trade_df["reason"].isin(reason_filter)
                & trade_df["step"].between(step_lo, step_hi)
            ]
            st.caption(f"{len(view):,} of {len(trade_df):,} events — includes skipped and rotation-rest rows.")
            cols = ["step", "account_id", "phase", "was_trade_taken", "win", "rr", "risk_amount",
                    "pnl", "balance_after", "locked_payout", "reason", "regime", "stream_index"]
            st.dataframe(view[cols].sort_values(["step", "account_id"], ascending=[False, True]),
                         use_container_width=True, hide_index=True)
            st.download_button("Download filtered log (CSV)", view.to_csv(index=False),
                               "wwa_trade_log.csv", "text/csv")

# =========================================================================
# ACCOUNT MATRIX
# =========================================================================
st.markdown("---")
st.markdown("### Account Matrix")
if not accounts_df.empty:
    matrix_cols = ["account_id", "phase", "status", "rotation_offset", "trade_count",
                   "balance", "locked_payout", "wins", "losses", "max_drawdown_pct"]
    st.dataframe(
        accounts_df[matrix_cols].style.format({
            "balance": "${:,.2f}", "locked_payout": "${:,.2f}", "max_drawdown_pct": "{:.1%}",
        }),
        use_container_width=True, hide_index=True,
    )
