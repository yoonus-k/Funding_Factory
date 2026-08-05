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
week = config.steps_per_week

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

print("\n  Rule 10 / p3 — 4 weeks ON, 1 week OFF, offset by 1 week")
check("weeks ON", config.rotation_on_trades / week, 4.0)
check("weeks OFF", config.rotation_off_trades / week, 1.0)
check("entry offset in weeks", config.stagger_trades / week, 1.0)
seats = config.seats_for(Phase.FUNDED)
offsets = [rotation_offset(s, config.rotation_on_trades, config.rotation_off_trades)
           for s in range(seats)]
check("one seat enters the rest week at a time", sorted(offsets),
      [s * config.rotation_off_trades for s in range(seats)])

print("\n  p5 — the three-tier architecture, sized by capital")
tiers = {t: config.seats_for(t) * config.eval_start_balance for t in Phase.ORDER}
for tier, capital in tiers.items():
    print(f"       {Phase.label(tier):<9} {config.seats_for(tier)} seats = ${capital:,.0f}")
check("Tier 1 is $500K", tiers[Phase.FUNDED], 500_000.0)
check("Tier 2 is $500K", tiers[Phase.EVAL2], 500_000.0)
check("Tier 3 is $200-300K", 200_000 <= tiers[Phase.EVAL1] <= 300_000, True)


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
    funded = seating[seating["tier"] == Phase.FUNDED]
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
COPY_ALL = dict(stagger_enabled=False, stagger_trades=0,
                rotation_on_trades=0, rotation_off_trades=0)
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
