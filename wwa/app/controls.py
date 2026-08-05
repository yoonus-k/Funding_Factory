"""The sidebar: widgets in, one `SimulationConfig` out.

Kept separate from the page body so there is exactly one place where a control
becomes a config field. The dashboard used to build its config inline in a
100-line literal, which is how it ended up disagreeing with the CLI about a
dozen defaults -- and how the profile selector came to change a label and
nothing else. Both drivers now go through `SimulationConfig.from_preset`, so an
unset control falls through to `wwa/config/*.yaml` rather than to a number typed
into a widget call.
"""

from __future__ import annotations

from dataclasses import dataclass

import streamlit as st

from wwa.models import presets
from wwa.models.config import SimulationConfig


@dataclass(frozen=True)
class Display:
    """Chart-only settings. Nothing here touches the model."""

    show_trades: bool
    # Draw Tier 3 (the eval pipeline) at the top instead of Tier 1. The field
    # guide lists the funded fleet first, which is the default; flipping it
    # gives the "watch an account fall down the page" reading instead.
    pipeline_first: bool


@dataclass(frozen=True)
class Batch:
    """Multi-Sim settings."""

    runs: int
    seed_base: int
    save_to_ledger: bool
    label: str


@dataclass(frozen=True)
class Controls:
    """Everything the sidebar decided."""

    base: SimulationConfig
    display: Display
    batch: Batch
    analyst: bool

    def config(self, seed: int) -> SimulationConfig:
        """The same config at a different seed -- the only thing a run varies."""
        return self.base.with_(seed=int(seed))


