"""Solve for the trader parameters that reproduce the field guide's archetypes.

The guide (p4) names five traders and states, for each, a win rate and the net
return on their own account. Those are *realized* numbers. The simulator's
inputs are *nominal*: `win_prob` goes through a regime shift, a common shock and
a sigmoid before it becomes an outcome, and `rr_mean` is the centre of a clipped
lognormal, not the mean of the winners it produces. Feeding the guide's figures
in directly gives something else entirely -- which is exactly how the shipped
profiles ended up positive-EV while calling themselves losers.

So: search for the nominal inputs whose realized behaviour matches the target,
and record both in the YAML. `calibrated: true` then means a measurement, not an
intention.

    python ops/calibrate_profiles.py            # report only
    python ops/calibrate_profiles.py --write    # rewrite the profile YAMLs

Calibration runs against the raw trade stream rather than a whole simulation:
realized win rate and R per trade are properties of `MarketModel` alone, and
execution noise is multiplicative with mean 1.0, so accounts cannot move them.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import numpy as np  # noqa: E402

from tradesync.engine.market import MarketModel  # noqa: E402
from tradesync.models.config import SimulationConfig  # noqa: E402

PROFILE_DIR = ROOT / "tradesync" / "config" / "profiles"

# Ticks per seed and number of seeds. The measurement has to be tighter than the
# tolerance the acceptance tests use, or calibration just chases sampling noise.
TICKS, SEEDS = 40_000, 6

# The field guide, p4: "FIVE TRADERS. FIVE CURVES. ALL PROFIT."
# `net_return_pct` is the trader's own account over the guide's 100-trade
# reference window at 1% risk, which fixes R per trade at
#     net / (trades * risk) = net / 1.0
# `rd_locked` is what the Revolving Door extracted from them -- not an input,
# an expectation that checks/doctrine.py measures against.
REFERENCE_TRADES, REFERENCE_RISK_PCT = 100, 1.0

ARCHETYPES = [
    dict(name="rocket", label="The Rocket", win_rate=0.31, net_return_pct=-5.0,
         rd_locked=6000,
         description="Exponential growth then a quick bust. The Revolving Door locked "
                     "$6K before the crash."),
    dict(name="grinder", label="The Grinder", win_rate=0.39, net_return_pct=2.0,
         rd_locked=9000,
         description="Slow steady climb, plateau, then mild decline. Multiple lock events."),
    dict(name="flatline", label="The Flatline", win_rate=0.37, net_return_pct=0.0,
         rd_locked=15000,
         description="Violent swings both ways, ends breakeven. Most locks captured "
                     "the upswings."),
    dict(name="bleeder", label="The Bleeder", win_rate=0.43, net_return_pct=-12.0,
         rd_locked=9000,
         description="Overall downtrend with profitable windows. The Revolving Door "
                     "captured those windows."),
    dict(name="climber", label="The Climber", win_rate=0.38, net_return_pct=5.0,
         rd_locked=18000,
         description="Consistent positive trajectory. Most accounts locked multiple times."),
]

# Not specified by the guide, so held fixed across all five: the archetypes are
# meant to differ in win rate and outcome, not in how dispersed their winners
# are. Acceptance is 1.0 -- the trader takes every valid setup. It used to be
# 0.85, which threw away one setup in seven for no modelled reason: the skip
# draw is independent of the regime, the shock and the win, so it did not model
# discretion, only a thinner sample of the same distribution.
RR_STD, TRADE_ACCEPTANCE = 0.75, 1.0


def measure(win_prob: float, rr_mean: float) -> tuple[float, float]:
    """(realized win rate, realized R per taken trade) for these nominal inputs."""
    # An explicit profile, because the default profile is one of the files this
    # tool writes -- it must be able to run before they exist. Every trader
    # field is overridden anyway, so which one it starts from cannot matter.
    base = SimulationConfig.from_preset(
        profile="v1_declining", win_prob=win_prob, rr_mean=rr_mean, rr_std=RR_STD,
        trade_acceptance=TRADE_ACCEPTANCE)
    wins, r_total, taken_count = 0, 0.0, 0
    for seed in range(SEEDS):
        model = MarketModel(base, np.random.default_rng(9_000 + seed))
        for tick in model.build(TICKS):
            if not tick.taken:
                continue
            taken_count += 1
            wins += int(tick.win)
            r_total += tick.rr if tick.win else -1.0
    return wins / taken_count, r_total / taken_count


def solve(target_wr: float, target_r: float) -> tuple[float, float]:
    """Bisect for nominal win_prob, then for nominal rr_mean.

    Sequential rather than joint: win_prob drives the win rate and is untouched
    by rr_mean, and rr_mean scales the winners without moving the win rate. Two
    one-dimensional searches converge where a joint one would wander.
    """
    low, high = 0.05, 0.95
    for _ in range(34):
        mid = (low + high) / 2
        realized, _ = measure(mid, 2.0)
        low, high = (mid, high) if realized < target_wr else (low, mid)
    win_prob = (low + high) / 2

    low, high = 0.3, 6.0
    for _ in range(34):
        mid = (low + high) / 2
        _, realized = measure(win_prob, mid)
        low, high = (mid, high) if realized < target_r else (low, mid)
    return win_prob, (low + high) / 2


TEMPLATE = """\
# {label} -- calibrated to the Revolving Door field guide, p4.
#
# The guide states a REALIZED win rate and net return; the simulator takes
# NOMINAL inputs that pass through a regime shift, a shared shock, a sigmoid and
# a clipped lognormal before becoming outcomes. The two numbers below were found
# by search, not chosen -- rerun ops/calibrate_profiles.py to reproduce them.
name: {name}
label: {label}
description: {description}
source: "Revolving Door Strategy field guide, p4 (five equity archetypes)"

