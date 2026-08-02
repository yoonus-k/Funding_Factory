import random

import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from pathlib import Path
import sys

# Resolve the engine relative to this file so the dashboard runs from any cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from wwa_engine import WWASimulator, SimulationConfig

st.set_page_config(page_title="Ultimate WWA Simulator", layout="wide", initial_sidebar_state="expanded")

# --- INITIALIZATION ---
if "simulator" not in st.session_state:
    st.session_state.simulator = None
if "run_trigger" not in st.session_state:
    st.session_state.run_trigger = False
if "mc_results" not in st.session_state:
    st.session_state.mc_results = None

# --- SIDEBAR (COCKPIT) ---
st.sidebar.title("WWA Simulator Cockpit")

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

st.sidebar.markdown("---")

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
    # make the seed random by using random.randint(1, 999999) or time-based, but for now we want deterministic results for testing
    seed = random.randint(1, 999999)
    st.session_state.simulator = WWASimulator(build_config(seed))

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
    
    # Generic config for the MC runs
    base_seed = mc_seed_base
    
    for i in range(mc_runs):
        progress_text.text(f"Running iteration {i+1}/{mc_runs}...")
        
        temp_sim = WWASimulator(build_config(base_seed + i))
        temp_sim.run_all()
        s = temp_sim.get_state()
        diag = temp_sim.get_diagnostics()

        # Extract meaningful metrics
        accts_list = s['accounts']
        n_purchased = len(accts_list)
        n_funded = sum(1 for a in accts_list if a.phase == "funded")
        n_blown = sum(1 for a in accts_list if a.status == "failed")

        mc_data.append({
            "Run": i + 1,
            "Net Equity": s["net_equity"],
            "Locked Payouts": s["locked_payout_total"],
            "Bankroll": s["bankroll"],
            "Accts Purchased": n_purchased,
            "Accts Funded": n_funded,
            "Accts Blown": n_blown,
            "Success Rate (%)": (n_funded / n_purchased * 100) if n_purchased > 0 else 0,
            "Avg Correlation": diag["avg_pairwise_correlation"],
            "Effective Accts": diag["effective_accounts"],
        })
        progress_bar.progress((i + 1) / mc_runs)
    
    st.session_state.mc_results = pd.DataFrame(mc_data)
    progress_text.text("Multi-Sim Complete!")
    progress_bar.empty()

sim = st.session_state.simulator
state_data = sim.get_state()

# --- COMMAND CENTER KPIs ---
st.title(f"Ultimate WWA Simulator (Trade {state_data['current_step']} / {state_data['total_steps']})")

active_accts = sum(1 for a in state_data['accounts'] if a.status not in ["failed", "completed"])
funded_accts = sum(1 for a in state_data['accounts'] if a.status == "funded")
graveyard = sum(1 for a in state_data['accounts'] if a.status == "failed")
locked_payouts = state_data["locked_payout_total"]

metric_col1, metric_col2, metric_col3, metric_col4 = st.columns(4)
metric_col1.metric("Net Equity", f"${state_data['net_equity']:,.2f}")
metric_col2.metric("Locked Payouts", f"${locked_payouts:,.2f}")
metric_col3.metric("Eval Fee Bankroll", f"${state_data['bankroll']:,.2f}")
metric_col4.metric("Accounts (Active/Funded/Dead)", f"{active_accts} / {funded_accts} / {graveyard}")

# --- DIVERSIFICATION HEALTH CHECK ---
diag = sim.get_diagnostics()
corr = diag["avg_pairwise_correlation"]
eff_n = diag["effective_accounts"]

st.markdown("#### 🔀 Revolving Door Health Check")
d_col1, d_col2, d_col3, d_col4 = st.columns(4)
d_col1.metric(
    "Avg Pairwise Correlation",
    "n/a" if pd.isna(corr) else f"{corr:+.3f}",
    help="Correlation of per-step returns between accounts. Near 1.0 = the fleet is effectively ONE account (copy-trading). Near 0.0 = genuine time-diversification.",
)
d_col2.metric(
    "Effective Accounts",
    "n/a" if pd.isna(eff_n) else f"{eff_n:.1f} of {diag['compared_accounts']}",
    help="How many independent accounts the fleet actually behaves like.",
)
d_col3.metric("Distinct Market Windows", diag["distinct_market_windows"],
              help=f"Stagger = {diag['stagger_trades']} trades between account windows.")
