"""Batch command line: one run, a Monte Carlo band, and a sensitivity sweep.

A driver over `wwa.engine`, nothing more. This script used to carry its own copy
of the config, the account state, the regime table and the whole trade loop, and
the two copies drifted: the copy here still gave every account an independent
outcome, so one trader could win a trade on one account and lose it on another
at the same instant. That manufactured the diversification the simulator exists
to measure. `checks/parity.py` is what keeps it from coming back.

Every flag defaults to `None` and falls through to `wwa/config/*.yaml`, so the
CLI and the dashboard cannot disagree about a default. `--help` prints the YAML
value for each one.

    python simulate.py --profile declining --cycles 12 --no-sweep --monte-carlo-runs 50

Start small: the sweep is `sweep_win_steps x sweep_rr_steps` *full simulations*
(100 by default) and Monte Carlo is another 100 on top.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from wwa.engine import WWASimulator
from wwa.models import presets
from wwa.models.config import SimulationConfig
from wwa.models.enums import CashFlow, Phase, Status


@dataclass
class RunResult:
    trade_log: pd.DataFrame
    account_summary: pd.DataFrame
    equity_curve: pd.DataFrame
    metrics: dict[str, float | int | str]
    cash_events: pd.DataFrame


def _format_money(value: float) -> str:
    if value < 0:
        return f"-${abs(value):,.2f}"
    return f"${value:,.2f}"


# ===========================================================================
# Flags
# ===========================================================================
# (flag, type, config field, help). One row per overridable field; the default
# shown in --help is read from the YAML, so this table cannot go stale.
FLAGS: list[tuple[str, type, str, str]] = [
    ("--seed", int, "seed", "Base random seed"),
    ("--cycles", int, "cycles", "Blocks of trades to simulate"),
    ("--trades-per-cycle", int, "trades_per_cycle", "Trades per block"),
    ("--trades-per-day", int, "trades_per_day", "Trades per day for day-stamped accounting"),

    ("--initial-accounts", int, "initial_accounts",
     "Evaluations BOUGHT at step 0 (started on a ladder, one per rung)"),
    ("--p2-buffer-cap", int, "p2_buffer_cap", "Accounts queued for a Phase 2 slot"),
    ("--funded-buffer-cap", int, "funded_buffer_cap", "Accounts queued for a funded slot"),
    ("--accounts-per-rotation", int, "accounts_per_rotation", "Legacy field, retained on the config"),

    ("--initial-fee-bankroll", float, "initial_fee_bankroll", "Cash reserved for evaluation fees"),
    ("--eval-fee", float, "eval_fee", "Per-evaluation fee (firm rule)"),
    ("--eval-start-balance", float, "eval_start_balance", "Evaluation account size (firm rule)"),
    ("--eval-p1-target-pct", float, "eval_p1_target_pct", "Phase 1 profit target %% (firm rule)"),
    ("--eval-p2-target-pct", float, "eval_p2_target_pct", "Phase 2 profit target %% (firm rule)"),
    ("--eval-fail-pct", float, "eval_fail_pct", "Evaluation drawdown limit %% (firm rule)"),
    ("--funded-start-balance", float, "funded_start_balance", "Funded account size (firm rule)"),
    ("--funded-lock-pct", float, "funded_lock_pct", "Profit lock threshold %% (firm rule)"),
    ("--funded-fail-pct", float, "funded_fail_pct", "Funded drawdown limit %% (firm rule)"),

    ("--funded-risk-pct", float, "funded_risk_pct", "Risk %% per funded trade"),
    ("--eval-p1-risk-pct", float, "eval_p1_risk_pct", "Phase 1 risk %% (see --base-risk-pct)"),
    ("--eval-p2-risk-pct", float, "eval_p2_risk_pct", "Phase 2 risk %% (see --base-risk-pct)"),
    ("--loss-risk-multiplier", float, "loss_risk_multiplier", "Eval risk multiplier after each loss"),
    ("--max-risk-pct", float, "max_risk_pct", "Absolute cap on per-trade risk %%"),

    ("--win-prob", float, "win_prob", "Baseline win probability (overrides the profile)"),
    ("--rr-mean", float, "rr_mean", "Mean reward:risk on winners (overrides the profile)"),
    ("--rr-std", float, "rr_std", "Reward:risk volatility (overrides the profile)"),
    ("--trade-acceptance", float, "trade_acceptance", "Chance a setup is taken (overrides the profile)"),
    ("--rr-min", float, "rr_min", "Minimum sampled reward:risk"),
    ("--rr-max", float, "rr_max", "Maximum sampled reward:risk -- clipping this low erases the profiles"),
    ("--common-shock-std", float, "common_shock_std", "Shared shock magnitude"),
    ("--idiosyncratic-shock-std", float, "idiosyncratic_shock_std", "Legacy field; the shared stream makes it inert"),
    ("--regime-switch-prob", float, "regime_switch_prob", "Probability of a regime shift per step"),

    # The three levels, one row each per setting. Everything is in TRADES --
    # there is no week in this model, so there is no second denomination to
    # convert from and no flag that means the same thing twice.
    ("--p1-seats", int, "eval1_seats", "Phase 1 seats (calendar rows)"),
    ("--p2-seats", int, "eval2_seats", "Phase 2 seats (calendar rows)"),
    ("--funded-seats", int, "funded_seats", "Funded seats (calendar rows)"),
    ("--p1-stagger-trades", int, "eval1_stagger_trades", "Ladder rung entering Phase 1, in trades"),
    ("--p2-stagger-trades", int, "eval2_stagger_trades", "Ladder rung entering Phase 2, in trades"),
    ("--funded-stagger-trades", int, "funded_stagger_trades",
     "Ladder rung entering Funded, in trades"),
    ("--p1-rotation-on-trades", int, "eval1_rotation_on_trades", "Phase 1 duty cycle: trades ON"),
    ("--p1-rotation-off-trades", int, "eval1_rotation_off_trades", "Phase 1 duty cycle: trades OFF"),
    ("--p2-rotation-on-trades", int, "eval2_rotation_on_trades", "Phase 2 duty cycle: trades ON"),
    ("--p2-rotation-off-trades", int, "eval2_rotation_off_trades", "Phase 2 duty cycle: trades OFF"),
    ("--rotation-on-trades", int, "funded_rotation_on_trades", "Funded duty cycle: trades ON"),
    ("--rotation-off-trades", int, "funded_rotation_off_trades", "Funded duty cycle: trades OFF"),
    ("--funded-profit-split-pct", float, "funded_profit_split_pct",
     "Share of locked profit the trader keeps (100 = the guide's gross figures)"),
    ("--execution-noise-std", float, "execution_noise_std", "Fill slippage on a shared winner's R"),

    ("--max-cycles-without-replacement", int, "max_cycles_without_replacement", "Legacy replacement trigger"),
    ("--sweep-rr-min", float, "sweep_rr_min", "Sweep grid minimum rr mean"),
    ("--sweep-rr-max", float, "sweep_rr_max", "Sweep grid maximum rr mean"),
    ("--sweep-rr-steps", int, "sweep_rr_steps", "Sweep grid rr points"),
    ("--sweep-win-min", float, "sweep_win_min", "Sweep grid minimum win probability"),
    ("--sweep-win-max", float, "sweep_win_max", "Sweep grid maximum win probability"),
    ("--sweep-win-steps", int, "sweep_win_steps", "Sweep grid win probability points"),
    ("--monte-carlo-runs", int, "monte_carlo_runs", "Monte Carlo replications"),
    ("--monte-carlo-trades", int, "monte_carlo_trades", "Monte Carlo trade horizon"),
    ("--monte-carlo-accounts", int, "monte_carlo_accounts", "Accounts in Monte Carlo validation"),
]


def build_parser() -> argparse.ArgumentParser:
    defaults = presets.load_defaults()
    parser = argparse.ArgumentParser(
        prog="simulate.py",
        description="WWA prop-firm architecture simulator: staged evaluations, a funded "
                    "fleet, profit locking and fee recycling, with Monte Carlo and a "
                    "sensitivity sweep.",
    )
    # Legacy profiles are accepted but not advertised: an invocation recorded in
    # a notebook a year ago should still run.
    parser.add_argument("--profile", default="bleeder",
                        choices=presets.profile_names(include_legacy=True),
                        help="Trader profile (wwa/config/profiles/*.yaml)")
    parser.add_argument("--firm", default="wwa", choices=presets.firm_names(),
                        help="Prop-firm rule set (wwa/config/firms/*.yaml)")
    parser.add_argument("--output-dir", default=None,
                        help=f"Directory for charts and CSV outputs (default: {defaults['output_dir']})")

    firm_fields = set(presets.firm("wwa").as_config_fields())
    trader_fields = set(presets.profile("bleeder").as_config_fields())
    # Resolved once so --help prints the value a bare run actually uses.
    composed = SimulationConfig.from_preset()
    for flag, kind, field, help_text in FLAGS:
        if field in defaults:
            shown = defaults[field]
        elif hasattr(composed, field):
            shown = getattr(composed, field)
        elif field in firm_fields:
            shown = "from --firm"
        elif field in trader_fields:
            shown = "from --profile"
        else:  # pragma: no cover - a FLAGS row with nowhere to get a default
            shown = "none"
        parser.add_argument(flag, type=kind, default=None,
                            help=f"{help_text} (default: {shown})")

    # `--base-risk-pct` predates the per-stage flags and still sets both.
    parser.add_argument("--base-risk-pct", type=float, default=None,
                        help="Risk %% per eval trade; fallback for BOTH evaluation stages")

    parser.add_argument("--no-stagger", action="store_true",
                        help="Start every account the moment it is seated, at every level "
                             "-- the copy-trading failure mode")
    parser.add_argument("--no-rotation", action="store_true",
                        help="Disable the duty cycle at all three levels")
    parser.add_argument("--no-profit-reset", action="store_true",
                        help="Retire a funded account after a payout instead of resetting it")
    parser.add_argument("--sweep", action="store_true", help="Run the sensitivity sweep")
    parser.add_argument("--no-sweep", action="store_true",
                        help="Skip the sensitivity sweep (default; kept for older invocations)")
    return parser


def build_config(args: argparse.Namespace) -> SimulationConfig:
    """Compose the config: YAML defaults, then profile, then firm, then flags."""
    overrides = {field: getattr(args, flag.lstrip("-").replace("-", "_"))
                 for flag, _, field, _ in FLAGS}

    if args.base_risk_pct is not None:
        for field in ("eval_p1_risk_pct", "eval_p2_risk_pct"):
            if overrides.get(field) is None:
                overrides[field] = args.base_risk_pct
    if args.output_dir is not None:
        overrides["output_dir"] = args.output_dir
    # Both switches act on all three levels: the levels are one machine, so
    # "no rotation" that left two of them rotating would be a lie.
    if args.no_stagger:
        overrides["stagger_enabled"] = False
        for phase in Phase.ORDER:
            overrides[f"{phase}_stagger_trades"] = 0
    if args.no_rotation:
        for phase in Phase.ORDER:
            overrides[f"{phase}_rotation_on_trades"] = 0
            overrides[f"{phase}_rotation_off_trades"] = 0
    if args.no_profit_reset:
        overrides["profit_reset_after_lock"] = False
    if args.sweep:
        overrides["generate_sweep"] = True
    if args.no_sweep:
        overrides["generate_sweep"] = False

    return SimulationConfig.from_preset(profile=args.profile, firm=args.firm, **overrides)


# ===========================================================================
# Running
# ===========================================================================
def simulate_run(config: SimulationConfig, seed_offset: int = 0) -> RunResult:
    """Run the engine once and shape its output into the CLI's report tables."""
    sim = WWASimulator(config, seed_offset=seed_offset)
    sim.run_all()

    trade_df = sim.get_trades().copy()
    equity_df = pd.DataFrame([asdict(event) for event in sim.equity_events])
    cash_df = pd.DataFrame([asdict(event) for event in sim.cash_events])
    account_df = pd.DataFrame([
        {
            "account_id": account.account_id,
            "phase": account.phase,
            "status": account.status,
            "purchased_step": account.purchased_step,
            "start_step": account.start_step,
            "wait_steps": account.wait_steps,
            "trade_count": account.trade_count,
            "wins": account.wins,
            "losses": account.losses,
            "balance": account.balance,
            "locked_payout": account.locked_payout,
            "total_payout": account.total_payout,
            "max_drawdown_pct": account.max_drawdown_pct,
            "passes": account.passes,
            "fails": account.fails,
            "last_trade_step": account.last_trade_step,
            "rotation_offset": account.rotation_offset,
        }
        for account in sim.all_accounts()
    ])

    state = sim.get_state()
    funnel = sim.get_funnel()
    diagnostics = sim.get_diagnostics()

    max_sys_dd = 0.0
    if not equity_df.empty:
        peak_equity = equity_df["net_equity"].cummax()
        max_sys_dd = float(((peak_equity - equity_df["net_equity"]) / peak_equity).max()) * 100.0

    taken = trade_df[trade_df["was_trade_taken"]] if not trade_df.empty else trade_df
    total_eval_fees = (
        float(abs(cash_df.loc[cash_df["event"] == CashFlow.EVAL_FEE, "amount"].sum()))
        if not cash_df.empty else 0.0
    )
    locked = float(state["locked_payout_total"])
    failed = (account_df[account_df["status"] == Status.FAILED]
              if not account_df.empty else account_df)

    metrics = {
        "profile": config.profile,
        "seed": config.seed,
        "cycles": config.cycles,
        "trades": int(len(trade_df)),
        "accounts": int(len(account_df)),
        "total_locked_payout": locked,
        "bankroll_end": float(state["bankroll"]),
        "net_equity_end": float(equity_df.iloc[-1]["net_equity"] if not equity_df.empty
                                else state["bankroll"]),
        "max_system_drawdown_pct": round(max_sys_dd, 2),
        "roi_vs_fees_pct": (round((locked - total_eval_fees) / total_eval_fees * 100.0, 2)
                            if total_eval_fees > 0 else 0.0),
        "avg_account_lifespan_trades": (round(float(failed["trade_count"].mean()), 1)
                                        if not failed.empty else 0.0),
        "winning_trades": int(taken["win"].sum()) if not taken.empty else 0,
        "losing_trades": int((~taken["win"]).sum()) if not taken.empty else 0,
        "eval_passes": int(funnel["passed_p2"]),
        "failed_accounts": int(len(failed)),
        "locked_payout_events": (int((cash_df["event"] == CashFlow.PAYOUT).sum())
                                 if not cash_df.empty else 0),
        # The diversification measures, so a CLI run reports the same health
        # check the dashboard shows rather than payouts with no context.
        "avg_lifetime_overlap": diagnostics["avg_lifetime_overlap"],
        "effective_accounts": diagnostics["effective_accounts"],
        "avg_concurrent_accounts": diagnostics["avg_concurrent_accounts"],
        "realized_r_per_trade": diagnostics["realized_r_per_trade"],
        "funnel_conserved": bool(funnel["conserved"]),
    }
    return RunResult(trade_df, account_df, equity_df, metrics, cash_df)


