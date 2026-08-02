from __future__ import annotations

import json
import argparse
from dataclasses import asdict, dataclass
from pathlib import Path
import math
import sys

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
	sys.path.insert(0, str(PROJECT_ROOT))


@dataclass(frozen=True)
class SimulationConfig:
	profile: str
	seed: int
	cycles: int
	trades_per_cycle: int
	trades_per_day: int
	pipeline_depth: int
	accounts_per_rotation: int
	initial_fee_bankroll: float
	eval_fee: float
	eval_start_balance: float
	eval_p1_target_pct: float
	eval_p2_target_pct: float
	eval_fail_pct: float
	funded_start_balance: float
	funded_lock_pct: float
	funded_fail_pct: float
	funded_risk_pct: float
	base_risk_pct: float
	loss_risk_multiplier: float
	max_risk_pct: float
	trade_acceptance: float
	common_shock_std: float
	idiosyncratic_shock_std: float
	rr_mean: float
	rr_std: float
	rr_min: float
	rr_max: float
	win_prob: float
	regime_switch_prob: float
	profit_reset_after_lock: bool
	max_cycles_without_replacement: int
	output_dir: Path
	generate_sweep: bool
	sweep_rr_min: float
	sweep_rr_max: float
	sweep_rr_steps: int
	sweep_win_min: float
	sweep_win_max: float
	sweep_win_steps: int
	monte_carlo_runs: int
	monte_carlo_trades: int
	monte_carlo_accounts: int


@dataclass
class AccountState:
	account_id: int
	phase: str
	status: str
	start_step: int
	balance: float
	starting_balance: float
	peak_balance: float
	trough_balance: float
	trade_count: int = 0
	wins: int = 0
	losses: int = 0
	locked_payout: float = 0.0
	total_payout: float = 0.0
	total_loss: float = 0.0
	current_loss_streak: int = 0
	current_win_streak: int = 0
	last_trade_step: int = -1
	passes: int = 0
	fails: int = 0
	replacements: int = 0
	max_drawdown_pct: float = 0.0
	next_active_step: int = 0
	cycle_age: int = 0

	def drawdown_pct(self) -> float:
		if self.peak_balance <= 0:
			return 0.0
		return max(0.0, (self.peak_balance - self.balance) / self.peak_balance)

	def active(self, step: int) -> bool:
		return self.status in {"eval1", "eval2", "funded"} and step >= self.next_active_step and step >= self.start_step


@dataclass
class TradeEvent:
	step: int
	day: int
	account_id: int
	phase: str
	status_before: str
	status_after: str
	was_trade_taken: bool
	win: bool
	risk_pct: float
	risk_amount: float
	rr: float
	pnl: float
	balance_before: float
	balance_after: float
	locked_payout: float
	reason: str
	regime: str
	market_score: float


@dataclass
class RunResult:
	trade_log: pd.DataFrame
	account_summary: pd.DataFrame
	equity_curve: pd.DataFrame
	metrics: dict[str, float | int | str]
	cash_events: pd.DataFrame


PROFILE_PRESETS: dict[str, dict[str, float]] = {
	"breakeven": {"win_prob": 0.51, "rr_mean": 1.60, "rr_std": 0.75, "trade_acceptance": 0.88},
	"profitable": {"win_prob": 0.58, "rr_mean": 2.00, "rr_std": 0.65, "trade_acceptance": 0.92},
	"declining": {"win_prob": 0.43, "rr_mean": 1.40, "rr_std": 0.85, "trade_acceptance": 0.84},
	"rocket": {"win_prob": 0.31, "rr_mean": 2.60, "rr_std": 1.05, "trade_acceptance": 0.97},
	"flatline": {"win_prob": 0.37, "rr_mean": 2.10, "rr_std": 0.90, "trade_acceptance": 0.90},
}

REGIMES = ("trend", "clean", "chop", "volatile")

REGIME_PARAMS = {
	"trend": {"win_shift": 0.09, "rr_shift": 0.28, "shock": 0.65},
	"clean": {"win_shift": 0.04, "rr_shift": 0.12, "shock": 0.42},
	"chop": {"win_shift": -0.03, "rr_shift": -0.08, "shock": 0.75},
	"volatile": {"win_shift": 0.00, "rr_shift": 0.05, "shock": 1.10},
}


def _clip(value: float, low: float, high: float) -> float:
	return float(min(max(value, low), high))


def _sigmoid(value: float) -> float:
	if value >= 0:
		z = math.exp(-value)
		return 1.0 / (1.0 + z)
	z = math.exp(value)
	return z / (1.0 + z)


def _format_money(value: float) -> str:
	if value < 0:
		return f"-${abs(value):,.2f}"
	return f"${value:,.2f}"