d_col4.metric(
    "Realized Edge",
    "n/a" if pd.isna(diag["realized_r_per_trade"]) else f"{diag['realized_r_per_trade']:+.3f} R",
    help="Actual per-trade expectancy in R, measured from executed trades. This is the trader's TRUE edge — check it against the profile label before trusting any payout figure.",
)

if not pd.isna(corr):
    if corr > 0.6:
        st.error(
            f"Fleet correlation is {corr:+.2f} — accounts are moving in lockstep, which is the "
            "copy-trading failure mode the Revolving Door is meant to avoid. Enable staggering."
        )
    elif corr > 0.3:
        st.warning(f"Fleet correlation is {corr:+.2f} — partial diversification. Increase the stagger.")
    else:
        st.success(
            f"Fleet correlation is {corr:+.2f} across {diag['compared_accounts']} accounts "
            f"(≈{eff_n:.1f} independent). Accounts are on genuinely different variance cycles."
        )

if not pd.isna(diag["realized_r_per_trade"]) and diag["realized_r_per_trade"] > 0.02:
    st.info(
        f"Note: this trader's realized edge is {diag['realized_r_per_trade']:+.3f} R per trade "
        f"(win rate {diag['realized_win_rate']:.1%}). That is a **profitable** trader, so these payouts "
        "do not demonstrate that structure alone extracts money. Lower win probability / R:R to test the zero-EV claim."
    )

# --- DATA PREP ---
accounts_df = pd.DataFrame([a.__dict__ for a in state_data['accounts']])
equity_df = pd.DataFrame([e.__dict__ for e in state_data['equity_events']])
trade_df = pd.DataFrame([t.__dict__ for t in state_data['trade_events']])

# --- ZONE 3: VISUALIZATIONS ---
st.markdown("### Executive System View")

# Pipeline Mega Graph (Live Status)
st.markdown("#### 🏭 Real-Time Factory Pipeline")
accts = state_data['accounts']
p1_active = sum(1 for a in accts if a.status == "eval1")
p2_active = sum(1 for a in accts if a.status == "eval2")
funded_active = sum(1 for a in accts if a.status == "funded")

p2_ready = state_data.get('p2_waiting_count', 0)
funded_ready = state_data.get('funded_waiting_count', 0)

failed_p1 = sum(1 for a in accts if a.phase == "eval1" and a.status == "failed")
failed_p2 = sum(1 for a in accts if a.phase == "eval2" and a.status == "failed")
failed_funded = sum(1 for a in accts if a.phase == "funded" and a.status == "failed")

# Simple HTML status bar
html_status = f"""
<div style="display: flex; justify-content: space-between; background-color: #1E1E2F; padding: 15px; border-radius: 10px; margin-bottom: 20px; text-align: center;">
    <div style="flex: 1; border-right: 1px solid #333;">
        <h4 style="margin:0; color: gold;">P1 Factory</h4>
        <p style="margin:5px 0 0 0; font-size:18px;">{p1_active} / 5 Running</p>
        <small style="color: grey;">{p2_ready} Ready for P2</small>
    </div>
    <div style="flex: 1; border-right: 1px solid #333;">
        <h4 style="margin:0; color: orange;">P2 Factory</h4>
        <p style="margin:5px 0 0 0; font-size:18px;">{p2_active} / 5 Running</p>
        <small style="color: grey;">{funded_ready} Ready for Funded</small>
    </div>
    <div style="flex: 1;">
        <h4 style="margin:0; color: mediumseagreen;">Funded Fleet</h4>
        <p style="margin:5px 0 0 0; font-size:18px;">{funded_active} / {max_concurrent_funded} Active</p>
        <small style="color: salmon;">{graveyard} Total Blown (Hidden)</small>
    </div>
</div>
"""
st.markdown(html_status, unsafe_allow_html=True)

