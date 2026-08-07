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

from wwa.engine import WWASimulator  # noqa: E402
from wwa.models.config import SimulationConfig  # noqa: E402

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


def cfg(seed: int, profile: str = "bleeder", firm: str = "wwa",
        **overrides) -> SimulationConfig:
    """The shipped defaults at a given seed -- the field guide's architecture.

    `bleeder` by default: the guide's losing trader, which is the case the whole
    thesis rests on.
    """
    return SimulationConfig.from_preset(
        profile=profile, firm=firm, seed=seed,
        output_dir=str(ARTIFACTS / "checks"), **overrides,
    )


def run(seed: int, **overrides) -> WWASimulator:
    sim = WWASimulator(cfg(seed, **overrides))
    sim.run_all()
    return sim


def run_legacy(seed: int, **overrides) -> WWASimulator:
    """The pre-doctrine settings, for comparing against the recorded tables."""
    sim = WWASimulator(cfg(seed, **{**LEGACY_BASELINE, **overrides}))
    sim.run_all()
    return sim


def section(title: str, width: int = 78) -> None:
    print(f"\n{'=' * width}\n{title}\n{'=' * width}")