def run_monte_carlo(config: SimulationConfig) -> pd.DataFrame:
    rows = []
    for run_idx in range(config.monte_carlo_runs):
        result = simulate_run(config, seed_offset=10_000 + run_idx)
        rows.append({
            "run": run_idx,
            "net_equity_end": result.metrics["net_equity_end"],
            "total_locked_payout": result.metrics["total_locked_payout"],
            "bankroll_end": result.metrics["bankroll_end"],
            "failed_accounts": result.metrics["failed_accounts"],
            "eval_passes": result.metrics["eval_passes"],
            "avg_lifetime_overlap": result.metrics["avg_lifetime_overlap"],
        })
    return pd.DataFrame(rows)


def run_sweep(config: SimulationConfig) -> pd.DataFrame:
    win_points = np.linspace(config.sweep_win_min, config.sweep_win_max, config.sweep_win_steps)
    rr_points = np.linspace(config.sweep_rr_min, config.sweep_rr_max, config.sweep_rr_steps)
    rows = []
    for win_prob in win_points:
        for rr_mean in rr_points:
            point = config.with_(
                win_prob=float(win_prob), rr_mean=float(rr_mean),
                generate_sweep=False,
                monte_carlo_runs=max(3, config.monte_carlo_runs // 10),
            )
            result = simulate_run(point, seed_offset=int(win_prob * 1000 + rr_mean * 100))
            rows.append({
                "win_prob": float(win_prob),
                "rr_mean": float(rr_mean),
                "net_equity_end": result.metrics["net_equity_end"],
                "total_locked_payout": result.metrics["total_locked_payout"],
                "failed_accounts": result.metrics["failed_accounts"],
            })
    return pd.DataFrame(rows)


# ===========================================================================
# Artifacts
# ===========================================================================
def _plot_report(result: RunResult, config: SimulationConfig, mc_df: pd.DataFrame,
                 sweep_df: pd.DataFrame | None) -> Path:
    fig = plt.figure(figsize=(22, 16), dpi=140)
    gs = fig.add_gridspec(3, 2, height_ratios=[1.2, 1, 1], hspace=0.3)

    ax_equity = fig.add_subplot(gs[0, 0])
    ax_timeline = fig.add_subplot(gs[0, 1])
    ax_dd = fig.add_subplot(gs[1, 0])
    ax_balances = fig.add_subplot(gs[1, 1])
    ax_mc = fig.add_subplot(gs[2, 0])
    ax_sweep = fig.add_subplot(gs[2, 1])

    equity = result.equity_curve.copy()
    ax_equity.plot(equity["step"], equity["net_equity"], color="#A78BFA", linewidth=2.0, label="Net equity")
    ax_equity.plot(equity["step"], equity["locked_payout_total"], color="#22C55E", linewidth=1.8, label="Locked payouts")
    ax_equity.plot(equity["step"], equity["bankroll"], color="#D4A843", linewidth=1.5, label="Fee bankroll")
    ax_equity.set_title("System Equity & Payouts Over Time")
    ax_equity.set_xlabel("Trade step")
    ax_equity.set_ylabel("USD")
    ax_equity.grid(alpha=0.2)
    ax_equity.legend(loc="best", fontsize=8)

    # The deployment ladder: shelf time from purchase, then the trading life.
    account_df = result.account_summary.sort_values("account_id")
    yticks, ylabels = [], []
    for i, row in enumerate(account_df.itertuples(index=False)):
        colour = ("#22C55E" if row.status == "funded"
                  else "#8B5CF6" if str(row.status).startswith("eval") else "#EF4444")
        if row.wait_steps > 0:
            ax_timeline.barh(i, row.wait_steps, left=row.purchased_step,
                             color="#4a5c78", alpha=0.6, height=0.3)
        start_val = row.start_step
        end_val = row.last_trade_step if row.last_trade_step > 0 else (start_val + row.trade_count)
        if end_val <= start_val:
            end_val = start_val + 1  # minimal visible width
        ax_timeline.barh(i, end_val - start_val, left=start_val, color=colour, alpha=0.8, height=0.6)
        yticks.append(i)
        ylabels.append(f"A{row.account_id}")
    ax_timeline.set_yticks(yticks)
    ax_timeline.set_yticklabels(ylabels, fontsize=7)
    ax_timeline.set_title("Revolving Door: purchase (thin) → trading life (thick)")
    ax_timeline.set_xlabel("Trade step")
    ax_timeline.grid(axis="x", alpha=0.2)

    if not equity.empty:
        peak_equity = equity["net_equity"].cummax()
        drawdown_pct = (peak_equity - equity["net_equity"]) / peak_equity * 100.0
        ax_dd.fill_between(equity["step"], drawdown_pct, 0, color="#EF4444", alpha=0.3)
        ax_dd.plot(equity["step"], drawdown_pct, color="#EF4444", linewidth=1.0)
    ax_dd.set_title("System Max Drawdown (%)")
    ax_dd.set_xlabel("Trade step")
    ax_dd.set_ylabel("Drawdown %")
    ax_dd.invert_yaxis()
    ax_dd.grid(alpha=0.2)

    for row in account_df.itertuples(index=False):
        label = f"A{row.account_id}:{row.phase[:4]}:{row.status[:4]}"
        ax_balances.barh(label, float(row.balance),
                         color="#22C55E" if row.status != Status.FAILED else "#EF4444", alpha=0.8)
    ax_balances.set_title("End-of-cycle account states")
    ax_balances.set_xlabel("Balance (USD)")
    ax_balances.grid(axis="x", alpha=0.2)
    ax_balances.tick_params(axis="y", labelsize=7)

    if not mc_df.empty:
        ax_mc.hist(mc_df["net_equity_end"], bins=36, color="#8B5CF6", alpha=0.85, edgecolor="white")
        ax_mc.axvline(mc_df["net_equity_end"].median(), color="white", linewidth=2.0, label="Median")
        ax_mc.set_title(f"Monte Carlo distribution ({len(mc_df)} runs)")
        ax_mc.set_xlabel("End net equity")
        ax_mc.set_ylabel("Frequency")
        ax_mc.grid(alpha=0.2)
        ax_mc.legend(loc="best", fontsize=8)

    if sweep_df is not None and not sweep_df.empty:
        pivot = sweep_df.pivot(index="win_prob", columns="rr_mean", values="net_equity_end")
        hm = ax_sweep.imshow(pivot.values, aspect="auto", origin="lower", cmap="RdYlGn")
        ax_sweep.set_title("Sensitivity sweep - final net equity")
        ax_sweep.set_xlabel("Reward:risk mean")
        ax_sweep.set_ylabel("Win probability")
        ax_sweep.set_xticks(range(len(pivot.columns)))
        ax_sweep.set_xticklabels([f"{v:.2f}" for v in pivot.columns], rotation=45, ha="right")
        ax_sweep.set_yticks(range(len(pivot.index)))
        ax_sweep.set_yticklabels([f"{v:.2f}" for v in pivot.index])
        fig.colorbar(hm, ax=ax_sweep, fraction=0.046, pad=0.04)
    else:
        ax_sweep.axis("off")

    fig.suptitle(
        f"WWA Analysis | Profile: {config.profile} | Eval Fee: ${config.eval_fee:,.0f} | "
        f"Lock: {config.funded_lock_pct}% | Funded Risk: {config.funded_risk_pct}%\n"
        f"System ROI: {result.metrics.get('roi_vs_fees_pct', 0.0)}% | "
        f"Max Drawdown: {result.metrics.get('max_system_drawdown_pct', 0.0)}% | "
        f"Realized edge: {result.metrics.get('realized_r_per_trade', float('nan')):+.3f} R/trade",
        fontsize=16, fontweight="bold",
    )
    plt.tight_layout(rect=[0, 0.03, 1, 0.95])
    out_path = config.output_dir / "wwa_simulation_report.png"
    fig.savefig(out_path)
    plt.close(fig)
    return out_path


def _save_artifacts(result: RunResult, config: SimulationConfig, mc_df: pd.DataFrame,
                    sweep_df: pd.DataFrame | None) -> dict[str, str]:
    config.output_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "trade_log": config.output_dir / "wwa_trade_log.csv",
        "account_states": config.output_dir / "wwa_account_states.csv",
        "equity_curve": config.output_dir / "wwa_equity_curve.csv",
        "monte_carlo": config.output_dir / "wwa_monte_carlo.csv",
    }
    result.trade_log.to_csv(paths["trade_log"], index=False)
    result.account_summary.to_csv(paths["account_states"], index=False)
    result.equity_curve.to_csv(paths["equity_curve"], index=False)
    mc_df.to_csv(paths["monte_carlo"], index=False)

    if sweep_df is not None:
        paths["sweep"] = config.output_dir / "wwa_sweep.csv"
        sweep_df.to_csv(paths["sweep"], index=False)

    summary = config.output_dir / "wwa_summary.json"
    with summary.open("w", encoding="utf-8") as handle:
        json.dump({"config": asdict(config), **result.metrics}, handle, indent=2, default=str)
    paths["summary"] = summary
    return {key: str(value) for key, value in paths.items()}


