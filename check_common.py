"""Shared fixture for the check_* scripts.

One config definition so the verification scripts cannot drift from each other
the way the model itself once did. Importing this runs nothing.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wwa_engine import SimulationConfig, WWASimulator

ARTIFACTS = Path(__file__).resolve().parent / "artifacts"


def cfg(seed: int, **overrides) -> SimulationConfig:
    """Dashboard defaults: 5 x $100k bought upfront, caps 5/3, rr_max 5.0."""
    base = dict(
        profile="declining", seed=seed, cycles=3, trades_per_cycle=50, trades_per_day=5,
        max_concurrent_funded=5, accounts_per_rotation=12, initial_fee_bankroll=2500, eval_fee=500,
        eval_start_balance=100000.0, eval_p1_target_pct=10.0, eval_p2_target_pct=5.0, eval_fail_pct=10.0,
        funded_start_balance=100000.0, funded_lock_pct=3.0, funded_fail_pct=5.0,
        funded_risk_pct=1.0, eval_p1_risk_pct=2.0, eval_p2_risk_pct=1.0,
        loss_risk_multiplier=1.22, max_risk_pct=3.5,
        trade_acceptance=0.88, common_shock_std=0.03, idiosyncratic_shock_std=0.05,
        rr_mean=2.0, rr_std=0.75, rr_min=0.2, rr_max=5.0, win_prob=0.40, regime_switch_prob=0.02,
        profit_reset_after_lock=True, max_cycles_without_replacement=1,
        output_dir=ARTIFACTS / "checks", generate_sweep=False,
        sweep_rr_min=0.8, sweep_rr_max=5.0, sweep_rr_steps=10,
        sweep_win_min=0.25, sweep_win_max=0.7, sweep_win_steps=10,
        monte_carlo_runs=100, monte_carlo_trades=150, monte_carlo_accounts=10,
        stagger_enabled=True, stagger_trades=25, rotation_on_trades=20, rotation_off_trades=5,
        execution_noise_std=0.05, initial_accounts=5,
        max_concurrent_p1=5, max_concurrent_p2=3,
    )
    base.update(overrides)
    return SimulationConfig(**base)


def run(seed: int, **overrides) -> WWASimulator:
    sim = WWASimulator(cfg(seed, **overrides))
    sim.run_all()
    return sim


def section(title: str, width: int = 78) -> None:
    print(f"\n{'=' * width}\n{title}\n{'=' * width}")