# Sankey Diagram (Machine Pipeline Snapshot)
if not trade_df.empty:
    cfg = sim.config
    # Nodes representing parts of the machine with forced horizontal layout
    node_labels = [
        "Factory Entrance", "P1 Testing", "P2 Buffer", "P2 Testing", "Funded Buffer", "Funded Fleet", "Payout Vault"
    ]
    # Coordinates for a single horizontal line
    node_x = [0.01, 0.16, 0.33, 0.5, 0.66, 0.83, 0.99]
    node_y = [0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5]
    
    sources, targets, values, custom_data = [], [], [], []
    
    for a in accts:
        if a.status == "failed":
            continue # ABSOLUTELY REMOVE BLOWN ACCOUNTS
            
        curr_status = a.status
        found_bucket = False
        
        if curr_status == "eval1":
            s, t = 0, 1
            found_bucket = True
        elif curr_status == "waiting_p2":
            s, t = 1, 2
            found_bucket = True
        elif curr_status == "eval2":
            s, t = 2, 3
            found_bucket = True
        elif curr_status == "waiting_funded":
            s, t = 3, 4
            found_bucket = True
        elif curr_status == "funded":
            s, t = 4, 5
            found_bucket = True
            
        if found_bucket:
            sources.append(s)
            targets.append(t)
            values.append(1)
            custom_data.append([a.account_id, a.status, a.balance, a.max_drawdown_pct*100, a.total_payout])

        # Additionally, if an active/passed account has generated payouts, show its flow to the vault
        if a.total_payout > 0:
            sources.append(5)
            targets.append(6)
            values.append(1)
            custom_data.append([a.account_id, a.status, a.balance, a.max_drawdown_pct*100, a.total_payout])

    fig_sankey = go.Figure(data=[go.Sankey(
        node = dict(
          pad = 15, thickness = 20,
          line = dict(color = "black", width = 0.5),
          label = node_labels,
          x = node_x, y = node_y,
          color = ["blue", "gold", "lightgrey", "orange", "lightgrey", "mediumseagreen", "royalblue"]
        ),
        link = dict(
          source = sources, target = targets, value = values,
          customdata = custom_data,
          hovertemplate = (
              "<b>Account A%{customdata[0]}</b><br>" +
              "Current Status: %{customdata[1]}<br>" +
              "Balance: $%{customdata[2]:,.2f}<br>" +
              "Max Drawdown: %{customdata[3]:.2f}%<br>" +
              "Total Payouts: $%{customdata[4]:,.2f}<br>" +
              "<extra></extra>"
          )
        )
    )])
    
    fig_sankey.update_layout(title_text="Real-Time Machine Pipeline (Current Active Snapshot)", font_size=12)
    st.plotly_chart(fig_sankey, use_container_width=True)

tab1, tab2, tab3, tab4, tab5 = st.tabs(["Timeline (Gantt)", "System Equity", "Milestone Events", "Full Trade Log", "📊 Monte Carlo Analysis"])

with tab5:
    st.markdown("### Monte Carlo Multi-Run Breakdown")
    if st.session_state.mc_results is not None:
        mcdf = st.session_state.mc_results
        
        # Stats summary
        stats_cols = ["Net Equity", "Locked Payouts", "Accts Funded", "Accts Blown"]
        summary = mcdf[stats_cols].describe().T
        summary["median"] = mcdf[stats_cols].median()
        
        st.markdown("#### Aggregate Strategy Performance")
        cols = st.columns(4)
        cols[0].metric("Avg Net Equity", f"${mcdf['Net Equity'].mean():,.2f}")
        cols[1].metric("Avg Payouts", f"${mcdf['Locked Payouts'].mean():,.2f}")
        cols[2].metric("Survival Prop (%)", f"{(mcdf['Accts Funded'].mean() / mcdf['Accts Purchased'].mean() * 100):.1f}%")
        cols[3].metric("Profit Probability", f"{(sum(mcdf['Net Equity'] > initial_bankroll) / len(mcdf) * 100):.1f}%")

        st.dataframe(summary[["mean", "std", "min", "50%", "max", "median"]].style.format("${:,.2f}"), use_container_width=True)
        
        m_col1, m_col2 = st.columns(2)
        
        with m_col1:
            fig_hist = px.histogram(mcdf, x="Net Equity", nbins=20, title="Distribution of Final Net Equity", color_discrete_sequence=['mediumpurple'])
            fig_hist.add_vline(x=mcdf['Net Equity'].mean(), line_dash="dash", line_color="white", annotation_text="Mean")
            st.plotly_chart(fig_hist, use_container_width=True)
            
        with m_col2:
            fig_box = px.box(mcdf, y="Net Equity", title="Equity Variance (Risk Profile Check)", points="all", color_discrete_sequence=['gold'])
            st.plotly_chart(fig_box, use_container_width=True)

        st.markdown("#### Raw Run Logs")
        st.dataframe(mcdf.sort_values("Net Equity", ascending=False), use_container_width=True, hide_index=True)
    else:
        st.info("Trigger a Multi-Sim from the sidebar to see aggregate analytics across N runs.")