def _build_config(args: argparse.Namespace) -> SimulationConfig:
	profile = args.profile.lower()
	if profile not in PROFILE_PRESETS:
		raise ValueError(f"Unknown profile '{args.profile}'. Choose from: {', '.join(sorted(PROFILE_PRESETS))}")
	preset = PROFILE_PRESETS[profile]
	return SimulationConfig(
		profile=profile,
		seed=args.seed,
		cycles=args.cycles,
		trades_per_cycle=args.trades_per_cycle,
		trades_per_day=args.trades_per_day,
		pipeline_depth=args.pipeline_depth,
		accounts_per_rotation=args.accounts_per_rotation,
		initial_fee_bankroll=args.initial_fee_bankroll,
		eval_fee=args.eval_fee,
		eval_start_balance=args.eval_start_balance,
		eval_p1_target_pct=args.eval_p1_target_pct,
		eval_p2_target_pct=args.eval_p2_target_pct,
		eval_fail_pct=args.eval_fail_pct,
		funded_start_balance=args.funded_start_balance,
		funded_lock_pct=args.funded_lock_pct,
		funded_fail_pct=args.funded_fail_pct,
		funded_risk_pct=args.funded_risk_pct,
		base_risk_pct=args.base_risk_pct,
		loss_risk_multiplier=args.loss_risk_multiplier,
		max_risk_pct=args.max_risk_pct,
		trade_acceptance=args.trade_acceptance if args.trade_acceptance is not None else preset["trade_acceptance"],
		common_shock_std=args.common_shock_std,
		idiosyncratic_shock_std=args.idiosyncratic_shock_std,
		rr_mean=args.rr_mean if args.rr_mean is not None else preset["rr_mean"],
		rr_std=args.rr_std if args.rr_std is not None else preset["rr_std"],
		rr_min=args.rr_min,
		rr_max=args.rr_max,
		win_prob=args.win_prob if args.win_prob is not None else preset["win_prob"],
		regime_switch_prob=args.regime_switch_prob,
		profit_reset_after_lock=not args.no_profit_reset,
		max_cycles_without_replacement=args.max_cycles_without_replacement,
		output_dir=Path(args.output_dir),
		generate_sweep=not args.no_sweep,
		sweep_rr_min=args.sweep_rr_min,
		sweep_rr_max=args.sweep_rr_max,
		sweep_rr_steps=args.sweep_rr_steps,
		sweep_win_min=args.sweep_win_min,
		sweep_win_max=args.sweep_win_max,
		sweep_win_steps=args.sweep_win_steps,
		monte_carlo_runs=args.monte_carlo_runs,
		monte_carlo_trades=args.monte_carlo_trades,
		monte_carlo_accounts=args.monte_carlo_accounts,
	)


def _make_account(account_id: int, phase: str, start_step: int, config: SimulationConfig) -> AccountState:
	starting_balance = config.eval_start_balance if phase.startswith("eval") else config.funded_start_balance
	return AccountState(
		account_id=account_id,
		phase=phase,
		status=phase,
		start_step=start_step,
		balance=starting_balance,
		starting_balance=starting_balance,
		peak_balance=starting_balance,
		trough_balance=starting_balance,
		next_active_step=start_step,
	)


def _market_regime_stream(rng: np.random.Generator, steps: int, switch_prob: float) -> list[str]:
	regime = "clean"
	stream: list[str] = []
	for _ in range(steps):
		if rng.random() < switch_prob:
			regime = str(rng.choice(REGIMES))
		stream.append(regime)
	return stream


def _sample_rr(rng: np.random.Generator, mean: float, std: float, rr_min: float, rr_max: float) -> float:
	loc = math.log(max(mean, 0.2)) - 0.5 * std * std * 0.30
	value = float(rng.lognormal(mean=loc, sigma=max(std, 0.05)))
	return _clip(value, rr_min, rr_max)


def _trade_outcome(
	rng: np.random.Generator,
	config: SimulationConfig,
	regime: str,
	account: AccountState,
	common_shock: float,
	trade_step: int,
) -> tuple[bool, float, float, float, float]:
	del trade_step
	reg = REGIME_PARAMS[regime]
	account_shock = rng.normal(0.0, config.idiosyncratic_shock_std)
	latent = config.win_prob + reg["win_shift"] + common_shock * config.common_shock_std + account_shock
	p_win = _clip(_sigmoid((latent - 0.5) * 4.2), 0.02, 0.98)
	win = bool(rng.random() < p_win)
	rr = _sample_rr(rng, config.rr_mean + reg["rr_shift"], config.rr_std, config.rr_min, config.rr_max)
	if not win:
		rr = 0.0
	trade_heat = abs(common_shock) + abs(account_shock) + reg["shock"]
	return win, p_win, rr, trade_heat, float(common_shock)


