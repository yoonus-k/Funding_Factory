"""The CLI and the dashboard must be the same model, with the same defaults.

This is the check that the duplicate implementation is really gone. The model
used to exist twice and the copies drifted: the CLI's version drew an
independent outcome per account, so one trader could win a trade on one account
and lose it on another at the same instant -- manufacturing exactly the
diversification the simulator exists to measure.

The second half is newer and just as important. The two drivers used to carry
their own defaults, and those drifted too (a 3-trade day vs a 5-trade day, a
0.55 common shock vs 0.03). Both now compose their config from
`tradesync/config/*.yaml` via `SimulationConfig.from_preset`, and this asserts that a
bare CLI invocation lands on exactly the same config a bare preset does.

Run after any change to `tradesync/cli`, `tradesync/app` or `tradesync/engine`.

    python checks/parity.py
"""

from __future__ import annotations

import sys
from dataclasses import fields
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from tradesync.cli import main as cli  # noqa: E402
from tradesync.engine import Simulator  # noqa: E402
from tradesync.models import presets  # noqa: E402
from tradesync.models.config import PHASE_FIELDS, SimulationConfig  # noqa: E402
from tradesync.models.enums import Phase  # noqa: E402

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
preset = SimulationConfig.from_preset(profile="bleeder", firm="reference")
drift = {field.name: (getattr(bare, field.name), getattr(preset, field.name))
         for field in fields(SimulationConfig)
         if getattr(bare, field.name) != getattr(preset, field.name)}
check("CLI defaults == preset defaults", drift, {})

# Nothing in the YAML may name a field the model has no slot for, and nothing
# the model needs may be missing -- from_preset would have raised, so this is
# really a readability assertion about where each field comes from.
covered = (set(presets.load_defaults())
           | set(presets.profile("bleeder").as_config_fields())
           | set(presets.firm("reference").as_config_fields())
           | {"profile"})
check("every config field has a declared source", sorted(SimulationConfig.field_names() - covered), [])

# THE UNIT IS A TRADE. Nothing may reintroduce a week: a second denomination for
# one quantity is how the config, the engine and the chart came to disagree.
week_named = sorted(name for name in SimulationConfig.field_names()
                    if "week" in name or "day" in name)
# `min_trading_days` is the one legitimate day-denominated field: it is a FIRM's
# calendar rule -- "you must trade on N distinct days before we pay you" -- not
# the model re-denominating its own unit. `trades_per_day` is what converts
# between them, and Phase 6 is where it stopped being decorative.
check("no week-denominated config field", week_named,
      ["min_trading_days", "trades_per_day"])

# THE NEWS GUARD IS LIVE-ONLY, and this is the line that keeps it that way. The
# simulator has no clock and no economic calendar -- its horizon is a count of
# trades, not a span of time, so there is no minute for a release to land on. A
# config field the engine never reads is the inert-parameter debt this repo has
# already paid off once, and `tradesync/live/news.py` holds its own defaults precisely
# so `defaults.yaml` does not have to carry eight settings nothing in `engine/`
# would ever consult.
check("no news setting leaks into the simulator's config",
      sorted(n for n in SimulationConfig.field_names() if "news" in n), [])

# THE CHANNEL IS LIVE-ONLY ON THE SAME TERMS. The simulator has no Telegram, no
# group to post to and no clock to send a daily report on, and `notify.DEFAULTS`
# holds the six settings for exactly the reason `news.DEFAULTS` holds its eight.
check("no notification setting leaks into the simulator's config",
      sorted(n for n in SimulationConfig.field_names() if "notify" in n), [])

# The three levels are one structure, so every level declares every setting --
# a level missing one would be a level that behaves differently by accident.
raw = presets.load_defaults()
for phase in Phase.ORDER:
    for name in PHASE_FIELDS:
        key = f"{phase}_{name}"
        check(f"defaults.yaml declares phases.{phase}.{name}",
              key in raw and getattr(preset, key) == raw[key], True)
check("seats_for reads the per-level field",
      [preset.seats_for(p) for p in Phase.ORDER],
      [preset.phase_field(p, "seats") for p in Phase.ORDER])
check("every level ladders and rotates",
      all(preset.stagger_for(p) > 0 and preset.rotation_for(p) != (0, 0) for p in Phase.ORDER),
      True)


section("3. CLI RESULT == DASHBOARD RESULT, SAME CONFIG AND SEED")
args = cli.build_parser().parse_args([
    "--profile", "bleeder", "--cycles", "3", "--seed", "77",
    "--no-sweep", "--monte-carlo-runs", "2",
])
config = cli.build_config(args)

result = cli.simulate_run(config)      # the CLI path
sim = Simulator(config)             # the dashboard path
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
    "--initial-accounts", "3", "--p1-stagger-trades", "40", "--rr-max", "9.5",
    "--base-risk-pct", "1.5", "--no-rotation", "--firm", "reference",
]))
check("initial_accounts", flagged.initial_accounts, 3)
check("eval1_stagger_trades", flagged.stagger_for(Phase.EVAL1), 40)
check("rr_max", flagged.rr_max, 9.5)
check("eval_p1_risk_pct via --base-risk-pct", flagged.eval_p1_risk_pct, 1.5)
check("eval_p2_risk_pct via --base-risk-pct", flagged.eval_p2_risk_pct, 1.5)
# --no-rotation acts on all three levels: they are one machine, so switching it
# off for funded alone would be a lie.
check("rotation off everywhere", [flagged.rotation_for(p) for p in Phase.ORDER],
      [(0, 0)] * len(Phase.ORDER))
laddered_off = cli.build_config(cli.build_parser().parse_args(["--no-stagger"]))
check("ladder off everywhere", [laddered_off.stagger_for(p) for p in Phase.ORDER],
      [0] * len(Phase.ORDER))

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
