import random
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

# Resolve the engine relative to this file so the dashboard runs from any cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import viz
from wwa_engine import WWASimulator, SimulationConfig

st.set_page_config(page_title="WWA Simulator", layout="wide", initial_sidebar_state="expanded")

# --- INITIALIZATION ---
for key, default in [("simulator", None), ("mc_results", None), ("inspect_account", None)]:
    if key not in st.session_state:
        st.session_state[key] = default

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

with st.sidebar.expander("Revolving Door Deployment", expanded=True):
    st.caption(
        "The trader runs ONE trade stream. Each account reads it at its own "
        "offset, so accounts live at the same time still face different market "
        "conditions. Turn staggering off to see the copy-trading failure mode."
    )
    stagger_enabled = st.checkbox("Stagger account market windows", value=True)
    stagger_trades = st.slider(
        "Stagger between accounts (trades)", min_value=0, max_value=60, value=25, step=5,
        help="0 = auto (one trading week). Larger = less overlap between accounts.",
        disabled=not stagger_enabled,
    )
    use_rotation = st.checkbox("Duty-cycle rotation (4 ON / 1 OFF)", value=True)
    rot_on = st.slider("Trades ON", min_value=1, max_value=60, value=20, disabled=not use_rotation)
    rot_off = st.slider("Trades OFF", min_value=1, max_value=30, value=5, disabled=not use_rotation)
    exec_noise = st.slider(
        "Execution dispersion (R jitter)", min_value=0.0, max_value=0.5, value=0.15, step=0.05,
        help="Per-account slippage/fill variation so co-live accounts are not clones.",
    )

with st.sidebar.expander("Simulation Duration", expanded=False):
    total_cycles = st.number_input("Total Cycles", value=3, min_value=1, max_value=20)
    trades_per_cycle = st.number_input("Trades per Cycle", value=50, min_value=10, max_value=500)

with st.sidebar.expander("Monte Carlo Settings", expanded=False):
    mc_runs = st.number_input("Multi-Run Count (N)", value=10, min_value=2, max_value=200)
    mc_seed_base = st.number_input("Seed Base", value=42)

with st.sidebar.expander("Display", expanded=False):
    max_lanes = st.slider("Max accounts shown", min_value=6, max_value=120, value=25, step=1)
    band_size = st.slider("Accounts per band", min_value=2, max_value=20, value=6,
                          help="Horizontal separators every N rows, for scanning.")
    show_trades = st.checkbox("Show individual trades", value=True,
                              help="Draw every trade as a square inside its block. Turn off for a compact overview.")
    gap_threshold = st.slider("Gap threshold (trades)", min_value=1, max_value=40, value=10,
                              help="A pause longer than this splits a block, so buffer waits and rotation rests show as gaps.")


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
        rr_mean=rr_mean, rr_std=0.75, rr_min=0.2, rr_max=15.0, win_prob=win_prob, regime_switch_prob=0.02,
        profit_reset_after_lock=True, max_cycles_without_replacement=1,
        output_dir=Path("./artifacts/wwa_dashboard"), generate_sweep=False,
        sweep_rr_min=0.8, sweep_rr_max=5.0, sweep_rr_steps=10, sweep_win_min=0.25, sweep_win_max=0.7, sweep_win_steps=10,
        monte_carlo_runs=100, monte_carlo_trades=150, monte_carlo_accounts=10,
        stagger_enabled=stagger_enabled,
        stagger_trades=stagger_trades if stagger_enabled else 0,
        rotation_on_trades=rot_on if use_rotation else 0,
        rotation_off_trades=rot_off if use_rotation else 0,
        execution_noise_std=exec_noise,
    )


def init_simulator():
    st.session_state.simulator = WWASimulator(build_config(random.randint(1, 999999)))
    st.session_state.inspect_account = None


if st.sidebar.button("🔄 Reset / Apply Settings", type="primary") or st.session_state.simulator is None:
    init_simulator()

st.sidebar.markdown("---")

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

blown_total = funnel["blown_p1"] + funnel["blown_p2"] + funnel["blown_funded"]
k1, k2, k3, k4 = st.columns(4)
k1.metric("Net Equity", f"${state_data['net_equity']:,.0f}",
          help="Note: double-counts payouts (added to bankroll AND locked total).")
k2.metric("Locked Payouts", f"${state_data['locked_payout_total']:,.0f}")
k3.metric("Fee Bankroll", f"${state_data['bankroll']:,.0f}")
k4.metric("Accounts Paid / Bought", f"{funnel['paid_accounts']} / {funnel['entered']}",
          delta=f"{blown_total} blown", delta_color="inverse")