def _risk_for_account(account: AccountState, config: SimulationConfig) -> float:
	if account.phase.startswith("eval"):
		risk_pct = (config.base_risk_pct / 100.0) * (config.loss_risk_multiplier ** account.current_loss_streak)
	else:
		risk_pct = config.funded_risk_pct / 100.0
	return _clip(risk_pct, 0.0001, config.max_risk_pct / 100.0)


def _maybe_activate_funded_account(
	accounts: list[AccountState],
	config: SimulationConfig,
	step: int,
	next_account_id: int,
	bankroll: float,
) -> tuple[int, float]:
	active_funded = [acct for acct in accounts if acct.phase == "funded" and acct.status != "failed"]
	in_pipeline = [acct for acct in accounts if acct.phase.startswith("eval") and acct.status != "failed"]
	
	if len(active_funded) + len(in_pipeline) >= config.accounts_per_rotation:
		return next_account_id, bankroll
		
	if bankroll < config.eval_fee:
		return next_account_id, bankroll
		
	# Space evaluations apart strictly as described in the WWA HTML document.
	# The Revolving Door staggers accounts logically (e.g., 1 week apart).
	# For the simulation, trades_per_cycle roughly represents a month/week segment.
	# We enforce a spacing based on pipeline depth and cycle logic.
	stagger_delay = max(config.trades_per_cycle // config.pipeline_depth, 1)
	start_step = step + stagger_delay
	accounts.append(_make_account(next_account_id, "eval1", start_step, config))
	return next_account_id + 1, bankroll - config.eval_fee


def simulate_run(config: SimulationConfig, seed_offset: int = 0) -> RunResult:
	rng = np.random.default_rng(config.seed + seed_offset)
	steps = int(config.cycles * config.trades_per_cycle)
	regimes = _market_regime_stream(rng, steps, config.regime_switch_prob)
	accounts: list[AccountState] = []
	for idx in range(config.pipeline_depth):
		accounts.append(_make_account(idx, "eval1", idx * max(config.trades_per_day, 1), config))

	trade_rows: list[TradeEvent] = []
	equity_rows: list[dict[str, float | int | str]] = []
	cash_rows: list[dict[str, float | int | str]] = []
	next_account_id = len(accounts)
	bankroll = float(config.initial_fee_bankroll)
	for i in range(len(accounts)):
		if bankroll >= config.eval_fee:
			accounts[i].start_step = i * max(config.trades_per_cycle // config.pipeline_depth, 1) # Force strict WWA spacing at initialization
			accounts[i].next_active_step = accounts[i].start_step
			bankroll -= config.eval_fee
			cash_rows.append({"step": 0, "day": 0, "event": "eval_fee_paid", "amount": -config.eval_fee, "bankroll": bankroll})
	locked_payout_total = 0.0

	for step in range(steps):
		day = step // max(config.trades_per_day, 1)
		common_shock = float(rng.normal(0.0, 1.0))
		regime = regimes[step]
		active_accounts = [acct for acct in accounts if acct.active(step) and acct.status != "failed"]
		if not active_accounts:
			equity_rows.append(
				{"step": step, "day": day, "bankroll": bankroll, "locked_payout_total": locked_payout_total, "active_balance_total": 0.0, "net_equity": bankroll + locked_payout_total}
			)
			continue

		for account in sorted(active_accounts, key=lambda item: (not item.phase.startswith("eval"), item.account_id)):
			if rng.random() > config.trade_acceptance:
				trade_rows.append(
					TradeEvent(
						step=step,
						day=day,
						account_id=account.account_id,
						phase=account.phase,
						status_before=account.status,
						status_after=account.status,
						was_trade_taken=False,
						win=False,
						risk_pct=0.0,
						risk_amount=0.0,
						rr=0.0,
						pnl=0.0,
						balance_before=account.balance,
						balance_after=account.balance,
						locked_payout=0.0,
						reason="skipped",
						regime=regime,
						market_score=common_shock,
					)
				)
				continue

			balance_before = account.balance
			status_before = account.status
			risk_pct = _risk_for_account(account, config)
			risk_amount = balance_before * risk_pct
			win, p_win, rr, trade_heat, market_score = _trade_outcome(rng, config, regime, account, common_shock, step)
			pnl = risk_amount * rr if win else -risk_amount
			account.balance += pnl
			account.trade_count += 1
			account.last_trade_step = step
			account.peak_balance = max(account.peak_balance, account.balance)
			account.trough_balance = min(account.trough_balance, account.balance)
			account.max_drawdown_pct = max(account.max_drawdown_pct, account.drawdown_pct())
			account.cycle_age += 1

			reason = "trade"
			locked_payout = 0.0
			status_after = account.status

			if win:
				account.wins += 1
				account.current_win_streak += 1
				account.current_loss_streak = 0
			else:
				account.losses += 1
				account.current_loss_streak += 1
				account.current_win_streak = 0
				account.total_loss += abs(pnl)

			if account.phase == "eval1" and account.balance >= account.starting_balance * (1.0 + config.eval_p1_target_pct / 100.0):
				account.phase = "eval2"
				account.status = "eval2"
				account.passes += 1
				status_after = "eval2"
				reason = "eval1_passed"
				account.balance = account.starting_balance
				account.peak_balance = account.starting_balance
				account.trough_balance = account.starting_balance
				
			elif account.phase == "eval2" and account.balance >= account.starting_balance * (1.0 + config.eval_p2_target_pct / 100.0):
				account.phase = "funded"
				account.status = "funded"
				account.passes += 1
				status_after = "funded"
				reason = "eval2_passed"
				account.starting_balance = config.funded_start_balance
				account.balance = config.funded_start_balance
				account.peak_balance = config.funded_start_balance
				account.trough_balance = config.funded_start_balance

			if account.phase == "funded" and account.balance >= account.starting_balance * (1.0 + config.funded_lock_pct / 100.0):
				locked_payout = account.balance - account.starting_balance
				if locked_payout > 0:
					account.locked_payout += locked_payout
					account.total_payout += locked_payout
					locked_payout_total += locked_payout
					bankroll += locked_payout
					cash_rows.append({"step": step, "day": day, "event": "payout_locked", "amount": locked_payout, "bankroll": bankroll})
				if config.profit_reset_after_lock:
					account.balance = account.starting_balance
					account.peak_balance = max(account.peak_balance, account.balance)
					reason = "payout_locked_reset"
				else:
					account.status = "completed"
					status_after = "completed"
					reason = "payout_completed"

			failure_threshold = 1.0 - (config.eval_fail_pct / 100.0 if account.phase.startswith("eval") else config.funded_fail_pct / 100.0)
			if account.balance <= account.starting_balance * failure_threshold:
				account.fails += 1
				account.status = "failed"
				status_after = "failed"
				reason = "failed_drawdown"

			trade_rows.append(
				TradeEvent(
					step=step,
					day=day,
					account_id=account.account_id,
					phase=account.phase,
					status_before=status_before,
					status_after=status_after,
					was_trade_taken=True,
					win=win,
					risk_pct=risk_pct,
					risk_amount=risk_amount,
					rr=rr,
					pnl=pnl,
					balance_before=balance_before,
					balance_after=account.balance,
					locked_payout=locked_payout,
					reason=reason,
					regime=regime,
					market_score=trade_heat + market_score,
				)
			)

		equity_rows.append(
			{
				"step": step,
				"day": day,
				"bankroll": bankroll,
				"locked_payout_total": locked_payout_total,
				"active_balance_total": sum(acct.balance for acct in accounts if acct.active(step) and acct.status != "failed"),
				"net_equity": bankroll + locked_payout_total,
			}
		)

		if (step + 1) % max(config.trades_per_day, 1) == 0:
			for account in accounts:
				if account.status != "failed":
					account.next_active_step = step + 1

		if len([acct for acct in accounts if acct.status == "failed"]) > config.max_cycles_without_replacement:
			old_id = next_account_id
			next_account_id, bankroll = _maybe_activate_funded_account(accounts, config, step, next_account_id, bankroll)
			if next_account_id > old_id:
				cash_rows.append({"step": step, "day": day, "event": "eval_fee_paid", "amount": -config.eval_fee, "bankroll": bankroll})

	account_summary_rows = []
	for account in sorted(accounts, key=lambda item: item.account_id):
		account_summary_rows.append(
			{
				"account_id": account.account_id,
				"phase": account.phase,
				"status": account.status,
				"start_step": account.start_step,
				"trade_count": account.trade_count,
				"wins": account.wins,
				"losses": account.losses,
				"balance": account.balance,
				"starting_balance": account.starting_balance,
				"peak_balance": account.peak_balance,
				"trough_balance": account.trough_balance,
				"locked_payout": account.locked_payout,
				"total_payout": account.total_payout,
				"total_loss": account.total_loss,
				"current_loss_streak": account.current_loss_streak,
				"max_drawdown_pct": account.max_drawdown_pct,
				"passes": account.passes,
				"fails": account.fails,
				"last_trade_step": account.last_trade_step,
			}
		)

	trade_df = pd.DataFrame([asdict(row) for row in trade_rows])
	account_df = pd.DataFrame(account_summary_rows)
	equity_df = pd.DataFrame(equity_rows)
	cash_df = pd.DataFrame(cash_rows)

	# Calculate Max System Drawdown
	max_sys_dd = 0.0
	if not equity_df.empty:
		peak_equity = equity_df["net_equity"].cummax()
		drawdowns = (peak_equity - equity_df["net_equity"]) / peak_equity
		max_sys_dd = float(drawdowns.max()) * 100.0

	winning_trades = int(trade_df[trade_df["was_trade_taken"] & trade_df["win"]].shape[0]) if not trade_df.empty else 0
	losing_trades = int(trade_df[trade_df["was_trade_taken"] & ~trade_df["win"]].shape[0]) if not trade_df.empty else 0

	# Calculate advanced stats
	total_eval_fees = float(abs(cash_df[cash_df["event"] == "eval_fee_paid"]["amount"].sum())) if not cash_df.empty else 0.0
	roi_pct = ((float(locked_payout_total) - total_eval_fees) / total_eval_fees * 100.0) if total_eval_fees > 0 else 0.0
	avg_lifespan = float(account_df[account_df["status"] == "failed"]["trade_count"].mean()) if not account_df[account_df["status"] == "failed"].empty else 0.0

	metrics = {
		"profile": config.profile,
		"seed": config.seed,
		"cycles": config.cycles,
		"trades": int(len(trade_df)),
		"accounts": int(len(account_df)),
		"total_locked_payout": float(locked_payout_total),
		"bankroll_end": float(bankroll),
		"net_equity_end": float(equity_df.iloc[-1]["net_equity"] if not equity_df.empty else bankroll),
		"max_system_drawdown_pct": round(max_sys_dd, 2),
		"roi_vs_fees_pct": round(roi_pct, 2),
		"avg_account_lifespan_trades": round(avg_lifespan, 1),
		"winning_trades": winning_trades,
		"losing_trades": losing_trades,
		"eval_passes": int((account_df["phase"] == "funded").sum()) if not account_df.empty else 0,
		"failed_accounts": int((account_df["status"] == "failed").sum()) if not account_df.empty else 0,
		"locked_payout_events": int(len(cash_df[cash_df["event"] == "payout_locked"])) if not cash_df.empty else 0,
	}

	return RunResult(trade_df, account_df, equity_df, metrics, cash_df)


def run_monte_carlo(config: SimulationConfig) -> pd.DataFrame:
	rows = []
	for run_idx in range(config.monte_carlo_runs):
		result = simulate_run(config, seed_offset=10_000 + run_idx)
		rows.append(
			{
				"run": run_idx,
				"net_equity_end": result.metrics["net_equity_end"],
				"total_locked_payout": result.metrics["total_locked_payout"],
				"bankroll_end": result.metrics["bankroll_end"],
				"failed_accounts": result.metrics["failed_accounts"],
				"eval_passes": result.metrics["eval_passes"],
			}
		)
	return pd.DataFrame(rows)


def run_sweep(config: SimulationConfig) -> pd.DataFrame:
	win_points = np.linspace(config.sweep_win_min, config.sweep_win_max, config.sweep_win_steps)
	rr_points = np.linspace(config.sweep_rr_min, config.sweep_rr_max, config.sweep_rr_steps)
	rows = []
	for win_prob in win_points:
		for rr_mean in rr_points:
			sweep_config = SimulationConfig(
				**{
					**asdict(config),
					"win_prob": float(win_prob),
					"rr_mean": float(rr_mean),
					"generate_sweep": False,
					"monte_carlo_runs": max(3, config.monte_carlo_runs // 10),
				},
			)
			result = simulate_run(sweep_config, seed_offset=int(win_prob * 1000 + rr_mean * 100))
			rows.append(
				{
					"win_prob": float(win_prob),
					"rr_mean": float(rr_mean),
					"net_equity_end": result.metrics["net_equity_end"],
					"total_locked_payout": result.metrics["total_locked_payout"],
					"failed_accounts": result.metrics["failed_accounts"],
				}
			)
	return pd.DataFrame(rows)


def _plot_report(result: RunResult, config: SimulationConfig, mc_df: pd.DataFrame, sweep_df: pd.DataFrame | None) -> Path:
	fig = plt.figure(figsize=(22, 16), dpi=140)
	gs = fig.add_gridspec(3, 2, height_ratios=[1.2, 1, 1], hspace=0.3)
	
	ax_equity = fig.add_subplot(gs[0, 0])
	ax_timeline = fig.add_subplot(gs[0, 1])
	ax_dd = fig.add_subplot(gs[1, 0])
	ax_balances = fig.add_subplot(gs[1, 1])
	ax_mc = fig.add_subplot(gs[2, 0])
	ax_sweep = fig.add_subplot(gs[2, 1])

	# Plot 1: Equity Curve
	equity = result.equity_curve.copy()
	ax_equity.plot(equity["step"], equity["net_equity"], color="#A78BFA", linewidth=2.0, label="Net equity")
	ax_equity.plot(equity["step"], equity["locked_payout_total"], color="#22C55E", linewidth=1.8, label="Locked payouts")
	ax_equity.plot(equity["step"], equity["bankroll"], color="#D4A843", linewidth=1.5, label="Fee bankroll")
	ax_equity.set_title("System Equity & Payouts Over Time")
	ax_equity.set_xlabel("Trade step")
	ax_equity.set_ylabel("USD")
	ax_equity.grid(alpha=0.2)
	ax_equity.legend(loc="best", fontsize=8)

	# Plot 2: Account Staggering Timeline (Gantt Chart style)
	account_df = result.account_summary.sort_values("account_id")
	yticks, ylabels = [], []
	for i, row in enumerate(account_df.itertuples(index=False)):
		color = "#22C55E" if row.status == "funded" else ("#8B5CF6" if row.status.startswith("eval") else "#EF4444")
		start_val = row.start_step
		end_val = row.last_trade_step if row.last_trade_step > 0 else (start_val + row.trade_count)
		if end_val <= start_val: end_val = start_val + 1 # minimal visible width
		ax_timeline.barh(i, end_val - start_val, left=start_val, color=color, alpha=0.8, height=0.6)
		yticks.append(i)
		ylabels.append(f"A{row.account_id}")
	ax_timeline.set_yticks(yticks)
	ax_timeline.set_yticklabels(ylabels, fontsize=7)
	ax_timeline.set_title("Revolving Door: Account Execution Timeline")
	ax_timeline.set_xlabel("Trade step")
	ax_timeline.grid(axis="x", alpha=0.2)

	# Plot 3: System Drawdown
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

	# Plot 4: End-of-cycle Balances
	for row in account_df.itertuples(index=False):
		label = f"A{row.account_id}:{row.phase[:4]}:{row.status[:4]}"
		ax_balances.barh(label, float(row.balance), color="#22C55E" if row.status != "failed" else "#EF4444", alpha=0.8)
	ax_balances.set_title("End-of-cycle account states")
	ax_balances.set_xlabel("Balance (USD)")
	ax_balances.grid(axis="x", alpha=0.2)
	ax_balances.tick_params(axis='y', labelsize=7)

	# Plot 5: Monte Carlo Distribution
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
		f"Advanced WWA Analysis | Profile: {config.profile} | Eval Fee: ${_format_money(config.eval_fee)[1:]} | Lock: {config.funded_lock_pct}% | Risk: {config.funded_risk_pct}%\n"
		f"System ROI: {result.metrics.get('roi_vs_fees_pct', 0.0)}% | System Max Drawdown: {result.metrics.get('max_system_drawdown_pct', 0.0)}% | Avg Account Lifespan: {result.metrics.get('avg_account_lifespan_trades', 0.0)} trades",
		fontsize=16,
		fontweight="bold"
	)
	plt.tight_layout(rect=[0, 0.03, 1, 0.95])
	out_path = config.output_dir / "wwa_simulation_report.png"
	fig.savefig(out_path)
	plt.close(fig)
	return out_path


def _save_artifacts(result: RunResult, config: SimulationConfig, mc_df: pd.DataFrame, sweep_df: pd.DataFrame | None) -> dict[str, str]:
	config.output_dir.mkdir(parents=True, exist_ok=True)
	trade_path = config.output_dir / "wwa_trade_log.csv"
	accounts_path = config.output_dir / "wwa_account_states.csv"
	equity_path = config.output_dir / "wwa_equity_curve.csv"
	metrics_path = config.output_dir / "wwa_summary.json"
	mc_path = config.output_dir / "wwa_monte_carlo.csv"
	sweep_path = config.output_dir / "wwa_sweep.csv"

	result.trade_log.to_csv(trade_path, index=False)
	result.account_summary.to_csv(accounts_path, index=False)
	result.equity_curve.to_csv(equity_path, index=False)
	mc_df.to_csv(mc_path, index=False)
	if sweep_df is not None:
		sweep_df.to_csv(sweep_path, index=False)
	metrics_payload = {"config": asdict(config), **result.metrics}
	with metrics_path.open("w", encoding="utf-8") as handle:
		json.dump(metrics_payload, handle, indent=2, default=str)
	return {
		"trade_log": str(trade_path),
		"account_states": str(accounts_path),
		"equity_curve": str(equity_path),
		"summary": str(metrics_path),
		"monte_carlo": str(mc_path),
		"sweep": str(sweep_path) if sweep_df is not None else "",
	}


def _print_summary(result: RunResult, config: SimulationConfig, artifacts: dict[str, str], mc_df: pd.DataFrame, sweep_df: pd.DataFrame | None) -> None:
	metrics = result.metrics
	print("\n" + "=" * 80)
	print("          ADVANCED WWA STRATEGY SIMULATION SUMMARY")
	print("=" * 80)
	print(f"Profile:                      {metrics['profile'].upper()}")
	print(f"Base Random Seed:             {metrics['seed']}")
	print(f"Total Cycles Simulated:       {metrics['cycles']}")
	print("-" * 80)
	print("          SYSTEM METRICS")
	print("-" * 80)
	print(f"Total Trades Executed:        {metrics['trades']} (Wins: {metrics['winning_trades']} | Losses: {metrics['losing_trades']})")
	print(f"Total Evaluated Accounts:     {metrics['accounts']}")
	print(f"Failed Accounts:              {metrics['failed_accounts']}")
	print(f"Eval Passes (Funded):         {metrics['eval_passes']}")
	print(f"Average Account Lifespan:     {metrics.get('avg_account_lifespan_trades', 0.0)} trades (for failed accounts)")
	print("-" * 80)
	print("          FINANCIALS")
	print("-" * 80)
	print(f"Starting Bankroll:            {_format_money(config.initial_fee_bankroll)}")
	print(f"Final Fee Bankroll:           {_format_money(float(metrics['bankroll_end']))}")
	print(f"Total Locked Payouts:         {_format_money(float(metrics['total_locked_payout']))}")
	print(f"Number of Payout Locks:       {metrics['locked_payout_events']}")
	print(f"Final Net Equity (Cash):      {_format_money(float(metrics['net_equity_end']))}")
	print(f"System Maximum Drawdown:      {metrics.get('max_system_drawdown_pct', 0.0)}%")
	print(f"ROI vs Eval Fees Spent:       {metrics.get('roi_vs_fees_pct', 0.0)}%")
	
	if not mc_df.empty:
		median_payout = mc_df['total_locked_payout'].median()
		median_equity = mc_df['net_equity_end'].median()
		p05 = mc_df['net_equity_end'].quantile(0.05)
		p95 = mc_df['net_equity_end'].quantile(0.95)
		print("-" * 80)
		print(f"Monte Carlo ({len(mc_df)} runs) - Median Locked Payouts: {_format_money(float(median_payout))}")
		print(f"Monte Carlo ({len(mc_df)} runs) - Median Net Equity:   {_format_money(float(median_equity))}")
		print(f"Monte Carlo 5th / 95th %ile:  {_format_money(float(p05))} / {_format_money(float(p95))}")
		
	if sweep_df is not None and not sweep_df.empty:
		best = sweep_df.sort_values("net_equity_end", ascending=False).iloc[0]
		print(f"Sensitivity Sweep Best:       win_prob={best['win_prob']:.3f}, rr_mean={best['rr_mean']:.2f}, net_equity={_format_money(float(best['net_equity_end']))}")
		
	print("-" * 80)
	print("          END-OF-CYCLE ACCOUNT STATES")
	print("-" * 80)
	print(result.account_summary[["account_id", "phase", "status", "trade_count", "balance", "locked_payout", "total_payout", "max_drawdown_pct"]].to_string(index=False))
	
	print("-" * 80)
	print("          SAVED ARTIFACTS")
	print("-" * 80)
	for key, value in artifacts.items():
		if value:
			print(f"{key.ljust(20)}: {value}")
	print("=" * 80)
	
	if not mc_df.empty:
		median_payout = mc_df['total_locked_payout'].median()
		median_equity = mc_df['net_equity_end'].median()
		p05 = mc_df['net_equity_end'].quantile(0.05)
		p95 = mc_df['net_equity_end'].quantile(0.95)
		print("-" * 80)
		print(f"Monte Carlo ({len(mc_df)} runs) - Median Locked Payouts: {_format_money(float(median_payout))}")
		print(f"Monte Carlo ({len(mc_df)} runs) - Median Net Equity:   {_format_money(float(median_equity))}")
		print(f"Monte Carlo 5th / 95th %ile:  {_format_money(float(p05))} / {_format_money(float(p95))}")
		
	if sweep_df is not None and not sweep_df.empty:
		best = sweep_df.sort_values("net_equity_end", ascending=False).iloc[0]
		print(f"Sensitivity Sweep Best:       win_prob={best['win_prob']:.3f}, rr_mean={best['rr_mean']:.2f}, net_equity={_format_money(float(best['net_equity_end']))}")
		
	print("-" * 80)
	print("          END-OF-CYCLE ACCOUNT STATES")
	print("-" * 80)
	print(result.account_summary[["account_id", "phase", "status", "trade_count", "balance", "locked_payout", "total_payout", "max_drawdown_pct"]].to_string(index=False))
	
	print("-" * 80)
	print("          SAVED ARTIFACTS")
	print("-" * 80)
	for key, value in artifacts.items():
		if value:
			print(f"{key.ljust(20)}: {value}")
	print("=" * 80 + "\n")


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(
		description="Advanced WWA prop-firm architecture simulator with eval, funded rotation, Monte Carlo, and sensitivity sweep",
		formatter_class=argparse.ArgumentDefaultsHelpFormatter,
	)
	parser.add_argument("--profile", default="declining", choices=sorted(PROFILE_PRESETS), help="Baseline trader profile (breakeven, profitable, declining, rocket, flatline)")
	parser.add_argument("--seed", type=int, default=41, help="Base random seed")
	parser.add_argument("--cycles", type=int, default=5, help="Number of cycle blocks to simulate")
	parser.add_argument("--trades-per-cycle", type=int, default=30, help="Trades per cycle block")
	parser.add_argument("--trades-per-day", type=int, default=3, help="Trades per day for day-based accounting")
	parser.add_argument("--pipeline-depth", type=int, default=5, help="Number of staged eval accounts")
	parser.add_argument("--accounts-per-rotation", type=int, default=4, help="Max funded accounts to keep live")
	parser.add_argument("--initial-fee-bankroll", type=float, default=5000.0, help="Starting cash reserved for evaluation fees")
	parser.add_argument("--eval-fee", type=float, default=500.0, help="Per-evaluation fee")
	parser.add_argument("--eval-start-balance", type=float, default=100000.0, help="Starting eval account balance")
	parser.add_argument("--eval-p1-target-pct", type=float, default=10.0, help="Eval phase 1 profit target in percent")
	parser.add_argument("--eval-p2-target-pct", type=float, default=5.0, help="Eval phase 2 profit target in percent")
	parser.add_argument("--eval-fail-pct", type=float, default=10.0, help="Eval failure drawdown in percent")
	parser.add_argument("--funded-start-balance", type=float, default=100000.0, help="Starting funded account balance")
	parser.add_argument("--funded-lock-pct", type=float, default=3.0, help="Profit lock threshold in percent")
	parser.add_argument("--funded-fail-pct", type=float, default=6.0, help="Funded failure drawdown in percent")
	parser.add_argument("--funded-risk-pct", type=float, default=1.0, help="Risk percent per funded trade")
	parser.add_argument("--base-risk-pct", type=float, default=2.0, help="Base risk percent per eval trade")
	parser.add_argument("--loss-risk-multiplier", type=float, default=1.22, help="Eval risk multiplier after each loss")
	parser.add_argument("--max-risk-pct", type=float, default=3.5, help="Absolute cap on per-trade risk percentage")
	parser.add_argument("--trade-acceptance", type=float, default=None, help="Chance a candidate setup is actually taken")
	parser.add_argument("--common-shock-std", type=float, default=0.55, help="Common shock magnitude shared by all accounts")
	parser.add_argument("--idiosyncratic-shock-std", type=float, default=0.35, help="Account-specific shock magnitude")
	parser.add_argument("--rr-mean", type=float, default=None, help="Average reward:risk multiple for winning trades")
	parser.add_argument("--rr-std", type=float, default=None, help="Reward:risk volatility")
	parser.add_argument("--rr-min", type=float, default=0.5, help="Minimum sampled reward:risk")
	parser.add_argument("--rr-max", type=float, default=2.0, help="Maximum sampled reward:risk")
	parser.add_argument("--win-prob", type=float, default=None, help="Baseline win probability before regime effects")
	parser.add_argument("--regime-switch-prob", type=float, default=0.08, help="Probability of regime shift per step")
	parser.add_argument("--no-profit-reset", action="store_true", help="Do not reset funded balance after a payout lock")
	parser.add_argument("--max-cycles-without-replacement", type=int, default=2, help="Trigger replacement logic after this many failed accounts")
	parser.add_argument("--output-dir", default="artifacts/wwa_simulation", help="Directory for charts and CSV outputs")
	parser.add_argument("--no-sweep", action="store_true", help="Disable the parameter sweep chart")
	parser.add_argument("--sweep-rr-min", type=float, default=0.8, help="Sweep grid minimum rr mean")
	parser.add_argument("--sweep-rr-max", type=float, default=4.8, help="Sweep grid maximum rr mean")
	parser.add_argument("--sweep-rr-steps", type=int, default=10, help="Sweep grid rr points")
	parser.add_argument("--sweep-win-min", type=float, default=0.25, help="Sweep grid minimum win probability")
	parser.add_argument("--sweep-win-max", type=float, default=0.70, help="Sweep grid maximum win probability")
	parser.add_argument("--sweep-win-steps", type=int, default=10, help="Sweep grid win probability points")
	parser.add_argument("--monte-carlo-runs", type=int, default=100, help="Monte Carlo replications")
	parser.add_argument("--monte-carlo-trades", type=int, default=240, help="Monte Carlo trade horizon")
	parser.add_argument("--monte-carlo-accounts", type=int, default=4, help="Accounts in Monte Carlo validation")
	return parser


def main() -> None:
	parser = build_parser()
	args = parser.parse_args()
	config = _build_config(args)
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
