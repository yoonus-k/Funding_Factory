"""The settings page: widgets in, one `SimulationConfig` out.

Kept separate from the page body so there is exactly one place where a control
becomes a config field. The dashboard used to build its config inline in a
100-line literal, which is how it ended up disagreeing with the CLI about a
dozen defaults -- and how the profile selector came to change a label and
nothing else. Both drivers now go through `SimulationConfig.from_preset`, so an
unset control falls through to `tradesync/config/*.yaml` rather than to a number typed
into a widget call.

**This is a page, not a sidebar and not a modal.** The sidebar version put
thirty controls permanently beside a chart that wanted the whole window, and a
modal cannot hold six groups of them without becoming a scroll-box. A page also
means every widget really exists in the element tree while it is open, which is
what lets `checks/app.py` sweep them.

**Two things follow from settings living somewhere you have to navigate to.**

First, **every widget here is keyed**, because a widget that is not currently
rendered loses an unkeyed value. The keys carry one of two prefixes and the
split is the whole state contract:

  * ``cfg.*`` -- seeded from the chosen profile and firm, and therefore *cleared*
    when either changes. Without that, picking a new trader would silently keep
    the previous firm's risk numbers while the caption claimed otherwise.
  * ``ui.*``  -- the user's own choices about the page. Never cleared.

Second, **nothing here takes effect until Apply.** Changing a model parameter
has to restart the run -- there is no way to re-deal 250 trades under new rules
half way through -- so the page reports what would change and the caller decides
when to pay for it. Settings that only move pixels are deliberately NOT here;
they live next to the thing they draw and apply immediately.
"""

from __future__ import annotations

from dataclasses import dataclass, fields

import streamlit as st

from tradesync.models import presets
from tradesync.models.config import SimulationConfig
from tradesync.models.enums import Phase

DEFAULT_PROFILE = "bleeder"
DEFAULT_FIRM = "reference"

CFG = "cfg."   # cleared when the profile or firm changes
UI = "ui."     # never cleared


@dataclass(frozen=True)
class Controls:
    """The model settings, resolved. Everything a run needs except its seed."""

    base: SimulationConfig
    firm: str

    @property
    def profile(self) -> str:
        return self.base.profile

    def config(self, seed: int) -> SimulationConfig:
        """The same settings at a different seed -- the only thing a run varies."""
        return self.base.with_(seed=int(seed))


def initial() -> Controls:
    """Cold start: the YAML, before the settings page has ever been opened."""
    return Controls(
        base=SimulationConfig.from_preset(profile=DEFAULT_PROFILE, firm=DEFAULT_FIRM, seed=0),
        firm=DEFAULT_FIRM,
    )


def forget_derived() -> None:
    """Drop every preset-seeded widget so it re-seeds from the new preset."""
    for key in [k for k in st.session_state if k.startswith(CFG)]:
        del st.session_state[key]


def overrides_against_yaml(resolved: SimulationConfig, firm: str) -> dict[str, tuple]:
    """Which fields this page moved away from the shipped defaults, and to what.

    The provenance readout. `from_preset` composes defaults + profile + firm in
    that order, so re-composing it at the same seed and diffing tells you
    exactly what is yours -- which is the difference between a run you can
    explain and a run you merely have.
    """
    baseline = SimulationConfig.from_preset(profile=resolved.profile, firm=firm,
                                            seed=resolved.seed)
    return {f.name: (getattr(baseline, f.name), getattr(resolved, f.name))
            for f in fields(resolved)
            if getattr(baseline, f.name) != getattr(resolved, f.name)}