def _print_summary(result: RunResult, config: SimulationConfig, artifacts: dict[str, str],
                   mc_df: pd.DataFrame, sweep_df: pd.DataFrame | None) -> None:
    metrics = result.metrics
    trader = config.trader
    rule = "-" * 80

    print("\n" + "=" * 80)
    print("          WWA STRATEGY SIMULATION SUMMARY")
    print("=" * 80)
    print(f"Profile:                      {str(metrics['profile']).upper()} "
          f"(nominal {trader.nominal_r_per_trade:+.3f} R/trade)")
    print(f"Base Random Seed:             {metrics['seed']}")
    print(f"Total Cycles Simulated:       {metrics['cycles']}")

    print(rule)
    print("          SYSTEM METRICS")
    print(rule)
    print(f"Total Trades Executed:        {metrics['trades']} "
          f"(Wins: {metrics['winning_trades']} | Losses: {metrics['losing_trades']})")
    print(f"Total Evaluated Accounts:     {metrics['accounts']}")
    print(f"Failed Accounts:              {metrics['failed_accounts']}")
    print(f"Eval Passes (Funded):         {metrics['eval_passes']}")
    print(f"Average Account Lifespan:     {metrics.get('avg_account_lifespan_trades', 0.0)} "
          "trades (for failed accounts)")

    print(rule)
    print("          REVOLVING DOOR HEALTH")
    print(rule)
    print(f"Lifetime Overlap:             {metrics['avg_lifetime_overlap']:.1%}  "
          "(share of an account's life spent live alongside another)")
    print(f"Effective Accounts:           {metrics['effective_accounts']:.1f}")
    print(f"Accounts per Trade:           {metrics['avg_concurrent_accounts']:.1f}")
    print(f"Realized Edge:                {metrics['realized_r_per_trade']:+.3f} R/trade  "
          f"(nominal {trader.nominal_r_per_trade:+.3f})")
    if metrics["realized_r_per_trade"] > 0.02:
        print("  ! This trader is PROFITABLE. Payouts here do not show that structure "
              "alone extracts money.")
    print(f"Funnel Conserved:             {'yes' if metrics['funnel_conserved'] else 'NO -- the funnel is lying'}")

    print(rule)
    print("          FINANCIALS")
    print(rule)
    print(f"Starting Bankroll:            {_format_money(config.initial_fee_bankroll)}")
    print(f"Final Fee Bankroll:           {_format_money(float(metrics['bankroll_end']))}")
    print(f"Total Locked Payouts:         {_format_money(float(metrics['total_locked_payout']))}")
    print(f"Number of Payout Locks:       {metrics['locked_payout_events']}")
    print(f"Final Net Equity (Cash):      {_format_money(float(metrics['net_equity_end']))}")
    print(f"System Maximum Drawdown:      {metrics.get('max_system_drawdown_pct', 0.0)}%")
    print(f"ROI vs Eval Fees Spent:       {metrics.get('roi_vs_fees_pct', 0.0)}%")

    if not mc_df.empty:
        print(rule)
        print(f"Monte Carlo ({len(mc_df)} runs) - Median Locked Payouts: "
              f"{_format_money(float(mc_df['total_locked_payout'].median()))}")
        print(f"Monte Carlo ({len(mc_df)} runs) - Median Net Equity:   "
              f"{_format_money(float(mc_df['net_equity_end'].median()))}")
        print(f"Monte Carlo 5th / 95th %ile:  "
              f"{_format_money(float(mc_df['net_equity_end'].quantile(0.05)))} / "
              f"{_format_money(float(mc_df['net_equity_end'].quantile(0.95)))}")
        print(f"Runs paying nothing at all:   "
              f"{int((mc_df['total_locked_payout'] <= 0).sum())} / {len(mc_df)}")

    if sweep_df is not None and not sweep_df.empty:
        best = sweep_df.sort_values("net_equity_end", ascending=False).iloc[0]
        print(f"Sensitivity Sweep Best:       win_prob={best['win_prob']:.3f}, "
              f"rr_mean={best['rr_mean']:.2f}, "
              f"net_equity={_format_money(float(best['net_equity_end']))}")

    print(rule)
    print("          END-OF-CYCLE ACCOUNT STATES")
    print(rule)
    print(result.account_summary[
        ["account_id", "phase", "status", "purchased_step", "start_step", "wait_steps",
         "trade_count", "balance", "locked_payout", "total_payout", "max_drawdown_pct"]
    ].to_string(index=False))

    print(rule)
    print("          SAVED ARTIFACTS")
    print(rule)
    for key, value in artifacts.items():
        if value:
            print(f"{key.ljust(20)}: {value}")
    print("=" * 80 + "\n")


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    config = build_config(args)
    config.output_dir.mkdir(parents=True, exist_ok=True)

    result = simulate_run(config)
    mc_df = run_monte_carlo(config)
    sweep_df = run_sweep(config) if config.generate_sweep else None
    report_path = _plot_report(result, config, mc_df, sweep_df)
    artifacts = _save_artifacts(result, config, mc_df, sweep_df)
    artifacts["report"] = str(report_path)
    _print_summary(result, config, artifacts, mc_df, sweep_df)


if __name__ == "__main__":
    main()
