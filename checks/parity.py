"""The CLI and the dashboard must be the same model, with the same defaults.

This is the check that the duplicate implementation is really gone. The model
used to exist twice and the copies drifted: the CLI's version drew an
independent outcome per account, so one trader could win a trade on one account
and lose it on another at the same instant -- manufacturing exactly the
diversification the simulator exists to measure.

The second half is newer and just as important. The two drivers used to carry
their own defaults, and those drifted too (a 3-trade day vs a 5-trade day, a
0.55 common shock vs 0.03). Both now compose their config from
`wwa/config/*.yaml` via `SimulationConfig.from_preset`, and this asserts that a
bare CLI invocation lands on exactly the same config a bare preset does.

Run after any change to `wwa/cli`, `wwa/app` or `wwa/engine`.

    python checks/parity.py
"""

from __future__ import annotations

import sys
from dataclasses import asdict, fields
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from wwa.cli import main as cli  # noqa: E402
from wwa.engine import WWASimulator  # noqa: E402
from wwa.models import presets  # noqa: E402
from wwa.models.config import WEEK_FIELDS, SimulationConfig  # noqa: E402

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
for name in ["AccountState", "TradeEvent", "MarketTick", "REGIME_PARAMS", "REGIMES",
             "PROFILE_PRESETS", "_trade_outcome", "_risk_for_account", "_make_account",
             "_sigmoid", "_clip", "_sample_rr", "_market_regime_stream",
             "_maybe_activate_funded_account", "_build_config"]:
    present = hasattr(cli, name)
    if present:
        failures.append(f"{name} still defined in the CLI")
    print(f"  {'FAIL' if present else 'ok  '} {name} removed")

shared = cli.SimulationConfig is SimulationConfig
if not shared:
    failures.append("SimulationConfig is not the models' class")
print(f"  {'ok  ' if shared else 'FAIL'} SimulationConfig is the models' class")


section("2. DEFAULTS COME FROM YAML, NOT FROM EITHER DRIVER")
bare = cli.build_config(cli.build_parser().parse_args([]))
preset = SimulationConfig.from_preset(profile="bleeder", firm="wwa")
drift = {field.name: (getattr(bare, field.name), getattr(preset, field.name))
         for field in fields(SimulationConfig)
         if getattr(bare, field.name) != getattr(preset, field.name)}
check("CLI defaults == preset defaults", drift, {})

# Nothing in the YAML may name a field the model has no slot for, and nothing
# the model needs may be missing -- from_preset would have raised, so this is
# really a readability assertion about where each field comes from.
covered = (set(presets.load_defaults())
           | set(presets.profile("bleeder").as_config_fields())
           | set(presets.firm("wwa").as_config_fields())
           | set(WEEK_FIELDS.values())   # YAML states these in weeks; config stores steps
           | {"profile"})
check("every config field has a declared source", sorted(SimulationConfig.field_names() - covered), [])

# And the week -> step conversion itself, since it is the one place a YAML key
# and a config field are deliberately not the same name.
raw = presets.load_defaults()
week = int(preset.trades_per_day) * int(preset.days_per_week)
check("one week in steps", preset.steps_per_week, week)
for weeks_key, steps_key in WEEK_FIELDS.items():
    check(f"{weeks_key} -> {steps_key}",
          getattr(preset, steps_key), int(round(float(raw[weeks_key]) * week)))
check("the duty cycle is the guide's 4 ON / 1 OFF",
      (preset.rotation_on_trades / week, preset.rotation_off_trades / week), (4.0, 1.0))


section("3. CLI RESULT == DASHBOARD RESULT, SAME CONFIG AND SEED")
args = cli.build_parser().parse_args([
    "--profile", "bleeder", "--cycles", "3", "--seed", "77",
    "--no-sweep", "--monte-carlo-runs", "2",
])
config = cli.build_config(args)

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


section("4. THE CLI OBEYS ONE TRADER, ONE TRADE")
disagreements = 0
for seed in (3, 11, 29):
    seeded = cli.build_parser().parse_args([
        "--profile", "grinder", "--cycles", "3", "--seed", str(seed),
        "--no-sweep", "--monte-carlo-runs", "2", "--initial-accounts", "5",
    ])
    log = cli.simulate_run(cli.build_config(seeded)).trade_log
    taken = log[log["was_trade_taken"]]
    for _, group in taken.groupby("step"):
        if group["win"].nunique() > 1:
            disagreements += 1
if disagreements:
    failures.append("CLI broke the one-trader-one-trade invariant")
print(f"  steps where co-live accounts disagreed: {disagreements}")
print(f"  {'FAIL' if disagreements else 'ok  '} one trader, one trade holds in the CLI too")


section("5. FLAGS REACH THE CONFIG")
flagged = cli.build_config(cli.build_parser().parse_args([
    "--initial-accounts", "3", "--stagger-trades", "40", "--rr-max", "9.5",
    "--base-risk-pct", "1.5", "--no-rotation", "--firm", "wwa",
]))
check("initial_accounts", flagged.initial_accounts, 3)
check("stagger_trades", flagged.stagger_trades, 40)
check("rr_max", flagged.rr_max, 9.5)
check("eval_p1_risk_pct via --base-risk-pct", flagged.eval_p1_risk_pct, 1.5)
check("eval_p2_risk_pct via --base-risk-pct", flagged.eval_p2_risk_pct, 1.5)
check("rotation off", (flagged.rotation_on_trades, flagged.rotation_off_trades), (0, 0))

# A profile really changes the trader now, rather than only the label.
for name in presets.profile_names():
    built = cli.build_config(cli.build_parser().parse_args(["--profile", name]))
    trader = presets.profile(name)
    if (built.win_prob, built.rr_mean, built.rr_std, built.trade_acceptance) != (
            trader.win_prob, trader.rr_mean, trader.rr_std, trader.trade_acceptance):
        failures.append(f"profile {name} did not reach the config")
print(f"  ok   all {len(presets.profile_names())} profiles reach the config")


section("6. THE PRESETS ARE STILL NOT CALIBRATED")
# Not a failure -- a standing reminder. Every profile realizes a bigger edge
# than it nominally has, so no run of any of them tests the zero-EV claim.
rows = [{"profile": name,
         "nominal R": f"{p.nominal_r_per_trade:+.3f}",
         "measured R": "n/a" if p.realized_r_per_trade is None else f"{p.realized_r_per_trade:+.3f}",
         "gap": "n/a" if p.edge_gap is None else f"{p.edge_gap:+.3f}",
         "calibrated": p.calibrated}
        for name, p in sorted(presets.load_profiles().items())]
print(pd.DataFrame(rows).to_string(index=False))
if not any(row["calibrated"] and float(row["nominal R"]) <= 0.0 for row in rows):
    print("\n  NOTE: still no calibrated zero-EV or negative-EV profile. Payouts from any "
          "\n        profile here are a profitable trader making money, not structure.")


print(f"\n{'=' * 70}")
if failures:
    print(f"{len(failures)} FAILURE(S): " + ", ".join(failures))
    sys.exit(1)
print("PARITY HOLDS — one model, one set of defaults")