def render(current: Controls) -> Controls:
    """Draw the settings page into the current container; return what it says."""
    profiles, firms = presets.profile_names(), presets.firm_names()
    pick = st.columns([3, 3, 6])
    profile_name = pick[0].selectbox(
        "Profile", profiles, key=UI + "profile", on_change=forget_derived,
        index=profiles.index(current.profile) if current.profile in profiles else 0,
        help="The trader. Changing this resets every number below to that "
             "profile's and this firm's shipped values.")
    firm_name = pick[1].selectbox(
        "Prop firm", firms, key=UI + "firm", on_change=forget_derived,
        index=firms.index(current.firm) if current.firm in firms else 0)

    trader, rules = presets.profile(profile_name), presets.firm(firm_name)
    gap = trader.edge_gap
    pick[2].caption(
        f"**{trader.label}** — {trader.description}\n\n"
        f"Nominal edge **{trader.nominal_r_per_trade:+.3f} R/trade**"
        + (f" · measured **{trader.realized_r_per_trade:+.3f} R** ({gap:+.3f} gap)"
           if gap is not None else "")
        + ("" if trader.calibrated else " — **not calibrated**, see the profile YAML.")
        + f"\n\n${rules.eval_start_balance:,.0f} accounts · ${rules.eval_fee:,.0f} fee · "
        f"targets {rules.eval_p1_target_pct:g}% / {rules.eval_p2_target_pct:g}% · "
        f"lock {rules.funded_lock_pct:g}% · bin -{rules.funded_fail_pct:g}%")

    # Every widget below defaults to the composed config, never to a literal.
    # Hardcoding them here is exactly how the sidebar and the CLI drifted: a
    # slider that says 2.0 while the YAML says 4.5 silently overrides it.
    base = SimulationConfig.from_preset(profile=profile_name, firm=firm_name)
    overrides: dict = {}

    tabs = st.tabs(["🪜 The three levels", "💰 Firm & risk", "🎲 Trader", "⏱ Horizon"])

    # --- The three levels ------------------------------------------------
    # One block, rendered three times. P1, P2 and Funded are the same structure
    # with different numbers, and the page says so by having no way to give one
    # of them a control the others do not get.
    with tabs[0]:
        st.caption(
            "**P1, P2 and Funded are one machine.** Each holds a fixed number of **seats** "
            "(a seat is a row on the calendar), ladders every account that enters it, and "
            "runs its own duty cycle phased by seat — so the seats of a level rest in turn "
            "instead of the whole level resting together. Everything below is in **trades**; "
            "this model has no week.")
        st.caption(
            "The trader runs ONE trade stream and **every account live on a trade takes "
            "that trade** — same win, same R. Accounts can only decorrelate by not being "
            "alive together, which is what the ladder and the duty cycle buy. "
            "**Concurrency is not the goal:** extra co-live accounts raise the median and "
            "leave the tail at zero.")

        top = st.columns(2)
        overrides["initial_accounts"] = top[0].slider(
            "Evaluations bought at the start", 1, 10, int(base.initial_accounts),
            key=CFG + "initial_accounts",
            help="Fees are paid together at trade 0, but the accounts START on the P1 "
                 "ladder, one rung apart. Starting them together makes them one account "
                 "wearing several hats.")
        stagger_on = top[1].checkbox(
            "Ladder every entry", value=bool(base.stagger_enabled), key=CFG + "stagger_enabled",
            help="Off starts each account the moment it takes a seat, at every level — the "
                 "copy-all failure mode the whole strategy exists to avoid.")
        overrides["stagger_enabled"] = stagger_on

        # Labels carry the level's name rather than relying on the heading:
        # Streamlit looks widgets up by label, so three sliders called "seats"
        # are indistinguishable to the app check and ambiguous to a reader.
        for phase, column in zip(Phase.ORDER, st.columns(len(Phase.ORDER))):
            short = Phase.short(phase)
            with column:
                st.markdown(f"##### {Phase.label(phase)}")
                overrides[f"{phase}_seats"] = st.slider(
                    f"{short} seats", 1, 10, int(base.phase_field(phase, "seats")),
                    key=CFG + f"{phase}_seats",
                    help="Accounts this level holds at once, and rows it draws "
                         "on the calendar.")
                overrides[f"{phase}_stagger_trades"] = st.slider(
                    f"{short} ladder rung (trades)", 0, 50,
                    int(base.phase_field(phase, "stagger_trades")), 1,
                    disabled=not stagger_on, key=CFG + f"{phase}_stagger",
                    help="Trades between one seat opening and the next. Seat k opens at "
                         "k × rung, once, which is the staircase on the calendar.")
                overrides[f"{phase}_rotation_on_trades"] = st.slider(
                    f"{short} duty ON (trades)", 0, 100,
                    int(base.phase_field(phase, "rotation_on_trades")), 1,
                    key=CFG + f"{phase}_on",
                    help="Trades a seat takes before it rests. 0 in either duty "
                         "slider leaves this level always on.")
                overrides[f"{phase}_rotation_off_trades"] = st.slider(
                    f"{short} duty OFF (trades)", 0, 50,
                    int(base.phase_field(phase, "rotation_off_trades")), 1,
                    key=CFG + f"{phase}_off")

        st.markdown("##### Buffers and fills")
        wide = st.columns(4)
        overrides["p2_buffer_cap"] = wide[0].slider(
            "Phase 2 buffer depth", 1, 20, int(base.p2_buffer_cap), key=CFG + "p2_buffer",
            help="Accounts that passed P1 and are queued for a P2 seat.")
        overrides["funded_buffer_cap"] = wide[1].slider(
            "Funded buffer depth", 1, 20, int(base.funded_buffer_cap), key=CFG + "funded_buffer",
            help="Accounts that passed P2 and are queued for a Funded seat.")
        overrides["execution_noise_std"] = wide[2].slider(
            "Execution dispersion (R jitter)", 0.0, 0.5, float(base.execution_noise_std), 0.01,
            key=CFG + "noise",
            help="Per-account fill slippage. Win/loss is always identical across co-live "
                 "accounts — this only varies how much R a shared winner realises on each "
                 "fill. Set 0 for perfect copies.")
        overrides["rr_max"] = wide[3].slider(
            "Max R:R per trade", 2.0, 15.0, float(base.rr_max), 0.5, key=CFG + "rr_max",
            help="Caps the fat tail. At 15 a single 4.5%-risk winner can clear a whole "
                 "evaluation on one trade. Clipping it too low erases the difference "
                 "between the trader profiles.")

    # --- Firm & risk -----------------------------------------------------
    with tabs[1]:
        money = st.columns(3)
        overrides["initial_fee_bankroll"] = money[0].number_input(
            "Starting Bankroll", value=float(base.initial_fee_bankroll), step=500.0,
            key=CFG + "bankroll",
            help="Field guide, phase 1: $5K–$10K buys 15–20 evaluations.")
        overrides["eval_fee"] = money[1].number_input(
            "Eval Fee Cost", value=float(base.eval_fee), step=50.0, key=CFG + "fee")
        overrides["funded_profit_split_pct"] = money[2].slider(
            "Profit split kept (%)", 50.0, 100.0, value=float(base.funded_profit_split_pct),
            step=5.0, key=CFG + "split",
            help="Real firms pay 80–90%. The guide's $3,000-per-lock figures are gross, "
                 "so 100% reproduces them.")

        st.markdown("##### Thresholds")
        gate = st.columns(2)
        overrides["funded_lock_pct"] = gate[0].slider(
            "Funded Lock Payout (%)", 1.0, 10.0, value=float(base.funded_lock_pct), step=0.5,
            key=CFG + "lock",
            help="Rule 01: lock at 3%. Traders targeting 5–10% almost always give it back.")
        overrides["funded_fail_pct"] = gate[1].slider(
            "Bin threshold (%)", 1.0, 15.0, value=float(base.funded_fail_pct), step=0.5,
            key=CFG + "fail",
            help="Rule 02: bin at -6%. No recovery attempts — -6% to +3% is a 9% swing.")

        st.markdown("##### Risk per trade")
        risk = st.columns(4)
        overrides["eval_p1_risk_pct"] = risk[0].slider(
            "Phase 1 Risk (%)", 0.1, 6.0, float(base.eval_p1_risk_pct), 0.1, key=CFG + "r_p1",
            help="Rule 06: Golden Bullet runs 4–4.5% to pass in 3–5 days, not weeks.")
        overrides["eval_p2_risk_pct"] = risk[1].slider(
            "Phase 2 Risk (%)", 0.1, 6.0, float(base.eval_p2_risk_pct), 0.1, key=CFG + "r_p2")
        overrides["funded_risk_pct"] = risk[2].slider(
            "Funded Risk (%)", 0.1, 5.0, float(base.funded_risk_pct), 0.1, key=CFG + "r_funded",
            help="Rule 07: 1% fixed once funded. Protect the golden goose.")
        overrides["max_risk_pct"] = risk[3].slider(
            "Hard risk cap (%)", 0.5, 10.0, float(base.max_risk_pct), 0.5, key=CFG + "r_cap")

    # --- Trader ----------------------------------------------------------
    with tabs[2]:
        st.caption(
            "The profile above already carries these, **calibrated by measurement** — "
            "`win_prob` passes through a regime shift, a shared shock and a sigmoid before "
            "it becomes an outcome, so the nominal number is not the realized one. Override "
            "only to explore; re-run `ops/calibrate_profiles.py` to change a profile.")
        tune = st.checkbox(
            "Override the profile's trader parameters", value=False, key=CFG + "tune",
            help="Off means the numbers come straight from "
                 "tradesync/config/profiles/<name>.yaml.")
        hand = st.columns(2)
        win_prob = hand[0].slider("Win Probability (%)", 1.0, 99.0,
                                  value=float(trader.win_prob * 100), step=1.0,
                                  disabled=not tune, key=CFG + "win_prob")
        rr_mean = hand[1].slider("Reward:Risk Mean", 0.5, 5.0, value=float(trader.rr_mean),
                                 step=0.1, disabled=not tune, key=CFG + "rr_mean")
        if tune:
            overrides["win_prob"] = win_prob / 100.0
            overrides["rr_mean"] = rr_mean

    # --- Horizon ---------------------------------------------------------
    with tabs[3]:
        st.caption(f"The horizon is **{base.steps} trades** — blocks × trades per block. "
                   "There is no week anywhere in this model.")
        span = st.columns(2)
        overrides["cycles"] = int(span[0].number_input(
            "Blocks", value=int(base.cycles), min_value=1, max_value=104, key=CFG + "cycles"))
        overrides["trades_per_cycle"] = int(span[1].number_input(
            "Trades per block", value=int(base.trades_per_cycle), min_value=5, max_value=500,
            key=CFG + "trades_per_cycle"))

    resolved = SimulationConfig.from_preset(profile=profile_name, firm=firm_name,
                                            seed=0, **overrides)
    return Controls(base=resolved, firm=firm_name)
