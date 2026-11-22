# the reference architecture Strategy Simulator Guide

> **STATUS 2026-10-18: the concepts are current, the entry point is not what it
> was.** `scripts/the guide's strategy script` became
> [`simulate.py`](../../simulate.py) at the repository root, and the profile names
> it documents were superseded — `declining`, `breakeven`, `profitable` are now
> the field guide's archetypes (`bleeder`, `flatline`, `grinder`, `climber`,
> `rocket`), with the originals kept loadable as `v1_declining` and friends so
> stored runs still open. The command lines below have been corrected; the
> parameter reference in §8 is generated from nothing and may lag `simulate.py
> --help`, which is authoritative. For the architecture rather than the model,
> read [`../README.md`](../../README.md) and [`../CLAUDE.md`](../../CLAUDE.md).

This document explains the purpose, mechanics, assumptions, parameters, outputs, and practical interpretation of the simulator implemented in [`simulate.py`](../../simulate.py).

The simulator is intended to validate the the reference architecture prop-firm architecture as a research model, not to guarantee live performance. It is a scenario engine for studying how the structure behaves under different trader profiles, payout rules, and parameter combinations.

## 1. What The Simulator Is Trying To Answer

The the reference architecture strategy thesis is not just "can the trader make money?" It is:

1. Can a trader with modest or even negative personal expectancy still extract payouts through a staged prop-firm deployment structure?
2. How sensitive is that outcome to win rate, reward:risk, trade frequency, account rotation, and payout rules?
3. What happens when the same behavioral profile is deployed through multiple accounts that are staggered in time instead of being copy-traded as one fragile stack?
4. How much of the result is due to strategy edge, and how much is due to structure?

The simulator is built to explore exactly those questions.

## 2. High-Level Model

The simulator represents the the reference architecture concept as a multi-layer system:

1. A trader profile defines baseline win probability, reward:risk, and how often candidate trades are actually taken.
2. A hidden market regime stream introduces changing conditions such as clean trend, chop, volatile conditions, and trend-friendly periods.
3. Multiple accounts are maintained in a pipeline, with evaluation accounts graduating into funded accounts.
4. Funded accounts lock profits when they reach a target threshold, then reset if profit reset is enabled.
5. Failed accounts are removed from the active stack.
6. The simulator tracks total locked payouts, end-of-cycle account states, equity curve, and Monte Carlo outcome dispersion.

The output is a research report rather than a single yes/no verdict.

## 3. The Underlying Strategy Logic

The simulator is aligned with the the reference architecture presentation you analyzed earlier:

1. **Golden Bullet** maps to the evaluation phase.
   - It models aggressive progress toward passing evaluations.
   - Risk can step up after losses through a multiplier.
   - The goal is to clear the evaluation quickly enough that the fee is treated as a capped acquisition cost.

2. **Revolving Door** maps to the funded phase.
   - Several accounts are active at the same time.
   - Accounts are staggered so they do not all experience the same lifecycle at the same time.
   - Profit is locked at a fixed threshold, and the account can optionally reset back to its starting balance.

3. **SCALP** is represented abstractly as the trade-generation layer.
   - The simulator does not re-create the exact discretionary chart logic.
   - Instead, it models the strategy as a repeatable, high-level intraday process with a baseline win probability and reward:risk distribution.

This means the simulator is validating the architecture thesis, not a line-by-line market-entry algorithm.

## 4. What Is Modeled

### 4.1 Trader Profiles

The script includes preset trader profiles:

1. `breakeven`
2. `profitable`
3. `declining`
4. `rocket`
5. `flatline`

Each profile changes the base win probability, typical reward:risk, and trade acceptance rate.

The `declining` profile is the losing profile you requested. It starts from a weaker baseline than the breakeven and profitable profiles, but it can still generate payouts if the structure is favorable enough.

### 4.2 Regime Dynamics

The simulator uses a hidden regime stream to create changing market conditions:

1. `trend`
2. `clean`
3. `chop`
4. `volatile`

Each regime shifts:

1. Win probability.
2. Reward:risk distribution.
3. Noise or shock intensity.

The regime changes are stochastic, meaning the same profile can produce materially different outcomes depending on the order of conditions.

### 4.3 Trade Acceptance

Not every candidate setup becomes a trade. The simulator applies a trade acceptance probability so that a profile does not trade every single opportunity.

This is important because the the reference architecture thesis is not about hyperactive overtrading. It is about selective participation and structure-aware deployment.

### 4.4 Risk Scaling

The simulator supports different risk behavior in eval and funded phases:

1. Eval accounts can increase risk after losses using a multiplier.
2. Funded accounts use a fixed risk percent per trade.
3. All risk is capped by a maximum percent.