# Capacity strip -- the pipeline is strictly sequential, so P1/P2 denominators are 1.
p1_active = sum(1 for a in accounts if a.status == "eval1")
p2_active = sum(1 for a in accounts if a.status == "eval2")
funded_active = sum(1 for a in accounts if a.status == "funded")
c1, c2, c3, c4 = st.columns(4)
c1.metric("Phase 1 (sequential)", f"{p1_active} / 1", help="Only one P1 evaluation trades at a time.")
c2.metric("Phase 2 (sequential)", f"{p2_active} / 1", help="Only one P2 evaluation trades at a time.")
c3.metric("Funded Fleet", f"{funded_active} / {max_concurrent_funded}")
c4.metric("Queues (P2 / Funded)", f"{state_data['p2_waiting_count']} / {state_data['funded_waiting_count']}",
          help="Accounts that passed and are waiting for a slot. Buffer cap is 5 each.")

if not funnel["conserved"]:
    st.error(f"Funnel conservation check FAILED: {funnel['conservation_detail']}. The lifecycle chart may be wrong.")

# --- Diversification health check ---
corr = diag["avg_pairwise_correlation"]
eff_n = diag["effective_accounts"]
with st.container():
    st.markdown("#### 🔀 Revolving Door Health Check")
    d1, d2, d3, d4 = st.columns(4)
    d1.metric("Avg Pairwise Correlation", "n/a" if pd.isna(corr) else f"{corr:+.3f}",
              help="Correlation of per-step returns between accounts. Near 1.0 = the fleet is effectively ONE account.")
    d2.metric("Effective Accounts", "n/a" if pd.isna(eff_n) else f"{eff_n:.1f} of {diag['compared_accounts']}")
    d3.metric("Distinct Market Windows", diag["distinct_market_windows"],
              help=f"Stagger = {diag['stagger_trades']} trades between account windows.")
    d4.metric("Realized Edge", "n/a" if pd.isna(diag["realized_r_per_trade"]) else f"{diag['realized_r_per_trade']:+.3f} R",
              help="Actual per-trade expectancy in R. Check against the profile label before trusting any payout figure.")

    if not pd.isna(corr):
        if corr > 0.6:
            st.error(f"Fleet correlation is {corr:+.2f} — accounts are moving in lockstep (copy-trading). Enable staggering.")
        elif corr > 0.3:
            st.warning(f"Fleet correlation is {corr:+.2f} — partial diversification. Increase the stagger.")
        else:
            st.success(f"Fleet correlation is {corr:+.2f} across {diag['compared_accounts']} accounts "
                       f"(≈{eff_n:.1f} independent). Accounts are on genuinely different variance cycles.")

    if not pd.isna(diag["realized_r_per_trade"]) and diag["realized_r_per_trade"] > 0.02:
        st.info(f"This trader's realized edge is {diag['realized_r_per_trade']:+.3f} R per trade "
                f"(win rate {diag['realized_win_rate']:.1%}) — a **profitable** trader. These payouts therefore do not "
                "demonstrate that structure alone extracts money. Lower win probability / R:R to test the zero-EV claim.")

st.markdown("---")

# =========================================================================
# TABS
# =========================================================================
tab_names = ["🏭 Fleet Flow", "🔻 Lifecycle Funnel", "💵 Money", "📈 Distribution"]
if analyst:
    tab_names += ["🔀 Market & Diversification", "🔬 Account Inspector", "📋 Trade Log"]
tabs = st.tabs(tab_names)

# --- L2b: Fleet flow — the big picture ------------------------------------
with tabs[0]:
    blocks = sim.get_activity_blocks(gap_threshold=gap_threshold)
    if blocks.empty:
        st.info("No trading activity yet — step the simulation.")
    else:
        st.plotly_chart(
            viz.fleet_flow(blocks, trade_df, max_accounts=max_lanes,
                           band_size=band_size, show_trades=show_trades),
            use_container_width=True,
        )
        total_accounts = blocks["account_id"].nunique()
        bits = [
            f"Each row is one account, ordered by when it started — the staircase is the staggered deployment.",
            f"Blocks are stretches of active trading; the gaps are buffer waits and rotation rests.",
        ]
        if total_accounts > max_lanes:
            bits.append(f"Showing the {max_lanes} most recent of {total_accounts} accounts (raise the cap under Display).")
        st.caption(" ".join(bits))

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
            st.plotly_chart(viz.market_windows(trade_df, highlight=st.session_state.inspect_account),
                            use_container_width=True)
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

            st.plotly_chart(viz.account_balance(trace, sim.config), use_container_width=True)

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
    matrix_cols = ["account_id", "phase", "status", "stream_offset", "trade_count",
                   "balance", "locked_payout", "wins", "losses", "max_drawdown_pct"]
    st.dataframe(
        accounts_df[matrix_cols].style.format({
            "balance": "${:,.2f}", "locked_payout": "${:,.2f}", "max_drawdown_pct": "{:.1%}",
        }),
        use_container_width=True, hide_index=True,
    )
