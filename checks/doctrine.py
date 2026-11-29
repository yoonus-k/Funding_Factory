"""Does the simulator implement the Revolving Door as the field guide states it?

The guide publishes numbers -- thresholds, a rotation calendar, per-archetype
payouts -- so model fidelity does not have to be a matter of opinion. This suite
asserts the parts that are structural rules, and *measures and reports* the
parts that are claims about outcomes.

That split is deliberate. A threshold either is -6% or it isn't. Whether the
architecture extracts $9,000 from a bleeding trader depends on the horizon, the
account size and a profit split the guide never states, so turning it into a
pass/fail gate would only encode my guesses about the missing terms.

    python checks/doctrine.py

**IT RUNS ON THE GUIDE'S TERMS, NOT ON THE SHIPPED DEFAULTS.** Those parted
company on 11 Aug 2026 and did so deliberately -- a 1-trade ladder rung, a
5%/9% funded band, an 80% split, a bleeder re-pointed to 0.3 x 4R, all working
values the live fleet uses. Asserting the guide's published figures against
them made this file fail ten checks on every run for two months, which told
nobody anything: a suite that always fails cannot distinguish an intended
divergence from a broken model.

The question worth asking is whether the model can still reproduce the doctrine
WHEN GIVEN THE DOCTRINE, so `checks.common.DOCTRINE_BASELINE` supplies those
terms and everything below is measured on them. To see what the shipped
defaults do instead, import `cfg` rather than `doctrine_cfg`.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from checks.common import doctrine_cfg as cfg, section  # noqa: E402
from tradesync.engine.market import MarketModel  # noqa: E402
from tradesync.engine.seating import rotation_offset  # noqa: E402
from tradesync.engine.simulator import Simulator  # noqa: E402
from tradesync.models import presets  # noqa: E402
from tradesync.models.config import SimulationConfig  # noqa: E402
from tradesync.models.enums import CashFlow, Phase, Reason  # noqa: E402

failures: list[str] = []
SEEDS = range(1, 26)


def check(name: str, actual, expected, tolerance: float = 0.0) -> None:
    if tolerance and isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        ok = abs(actual - expected) <= tolerance
    else:
        ok = actual == expected
    if not ok:
        failures.append(name)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}: {actual} vs {expected}")


# ===========================================================================
section("1. THE TEN GOLDEN RULES  (structural -- asserted)")
# ===========================================================================
config = cfg(1)
# The doctrine states rotation in weeks; this model has no week, so the
# comparison is made once, here, against the block the config actually uses.
# One block is `trades_per_cycle` trades, and the doctrine's 4-ON/1-OFF is
# therefore 4 blocks on, 1 block off.
block = int(config.trades_per_cycle)  # kept for the payout arithmetic below

print("\n  Rule 01 — lock at 3%")
check("funded_lock_pct", config.funded_lock_pct, 3.0)
lock_value = config.funded_start_balance * config.funded_lock_pct / 100.0
check("payout per lock on a $100K account", lock_value, 3000.0)

print("\n  Rule 02 — bin at -6%, no recovery")
check("funded_fail_pct", config.funded_fail_pct, 6.0)

print("\n  Rule 06 / 07 — aggressive eval risk, conservative funded risk")
check("eval risk in the 4-4.5% band", 4.0 <= config.eval_p1_risk_pct <= 4.5, True)
check("eval risk is not clipped by the cap", config.max_risk_pct >= config.eval_p1_risk_pct, True)
check("funded risk", config.funded_risk_pct, 1.0)

print("\n  Rule 08 — one lock covers six failed evaluations")
check("evals funded by one lock", int(lock_value // config.eval_fee), 6)

print("\n  Rule 10 / p3 — 4 ON, 1 OFF, activate one per rung, AT EVERY LEVEL")
# The guide's calendar column is a WEEK; this model's column is a TRADE, so its
# 4-ON/1-OFF is read at trade grain. That is the one deliberate reinterpretation
# in the file, and it is what keeps four of five seats trading and one resting.
#
# "Activate weekly" gets no such exact translation, so the rung is asserted as a
# SHAPE rather than a rate: strictly positive, so entrants are laddered at all,
# and at least as wide as one duty period, so the separation it buys outlives a
# single rest. A rung of 1 satisfied the first and failed the second -- it put
# a colliding entrant one trade behind, which is less than the duty cycle was
# already giving it, and the whole opening ramp was over by trade 4.
for phase in Phase.ORDER:
    on, off = config.rotation_for(phase)
    check(f"{phase}: trades ON", on, 4)
    check(f"{phase}: trades OFF", off, 1)
    check(f"{phase}: ladder rung is at least one duty period",
          config.stagger_for(phase) >= on + off, True)
    seats = config.seats_for(phase)
    offsets = [rotation_offset(s, on, off) for s in range(seats)]
    # Seat k opens k rungs late, so it must rest k rungs late too, or the seats
    # that open last get cut short. The sign here was wrong and A1 went off
    # after two trades instead of four.
    check(f"{phase}: each seat rests a full ON run after it opens", offsets,
          [(-s * off) % (on + off) for s in range(seats)])
    check(f"{phase}: seats never all rest together", len(set(offsets)), min(seats, on + off))

print("\n  p5 — three levels, sized by capital")
levels = {p: config.seats_for(p) * config.eval_start_balance for p in Phase.ORDER}
for phase, capital in levels.items():
    print(f"       {Phase.label(phase):<9} {config.seats_for(phase)} seats = ${capital:,.0f}")
check("Funded is $500K", levels[Phase.FUNDED], 500_000.0)
check("P2 is $500K", levels[Phase.EVAL2], 500_000.0)
# The guide contradicts itself here and the calendar wins. p5 sizes the
# evaluation pipeline at $200-300K, which is 2-3 seats; p3's rotation calendar
# draws FIVE accounts entering one week apart, which needs five. Five seats is
# what the calendar the whole chart is modelled on actually shows.
check("P1 seats the guide's five-account calendar", config.seats_for(Phase.EVAL1) >= 5, True)
print(f"       (p5 sizes P1 at $200-300K, which is 2-3 seats; p3's calendar draws 5. "
      f"Shipped: {config.seats_for(Phase.EVAL1)} = ${levels[Phase.EVAL1]:,.0f})")


# ===========================================================================
section("2. ZERO DOWNTIME  (rule 03 -- asserted)")
# ===========================================================================
# "Maintain Phase 2 backup. Never have downtime. Activate within hours."
# A binned funded account must free its seat immediately, and the backup behind
# it must take that seat on the very next step if one is standing by.
gaps, refills = [], 0
for seed in SEEDS:
    sim = Simulator(cfg(seed))
    sim.run_all()
    seating = sim.get_seating()
    funded = seating[seating["phase"] == Phase.FUNDED]
    for seat, group in funded.groupby("seat"):
        group = group.sort_values("from_step")
        for previous, following in zip(group.itertuples(), list(group.itertuples())[1:]):
            if previous.exit_reason == Reason.BLOWN:
                gaps.append(following.from_step - previous.to_step - 1)
                refills += 1
if gaps:
    print(f"  {refills} seats refilled after a bin; idle steps: "
          f"min {min(gaps)}, median {int(np.median(gaps))}, max {max(gaps)}")
    check("a binned seat can be refilled on the next step", min(gaps), 0)
else:
    print("  (no funded seat was binned and later refilled in these runs)")


# ===========================================================================
section("3. THE ARCHETYPES ARE CALIBRATED  (p4 -- asserted)")
# ===========================================================================
# Measured on the trade stream, which is the trader's own record: one account,
# every trade, no rotation. That is what the guide's "net return" describes.
# The fleet-weighted figure is a different quantity -- accounts are promoted out
# of winning streaks and blow out of losing ones -- and is reported in §4.
rows = []
for name in presets.profile_names():
    trader = presets.profile(name)
    if trader.target_win_rate is None:
        continue
    # AS CALIBRATED, not as the fleet is running it. The question this
    # section asks is whether the archetype's measured parameters reproduce
    # the guide's published outcome -- which is a fact about the model, and
    # stays true while the live fleet runs something else on purpose.
    tuned = trader.as_calibrated
    base = SimulationConfig.from_preset(
        profile=name, win_prob=tuned.win_prob, rr_mean=tuned.rr_mean)
    wins, r_total, taken = 0, 0.0, 0
    for seed in range(4):
        for tick in MarketModel(base, np.random.default_rng(9_000 + seed)).build(40_000):
            if not tick.taken:
                continue
            taken += 1
            wins += int(tick.win)
            r_total += tick.rr if tick.win else -1.0
    win_rate, r_per_trade = wins / taken, r_total / taken
    target_r = (trader.target_net_return_pct / 100.0) / 1.0   # 100 trades at 1% risk
    rows.append({
        "profile": name, "label": trader.label,
        "target WR": f"{trader.target_win_rate:.0%}", "measured WR": f"{win_rate:.3f}",
        "target R": f"{target_r:+.3f}", "measured R": f"{r_per_trade:+.3f}",
        "net %": f"{trader.target_net_return_pct:+g}%",
    })
    check(f"{name} win rate", round(win_rate, 3), trader.target_win_rate, tolerance=0.006)
    check(f"{name} R per trade", round(r_per_trade, 3), round(target_r, 3), tolerance=0.006)
print()
print(pd.DataFrame(rows).to_string(index=False))
negative = [r for r in rows if float(r["measured R"]) < 0]
print(f"\n  {len(negative)} of {len(rows)} archetypes are genuinely negative-expectancy.")
check("at least one negative-EV profile exists", len(negative) >= 1, True)


# ===========================================================================
section("4. WHAT THE STRUCTURE EXTRACTS  (p4 -- measured, not asserted)")
# ===========================================================================
# The guide's per-archetype payouts. The horizon behind them is not stated, so
# this is a comparison, not a gate. A large gap is a finding to explain, not a
# failing test -- see the note at the end.
rows = []
for name in presets.profile_names():
    trader = presets.profile(name)
    if trader.target_rd_locked is None:
        continue
    locks, fleet_r, zero = [], [], 0
    for seed in SEEDS:
        sim = Simulator(cfg(seed, profile=name))
        sim.run_all()
        locks.append(sim.locked_payout_total)
        fleet_r.append(sim.get_diagnostics()["realized_r_per_trade"])
        zero += int(sim.locked_payout_total == 0)
    rows.append({
        "profile": name,
        "guide": f"${trader.target_rd_locked:,}",
        "median": f"${np.median(locks):,.0f}",
        "p05": f"${np.percentile(locks, 5):,.0f}",
        "p95": f"${np.percentile(locks, 95):,.0f}",
        "$0 runs": f"{zero}/{len(SEEDS)}",
        "fleet R": f"{np.mean(fleet_r):+.3f}",
    })
print(pd.DataFrame(rows).to_string(index=False))
print("\n  Not asserted. The guide states no horizon behind these figures, and it "
      "\n  models no profit split, so the only honest thing to do is show both.")


# ===========================================================================
section("5. COPY-ALL vs THE REVOLVING DOOR  (p2 -- the control arm)")
# ===========================================================================
# "Most traders copy-trade all funded accounts simultaneously. Breakeven = $0
# payouts everywhere." Same seed, same trader, same trade stream -- the only
# difference is whether the accounts are laddered and rotated.
# Every level, not just funded: leaving P1 and P2 rotating would make the
# "copy-all" arm a half-measure and understate the difference.
COPY_ALL = dict(stagger_enabled=False,
                **{f"{phase}_{name}": 0
                   for phase in Phase.ORDER
                   for name in ("stagger_trades", "rotation_on_trades",
                                "rotation_off_trades")})
rows = []
for name in presets.profile_names():
    both = {}
    for label, extra in [("copy-all", COPY_ALL), ("revolving door", {})]:
        locks, overlap, zero = [], [], 0
        for seed in SEEDS:
            sim = Simulator(cfg(seed, profile=name, **extra))
            sim.run_all()
            locks.append(sim.locked_payout_total)
            overlap.append(sim.get_diagnostics()["avg_lifetime_overlap"])
            zero += int(sim.locked_payout_total == 0)
        both[label] = (np.median(locks), np.percentile(locks, 5), zero,
                       float(np.nanmean(overlap)))
    rows.append({
        "profile": name,
        "copy-all median": f"${both['copy-all'][0]:,.0f}",
        "copy-all $0": f"{both['copy-all'][2]}/{len(SEEDS)}",
        "copy-all overlap": f"{both['copy-all'][3]:.0%}",
        "RD median": f"${both['revolving door'][0]:,.0f}",
        "RD $0": f"{both['revolving door'][2]}/{len(SEEDS)}",
        "RD overlap": f"{both['revolving door'][3]:.0%}",
    })
print(pd.DataFrame(rows).to_string(index=False))
copy_overlap = np.mean([float(r["copy-all overlap"].rstrip("%")) for r in rows])
rd_overlap = np.mean([float(r["RD overlap"].rstrip("%")) for r in rows])
print(f"\n  mean lifetime overlap: copy-all {copy_overlap:.0f}% vs revolving door {rd_overlap:.0f}%")
check("the revolving door actually decorrelates the fleet", rd_overlap < copy_overlap, True)


section("6. THE FIRM RULES THE LIVE SYSTEM FOUND")
# Phase 6 of docs/plans/copier/production_plan.md. Three real rules the model was missing.
# They ship OFF so every figure above still reproduces, and this asserts both
# halves of that: off by default, and biting when switched on.
#
# Every number is pinned, including the FIRM's, and neither the default profile
# nor `firms/reference.yaml` is consulted. These assertions compare "with the rule"
# against "without it", which says nothing if neither run gets far enough to
# pass a phase or reach a payout -- and both the default trader and the firm's
# thresholds are things an operator is expected to tune. The RULE is under test
# here, not the trader and not the firm.
BASE = dict(profile="climber", cycles=20, trades_per_cycle=25, seed=7,
            eval_p1_target_pct=5.0, eval_p2_target_pct=3.0, funded_lock_pct=2.0,
            eval_p1_risk_pct=2.0, eval_p2_risk_pct=2.0, funded_risk_pct=2.0,
            eval_fail_pct=10.0, funded_fail_pct=10.0)
BASE_CONFIG = default = SimulationConfig.from_preset(**BASE)
check("daily loss limit ships off", default.daily_loss_pct, None)
check("minimum trading days ships off", default.min_trading_days, None)
check("fee refund ships off", default.eval_fee_refundable, False)


def _run(**overrides):
    sim = Simulator(SimulationConfig.from_preset(**BASE, **overrides))
    sim.run_all()
    return sim


baseline = _run()
base_passes = baseline.get_funnel()["passed_p1"]

# THE LIMIT IS ONLY BINDING WHEN IT IS REACHABLE, and there are TWO ceilings.
# A day holds `trades_per_day` steps, but the duty cycle rests each seat for
# `off` of every `on + off` of them -- so an account can only lose on the ~4
# steps of every 5 that it is actually on duty. The rotation therefore protects
# against the daily limit as well as against correlation, which is a second-order
# effect worth knowing before blaming a limit that "does nothing".
risk = BASE_CONFIG.eval_p1_risk_pct / 100
on, off = BASE_CONFIG.rotation_for(Phase.EVAL1)
on_duty_trades = int(BASE_CONFIG.trades_per_day * on / (on + off)) if off else BASE_CONFIG.trades_per_day
worst_day_pct = (1 - (1 - risk) ** BASE_CONFIG.trades_per_day) * 100
reachable_pct = (1 - (1 - risk) ** on_duty_trades) * 100
print(f"  at {BASE_CONFIG.eval_p1_risk_pct}% risk: {BASE_CONFIG.trades_per_day} steps a day "
      f"caps the worst day at {worst_day_pct:.2f}%, but {on}-on/{off}-off rotation means "
      f"only {on_duty_trades} are traded — so {reachable_pct:.2f}% is what is REACHABLE")

unreachable = _run(daily_loss_pct=round(worst_day_pct + 0.5, 2))
check("a limit above the worst possible day never fires",
      len([e for e in unreachable.trade_events if e.reason == Reason.DAILY_LOSS]), 0)

binding = _run(daily_loss_pct=round(reachable_pct / 2, 2))
daily_kills = len([e for e in binding.trade_events if e.reason == Reason.DAILY_LOSS])
check("a reachable daily limit kills accounts", daily_kills > 0, True)
check("and it costs pass rate", binding.get_funnel()["passed_p1"] < base_passes, True)
print(f"  passes: {base_passes} with no daily limit, "
      f"{binding.get_funnel()['passed_p1']} with one ({daily_kills} accounts killed by it)")

# Conservation is the one that would silently poison the dashboard: a new death
# reason that the funnel does not count turns the red banner on permanently.
for label, sim in (("no rules", baseline), ("daily limit", binding)):
    check(f"funnel still conserves — {label}", sim.get_funnel()["conserved"], True)

held = _run(min_trading_days=20)
check("minimum trading days holds accounts back",
      held.get_funnel()["passed_p1"] < base_passes, True)
print(f"  passes: {base_passes} unrestricted, {held.get_funnel()['passed_p1']} "
      "at 20 minimum trading days")

refunded = _run(eval_fee_refundable=True)
refunds = [e for e in refunded.cash_events if e.event == CashFlow.FEE_REFUND]
check("a refundable fee comes back", len(refunds) > 0, True)
check("and it comes back whole, once per account",
      round(sum(e.amount for e in refunds), 6),
      round(len(refunds) * BASE_CONFIG.eval_fee, 6))
# The refund is a return of money already spent, not profit, so it is tagged
# FEE_REFUND and never PAYOUT: anything totalling cash events by kind -- the
# bankroll panel, a payout claim -- must not be able to count it as earnings.
check("and it is never tagged as a payout",
      all(e.event == CashFlow.FEE_REFUND for e in refunds), True)
# NOT "the ending bankroll is higher". It usually is not, and that is the
# mechanism working rather than failing: the returned fee buys another
# evaluation, so it leaves as quickly as it arrived. Recycling raises
# THROUGHPUT, not the balance sitting still at the end.
print(f"  {len(refunds)} fee(s) refunded; ending bankroll "
      f"{refunded.get_state()['bankroll']:,.0f} vs {baseline.get_state()['bankroll']:,.0f} "
      "— lower is the flywheel spending it, not a bug")


print(f"\n{'=' * 78}")
if failures:
    print(f"{len(failures)} FAILURE(S)")
    for name in failures:
        print(f"  - {name}")
    sys.exit(1)
print("ALL DOCTRINE CHECKS PASSED")