The current implementation interprets `risk_pct` values as percentages and converts them into fractions before calculating trade risk.

### 4.5 Profit Locking

When a funded account reaches the lock threshold:

1. The profit above the starting balance is captured as a payout.
2. That payout is added to total locked payouts.
3. The fee bankroll is increased by the payout.
4. If profit reset is enabled, the account balance resets to the starting balance.

This is the key compounding mechanic in the simulation.

## 5. State Machine

Each account has one of several phases or statuses.

### 5.1 Eval Phase

The account begins as an evaluation account.

It can:

1. Continue trading and accumulate profit.
2. Pass the target and convert to funded status.
3. Fail if it hits the drawdown threshold.

### 5.2 Funded Phase

After passing the evaluation, the account becomes funded.

It can:

1. Continue trading.
2. Lock profit when the funded threshold is reached.
3. Fail if the drawdown threshold is hit.
4. Reset or complete depending on the `profit_reset_after_lock` setting.

### 5.3 Failure State

When an account breaches its drawdown threshold, it transitions to `failed`.

Failed accounts are no longer active.

### 5.4 Completion State

If profit reset is disabled, a funded account can move to a completed state after payout.

This is useful for testing single-cycle extraction behavior rather than a continuous revenue machine.

## 6. Core Assumptions

This simulator makes a number of simplifying assumptions. These are deliberate, because the goal is to study structure rather than microstructure.

1. There is no real broker connection.
2. There is no tick-by-tick slippage model.
3. There is no spread widening model tied to actual economic events.
4. There is no calendar-based news filter.
5. There is no live execution latency model.
6. Trade outcomes are probabilistic and regime-adjusted, not derived from replayed market bars.
7. The model assumes that payout mechanics are the dominant structural variable once a trader has an acceptable baseline process.

These assumptions are good enough for architecture testing, but not enough for live trading validation.

## 7. Command-Line Usage

### 7.1 Basic Run

Run the default breakeven profile:

```bash
python simulate.py
```

### 7.2 Losing Profile Over 10 Cycles

Run the declining profile for more than 10 cycles:

```bash
python simulate.py --profile bleeder --cycles 12 --no-sweep --monte-carlo-runs 50 --output-dir artifacts/bleeder_12cyc
```

### 7.3 Heavier Validation Run

Increase the horizon and keep the sweep enabled:

```bash
python simulate.py --profile flatline --cycles 24 --monte-carlo-runs 500 --output-dir artifacts/full_run
```

## 8. CLI Parameter Reference

Below is the full meaning of the major parameters.

### 8.1 Profile and Randomness

1. `--profile`
   - Chooses the baseline trader archetype.
   - Default: `breakeven`
   - Choices: `breakeven`, `profitable`, `declining`, `rocket`, `flatline`

2. `--seed`
   - Base seed for all random draws.
   - Use this when you want reproducible simulation runs.

### 8.2 Simulation Horizon

1. `--cycles`
   - Number of cycle blocks to simulate.
   - A larger number gives more structural evidence.

2. `--trades-per-cycle`
   - Number of trade steps per cycle block.
   - Higher values mean more market activity inside each cycle.

3. `--trades-per-day`
   - Used to create a day-based structure for the simulation.
   - This affects how the account pipeline staggers activation.

### 8.3 Account Pipeline

1. `--pipeline-depth`
   - Number of staged evaluation accounts initially created.

2. `--accounts-per-rotation`
   - Maximum number of funded accounts kept live at once.

3. `--initial-fee-bankroll`
   - Starting fee capital available to pay for evaluations.

### 8.4 Evaluation Phase

1. `--eval-fee`
   - Cost of a single evaluation.

2. `--eval-start-balance`
   - Notional evaluation account starting balance.

3. `--eval-target-pct`
   - Profit target required to pass the evaluation.

4. `--eval-fail-pct`
   - Drawdown threshold that fails the evaluation.

5. `--base-risk-pct`
   - Base risk percent for evaluation trades.

6. `--loss-risk-multiplier`
   - Multiplier applied to eval risk after each loss.

7. `--max-risk-pct`
   - Hard maximum risk percentage allowed.

### 8.5 Funded Phase

1. `--funded-start-balance`
   - Starting balance for funded accounts.

2. `--funded-lock-pct`
   - Profit threshold at which payout is locked.

3. `--funded-fail-pct`
   - Drawdown threshold that fails a funded account.

4. `--funded-risk-pct`
   - Fixed risk percentage used for funded trades.

5. `--no-profit-reset`
   - If set, profit is not reset after payout locking.

### 8.6 Trade Generation

