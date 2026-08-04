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

    # --- Pipeline width ---------------------------------------------------
    # How many evaluations may be trading at once in each stage. 1 reproduces
    # the original strictly-sequential factory, so existing baselines stay
    # reproducible; raising it widens throughput *and* eval-fee burn.
    max_concurrent_p1: int = 1
    max_concurrent_p2: int = 1
    # Evaluations bought together at step 0. Accounts deployed on the same step
    # share every trade, so a large initial batch is one account wearing N
    # hats until rotation and differing failure times pull them apart.
    initial_accounts: int = 1
    # Depth of the buffers between stages (previously hardcoded to 5).
    # Widening the pipeline without widening these just moves the bottleneck.
    p2_buffer_cap: int = 5
    funded_buffer_cap: int = 5


@dataclass(frozen=True)
class MarketTick:
    """One trade in the trader's single, continuous trade stream.

    Every account live at this step gets THIS tick. One trader placing one
    trade cannot win it on one account and lose it on another at the same
    moment -- including the decision to take the setup at all (`taken`),
    which is made once by the trader, not once per account.
    """
    regime: str
    win: bool
    rr: float
    shock: float
    p_win: float
    taken: bool = True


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
    # Phase of this account's duty cycle. Accounts deployed together would
    # otherwise rest on the same steps and stay perfect clones of each other.
    rotation_offset: int = 0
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

    def __init__(self, config: SimulationConfig, seed_offset: int = 0):
        self.config = config
        self.rng = np.random.default_rng(config.seed + seed_offset)
        self.steps = int(config.cycles * config.trades_per_cycle)

        # One trader, one continuous trade stream. Every account reads from
        # this same stream -- the diversification comes from *where* each
        # account reads it, not from giving each account its own market.
        self.stagger = self._resolve_stagger()
        self.stream_length = self.steps + 64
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
        # Gates how often a replacement evaluation may be bought, which is what
        # keeps new accounts off the same market stretch as the existing fleet.
        self.last_purchase_step = -10 ** 9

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
            # The trader decides once whether the setup is worth taking. If it
            # is skipped, it is skipped on every account.
            taken = bool(self.rng.random() <= self.config.trade_acceptance)
            stream.append(MarketTick(regime=regime, win=win, rr=rr, shock=shock,
                                     p_win=p_win, taken=taken))
        return stream

    def _stream_index(self, account: AccountState, step: int) -> int:
        """Every account reads the same point in the stream.

        Accounts do NOT get their own market. Diversification comes from *when*
        an account is alive and trading -- staggered deployment, so lifetimes
        cover different stretches of the trader's run, and duty-cycle rotation,
        so co-live accounts sit out different steps. That is the Revolving
        Door: it is about time, not about giving one trader several markets.
        """
        return step % self.stream_length

    def _rotation_offset(self, account_id: int) -> int:
        """Interleave duty cycles so co-live accounts rest on different steps.

        With 4 ON / 1 OFF and five accounts, each rests on a different step --
        which is the literal revolving door, and the only thing that decorrelates
        accounts that were deployed together.
        """
        period = int(self.config.rotation_on_trades) + int(self.config.rotation_off_trades)
        return (account_id % period) if period > 0 else 0

    def _is_on_duty(self, account: AccountState, step: int) -> bool:
        """4 ON / 1 OFF style rotation. Applies to the funded fleet only --
        evaluations are meant to be cleared fast, not rotated."""
        on = int(self.config.rotation_on_trades)
        off = int(self.config.rotation_off_trades)
        if on <= 0 or off <= 0 or account.phase != "funded":
            return True
        position = (step + account.rotation_offset) % (on + off)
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
            rotation_offset=self._rotation_offset(account_id),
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

    def _holds(self, account: AccountState) -> bool:
        """Identity membership. `in` would use the dataclass __eq__ and compare
        every field of every account, which gets expensive once the pipeline is
        wide."""
        return any(item is account for item in self.accounts)

    def _manage_pipeline(self, step: int):
        """Manages the 3-tier 'Money Maker Machine'. Each stage fills to its own
        concurrency cap, feeding the next through a bounded buffer."""
        day = step // max(self.config.trades_per_day, 1)

        # 1. Funded Fleet
        active_funded = [acct for acct in self.accounts if acct.phase == "funded" and acct.status == "funded"]
        while len(active_funded) < self.config.max_concurrent_funded and self.funded_waiting:
            new_funded = self.funded_waiting.pop(0)
            new_funded.next_active_step = step + max(self.config.trades_per_day, 1)
            new_funded.status = "funded"
            if not self._holds(new_funded):
                self.accounts.append(new_funded)
            active_funded.append(new_funded)

        # 2. P2 Evaluators -- promote from the buffer up to capacity
        active_p2 = [acct for acct in self.accounts if acct.phase == "eval2" and acct.status == "eval2"]
        while (len(active_p2) < self.config.max_concurrent_p2
               and self.p2_waiting
               and len(self.funded_waiting) < self.config.funded_buffer_cap):
            new_p2 = self.p2_waiting.pop(0)
            new_p2.next_active_step = step
            new_p2.status = "eval2"
            if not self._holds(new_p2):
                self.accounts.append(new_p2)
            active_p2.append(new_p2)

        # 3. P1 Evaluators -- buy up to capacity, bankroll permitting.
        # At a low bankroll this guard, not the cap, is the real constraint.
        #
        # Deployment timing is the whole diversification mechanism now: every
        # account live on a step takes the same trade, so accounts bought
        # together are clones. `stagger_trades` spaces replacements out;
        # `initial_accounts` is the deliberate exception at step 0.
        active_p1 = [acct for acct in self.accounts if acct.phase == "eval1" and acct.status == "eval1"]
        if step <= 0:
            budget = max(int(self.config.initial_accounts), 1)
        elif self.stagger > 0:
            budget = 1 if step - self.last_purchase_step >= self.stagger else 0
        else:
            budget = self.config.max_concurrent_p1

        deployed = 0
        while (budget > 0
               and len(active_p1) < self.config.max_concurrent_p1
               and self.bankroll >= self.config.eval_fee
               and len(self.p2_waiting) < self.config.p2_buffer_cap):
            budget -= 1
            # The opening batch is BOUGHT together but STARTED on a ladder.
            # Owning five evaluations does not mean trading all five on day
            # one -- and starting them together would make them one account
            # wearing five hats, since co-live accounts share every trade.
            # The ladder is what gives each one its own stretch of market.
            first_step = step + deployed * self.stagger if step <= 0 else step
            new_p1 = self._make_account(self.next_account_id, "eval1", first_step)
            self.next_account_id += 1
            self.bankroll -= self.config.eval_fee
            self.cash_events.append(CashEvent(step=step, day=day, event="eval_fee_paid", amount=-self.config.eval_fee, bankroll=self.bankroll))
            self.accounts.append(new_p1)
            active_p1.append(new_p1)
            self.last_purchase_step = first_step
            deployed += 1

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

            # Not every candidate setup becomes a trade. The trader made that
            # call once, when the tick was generated -- so it is skipped on
            # every account or on none.
            if not tick.taken:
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
                                         "wins", "losses", "payout", "ended_blown",
                                         "balance_start", "balance_end", "r_sum",
                                         "max_dd_pct", "ended", "regime_mix", "r_per_trade"])
        taken = frame[frame["was_trade_taken"]]
        if taken.empty:
            return pd.DataFrame(columns=["account_id", "phase", "start", "end", "trades",
                                         "wins", "losses", "payout", "ended_blown",
                                         "balance_start", "balance_end", "r_sum",
                                         "max_dd_pct", "ended", "regime_mix", "r_per_trade"])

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
                        rows.append(self._finish_block(block))
                    block = {"account_id": account_id, "phase": record.phase_at_trade,
                             "start": record.step, "end": record.step, "trades": 0,
                             "wins": 0, "losses": 0, "payout": 0.0, "ended_blown": False,
                             "balance_start": float(record.balance_before),
                             "balance_end": float(record.raw_balance_after),
                             "r_sum": 0.0, "max_dd_pct": 0.0, "ended": "running",
                             "_peak": float(record.balance_before), "_regimes": {}}
                block["end"] = record.step
                block["trades"] += 1
                block["wins"] += int(bool(record.win))
                block["losses"] += int(not record.win)
                block["payout"] += float(record.locked_payout)
                block["ended_blown"] = record.reason == "failed_drawdown"
                # Charts must show the balance actually reached, not the value
                # left behind after a pass or payout reset.
                block["balance_end"] = float(record.raw_balance_after)
                block["r_sum"] += float(record.rr) if record.win else -1.0
                block["_peak"] = max(block["_peak"], float(record.raw_balance_after))
                if block["_peak"] > 0:
                    drop = (block["_peak"] - float(record.raw_balance_after)) / block["_peak"]
                    block["max_dd_pct"] = max(block["max_dd_pct"], drop * 100.0)
                block["_regimes"][record.regime] = block["_regimes"].get(record.regime, 0) + 1
                block["ended"] = self.BLOCK_OUTCOME.get(record.reason, "running")
                prev_step = record.step
            if block is not None:
                rows.append(self._finish_block(block))
        blocks = pd.DataFrame(rows)
        if not blocks.empty:
            # Give single-trade blocks a visible width.
            blocks["end"] = blocks[["end", "start"]].max(axis=1)
            blocks.loc[blocks["end"] == blocks["start"], "end"] += 1
        return blocks

    BLOCK_OUTCOME = {
        "eval1_passed": "passed to Phase 2",
        "eval2_passed": "passed to Funded",
        "failed_drawdown": "blown",
        "payout_locked_reset": "payout locked",
        "payout_completed": "paid out and closed",
    }

    @staticmethod
    def _finish_block(block: dict) -> dict:
        """Collapse the running accumulators into the columns charts read."""
        regimes = block.pop("_regimes")
        block.pop("_peak")
        total = sum(regimes.values()) or 1
        top = sorted(regimes.items(), key=lambda item: -item[1])[:3]
        block["regime_mix"] = " · ".join(f"{name} {count / total:.0%}" for name, count in top)
        block["r_per_trade"] = block["r_sum"] / block["trades"] if block["trades"] else 0.0
        return block

    # ------------------------------------------------------------------
    # Tier grid
    # ------------------------------------------------------------------
    TIERS = ("eval1", "eval2", "funded")

    def _tier_reference(self, phase: str) -> tuple[float, float]:
        """(base balance, target pct) for a tier -- the yardstick a box is
        measured against. Balance resets to the base on every phase change and
        on every payout lock, so the config constant is the right reference."""
        if phase == "eval1":
            return float(self.config.eval_start_balance), float(self.config.eval_p1_target_pct)
        if phase == "eval2":
            return float(self.config.eval_start_balance), float(self.config.eval_p2_target_pct)
        return float(self.config.funded_start_balance), float(self.config.funded_lock_pct)

    def _pct_of_target(self, phase: str, balance: float) -> float:
        base, target_pct = self._tier_reference(phase)
        goal = base * (target_pct / 100.0)
        if goal <= 0:
            return 0.0
        return float((balance - base) / goal * 100.0)

    @staticmethod
    def _pack_lanes(spans: list[tuple[int, int]], pad: int) -> list[int]:
        """Greedy first-fit lane assignment for non-overlapping intervals.

        Fed spans sorted by start, first-fit is what turns a staggered
        deployment into a cascade: each later account finds every earlier lane
        still busy and drops to a new one.
        """
        lane_end: list[int] = []
        lanes: list[int] = []
        for start, end in spans:
            lane = next((i for i, last in enumerate(lane_end) if start > last + pad), None)
            if lane is None:
                lane = len(lane_end)
                lane_end.append(start - 1)
            lane_end[lane] = end
            lanes.append(lane)
        return lanes

    def get_tier_grid(self, gap_threshold: int | None = None, pad: int = 2,
                      max_lanes_per_band: int = 12) -> Dict[str, Any]:
        """Boxes for the tier grid.

        One box per stint an account spent actively trading inside one tier,
        packed into non-overlapping lanes within that tier's band. An account
        that progresses appears as a box in Phase 1, then Phase 2, then Funded
        -- you watch it fall down the page.
        """
        blocks = self.get_activity_blocks(gap_threshold=gap_threshold)
        lanes = {tier: 0 for tier in self.TIERS}
        overflow = {tier: 0 for tier in self.TIERS}
        if blocks.empty:
            return {"boxes": blocks, "cells": self._empty_cells(), "lanes": lanes,
                    "overflow": overflow, "max_lanes_per_band": max_lanes_per_band}

        parts = []
        for tier in self.TIERS:
            part = blocks[blocks["phase"] == tier].sort_values(["start", "account_id"]).copy()
            if part.empty:
                continue
            part["lane"] = self._pack_lanes(list(zip(part["start"], part["end"])), pad)
            lanes[tier] = int(part["lane"].max()) + 1
            overflow[tier] = int((part["lane"] >= max_lanes_per_band).sum())
            parts.append(part[part["lane"] < max_lanes_per_band])

        boxes = pd.concat(parts, ignore_index=True) if parts else blocks
        # Stable identity for each box, so cells can name the box they belong
        # to instead of the chart re-deriving it from overlapping step ranges.
        boxes["box_id"] = range(len(boxes))
        boxes["pct_of_target"] = [
            self._pct_of_target(phase, balance)
            for phase, balance in zip(boxes["phase"], boxes["balance_end"])
        ]
        boxes["win_rate"] = boxes["wins"] / boxes["trades"].where(boxes["trades"] > 0, 1)
        return {"boxes": boxes, "cells": self._grid_cells(boxes), "lanes": lanes,
                "overflow": overflow, "max_lanes_per_band": max_lanes_per_band}

    CELL_COLUMNS = ["box_id", "account_id", "phase", "lane", "step", "action", "rr",
                    "pnl", "balance", "pct_of_target", "regime"]

    @staticmethod
    def _empty_cells() -> pd.DataFrame:
        return pd.DataFrame(columns=WWASimulator.CELL_COLUMNS)

    def _grid_cells(self, boxes: pd.DataFrame) -> pd.DataFrame:
        """One row per account-step inside a box — the atoms of the grid.

        Every step an account spent in a box becomes a cell, including the
        rests and skips *between* its trades, so a box is a solid run of cells
        rather than a bar with dots floating in it. Events outside any box are
        the gaps and are deliberately left out.
        """
        frame = self._trade_frame()
        if frame.empty or boxes.empty:
            return self._empty_cells()

        spans: dict[int, list[tuple]] = {}
        for box in boxes.itertuples():
            spans.setdefault(box.account_id, []).append(
                (box.start, box.end, box.phase, box.lane, box.box_id))

        rows = []
        for record in frame.itertuples():
            for start, end, phase, lane, box_id in spans.get(record.account_id, ()):
                if start <= record.step <= end and record.phase_at_trade == phase:
                    if record.was_trade_taken:
                        action = "win" if record.win else "loss"
                    elif record.reason == "rotation_rest":
                        action = "rest"
                    else:
                        action = "skip"
                    balance = float(record.raw_balance_after)
                    rows.append({
                        "box_id": int(box_id), "account_id": int(record.account_id),
                        "phase": phase, "lane": int(lane), "step": int(record.step),
                        "action": action, "rr": float(record.rr),
                        "pnl": float(record.pnl), "balance": balance,
                        "pct_of_target": self._pct_of_target(phase, balance),
                        "regime": record.regime,
                    })
                    break
        return pd.DataFrame(rows, columns=self.CELL_COLUMNS)

    def get_step_slice(self, step: int) -> pd.DataFrame:
        """Who was live at one step, and what they were doing.

        Drives the cursor highlight and its side rail. Every value is read back
        out of the trade log -- 'rest' and 'skip' are logged explicitly, and
        'waiting' is inferred from an account that traded both before and after
        this step but was silent during it (i.e. sitting in a buffer).
        """
        cols = ["account_id", "tier", "action", "pnl", "balance", "pct_of_target", "rr", "regime"]
        frame = self._trade_frame()
        if frame.empty:
            return pd.DataFrame(columns=cols)

        rows = []
        at_step = frame[frame["step"] == step]
        for record in at_step.itertuples():
            if record.was_trade_taken:
                action = "trade"
            elif record.reason == "rotation_rest":
                action = "rest"
            else:
                action = "skip"
            rows.append({
                "account_id": int(record.account_id), "tier": record.phase_at_trade,
                "action": action, "pnl": float(record.pnl),
                "balance": float(record.raw_balance_after),
                "pct_of_target": self._pct_of_target(record.phase_at_trade, float(record.raw_balance_after)),
                "rr": float(record.rr), "regime": record.regime,
            })

        live = {row["account_id"] for row in rows}
        before = frame[frame["step"] < step]
        after = frame[frame["step"] > step]
        waiting = (set(before["account_id"]) - live) & set(after["account_id"])
        for account_id in sorted(waiting):
            last = before[before["account_id"] == account_id].iloc[-1]
            nxt = after[after["account_id"] == account_id].iloc[0]
            balance = float(last["balance_after"])
            rows.append({
                "account_id": int(account_id), "tier": nxt["phase_at_trade"],
                "action": "waiting", "pnl": 0.0, "balance": balance,
                "pct_of_target": self._pct_of_target(nxt["phase_at_trade"], balance),
                "rr": 0.0, "regime": nxt["regime"],
            })

        slice_frame = pd.DataFrame(rows, columns=cols)
        if slice_frame.empty:
            return slice_frame
        order = {tier: i for i, tier in enumerate(self.TIERS)}
        slice_frame["_order"] = slice_frame["tier"].map(order).fillna(len(order))
        return (slice_frame.sort_values(["_order", "account_id"])
                .drop(columns="_order").reset_index(drop=True))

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

        Two numbers, doing two different jobs:

        `avg_pairwise_correlation` is the mean Pearson correlation of per-step
        returns across accounts that traded together. Under the current model
        this is expected to be ~1.0 and is NOT a diversification measure -- one
        trader placing one trade gives every co-live account the same result,
        so agreement on shared steps is structural. Treat it as an invariant
        check: if it drops well below 1.0, something has broken the "one trader,
        one trade" rule.

        `avg_lifetime_overlap` is the real measure. For each pair of accounts it
        is the share of the shorter account's trading life spent trading
        alongside the other. 0 means the fleet genuinely revolves -- accounts
        take turns and their outcomes are independent. 1 means they are the same
        account N times over. `effective_accounts` is derived from it.
        """
        empty = {
            "avg_pairwise_correlation": float("nan"),
            "effective_accounts": float("nan"),
            "compared_accounts": 0,
            "avg_concurrent_accounts": 0.0,
            "avg_lifetime_overlap": float("nan"),
            "stagger_trades": self.stagger,
            "realized_r_per_trade": float("nan"),
            "realized_win_rate": float("nan"),
            "trades_taken": 0,
            "trades_skipped": 0,
            "trades_rested": 0,
            "overlapping_steps": 0,
        }
        if not self.trade_events:
            return empty

        frame = pd.DataFrame([event.__dict__ for event in self.trade_events])
        taken = frame[frame["was_trade_taken"]]
        if not taken.empty:
            # Every account trading on the same step takes the same trade, so
            # this is the single best predictor of fleet correlation.
            empty["avg_concurrent_accounts"] = float(
                taken.groupby("step")["account_id"].nunique().mean())
        empty["trades_taken"] = int(len(taken))
        empty["trades_skipped"] = int((frame["reason"] == "skipped").sum())
        empty["trades_rested"] = int((frame["reason"] == "rotation_rest").sum())

        if not taken.empty:
            realized_r = (taken["pnl"] / taken["risk_amount"].replace(0.0, np.nan)).dropna()
            if not realized_r.empty:
                empty["realized_r_per_trade"] = float(realized_r.mean())
            empty["realized_win_rate"] = float(taken["win"].mean())

        # --- The diversification measure ---------------------------------
        # Computed FIRST and unconditionally. It is the headline number, and it
        # needs none of the correlation machinery below -- gating it behind
        # those early returns is how it silently went n/a.
        # Two trades is enough for an intersection ratio to mean something --
        # this is not a correlation and does not need correlation's sample
        # size. At the old threshold of 5 a fleet that blew up together after
        # four trades reported "0% overlap", the opposite of what happened.
        active = taken.groupby("account_id")["step"].apply(set)
        ids = [account_id for account_id, steps in active.items() if len(steps) >= 2]
        n = len(ids)
        empty["compared_accounts"] = n
        if n >= 2:
            overlaps = []
            for i in range(n):
                for j in range(i + 1, n):
                    a, b = active[ids[i]], active[ids[j]]
                    shorter = min(len(a), len(b))
                    overlaps.append(len(a & b) / shorter if shorter else 0.0)
            avg_overlap = float(np.mean(overlaps)) if overlaps else 0.0
            empty["avg_lifetime_overlap"] = avg_overlap
            denominator = 1.0 + (n - 1) * avg_overlap
            effective = n / denominator if denominator > 1e-9 else float(n)
            empty["effective_accounts"] = float(min(max(effective, 1.0), float(n)))
        else:
            # Fewer than two comparable accounts: overlap is undefined, not
            # zero. Reporting 0.0 here would read as "perfectly diversified".
            empty["avg_lifetime_overlap"] = float("nan")
            empty["effective_accounts"] = float(n) if n else float("nan")

        # --- The invariant check ------------------------------------------
        # Per-step return correlation across accounts. Expected ~1.0: co-live
        # accounts take the same trade. Anything much lower means the "one
        # trader, one trade" rule has been broken somewhere.
        returns = taken.assign(
            ret=taken["pnl"] / taken["balance_before"].replace(0.0, np.nan)
        ).pivot_table(index="step", columns="account_id", values="ret", aggfunc="mean")
        empty["overlapping_steps"] = int((returns.notna().sum(axis=1) > 1).sum())

        usable = returns.loc[:, returns.notna().sum() >= 5]
        if usable.shape[1] >= 2:
            corr = usable.corr(min_periods=5)
            mask = np.triu(np.ones(corr.shape, dtype=bool), k=1)
            pairs = corr.to_numpy()[mask]
            pairs = pairs[~np.isnan(pairs)]
            if pairs.size:
                empty["avg_pairwise_correlation"] = float(pairs.mean())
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
