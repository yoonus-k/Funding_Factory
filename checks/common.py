"""Shared fixture for the check scripts.

One config definition so the verification scripts cannot drift from each other
the way the model itself once did. Importing this runs nothing.

The trader parameters are pinned as explicit overrides rather than taken from
the `declining` profile: every table in CLAUDE.md was measured at these numbers,
and letting them float with the YAML would silently invalidate the baseline.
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

# The measured baseline. Do not change these without re-measuring CLAUDE.md.
BASELINE = dict(
    cycles=3, trades_per_cycle=50, trades_per_day=5,
    win_prob=0.40, rr_mean=2.0, rr_std=0.75, trade_acceptance=0.88,
    rr_min=0.2, rr_max=5.0, common_shock_std=0.03, regime_switch_prob=0.02,
    initial_fee_bankroll=2500, eval_fee=500,
    initial_accounts=5, max_concurrent_p1=5, max_concurrent_p2=3, max_concurrent_funded=5,
    stagger_enabled=True, stagger_trades=25,
    rotation_on_trades=20, rotation_off_trades=5, execution_noise_std=0.05,
)


def cfg(seed: int, **overrides) -> SimulationConfig:
    """Dashboard defaults: 5 x $100k bought upfront, caps 5/3, rr_max 5.0."""
    return SimulationConfig.from_preset(
        profile="declining", firm="wwa", seed=seed,
        output_dir=str(ARTIFACTS / "checks"),
        **{**BASELINE, **overrides},
    )


def run(seed: int, **overrides) -> WWASimulator:
    sim = WWASimulator(cfg(seed, **overrides))
    sim.run_all()
    return sim


def section(title: str, width: int = 78) -> None:
    print(f"\n{'=' * width}\n{title}\n{'=' * width}")