1. `--trade-acceptance`
   - Probability that a candidate setup is actually taken.

2. `--common-shock-std`
   - Shared shock magnitude affecting all accounts.

3. `--idiosyncratic-shock-std`
   - Account-specific noise term.

4. `--rr-mean`
   - Mean reward:risk multiple for winning trades.

5. `--rr-std`
   - Standard deviation of the reward:risk distribution.

6. `--rr-min`
   - Minimum reward:risk value allowed.

7. `--rr-max`
   - Maximum reward:risk value allowed.

8. `--win-prob`
   - Baseline win probability before regime adjustments.

9. `--regime-switch-prob`
   - Probability that the hidden regime changes at a step.

### 8.7 Replacement Logic

1. `--max-cycles-without-replacement`
   - Controls the replacement trigger logic for failed accounts.

### 8.8 Output Controls

1. `--output-dir`
   - Directory where charts and CSVs are written.

2. `--no-sweep`
   - Disables the parameter sweep section of the report.

### 8.9 Sweep Controls

1. `--sweep-rr-min`
2. `--sweep-rr-max`
3. `--sweep-rr-steps`
4. `--sweep-win-min`
5. `--sweep-win-max`
6. `--sweep-win-steps`

These control the grid used for sensitivity testing.

### 8.10 Monte Carlo Controls

1. `--monte-carlo-runs`
   - Number of Monte Carlo replications.

2. ~~`--monte-carlo-trades`~~ and ~~`--monte-carlo-accounts`~~
   - Gone. The horizon is `--cycles × --trades-per-cycle`, which is the same
     quantity stated once instead of twice.

## 9. How The Simulation Works Internally

This section explains the logic in operational order.

### 9.1 Configuration Build

The script first merges:

1. The selected profile preset.
2. The command-line arguments.
3. Default values for missing overrides.

This produces a `SimulationConfig` object.

### 9.2 Market Regime Stream

The simulator builds a sequence of regimes for the whole run.

Each step can either:

1. Stay in the current regime.
2. Switch to a new regime based on `regime_switch_prob`.

### 9.3 Account Initialization

The simulator seeds a pipeline of evaluation accounts.

Each account tracks:

1. Balance.
2. Starting balance.
3. Peak and trough balance.
4. Trade counts.
5. Win/loss counts.
6. Lock payouts.
7. Drawdown.
8. Lifecycle status.

### 9.4 Trade Decision

For each active account and each step:

1. The simulator decides whether a setup is taken.
2. If a trade is taken, it calculates risk percent.
3. It samples a win/loss outcome.
4. It samples reward:risk when the trade is a win.
5. It computes profit or loss.
6. It updates account state.

### 9.5 Eval Pass / Funded Lock

If an eval account crosses its target, it becomes funded.

If a funded account crosses its lock threshold:

1. The profit above the starting balance is realized.
2. The payout is added to total extracted value.
3. The balance may reset.

### 9.6 Failure Handling

If the account falls below the failure threshold, it is marked failed and excluded from future steps.

### 9.7 End-of-Step Equity Calculation

At every step the simulator updates:

1. Bankroll.
2. Locked payouts total.
3. Active account balances.
4. Net equity.

This gives the equity curve you see in the final chart.

## 10. What The Outputs Mean

The simulator writes several artifacts into the output directory.

### 10.1 `trade_log.csv`

This file records every trade event and skip event.

Important columns include:

1. `step`
2. `day`
3. `account_id`
4. `phase`
5. `status_before`
6. `status_after`
7. `was_trade_taken`
8. `win`
9. `risk_pct`
10. `risk_amount`
11. `rr`
12. `pnl`
13. `balance_before`
14. `balance_after`
15. `locked_payout`
16. `reason`
17. `regime`
18. `market_score`

Use this file when you want to audit the decision path of the simulation.

### 10.2 `account_states.csv`

This file summarizes the final state of every account.

Important columns include:

1. `account_id`
2. `phase`
3. `status`
4. `trade_count`
5. `wins`
6. `losses`
7. `balance`
8. `starting_balance`
9. `peak_balance`
10. `trough_balance`
11. `locked_payout`
12. `total_payout`
13. `total_loss`
14. `current_loss_streak`
15. `max_drawdown_pct`
16. `passes`
17. `fails`
18. `last_trade_step`

Use this file to understand which accounts survived, failed, or extracted payouts.

### 10.3 `equity_curve.csv`

This file contains the step-by-step equity curve.

It includes:

1. `step`
2. `day`
3. `bankroll`
4. `locked_payout_total`
5. `active_balance_total`
6. `net_equity`

Use this file to inspect compounding and drawdown behavior over time.

### 10.4 `monte_carlo.csv`