def render() -> Controls:
    st.sidebar.title("WWA Simulator Cockpit")

    mode = st.sidebar.radio(
        "View mode", ["Executive", "Analyst"], horizontal=True,
        help="Executive shows the headline flow. Analyst adds diversification, "
             "per-account tracing and the raw log.",
    )

    overrides: dict = {}

    # --- Trader ----------------------------------------------------------
    with st.sidebar.expander("Trader", expanded=True):
        profile_name = st.selectbox("Profile", presets.profile_names(),
                                    index=presets.profile_names().index("bleeder"))
        trader = presets.profile(profile_name)
        st.caption(f"**{trader.label}** — {trader.description}")
        gap = trader.edge_gap
        st.caption(
            f"Nominal edge **{trader.nominal_r_per_trade:+.3f} R/trade**"
            + (f" · measured **{trader.realized_r_per_trade:+.3f} R** ({gap:+.3f} gap)"
               if gap is not None else "")
            + ("" if trader.calibrated else " — **not calibrated**, see the profile YAML.")
        )
        tune = st.checkbox("Override the profile's trader parameters", value=False,
                           help="Off means the numbers come straight from "
                                "wwa/config/profiles/<name>.yaml.")
        win_prob = st.slider("Win Probability (%)", 1.0, 99.0,
                             value=float(trader.win_prob * 100), step=1.0, disabled=not tune)
        rr_mean = st.slider("Reward:Risk Mean", 0.5, 5.0,
                            value=float(trader.rr_mean), step=0.1, disabled=not tune)
        if tune:
            overrides["win_prob"] = win_prob / 100.0
            overrides["rr_mean"] = rr_mean

    # --- Firm ------------------------------------------------------------
    with st.sidebar.expander("Firm & Risk", expanded=False):
        firm_name = st.selectbox("Prop firm", presets.firm_names(),
                                 index=presets.firm_names().index("wwa"))
        rules = presets.firm(firm_name)
        st.caption(f"${rules.eval_start_balance:,.0f} accounts · ${rules.eval_fee:,.0f} fee · "
                   f"targets {rules.eval_p1_target_pct:g}% / {rules.eval_p2_target_pct:g}% · "
                   f"lock {rules.funded_lock_pct:g}% · bin -{rules.funded_fail_pct:g}%")

        # Every widget below defaults to the composed config, never to a literal.
        # Hardcoding them here is exactly how the sidebar and the CLI drifted:
        # a slider that says 2.0 while the YAML says 4.5 silently overrides it.
        base = SimulationConfig.from_preset(profile=profile_name, firm=firm_name)

        overrides["initial_fee_bankroll"] = st.number_input(
            "Starting Bankroll", value=float(base.initial_fee_bankroll), step=500.0,
            help="Field guide, phase 1: $5K–$10K buys 15–20 evaluations.")
        overrides["eval_fee"] = st.number_input("Eval Fee Cost", value=float(base.eval_fee),
                                                step=50.0)
        overrides["funded_lock_pct"] = st.slider(
            "Funded Lock Payout (%)", 1.0, 10.0, value=float(base.funded_lock_pct), step=0.5,
            help="Rule 01: lock at 3%. Traders targeting 5–10% almost always give it back.")
        overrides["funded_fail_pct"] = st.slider(
            "Bin threshold (%)", 1.0, 15.0, value=float(base.funded_fail_pct), step=0.5,
            help="Rule 02: bin at -6%. No recovery attempts — -6% to +3% is a 9% swing.")
        overrides["funded_profit_split_pct"] = st.slider(
            "Profit split kept (%)", 50.0, 100.0, value=float(base.funded_profit_split_pct),
            step=5.0,
            help="Real firms pay 80–90%. The guide's $3,000-per-lock figures are gross, "
                 "so 100% reproduces them.")
        st.markdown("##### Risk per trade")
        overrides["eval_p1_risk_pct"] = st.slider(
            "Phase 1 Risk (%)", 0.1, 6.0, float(base.eval_p1_risk_pct), 0.1,
            help="Rule 06: Golden Bullet runs 4–4.5% to pass in 3–5 days, not weeks.")
        overrides["eval_p2_risk_pct"] = st.slider("Phase 2 Risk (%)", 0.1, 6.0,
                                                  float(base.eval_p2_risk_pct), 0.1)
        overrides["funded_risk_pct"] = st.slider(
            "Funded Risk (%)", 0.1, 5.0, float(base.funded_risk_pct), 0.1,
            help="Rule 07: 1% fixed once funded. Protect the golden goose.")
        overrides["max_risk_pct"] = st.slider("Hard risk cap (%)", 0.5, 10.0,
                                              float(base.max_risk_pct), 0.5)

    # --- Pipeline --------------------------------------------------------
    with st.sidebar.expander("Three-Tier Architecture", expanded=False):
        st.caption(
            "Each tier holds a fixed number of **seats**, and a seat is a row on the "
            "calendar. The guide sizes them by capital: Tier 1 and Tier 2 are $500K each "
            "(5 × $100K), Tier 3 is $200–300K of evaluations in flight. "
            "**Concurrency is not the goal:** extra co-live accounts raise the median and "
            "leave the tail at zero."
        )
        overrides["initial_accounts"] = st.slider(
            "Accounts bought at the start", 1, 10, int(base.initial_accounts),
            help="Fees are paid together at step 0, but the accounts START on a ladder — "
                 "one week apart. Starting them together makes them one account wearing "
                 "several hats, since co-live accounts share every trade.")
        overrides["max_concurrent_p1"] = st.slider("Tier 3 seats (Phase 1)", 1, 10,
                                                   int(base.max_concurrent_p1))
        overrides["max_concurrent_p2"] = st.slider("Tier 2 seats (Phase 2)", 1, 10,
                                                   int(base.max_concurrent_p2))
        overrides["max_concurrent_funded"] = st.slider("Tier 1 seats (Funded)", 1, 10,
                                                       int(base.max_concurrent_funded))
        overrides["p2_buffer_cap"] = st.slider(
            "Phase 2 buffer depth", 1, 20, int(base.p2_buffer_cap),
            help="Accounts that passed P1 and are queued for a Tier 2 seat.")
        overrides["funded_buffer_cap"] = st.slider(
            "Funded buffer depth", 1, 20, int(base.funded_buffer_cap),
            help="Accounts that passed P2 and are queued for a Tier 1 seat.")
        overrides["rr_max"] = st.slider(
            "Max R:R per trade", 2.0, 15.0, float(base.rr_max), 0.5,
            help="Caps the fat tail. At 15 a single 4.5%-risk winner can clear a whole "
                 "evaluation on one trade. Clipping it too low erases the difference "
                 "between the trader profiles.")

    # --- Deployment ------------------------------------------------------
    with st.sidebar.expander("Revolving Door Deployment", expanded=True):
        st.caption(
            "The trader runs ONE trade stream, and **every account live on a step takes "
            "that step's trade** — same win, same R. Diversification can only come from "
            "accounts *not* overlapping: a one-week entry ladder, and a duty cycle whose "
            "phase comes from the **seat**, so the seats rest in turn instead of the whole "
            "fleet resting together."
        )
        per_week = base.steps_per_week
        st.caption(f"One trading week = {per_week} steps "
                   f"({base.trades_per_day}/day × {base.days_per_week} days).")

        stagger_on = st.checkbox("Ladder the opening batch", value=bool(base.stagger_enabled))
        stagger_weeks = st.slider(
            "Weeks between entries", 0.0, 4.0, base.stagger_trades / per_week, 0.5,
            help="Rung spacing of the opening ladder — the staircase down the left of each "
                 "band. Off starts every account at once, which is the copy-all failure mode "
                 "the whole strategy exists to avoid.",
            disabled=not stagger_on)
        overrides["stagger_enabled"] = stagger_on
        overrides["stagger_trades"] = int(stagger_weeks * per_week) if stagger_on else 0

        rotation_on = st.checkbox("Duty-cycle rotation (4 weeks ON / 1 OFF)",
                                  value=base.rotation_off_trades > 0)
        rot_on = st.slider("Weeks ON", 1.0, 12.0, max(base.rotation_on_trades / per_week, 1.0),
                           0.5, disabled=not rotation_on)
        rot_off = st.slider("Weeks OFF", 0.5, 4.0, max(base.rotation_off_trades / per_week, 0.5),
                            0.5, disabled=not rotation_on)
        overrides["rotation_on_trades"] = int(rot_on * per_week) if rotation_on else 0
        overrides["rotation_off_trades"] = int(rot_off * per_week) if rotation_on else 0

        overrides["execution_noise_std"] = st.slider(
            "Execution dispersion (R jitter)", 0.0, 0.5, float(base.execution_noise_std), 0.01,
            help="Per-account fill slippage. Win/loss is always identical across co-live "
                 "accounts — this only varies how much R a shared winner realises on each "
                 "fill. Set 0 for perfect copies.")

    # --- Duration --------------------------------------------------------
    with st.sidebar.expander("Simulation Duration", expanded=False):
        st.caption("One cycle is one trading week, so 'weeks' is the horizon. "
                   "The guide's own rotation calendar is 10 weeks.")
        overrides["cycles"] = int(st.number_input(
            "Weeks", value=int(base.cycles), min_value=1, max_value=104))
        overrides["trades_per_cycle"] = int(st.number_input(
            "Trades per week", value=int(base.trades_per_cycle), min_value=5, max_value=500))

    # --- Monte Carlo -----------------------------------------------------
    with st.sidebar.expander("Monte Carlo Settings", expanded=False):
        mc_runs = int(st.number_input("Multi-Run Count (N)", value=10, min_value=2, max_value=200))
        mc_seed_base = int(st.number_input("Seed Base", value=42))
        save_batch = st.checkbox("Save each run to the ledger", value=False,
                                 help="Persists all N runs so the batch can be reopened later.")
        batch_label = st.text_input("Batch label", value="", disabled=not save_batch,
                                    placeholder="e.g. caps 3/3, stagger 25")

    # --- Display ---------------------------------------------------------
    with st.sidebar.expander("Display", expanded=False):
        display = Display(
            show_trades=st.checkbox("Show individual trades", value=True,
                                    help="Draw every trade as its own cell. Off is reserved "
                                         "for future roll-ups; the calendar is trade-grained."),
            pipeline_first=st.checkbox(
                "Pipeline at the top", value=False,
                help="Default puts Tier 1 (the funded fleet) first, as the field guide does. "
                     "Flip it to watch an account fall down the page as it progresses."),
        )

    resolved = SimulationConfig.from_preset(profile=profile_name, firm=firm_name,
                                            seed=0, **overrides)
    return Controls(
        base=resolved, display=display, analyst=(mode == "Analyst"),
        batch=Batch(runs=mc_runs, seed_base=mc_seed_base,
                    save_to_ledger=save_batch, label=batch_label),
    )
