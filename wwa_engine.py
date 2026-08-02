import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class SimulationConfig:
    profile: str
    seed: int
    cycles: int
    trades_per_cycle: int
    trades_per_day: int
    max_concurrent_funded: int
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
    eval_p1_risk_pct: float
    eval_p2_risk_pct: float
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

    # --- Revolving Door deployment controls -------------------------------
    # Trades between successive account market-windows. Each account reads the
    # trader's single trade stream at its own offset, so two accounts that are
    # live on the same step are looking at different stretches of market.
    # 0 means "auto": one trading week (trades_per_day * 5).
    stagger_trades: int = 0
    # Duty cycle for the funded fleet ("4 ON / 1 OFF"). Measured in trades.
    # Both must be > 0 for rotation to engage; 0 means always on.
    rotation_on_trades: int = 0
    rotation_off_trades: int = 0
    # Per-account execution dispersion (slippage/fills). Multiplicatively
    # jitters realised R on winners so simultaneously-live accounts are not
    # bit-identical clones. 0 disables.
    execution_noise_std: float = 0.0
    # Set False to disable offsetting entirely and reproduce the old
    # fully-correlated behaviour (all accounts take the same trade each step).
    stagger_enabled: bool = True


@dataclass(frozen=True)
class MarketTick:
    """One trade in the trader's single, continuous trade stream."""
    regime: str
    win: bool
    rr: float
    shock: float
    p_win: float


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
    # Where this account reads the shared trade stream. Fixed for the life of
    # the account, so it carries its market window through P1 -> P2 -> funded.
    stream_offset: int = 0
    on_duty: bool = True
    rest_trades: int = 0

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
    stream_index: int = 0
    # `balance_after` is the balance once phase-pass / payout-lock resets have
    # been applied, so on those rows it hides the value that actually triggered
    # the event. These two record what really happened at trade time.
    raw_balance_after: float = 0.0
    phase_at_trade: str = ""


@dataclass
class CashEvent:
    step: int
    day: int
    event: str
    amount: float
    bankroll: float


@dataclass
class EquityEvent:
    step: int
    day: int
    bankroll: float
    locked_payout_total: float
    active_balance_total: float
    net_equity: float