This file stores the outcomes of the Monte Carlo replication batch.

Use it to inspect dispersion in final outcomes.

### 10.5 `sweep.csv`

This file is written when the parameter sweep is enabled.

It records final net equity under combinations of win probability and reward:risk mean.

### 10.6 `summary.json`

This file contains the full configuration and top-level metrics.

It is the quickest artifact for programmatic reporting.

### 10.7 `simulation_report.png`

This chart combines:

1. Net equity over time.
2. End-of-cycle account states.
3. Monte Carlo distribution.
4. Parameter sweep heatmap when enabled.

This is the most human-readable artifact in the set.

## 11. How To Read The Results

The simulator is useful only if you interpret it correctly.

### 11.1 Do Not Look Only At Total Payout

Total payout can be misleading by itself.

You also need to check:

1. How many accounts failed.
2. How concentrated the gains were.
3. Whether the payout curve is stable across Monte Carlo runs.
4. Whether the equity curve depends on a single lucky regime.

### 11.2 Look At The Distribution, Not Just The Median

The Monte Carlo batch shows whether the architecture is robust or whether it only works in a narrow path.

You should care about:

1. Median final equity.
2. Tail outcomes.
3. Variability between runs.

### 11.3 Compare Strategy Edge Versus Structural Edge

The simulator is specifically designed to test whether the structure alone can produce payouts from a weak profile.

If a losing profile still produces reasonable payouts, that supports the structure thesis.

If it does not, then the claim that zero EV is sufficient becomes weaker under the chosen assumptions.

## 12. Important Caveats

This is a research simulation, not proof of live profitability.

### 12.1 It Is A Model, Not The Market

The simulator does not replay real market microstructure.

That means it cannot fully capture:

1. Spread spikes.
2. Slippage.
3. Execution latency.
4. Broker rule changes.
5. News-driven discontinuities.

### 12.2 It Assumes Structured Behavior

The architecture works only if the trader can actually follow the process.

Operational mistakes can destroy the intended edge.

### 12.3 It Can Overstate Structural Power

If the assumptions are too favorable, the simulator may make the strategy look more robust than it really is.

This is why the sweep and Monte Carlo views matter.

### 12.4 The Result Is Sensitive To Configuration

Changing the following can materially alter the outcome:

1. Win probability.
2. Reward:risk distribution.
3. Funded lock threshold.
4. Funded fail threshold.
5. Profit reset behavior.
6. Number of active accounts.
7. Trade acceptance rate.

## 13. Recommended Research Workflow

If you want to use this simulator properly, run it in layers.

### 13.1 Start With A Known Profile

Recommended first runs:

1. `breakeven`
2. `declining`

These help you compare the structure under weak and neutral skill assumptions.

### 13.2 Reduce The Sweep First

Start with:

1. Low Monte Carlo count.
2. Small cycle count.
3. Sweep disabled or reduced.

Once the basic run is stable, increase the workload.

### 13.3 Stress Test One Variable At A Time

Try changing:

1. `funded_lock_pct`
2. `funded_fail_pct`
3. `accounts_per_rotation`
4. `profit_reset_after_lock`
5. `trade_acceptance`

This tells you which assumption is carrying the result.

### 13.4 Compare Profiles Using The Same Seed

Use the same seed when comparing profiles so you can isolate the effect of the profile itself from the effect of random path noise.

## 14. Interpreting The Declining Profile Run

In the 12-cycle declining-profile run, the simulator still produced strong extraction because the structure was able to:

1. Capture enough winning windows.
2. Lock profits before later reversals.
3. Maintain enough surviving accounts to keep the pipeline moving.

That does not mean the strategy is automatically live-ready.

It means the architecture is powerful under the simulator's assumptions.

The exact same result would need to be stress tested against stricter assumptions before any practical conclusion is made.

## 15. Practical Next Steps For This Repo

If you want to extend the simulator, the next valuable upgrades are:

1. Add a replay mode from historical trade sequences.
2. Add prop-firm-specific rule presets.
3. Add explicit transaction-cost and slippage modeling.
4. Add news/session filters.
5. Add side-by-side comparison of multiple profiles in one figure.
6. Add a JSON config file mode so the simulator can be run from saved scenarios.

## 16. Bottom Line

This simulator is a structural validation tool.

It is designed to answer whether the the reference architecture deployment logic can monetize variance and payout rules across multiple accounts, not whether the trader has a durable market edge.

The core idea is:

1. Personal trading edge matters for long-term sustainability.
2. Structure matters for payout extraction.
3. The simulator lets you study both, separately and together.

If you want to validate the strategy honestly, this is the right place to start, because it makes the assumptions explicit and the outcomes auditable.