win_prob: {win_prob:.4f}
rr_mean: {rr_mean:.4f}
rr_std: {rr_std}
trade_acceptance: {trade_acceptance}    # the trader takes every valid setup; nothing is skipped

calibrated: true
realized_r_per_trade: {realized_r:.4f}
target_win_rate: {win_rate}
target_net_return_pct: {net_return_pct}
target_rd_locked: {rd_locked}
notes: >
  Guide target: {win_rate:.0%} win rate, {net_return_pct:+g}% net on the trader's own
  account over {trades} trades at {risk:g}% risk, which is {target_r:+.4f} R per trade.
  Measured here: {realized_wr:.4f} win rate, {realized_r:+.4f} R per trade.
  The guide says the Revolving Door still extracted ${rd_locked:,} from this
  trader; checks/doctrine.py measures whether it does, and reports the gap
  rather than asserting it.
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true",
                        help="Rewrite tradesync/config/profiles/*.yaml with the solved values")
    args = parser.parse_args()

    print(f"{'profile':<10} {'target WR':>10} {'got WR':>8} {'target R':>9} {'got R':>8} "
          f"{'win_prob':>9} {'rr_mean':>8}")
    print("-" * 68)
    for spec in ARCHETYPES:
        target_r = (spec["net_return_pct"] / 100.0) / (
            REFERENCE_TRADES * REFERENCE_RISK_PCT / 100.0)
        win_prob, rr_mean = solve(spec["win_rate"], target_r)
        realized_wr, realized_r = measure(win_prob, rr_mean)
        print(f"{spec['name']:<10} {spec['win_rate']:>10.3f} {realized_wr:>8.3f} "
              f"{target_r:>+9.4f} {realized_r:>+8.4f} {win_prob:>9.4f} {rr_mean:>8.4f}")

        if args.write:
            path = PROFILE_DIR / f"{spec['name']}.yaml"
            path.write_text(TEMPLATE.format(
                win_prob=win_prob, rr_mean=rr_mean, rr_std=RR_STD,
                trade_acceptance=TRADE_ACCEPTANCE, realized_r=realized_r,
                realized_wr=realized_wr, target_r=target_r,
                trades=REFERENCE_TRADES, risk=REFERENCE_RISK_PCT, **spec,
            ), encoding="utf-8")
            print(f"           wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
