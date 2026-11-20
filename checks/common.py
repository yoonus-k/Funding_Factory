"""Shared fixture for the check scripts.

One config definition so the verification scripts cannot drift from each other
the way the model itself once did. Importing this runs nothing.

Two fixtures, deliberately:

`run()` uses the **shipped defaults** -- the field guide's architecture, which
is what the simulator now claims to model. Invariants that are about the model
being right (the rotation revolving, seats, the ladder) test this.

`run_legacy()` pins the **pre-doctrine numbers** every table in CLAUDE.md was
measured at. It exists so that regression is visible rather than silent: the
old measurements stay reproducible even though the defaults have moved.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "src"))

from tradesync.engine import Simulator  # noqa: E402
from tradesync.models import presets  # noqa: E402
from tradesync.models.config import SimulationConfig  # noqa: E402

ARTIFACTS = ROOT / "artifacts"

# The pre-doctrine baseline, kept only so old measurements stay reproducible.
# Note the 20/5 funded duty cycle: a 25-trade period, i.e. 4 days on and 1 day
# off where the doctrine wants 4 weeks on and 1 week off. That, plus an offset
# taken from account_id, is what made the whole fleet rest in the same window.
# Note also that only the funded level rotated and only the opening batch was
# laddered -- P1 and P2 had no decorrelation at all. Preserved here precisely so
# the regression stays testable.
LEGACY_BASELINE = dict(
    cycles=3, trades_per_cycle=50, trades_per_day=5,
    win_prob=0.40, rr_mean=2.0, rr_std=0.75, trade_acceptance=0.88,
    rr_min=0.2, rr_max=5.0, common_shock_std=0.03, regime_switch_prob=0.02,
    initial_fee_bankroll=2500, eval_fee=500,
    initial_accounts=5,
    eval1_seats=5, eval2_seats=3, funded_seats=5,
    stagger_enabled=True,
    eval1_stagger_trades=25, eval2_stagger_trades=0, funded_stagger_trades=0,
    eval1_rotation_on_trades=0, eval1_rotation_off_trades=0,
    eval2_rotation_on_trades=0, eval2_rotation_off_trades=0,
    funded_rotation_on_trades=20, funded_rotation_off_trades=5,
    execution_noise_std=0.05,
    eval_p1_risk_pct=2.0, eval_p2_risk_pct=1.0, max_risk_pct=3.5, funded_fail_pct=5.0,
)


# THE FIELD GUIDE'S OWN NUMBERS, which the shipped defaults no longer are.
#
# 145424c moved three sets of values away from the doctrine on purpose and said
# so: a 1-trade ladder rung, a 5%/9% funded band, an 80% split, and a bleeder
# re-pointed to 0.3 x 4R. Every one is a working value the live fleet uses.
#
# The cost was `checks/doctrine.py`, which asserts the guide's published figures
# against whatever `cfg()` returns -- so from 11 Aug 2026 it failed ten checks
# on every run, `run_all.py` exited 1 every time, and a suite that always fails
# is a suite nobody reads. It stopped being able to tell a deliberate
# divergence from a broken model, which is the only thing it was for.
#
# So the question it asks is now the right one: not "are the defaults the
# guide's numbers", which they are deliberately not, but **"can this model
# still reproduce the guide when given the guide's terms"**. Same split as
# `LEGACY_BASELINE` above, same reason.
DOCTRINE_BASELINE = dict(
    # Rules 01 and 02: lock at 3%, bin at -6%.
    funded_lock_pct=3.0, funded_fail_pct=6.0,
    # The guide's payout figures are gross of any split.
    funded_profit_split_pct=100.0,
    # Rules 06/07: aggressive on evaluations, conservative when funded.
    eval_p1_risk_pct=4.0, eval_p2_risk_pct=4.0, funded_risk_pct=1.0,
    # Rule 10: one entrant per rung, and a rung at least one duty period wide
    # so the separation it buys outlives a single rest.
    eval1_stagger_trades=5, eval2_stagger_trades=5, funded_stagger_trades=5,
)


def cfg(seed: int, profile: str = "bleeder", firm: str = "reference",
        **overrides) -> SimulationConfig:
    """The shipped defaults at a given seed -- the field guide's architecture.

    `bleeder` by default: the guide's losing trader, which is the case the whole
    thesis rests on.
    """
    return SimulationConfig.from_preset(
        profile=profile, firm=firm, seed=seed,
        output_dir=str(ARTIFACTS / "checks"), **overrides,
    )


def run(seed: int, **overrides) -> Simulator:
    sim = Simulator(cfg(seed, **overrides))
    sim.run_all()
    return sim


def run_legacy(seed: int, **overrides) -> Simulator:
    """The pre-doctrine settings, for comparing against the recorded tables."""
    sim = Simulator(cfg(seed, **{**LEGACY_BASELINE, **overrides}))
    sim.run_all()
    return sim


def doctrine_cfg(seed: int, profile: str = "bleeder",
                 **overrides) -> SimulationConfig:
    """The field guide's terms, whatever the shipped defaults have moved to.

    Including the archetype's CALIBRATED parameters, which are a property of
    the profile and so cannot live in the flat baseline above -- the bleeder's
    pair would be imposed on the climber and every archetype would measure as
    the same trader.
    """
    trader = presets.profile(profile).as_calibrated
    return cfg(seed, profile=profile,
               **{**DOCTRINE_BASELINE,
                  "win_prob": trader.win_prob, "rr_mean": trader.rr_mean,
                  **overrides})


def section(title: str, width: int = 78) -> None:
    print(f"\n{'=' * width}\n{title}\n{'=' * width}")