class WWASimulator:
    REGIMES = ("trend", "clean", "chop", "volatile")

    REGIME_PARAMS = {
        "trend": {"win_shift": 0.09, "rr_shift": 0.28, "shock": 0.65},
        "clean": {"win_shift": 0.04, "rr_shift": 0.12, "shock": 0.42},
        "chop": {"win_shift": -0.03, "rr_shift": -0.08, "shock": 0.75},
        "volatile": {"win_shift": 0.00, "rr_shift": 0.05, "shock": 1.10},
    }

    # Distinct market windows supported before offsets wrap around.
    MAX_WINDOWS = 64

    def __init__(self, config: SimulationConfig, seed_offset: int = 0):
        self.config = config
        self.rng = np.random.default_rng(config.seed + seed_offset)
        self.steps = int(config.cycles * config.trades_per_cycle)

        # One trader, one continuous trade stream. Every account reads from
        # this same stream -- the diversification comes from *where* each
        # account reads it, not from giving each account its own market.
        self.stagger = self._resolve_stagger()
        self.stream_length = self.steps + self.stagger * self.MAX_WINDOWS + 64
        self.market_stream = self._build_market_stream(self.stream_length)
        # Kept for backwards compatibility with anything reading .regimes
        self.regimes = [tick.regime for tick in self.market_stream[: self.steps]]

        self.accounts: list[AccountState] = []
        self.p2_waiting: list[AccountState] = []
        self.funded_waiting: list[AccountState] = []

        self.trade_events: list[TradeEvent] = []
        self.equity_events: list[EquityEvent] = []
        self.cash_events: list[CashEvent] = []

        self.next_account_id = 0
        self.bankroll = float(config.initial_fee_bankroll)
        self.locked_payout_total = 0.0

        self.current_step = 0

        # Cache for the derived trade frame (rebuilt only when events grow).
        self._trade_frame_cache: pd.DataFrame | None = None
        self._trade_frame_len: int = -1

        # Kickstart the factory by trying to buy the first P1
        self._manage_pipeline(0)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _clip(self, value: float, low: float, high: float) -> float:
        return float(min(max(value, low), high))

    def _sigmoid(self, value: float) -> float:
        if value >= 0:
            z = math.exp(-value)
            return 1.0 / (1.0 + z)
        z = math.exp(value)
        return z / (1.0 + z)

    def _resolve_stagger(self) -> int:
        if not self.config.stagger_enabled:
            return 0
        if self.config.stagger_trades > 0:
            return int(self.config.stagger_trades)
        # Auto: one trading week between account market-windows.
        return max(int(self.config.trades_per_day) * 5, 1)

    def _sample_rr(self, mean: float, std: float, rr_min: float, rr_max: float) -> float:
        loc = math.log(max(mean, 0.2)) - 0.5 * std * std * 0.30
        value = float(self.rng.lognormal(mean=loc, sigma=max(std, 0.05)))
        return self._clip(value, rr_min, rr_max)

    def _build_market_stream(self, length: int) -> list[MarketTick]:
        """The trader's own sequence of trades, independent of any account."""
        stream: list[MarketTick] = []
        regime = "clean"
        for _ in range(length):
            if self.rng.random() < self.config.regime_switch_prob:
                regime = str(self.rng.choice(self.REGIMES))
            reg = self.REGIME_PARAMS[regime]
            shock = float(self.rng.normal(0.0, 1.0))
            latent = self.config.win_prob + reg["win_shift"] + shock * self.config.common_shock_std
            p_win = self._clip(self._sigmoid((latent - 0.5) * 4.2), 0.02, 0.98)
            win = bool(self.rng.random() < p_win)
            rr = self._sample_rr(
                self.config.rr_mean + reg["rr_shift"],
                self.config.rr_std,
                self.config.rr_min,
                self.config.rr_max,
            ) if win else 0.0
            stream.append(MarketTick(regime=regime, win=win, rr=rr, shock=shock, p_win=p_win))
        return stream

    def _stream_index(self, account: AccountState, step: int) -> int:
        return (step + account.stream_offset) % self.stream_length

    def _next_offset(self) -> int:
        if self.stagger <= 0:
            return 0
        return (self.next_account_id % self.MAX_WINDOWS) * self.stagger

    def _is_on_duty(self, account: AccountState, step: int) -> bool:
        """4 ON / 1 OFF style rotation. Applies to the funded fleet only --
        evaluations are meant to be cleared fast, not rotated."""
        on = int(self.config.rotation_on_trades)
        off = int(self.config.rotation_off_trades)
        if on <= 0 or off <= 0 or account.phase != "funded":
            return True
        position = (step - account.start_step) % (on + off)
        return position < on

    def _make_account(self, account_id: int, phase: str, start_step: int) -> AccountState:
        starting_balance = self.config.eval_start_balance if phase.startswith("eval") else self.config.funded_start_balance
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
            stream_offset=self._next_offset(),
        )

    def _risk_for_account(self, account: AccountState) -> float:
        if account.phase == "eval1":
            base_risk = self.config.eval_p1_risk_pct
        elif account.phase == "eval2":
            base_risk = self.config.eval_p2_risk_pct
        else:
            base_risk = self.config.funded_risk_pct

        if account.phase.startswith("eval"):
            risk_pct = (base_risk / 100.0) * (self.config.loss_risk_multiplier ** account.current_loss_streak)
        else:
            risk_pct = base_risk / 100.0

        return self._clip(risk_pct, 0.0001, self.config.max_risk_pct / 100.0)

    def _manage_pipeline(self, step: int):
        """Manages the 3-tier 'Money Maker Machine' with sequential evaluators and revolving buffers."""
        day = step // max(self.config.trades_per_day, 1)

        # 1. Funded Fleet (Parallel - scaled by max_concurrent_funded)
        active_funded = [acct for acct in self.accounts if acct.phase == "funded" and acct.status == "funded"]
        while len(active_funded) < self.config.max_concurrent_funded and self.funded_waiting:
            new_funded = self.funded_waiting.pop(0)
            new_funded.next_active_step = step + max(self.config.trades_per_day, 1)
            new_funded.status = "funded"
            if new_funded not in self.accounts:
                self.accounts.append(new_funded)
            active_funded.append(new_funded)

        # 2. P2 Evaluator (Strictly SEQUENTIAL - max 1 trading at a time)
        active_p2 = [acct for acct in self.accounts if acct.phase == "eval2" and acct.status == "eval2"]
        if not active_p2 and self.p2_waiting and len(self.funded_waiting) < 5:
            new_p2 = self.p2_waiting.pop(0)
            new_p2.next_active_step = step
            new_p2.status = "eval2"
            if new_p2 not in self.accounts:
                self.accounts.append(new_p2)

        # 3. P1 Evaluator (Strictly SEQUENTIAL - max 1 trading at a time)
        active_p1 = [acct for acct in self.accounts if acct.phase == "eval1" and acct.status == "eval1"]
        if not active_p1 and self.bankroll >= self.config.eval_fee and len(self.p2_waiting) < 5:
            new_p1 = self._make_account(self.next_account_id, "eval1", step)
            self.next_account_id += 1
            self.bankroll -= self.config.eval_fee
            self.cash_events.append(CashEvent(step=step, day=day, event="eval_fee_paid", amount=-self.config.eval_fee, bankroll=self.bankroll))
            self.accounts.append(new_p1)

    # ------------------------------------------------------------------
    # Simulation
    # ------------------------------------------------------------------
    def step(self) -> bool:
        """Executes a single step. Returns True if successfully stepped, False if at the end."""
        if self.current_step >= self.steps:
            return False

        step = self.current_step
        day = step // max(self.config.trades_per_day, 1)
        system_tick = self.market_stream[step % self.stream_length]

        active_accounts = [acct for acct in self.accounts if acct.active(step) and acct.status != "failed"]

        if not active_accounts:
            self.equity_events.append(EquityEvent(
                step=step, day=day, bankroll=self.bankroll,
                locked_payout_total=self.locked_payout_total, active_balance_total=0.0,
                net_equity=self.bankroll + self.locked_payout_total
            ))
            self.current_step += 1
            self._manage_pipeline(step + 1)
            return True

        for account in sorted(active_accounts, key=lambda item: (not item.phase.startswith("eval"), item.account_id)):
            # Each account reads the trader's stream at its own offset, so the
            # market conditions it faces differ from its siblings'.
            index = self._stream_index(account, step)
            tick = self.market_stream[index]

            # Rotation: an account that is resting takes no trade this step.
            on_duty = self._is_on_duty(account, step)
            account.on_duty = on_duty
            if not on_duty:
                account.rest_trades += 1
                self.trade_events.append(TradeEvent(
                    step=step, day=day, account_id=account.account_id, phase=account.phase,
                    status_before=account.status, status_after=account.status, was_trade_taken=False,
                    win=False, risk_pct=0.0, risk_amount=0.0, rr=0.0, pnl=0.0,
                    balance_before=account.balance, balance_after=account.balance,
                    locked_payout=0.0, reason="rotation_rest", regime=tick.regime,
                    market_score=tick.shock, stream_index=index,
                    raw_balance_after=account.balance, phase_at_trade=account.phase,
                ))
                continue

            # Not every candidate setup becomes a trade.
            if self.rng.random() > self.config.trade_acceptance:
                self.trade_events.append(TradeEvent(
                    step=step, day=day, account_id=account.account_id, phase=account.phase,
                    status_before=account.status, status_after=account.status, was_trade_taken=False,
                    win=False, risk_pct=0.0, risk_amount=0.0, rr=0.0, pnl=0.0,
                    balance_before=account.balance, balance_after=account.balance,
                    locked_payout=0.0, reason="skipped", regime=tick.regime,
                    market_score=tick.shock, stream_index=index,
                    raw_balance_after=account.balance, phase_at_trade=account.phase,
                ))
                continue

            balance_before = account.balance
            status_before = account.status
            risk_pct = self._risk_for_account(account)
            risk_amount = balance_before * risk_pct

            win = tick.win
            rr = tick.rr
            if win and self.config.execution_noise_std > 0.0:
                jitter = float(self.rng.normal(1.0, self.config.execution_noise_std))
                rr = self._clip(rr * jitter, self.config.rr_min, self.config.rr_max)

            pnl = risk_amount * rr if win else -risk_amount
            account.balance += pnl
            # Snapshot before any pass/lock reset rewrites the balance.
            raw_balance_after = account.balance
            phase_at_trade = account.phase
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

            # Phase transition checks
            if account.phase == "eval1" and account.balance >= account.starting_balance * (1.0 + self.config.eval_p1_target_pct / 100.0):
                account.phase = "eval2"
                account.status = "waiting_p2"
                account.passes += 1
                status_after = "waiting_p2"
                reason = "eval1_passed"
                account.balance = account.starting_balance
                account.peak_balance = account.starting_balance
                account.trough_balance = account.starting_balance
                self.accounts.remove(account)
                self.p2_waiting.append(account)

            elif account.phase == "eval2" and account.balance >= account.starting_balance * (1.0 + self.config.eval_p2_target_pct / 100.0):
                account.phase = "funded"
                account.status = "waiting_funded"
                account.passes += 1
                status_after = "waiting_funded"
                reason = "eval2_passed"
                account.starting_balance = self.config.funded_start_balance
                account.balance = self.config.funded_start_balance
                account.peak_balance = self.config.funded_start_balance
                account.trough_balance = self.config.funded_start_balance
                self.accounts.remove(account)
                self.funded_waiting.append(account)

            # Funding lock check
            if account.phase == "funded" and account.balance >= account.starting_balance * (1.0 + self.config.funded_lock_pct / 100.0):
                locked_payout = account.balance - account.starting_balance
                if locked_payout > 0:
                    account.locked_payout += locked_payout
                    account.total_payout += locked_payout
                    self.locked_payout_total += locked_payout
                    self.bankroll += locked_payout
                    self.cash_events.append(CashEvent(step=step, day=day, event="payout_locked", amount=locked_payout, bankroll=self.bankroll))

                if self.config.profit_reset_after_lock:
                    account.balance = account.starting_balance
                    account.peak_balance = max(account.peak_balance, account.balance)
                    reason = "payout_locked_reset"
                else:
                    account.status = "completed"
                    status_after = "completed"
                    reason = "payout_completed"

            # Failure check
            failure_threshold = 1.0 - (self.config.eval_fail_pct / 100.0 if account.phase.startswith("eval") else self.config.funded_fail_pct / 100.0)
            if account.balance <= account.starting_balance * failure_threshold:
                account.fails += 1
                account.status = "failed"
                status_after = "failed"
                reason = "failed_drawdown"

            self.trade_events.append(TradeEvent(
                step=step, day=day, account_id=account.account_id, phase=account.phase,
                status_before=status_before, status_after=status_after, was_trade_taken=True,
                win=win, risk_pct=risk_pct, risk_amount=risk_amount, rr=rr, pnl=pnl,
                balance_before=balance_before, balance_after=account.balance,
                locked_payout=locked_payout, reason=reason, regime=tick.regime,
                market_score=tick.shock, stream_index=index,
                raw_balance_after=raw_balance_after, phase_at_trade=phase_at_trade,
            ))

        self.equity_events.append(EquityEvent(
            step=step, day=day, bankroll=self.bankroll,
            locked_payout_total=self.locked_payout_total,
            active_balance_total=sum(acct.balance for acct in self.accounts if acct.active(step) and acct.status != "failed"),
            net_equity=self.bankroll + self.locked_payout_total
        ))

        if (step + 1) % max(self.config.trades_per_day, 1) == 0:
            for account in self.accounts:
                if account.status not in ["failed", "waiting_p2", "waiting_funded", "completed"]:
                    account.next_active_step = step + 1

        self._manage_pipeline(step + 1)

        self.current_step += 1
        return True

    def run_all(self):
        """Runs remainder of steps."""
        while self.step():
            pass

    # ------------------------------------------------------------------
    # Derived views (the dashboard is a thin renderer over these)
    # ------------------------------------------------------------------
    TRANSITION_REASONS = ("eval1_passed", "eval2_passed", "payout_completed", "failed_drawdown")

    def all_accounts(self) -> list[AccountState]:
        return self.accounts + self.p2_waiting + self.funded_waiting

    def _trade_frame(self) -> pd.DataFrame:
        """Trade events as a DataFrame, rebuilt only when new events arrive."""
        count = len(self.trade_events)
        if self._trade_frame_len == count and self._trade_frame_cache is not None:
            return self._trade_frame_cache
        if self.trade_events:
            frame = pd.DataFrame([event.__dict__ for event in self.trade_events])
        else:
            frame = pd.DataFrame(columns=[f.name for f in TradeEvent.__dataclass_fields__.values()])
        self._trade_frame_cache = frame
        self._trade_frame_len = count
        return frame

    def get_trades(self) -> pd.DataFrame:
        """All trade events as a cached DataFrame."""
        return self._trade_frame()

    def get_equity_by_account(self) -> pd.DataFrame:
        """Per-account balance path over steps (steps x account_id)."""
        frame = self._trade_frame()
        if frame.empty:
            return pd.DataFrame()
        taken = frame[frame["was_trade_taken"]]
        if taken.empty:
            return pd.DataFrame()
        return taken.pivot_table(index="step", columns="account_id", values="balance_after", aggfunc="last")

    def get_lifecycle(self) -> pd.DataFrame:
        """One row per state change or notable event, oldest first.

        Includes synthetic 'purchased' rows so every account's life starts
        somewhere, which is what lets the funnel conserve flow.
        """
        rows = [
            {
                "step": acct.start_step, "day": acct.start_step // max(self.config.trades_per_day, 1),
                "account_id": acct.account_id, "status_before": "-", "status_after": "eval1",
                "reason": "purchased", "pnl": 0.0, "locked_payout": 0.0,
                "balance_after": acct.starting_balance, "phase": "eval1",
            }
            for acct in self.all_accounts()
        ]
        frame = self._trade_frame()
        if not frame.empty:
            changes = frame[frame["reason"].isin(self.TRANSITION_REASONS + ("payout_locked_reset",))]
            cols = ["step", "day", "account_id", "status_before", "status_after",
                    "reason", "pnl", "locked_payout", "balance_after", "phase"]
            rows.extend(changes[cols].to_dict("records"))
        result = pd.DataFrame(rows)
        if result.empty:
            return result
        return result.sort_values(["step", "account_id"]).reset_index(drop=True)

    def get_funnel(self) -> Dict[str, Any]:
        """Cumulative account funnel with explicit failure sinks.

        Every account ever purchased lands on exactly one path, so inflow must
        equal outflow at every node. `conserved` reports whether it does --
        if that ever goes False the funnel chart is lying and should not ship.
        """
        accounts = self.all_accounts()
        frame = self._trade_frame()

        passed_p1: set[int] = set()
        passed_p2: set[int] = set()
        if not frame.empty:
            passed_p1 = set(frame.loc[frame["reason"] == "eval1_passed", "account_id"])
            passed_p2 = set(frame.loc[frame["reason"] == "eval2_passed", "account_id"])

        def died_in(phase: str) -> int:
            return sum(1 for a in accounts if a.status == "failed" and a.phase == phase)

        entered = len(accounts)
        blown_p1, blown_p2, blown_funded = died_in("eval1"), died_in("eval2"), died_in("funded")
        completed = sum(1 for a in accounts if a.status == "completed")
        active_p1 = sum(1 for a in accounts if a.phase == "eval1" and a.status == "eval1")
        active_p2 = sum(1 for a in accounts if a.phase == "eval2" and a.status in ("eval2", "waiting_p2"))
        active_funded = sum(1 for a in accounts if a.phase == "funded" and a.status in ("funded", "waiting_funded"))

        paid_accounts = sum(1 for a in accounts if a.total_payout > 0)
        counts = {
            "entered": entered,
            "passed_p1": len(passed_p1), "passed_p2": len(passed_p2),
            "blown_p1": blown_p1, "blown_p2": blown_p2, "blown_funded": blown_funded,
            "completed": completed,
            "active_p1": active_p1, "active_p2": active_p2, "active_funded": active_funded,
            "paid_accounts": paid_accounts,
        }
        # Conservation: what enters a stage must leave it (or still be sitting in it).
        checks = {
            "p1": entered == blown_p1 + len(passed_p1) + active_p1,
            "p2": len(passed_p1) == blown_p2 + len(passed_p2) + active_p2,
            "funded": len(passed_p2) == blown_funded + completed + active_funded,
        }
        counts["conserved"] = all(checks.values())
        counts["conservation_detail"] = checks
        counts["pass_rate_p1"] = (len(passed_p1) / entered) if entered else 0.0
        counts["pass_rate_p2"] = (len(passed_p2) / len(passed_p1)) if passed_p1 else 0.0
        counts["paid_rate"] = (paid_accounts / entered) if entered else 0.0
        return counts

    def get_activity_blocks(self, gap_threshold: int | None = None) -> pd.DataFrame:
        """Contiguous runs of ACTIVE trading per account.

        A block breaks on a phase change AND on any gap longer than
        `gap_threshold` steps. Buffer waits and rotation rests therefore appear
        as real gaps, which is what makes the deployment rhythm visible.
        """
        if gap_threshold is None:
            gap_threshold = max(self.config.trades_per_day, 1) * 2
        frame = self._trade_frame()
        if frame.empty:
            return pd.DataFrame(columns=["account_id", "phase", "start", "end", "trades",
                                         "wins", "losses", "payout", "ended_blown"])
        taken = frame[frame["was_trade_taken"]]
        if taken.empty:
            return pd.DataFrame(columns=["account_id", "phase", "start", "end", "trades",
                                         "wins", "losses", "payout", "ended_blown"])

        rows = []
        for account_id, group in taken.groupby("account_id", sort=True):
            group = group.sort_values("step")
            block: dict | None = None
            prev_step = None
            for record in group.itertuples():
                broke = (
                    block is None
                    or record.phase_at_trade != block["phase"]
                    or (prev_step is not None and record.step - prev_step > gap_threshold)
                )
                if broke:
                    if block is not None:
                        rows.append(block)
                    block = {"account_id": account_id, "phase": record.phase_at_trade,
                             "start": record.step, "end": record.step, "trades": 0,
                             "wins": 0, "losses": 0, "payout": 0.0, "ended_blown": False}
                block["end"] = record.step
                block["trades"] += 1
                block["wins"] += int(bool(record.win))
                block["losses"] += int(not record.win)
                block["payout"] += float(record.locked_payout)
                block["ended_blown"] = record.reason == "failed_drawdown"
                prev_step = record.step
            if block is not None:
                rows.append(block)
        blocks = pd.DataFrame(rows)
        if not blocks.empty:
            # Give single-trade blocks a visible width.
            blocks["end"] = blocks[["end", "start"]].max(axis=1)
            blocks.loc[blocks["end"] == blocks["start"], "end"] += 1
        return blocks

    def get_account_trace(self, account_id: int) -> Dict[str, Any]:
        """Everything about one account: trades, transitions, balance path, window."""
        frame = self._trade_frame()
        account = next((a for a in self.all_accounts() if a.account_id == account_id), None)
        if frame.empty or account is None:
            # Slice from the (correctly-columned) frame rather than returning a
            # bare DataFrame -- callers select columns and would KeyError.
            blank = frame.iloc[0:0]
            return {"account": account, "trades": blank, "taken": blank, "transitions": blank,
                    "payouts": blank, "stream_window": (0, 0)}
        trades = frame[frame["account_id"] == account_id].sort_values("step")
        taken = trades[trades["was_trade_taken"]]
        transitions = trades[trades["reason"].isin(self.TRANSITION_REASONS)]
        payouts = trades[trades["locked_payout"] > 0]
        window = (int(trades["stream_index"].min()), int(trades["stream_index"].max())) if not trades.empty else (0, 0)
        return {
            "account": account, "trades": trades, "taken": taken,
            "transitions": transitions, "payouts": payouts, "stream_window": window,
        }

    def get_correlation_matrix(self) -> pd.DataFrame:
        """Pairwise correlation of per-step returns between accounts."""
        frame = self._trade_frame()
        if frame.empty:
            return pd.DataFrame()
        taken = frame[frame["was_trade_taken"]]
        if taken.empty:
            return pd.DataFrame()
        returns = taken.assign(
            ret=taken["pnl"] / taken["balance_before"].replace(0.0, np.nan)
        ).pivot_table(index="step", columns="account_id", values="ret", aggfunc="mean")
        usable = returns.loc[:, returns.notna().sum() >= 5]
        if usable.shape[1] < 2:
            return pd.DataFrame()
        return usable.corr(min_periods=5)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------
    def get_diagnostics(self) -> Dict[str, Any]:
        """Measures whether the Revolving Door is actually diversifying.

        avg_pairwise_correlation is the mean Pearson correlation of per-step
        percentage returns across accounts that traded together. Near 1.0 means
        the fleet is effectively one account (copy-trading); near 0.0 means the
        accounts are on genuinely different variance cycles.
        """
        empty = {
            "avg_pairwise_correlation": float("nan"),
            "effective_accounts": float("nan"),
            "compared_accounts": 0,
            "distinct_market_windows": 0,
            "stagger_trades": self.stagger,
            "realized_r_per_trade": float("nan"),
            "realized_win_rate": float("nan"),
            "trades_taken": 0,
            "trades_skipped": 0,
            "trades_rested": 0,
            "overlapping_steps": 0,
        }
        all_accounts = self.accounts + self.p2_waiting + self.funded_waiting
        empty["distinct_market_windows"] = int(len({acct.stream_offset for acct in all_accounts}))

        if not self.trade_events:
            return empty

        frame = pd.DataFrame([event.__dict__ for event in self.trade_events])
        taken = frame[frame["was_trade_taken"]]
        empty["trades_taken"] = int(len(taken))
        empty["trades_skipped"] = int((frame["reason"] == "skipped").sum())
        empty["trades_rested"] = int((frame["reason"] == "rotation_rest").sum())

        if not taken.empty:
            realized_r = (taken["pnl"] / taken["risk_amount"].replace(0.0, np.nan)).dropna()
            if not realized_r.empty:
                empty["realized_r_per_trade"] = float(realized_r.mean())
            empty["realized_win_rate"] = float(taken["win"].mean())

        # Per-step percentage return per account, then pairwise correlation.
        returns = taken.assign(
            ret=taken["pnl"] / taken["balance_before"].replace(0.0, np.nan)
        ).pivot_table(index="step", columns="account_id", values="ret", aggfunc="mean")

        # Only accounts with enough shared history are comparable.
        overlap = returns.notna().sum(axis=1)
        empty["overlapping_steps"] = int((overlap > 1).sum())
        usable = returns.loc[:, returns.notna().sum() >= 5]
        if usable.shape[1] < 2:
            return empty

        corr = usable.corr(min_periods=5)
        mask = np.triu(np.ones(corr.shape, dtype=bool), k=1)
        pairs = corr.to_numpy()[mask]
        pairs = pairs[~np.isnan(pairs)]
        if pairs.size == 0:
            return empty

        avg_corr = float(pairs.mean())
        n = int(usable.shape[1])
        # Equicorrelated effective-N. Slightly negative correlation can push the
        # raw ratio above n (or negative), so clamp to the achievable range.
        denominator = 1.0 + (n - 1) * avg_corr
        effective = n / denominator if denominator > 1e-9 else float(n)
        empty["avg_pairwise_correlation"] = avg_corr
        empty["effective_accounts"] = float(min(max(effective, 1.0), float(n)))
        empty["compared_accounts"] = n
        return empty

    def get_state(self) -> Dict[str, Any]:
        """Provides data for the dashboard UI."""
        return {
            "current_step": self.current_step,
            "total_steps": self.steps,
            "bankroll": self.bankroll,
            "locked_payout_total": self.locked_payout_total,
            "net_equity": self.bankroll + self.locked_payout_total,
            "accounts": self.accounts + self.p2_waiting + self.funded_waiting,
            "p2_waiting_count": len(self.p2_waiting),
            "funded_waiting_count": len(self.funded_waiting),
            "trade_events": self.trade_events,
            "equity_events": self.equity_events,
            "cash_events": self.cash_events,
            "stagger_trades": self.stagger,
        }
