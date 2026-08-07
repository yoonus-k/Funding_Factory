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
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from checks.common import cfg, section  # noqa: E402
from wwa.engine.market import MarketModel  # noqa: E402
from wwa.engine.seating import rotation_offset  # noqa: E402
from wwa.engine.simulator import WWASimulator  # noqa: E402
from wwa.models import presets  # noqa: E402
from wwa.models.config import SimulationConfig  # noqa: E402
from wwa.models.enums import Phase, Reason  # noqa: E402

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
    sim = WWASimulator(cfg(seed))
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
    base = SimulationConfig.from_preset(profile=name)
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
        sim = WWASimulator(cfg(seed, profile=name))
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
            sim = WWASimulator(cfg(seed, profile=name, **extra))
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


print(f"\n{'=' * 78}")
if failures:
    print(f"{len(failures)} FAILURE(S)")
    for name in failures:
        print(f"  - {name}")
    sys.exit(1)
print("ALL DOCTRINE CHECKS PASSED")
