"""The CLI and the dashboard must be the same model.

This is the check that the duplicate implementation is really gone. The model
used to exist twice and the copies drifted: the CLI's version drew an
independent outcome per account, so one trader could win a trade on one
account and lose it on another at the same instant -- manufacturing exactly
the diversification the simulator exists to measure.

Run this after any change to simulate_wwa_strategy.py or wwa_engine.py.

    python check_parity.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd

import simulate_wwa_strategy as cli
from wwa_engine import SimulationConfig, WWASimulator

failures: list[str] = []


def check(name: str, actual, expected) -> None:
    if isinstance(actual, float) and isinstance(expected, float):
        ok = abs(actual - expected) < 1e-9 or (np.isnan(actual) and np.isnan(expected))
    else:
        ok = actual == expected
    if not ok:
        failures.append(name)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}: {actual} vs {expected}")


def section(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


section("1. THE CLI NO LONGER DEFINES ITS OWN MODEL")
# Every name here was a second, drifting copy of something in the engine.
for name in ["SimulationConfig_local", "AccountState", "TradeEvent", "REGIME_PARAMS",
             "REGIMES", "_trade_outcome", "_risk_for_account", "_make_account",
             "_sigmoid", "_clip", "_sample_rr", "_market_regime_stream",
             "_maybe_activate_funded_account"]:
    present = hasattr(cli, name)
    if present:
        failures.append(f"{name} still defined in the CLI")
    print(f"  {'FAIL' if present else 'ok  '} {name} removed")

shared = cli.SimulationConfig is SimulationConfig
if not shared:
    failures.append("SimulationConfig is not the engine's class")
print(f"  {'ok  ' if shared else 'FAIL'} SimulationConfig is the engine's class")


section("2. CLI RESULT == DASHBOARD RESULT, SAME CONFIG AND SEED")
parser = cli.build_parser()
args = parser.parse_args([
    "--profile", "declining", "--cycles", "3", "--seed", "77",
    "--no-sweep", "--monte-carlo-runs", "2",
])
config = cli._build_config(args)

result = cli.simulate_run(config)      # the CLI path
sim = WWASimulator(config)             # the dashboard path
sim.run_all()
state, funnel, diag = sim.get_state(), sim.get_funnel(), sim.get_diagnostics()
equity = pd.DataFrame([event.__dict__ for event in sim.equity_events])

check("trade rows", len(result.trade_log), len(sim.get_trades()))
check("net equity", result.metrics["net_equity_end"], float(equity.iloc[-1]["net_equity"]))
check("locked payout", result.metrics["total_locked_payout"], float(state["locked_payout_total"]))
check("bankroll", result.metrics["bankroll_end"], float(state["bankroll"]))
check("accounts", result.metrics["accounts"], len(sim.all_accounts()))
check("eval passes", result.metrics["eval_passes"], int(funnel["passed_p2"]))
check("lifetime overlap", result.metrics["avg_lifetime_overlap"], diag["avg_lifetime_overlap"])
check("realized R", result.metrics["realized_r_per_trade"], diag["realized_r_per_trade"])
check("funnel conserved", result.metrics["funnel_conserved"], bool(funnel["conserved"]))
check("trade frames identical", True,
      result.trade_log.reset_index(drop=True).equals(sim.get_trades().reset_index(drop=True)))


section("3. THE CLI OBEYS ONE TRADER, ONE TRADE")
disagreements = 0
for seed in (3, 11, 29):
    seeded = parser.parse_args([
        "--profile", "breakeven", "--cycles", "3", "--seed", str(seed),
        "--no-sweep", "--monte-carlo-runs", "2", "--initial-accounts", "5",
    ])
    log = cli.simulate_run(cli._build_config(seeded)).trade_log
    taken = log[log["was_trade_taken"]]
    for _, group in taken.groupby("step"):
        if group["win"].nunique() > 1:
            disagreements += 1
if disagreements:
    failures.append("CLI broke the one-trader-one-trade invariant")
print(f"  steps where co-live accounts disagreed: {disagreements}")
print(f"  {'FAIL' if disagreements else 'ok  '} one trader, one trade holds in the CLI too")


section("4. CLI DEFAULTS MATCH THE DASHBOARD")
for field, expected in [("rr_max", 5.0), ("initial_accounts", 5), ("max_concurrent_p1", 5),
                        ("max_concurrent_p2", 3), ("max_concurrent_funded", 5),
                        ("execution_noise_std", 0.05), ("stagger_trades", 25)]:
    check(field, getattr(config, field), expected)


print(f"\n{'=' * 70}")
if failures:
    print(f"{len(failures)} FAILURE(S): " + ", ".join(failures))
    sys.exit(1)
print("PARITY HOLDS — the CLI and the dashboard are one model")