with tab1:
    if not accounts_df.empty:
        # Prepare Gantt data
        gantt_data = []
        for acct in state_data['accounts']:
            end_step = acct.last_trade_step if acct.last_trade_step > 0 else state_data['current_step'] + 1
            gantt_data.append({
                "Account": f"A{acct.account_id} ({acct.phase})",
                "Start Step": acct.start_step,
                "End Step": max(acct.start_step + 1, end_step),
                "Status": acct.status,
                "PnL": acct.total_payout if acct.phase == "funded" else acct.balance - acct.starting_balance
            })
        
        gdf = pd.DataFrame(gantt_data)
        
        color_map = {
            "eval1": "gold",
            "eval2": "orange",
            "waiting_p2": "lightgrey",
            "waiting_funded": "lightgrey",
            "funded": "mediumseagreen",
            "failed": "salmon",
            "completed": "royalblue"
        }
        
        fig_gantt = px.timeline(
            gdf, 
            x_start="Start Step", 
            x_end="End Step", 
            y="Account", 
            color="Status",
            color_discrete_map=color_map,
            hover_data=["Start Step", "End Step", "PnL", "Status"],
            title="Interactive Revolving Door Timeline"
        )
        
        # Plotly timeline expects datetimes, but we hacked integer steps in. 
        # For integer steps we usually use bar charts, but this is a trick:
        fig_gantt.update_layout(xaxis_title="Trade Step", yaxis_title="Account Engine")
        fig_gantt.layout.xaxis.type = 'linear'
        for d in fig_gantt.data:
            d.x = gdf.loc[gdf["Status"] == d.name, "End Step"] - gdf.loc[gdf["Status"] == d.name, "Start Step"]
            d.base = gdf.loc[gdf["Status"] == d.name, "Start Step"]
            
        st.plotly_chart(fig_gantt, use_container_width=True)

with tab2:
    if not equity_df.empty:
        fig_eq = go.Figure()
        fig_eq.add_trace(go.Scatter(x=equity_df["step"], y=equity_df["net_equity"], mode="lines", name="Total Net Equity", line=dict(color="mediumpurple", width=3)))
        fig_eq.add_trace(go.Scatter(x=equity_df["step"], y=equity_df["locked_payout_total"], mode="lines", name="Locked Payouts", line=dict(color="mediumseagreen", width=2)))
        fig_eq.add_trace(go.Scatter(x=equity_df["step"], y=equity_df["bankroll"], mode="lines", name="Available Bankroll", line=dict(color="goldenrod", width=2)))
        fig_eq.update_layout(title="System Equity Progression", xaxis_title="Trade Step", yaxis_title="USD ($)")
        st.plotly_chart(fig_eq, use_container_width=True)

with tab3:
    st.markdown("#### Live Trade Event Feed (Failures, Passes, Payouts)")
    if not trade_df.empty:
        # Show only interesting events (wins/losses are mundane, show phase changes/fails)
        interesting_events = trade_df[trade_df["reason"].isin(["eval1_passed", "eval2_passed", "payout_locked_reset", "failed_drawdown"])]
        st.dataframe(interesting_events[["step", "account_id", "status_before", "status_after", "reason", "pnl", "locked_payout"]].sort_values("step", ascending=False), use_container_width=True)

with tab4:
    st.markdown("#### Micro-Level Trade Execution Log (Every Trade)")
    if not trade_df.empty:
        st.write("You can see here exactly when each account takes a trade based on its staged `start_step`.")
        cols = ["step", "account_id", "phase", "win", "rr", "risk_amount", "pnl", "balance_after", "reason", "locked_payout"]
        # Format the dataframe columns for better readability
        formatted_df = trade_df[cols].copy()
        formatted_df["risk_amount"] = formatted_df["risk_amount"].apply(lambda x: f"${x:,.2f}")
        formatted_df["pnl"] = formatted_df["pnl"].apply(lambda x: f"${x:,.2f}")
        formatted_df["balance_after"] = formatted_df["balance_after"].apply(lambda x: f"${x:,.2f}")
        formatted_df["locked_payout"] = formatted_df["locked_payout"].apply(lambda x: f"${x:,.2f}" if x > 0 else "$0.00")
        formatted_df["rr"] = formatted_df["rr"].apply(lambda x: f"{x:.2f}R")
        st.dataframe(formatted_df.sort_values(["step", "account_id"], ascending=[False, True]), use_container_width=True)

# --- ZONE 4: LIVE ACCOUNT MATRIX ---
st.markdown("### Granular Account Matrix")
if not accounts_df.empty:
    st.dataframe(
        accounts_df[["account_id", "phase", "status", "stream_offset", "trade_count", "balance", "locked_payout", "wins", "losses"]].style.format({"balance": "${:,.2f}", "locked_payout": "${:,.2f}"}),
        use_container_width=True,
        hide_index=True
    )
