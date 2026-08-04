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

    max_lanes_per_band: int
    lane_pad: int
    show_trades: bool
    gap_threshold: int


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
                                    index=presets.profile_names().index("declining"))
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
                   f"lock {rules.funded_lock_pct:g}%")
        overrides["initial_fee_bankroll"] = st.number_input(
            "Starting Bankroll", value=float(presets.load_defaults()["initial_fee_bankroll"]),
            step=500.0)
        overrides["eval_fee"] = st.number_input("Eval Fee Cost", value=float(rules.eval_fee),
                                                step=50.0)
        overrides["funded_lock_pct"] = st.slider("Funded Lock Payout (%)", 1.0, 10.0,
                                                 value=float(rules.funded_lock_pct), step=0.5)
        st.markdown("##### Risk per trade")
        overrides["eval_p1_risk_pct"] = st.slider("Phase 1 Risk (%)", 0.1, 5.0, 2.0, 0.1)
        overrides["eval_p2_risk_pct"] = st.slider("Phase 2 Risk (%)", 0.1, 5.0, 1.0, 0.1)
        overrides["funded_risk_pct"] = st.slider("Funded Risk (%)", 0.1, 5.0, 1.0, 0.1)

    # --- Pipeline --------------------------------------------------------
    with st.sidebar.expander("Pipeline Width", expanded=False):
        st.caption(
            "Evaluations run in parallel up to these caps. 1 / 1 is the original "
            "strictly-sequential factory — raising them widens throughput *and* "
            "eval-fee burn, so a low bankroll becomes the real constraint. "
            "**Concurrency is the enemy here, not the goal:** extra co-live accounts "
            "raise the median and leave the tail at zero."
        )
        overrides["initial_accounts"] = st.slider(
            "Accounts bought at the start", 1, 10, 5,
            help="Fees are paid together at step 0, but the accounts START on a ladder — "
                 "one every 'Trades between deployments'. Owning five evaluations does not "
                 "mean trading all five on day one; starting them together makes them one "
                 "account wearing five hats, since co-live accounts share every trade. "
                 "The waiting accounts show on the grid as thin rails.",
        )
        overrides["max_concurrent_p1"] = st.slider("Max Concurrent Phase 1", 1, 10, 5)
        overrides["max_concurrent_p2"] = st.slider("Max Concurrent Phase 2", 1, 10, 3)
        overrides["max_concurrent_funded"] = st.slider("Max Concurrent Funded", 1, 10, 5)
        overrides["p2_buffer_cap"] = st.slider(
            "Phase 2 buffer depth", 1, 20, 5,
            help="Accounts that passed P1 and are queued for a P2 slot.")
        overrides["funded_buffer_cap"] = st.slider(
            "Funded buffer depth", 1, 20, 5,
            help="Accounts that passed P2 and are queued for a funded slot.")
        overrides["rr_max"] = st.slider(
            "Max R:R per trade", 2.0, 15.0, 5.0, 0.5,
            help="Caps the fat tail. At 15 a single 2%-risk winner is +30% and can clear a "
                 "whole evaluation on one trade. Clipping it too low erases the difference "
                 "between the trader profiles.")

    # --- Deployment ------------------------------------------------------
    with st.sidebar.expander("Revolving Door Deployment", expanded=True):
        st.caption(
            "The trader runs ONE trade stream, and **every account live on a step takes "
            "that step's trade** — same win, same R. Diversification can only come from "
            "accounts *not* overlapping: staggered deployment, so lifetimes cover different "
            "stretches of the run, and duty-cycle rotation, so co-live accounts sit out "
            "different steps."
        )
        stagger_on = st.checkbox("Stagger replacement deployments", value=True)
        stagger = st.slider(
            "Trades between deployments", 0, 60, 25, 5,
            help="Minimum gap before the next replacement evaluation is bought, AND the "
                 "rung spacing of the opening batch's ladder. 0 = auto (one trading week). "
                 "Off means replacements refill instantly and the whole fleet ends up on "
                 "the same stretch of market.",
            disabled=not stagger_on)
        overrides["stagger_enabled"] = stagger_on
        overrides["stagger_trades"] = stagger if stagger_on else 0

        rotation_on = st.checkbox("Duty-cycle rotation (4 ON / 1 OFF)", value=True)
        rot_on = st.slider("Trades ON", 1, 60, 20, disabled=not rotation_on)
        rot_off = st.slider("Trades OFF", 1, 30, 5, disabled=not rotation_on)
        overrides["rotation_on_trades"] = rot_on if rotation_on else 0
        overrides["rotation_off_trades"] = rot_off if rotation_on else 0

        overrides["execution_noise_std"] = st.slider(
            "Execution dispersion (R jitter)", 0.0, 0.5, 0.05, 0.01,
            help="Per-account fill slippage. Win/loss is always identical across co-live "
                 "accounts — this only varies how much R a shared winner realises on each "
                 "fill. Set 0 for perfect copies.")

    # --- Duration --------------------------------------------------------
    with st.sidebar.expander("Simulation Duration", expanded=False):
        overrides["cycles"] = int(st.number_input("Total Cycles", value=3, min_value=1, max_value=20))
        overrides["trades_per_cycle"] = int(
            st.number_input("Trades per Cycle", value=50, min_value=10, max_value=500))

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
            max_lanes_per_band=st.slider(
                "Max lanes per band", 2, 40, 12,
                help="Rows within one tier. Runs beyond this are counted, never silently dropped."),
            lane_pad=st.slider("Lane padding (steps)", 0, 10, 2,
                               help="Clear space required between two runs before they share a lane."),
            show_trades=st.checkbox("Show individual trades", value=True,
                                    help="Draw every trade as a cell inside its box."),
            gap_threshold=st.slider(
                "Gap threshold (trades)", 1, 40, 10,
                help="A pause longer than this splits a box, so buffer waits and rotation "
                     "rests show as gaps."),
        )

    base = SimulationConfig.from_preset(profile=profile_name, firm=firm_name, seed=0, **overrides)
    return Controls(
        base=base, display=display, analyst=(mode == "Analyst"),
        batch=Batch(runs=mc_runs, seed_base=mc_seed_base,
                    save_to_ledger=save_batch, label=batch_label),
    )
