"""The simulator: one trader, one trade stream, a fleet of accounts.

This is the only implementation of the model. `tradesync.cli` and `tradesync.app.dashboard`
are drivers over it, and `tradesync.store.RunView` replays it. The model used to exist
twice and the copies drifted badly -- the CLI's copy drew an independent outcome
per account, manufacturing the diversification the simulator exists to measure.
`checks/parity.py` is what keeps that from happening again.

The three collaborators, each in its own module:

    MarketModel   the trader's single trade stream        (engine/market.py)
    Pipeline      buying, promoting and capping accounts  (engine/pipeline.py)
    DerivedViews  every get_* the charts read             (engine/views.py)
"""

from __future__ import annotations

import numpy as np

from tradesync.engine.market import MarketModel, clip
from tradesync.engine.pipeline import PROMOTION, Pipeline
from tradesync.engine.seating import SeatingChart, on_duty
from tradesync.engine.views import DerivedViews
from tradesync.models.account import AccountState
from tradesync.models.config import SimulationConfig
from tradesync.models.enums import CashFlow, Phase, Reason, Status
from tradesync.models.events import CashEvent, EquityEvent, TradeEvent


class Simulator(DerivedViews):
    """Steps the fleet forward one trade at a time."""

    def __init__(self, config: SimulationConfig, seed_offset: int = 0):
        self.config = config
        self.rng = np.random.default_rng(config.seed + seed_offset)
        self.steps = config.steps

        # One trader, one continuous trade stream. Every account reads the same
        # point in it -- diversification comes from *when* an account is alive,
        # not from giving one trader several markets.
        self.stream_length = self.steps + 64
        self.market = MarketModel(config, self.rng)
        self.market_stream = self.market.build(self.stream_length)
        # Kept for anything reading .regimes directly.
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
        self._trade_frame_cache = None
        self._trade_frame_len = -1

        # Fixed rows of seats, one set per level. Seating an account is what
        # gives it a duty-cycle phase, so this must exist before the pipeline
        # buys anything.
        self.seating = SeatingChart(config)
        self.pipeline = Pipeline(self)
        self.pipeline.manage(0)

    # ------------------------------------------------------------------
    # Setup helpers
    # ------------------------------------------------------------------
    @property
    def stagger(self) -> int:
        """The P1 rung, in trades -- what the diagnostics report as the ladder."""
        return self.config.stagger_for(Phase.EVAL1)

    def make_account(self, account_id: int, phase: str, start_step: int,
                     purchased_step: int | None = None) -> AccountState:
        """A fresh account. `rotation_offset` stays 0 until it is seated --
        `SeatingChart.sit` sets it from the seat index, which is what makes the
        fleet rest in turn instead of all at once."""
        starting_balance = self.config.starting_balance_for(phase)
        return AccountState(
            account_id=account_id,
            phase=phase,
            status=phase,
            start_step=start_step,
            purchased_step=start_step if purchased_step is None else purchased_step,
            balance=starting_balance,
            starting_balance=starting_balance,
            peak_balance=starting_balance,
            trough_balance=starting_balance,
            next_active_step=start_step,
        )

    # ------------------------------------------------------------------
    # Per-step rules
    # ------------------------------------------------------------------
    def stream_index(self, step: int) -> int:
        """Every account reads the same point in the stream.

        Accounts do NOT get their own market. Diversification comes from *when*
        an account is alive and trading -- staggered deployment, so lifetimes
        cover different stretches of the trader's run, and duty-cycle rotation,
        so co-live accounts sit out different steps. That is the Revolving Door:
        it is about time, not about giving one trader several markets.
        """
        return step % self.stream_length

    def is_on_duty(self, account: AccountState, step: int) -> bool:
        """The duty cycle, at whatever level this account is sitting.

        All three levels rotate, each on its own ON/OFF numbers -- set either to
        0 in `defaults.yaml: phases` to leave that level always on. Rotation
        used to be funded-only, which meant two of the three levels had no
        decorrelation at all and the evaluation pipeline was one account wearing
        several hats.

        `rotation_offset` comes from the account's SEAT, so seats rest in turn:
        with five seats and a 100/25 cycle exactly one is off at any moment and
        four are trading. Taking the offset from `account_id` (as this did) put
        every rest in the same window and the whole fleet went off duty
        together -- see checks/grid.py, "the fleet revolves".
        """
        on, off = self.config.rotation_for(account.phase)
        return on_duty(step, account.rotation_offset, on, off)

    def risk_for(self, account: AccountState) -> float:
        """Fraction of balance at risk, after the loss ladder and the hard cap.

        The loss multiplier applies to evaluations only; funded accounts stay
        flat at `funded_risk_pct`.
        """
        base = self.config.risk_pct_for(account.phase)
        if account.is_evaluation():
            risk = (base / 100.0) * (self.config.loss_risk_multiplier ** account.current_loss_streak)
        else:
            risk = base / 100.0
        return clip(risk, 0.0001, self.config.max_risk_pct / 100.0)

    def _log(self, account: AccountState, step: int, day: int, tick, index: int,
             reason: str) -> None:
        """A no-trade row: a rotation rest or a setup the trader passed on."""
        self.trade_events.append(TradeEvent(
            step=step, day=day, account_id=account.account_id, phase=account.phase,
            status_before=account.status, status_after=account.status, was_trade_taken=False,
            win=False, risk_pct=0.0, risk_amount=0.0, rr=0.0, pnl=0.0,
            balance_before=account.balance, balance_after=account.balance,
            locked_payout=0.0, reason=reason, regime=tick.regime,
            market_score=tick.shock, stream_index=index,
            raw_balance_after=account.balance, phase_at_trade=account.phase,
        ))

    # ------------------------------------------------------------------
    # Simulation
    # ------------------------------------------------------------------
    def step(self) -> bool:
        """Execute one step. Returns False once the run is over."""
        if self.current_step >= self.steps:
            return False

        step = self.current_step
        day = step // max(self.config.trades_per_day, 1)

        active_accounts = [account for account in self.accounts
                           if account.active(step) and account.status != Status.FAILED]

        if not active_accounts:
            self.equity_events.append(EquityEvent(
                step=step, day=day, bankroll=self.bankroll,
                locked_payout_total=self.locked_payout_total, active_balance_total=0.0,
                net_equity=self.bankroll + self.locked_payout_total,
            ))
            self.current_step += 1
            self.pipeline.manage(step + 1)
            return True

        # Evaluations first, then funded, then by id -- a fixed order so a run is
        # reproducible regardless of the order accounts entered the list.
        ordered = sorted(active_accounts,
                         key=lambda a: (not a.is_evaluation(), a.account_id))

        for account in ordered:
            index = self.stream_index(step)
            tick = self.market_stream[index]

            # Rotation: an account that is resting takes no trade this step.
            account.on_duty = self.is_on_duty(account, step)
            if not account.on_duty:
                account.rest_trades += 1
                self._log(account, step, day, tick, index, Reason.REST)
                continue

            # Not every candidate setup becomes a trade. The trader made that
            # call once, when the tick was generated -- so it is skipped on
            # every account or on none.
            if not tick.taken:
                self._log(account, step, day, tick, index, Reason.SKIPPED)
                continue

            self._execute(account, step, day, tick, index)

        self.equity_events.append(EquityEvent(
            step=step, day=day, bankroll=self.bankroll,
            locked_payout_total=self.locked_payout_total,
            active_balance_total=sum(a.balance for a in self.accounts
                                     if a.active(step) and a.status != Status.FAILED),
            net_equity=self.bankroll + self.locked_payout_total,
        ))

        if (step + 1) % max(self.config.trades_per_day, 1) == 0:
            for account in self.accounts:
                if account.status not in Status.FROZEN:
                    account.next_active_step = step + 1

        self.pipeline.manage(step + 1)
        self.current_step += 1
        return True

    def _execute(self, account: AccountState, step: int, day: int, tick, index: int) -> None:
        """Take this step's trade on one account and apply every rule it trips."""
        # A DAY, and this is the one place `trades_per_day` is load-bearing
        # rather than decorative. The day's opening balance is what a firm's
        # daily loss limit is measured against, and `trading_days` is what its
        # minimum-trading-days rule counts.
        day_index = step // max(self.config.trades_per_day, 1)
        if account.last_trade_day != day_index:
            account.day_start_balance = account.balance
            account.last_trade_day = day_index
            account.trading_days += 1

        balance_before = account.balance
        status_before = account.status
        risk_pct = self.risk_for(account)
        risk_amount = balance_before * risk_pct

        win = tick.win
        rr = tick.rr
        if win and self.config.execution_noise_std > 0.0:
            # Fill slippage on a SHARED winner. It varies how much R each
            # account realises; it never flips the outcome.
            jitter = float(self.rng.normal(1.0, self.config.execution_noise_std))
            rr = clip(rr * jitter, self.config.rr_min, self.config.rr_max)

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

        if win:
            account.wins += 1
            account.current_win_streak += 1
            account.current_loss_streak = 0
        else:
            account.losses += 1
            account.current_loss_streak += 1
            account.current_win_streak = 0
            account.total_loss += abs(pnl)

        reason = Reason.TRADE
        locked_payout = 0.0
        status_after = account.status

        # --- Phase transitions --------------------------------------------
        # Balance resets on every transition, and peak/trough reset with it, so
        # drawdown is measured per phase rather than over the account's life.
        _, target_pct = self.config.target_for(account.phase)
        cleared = account.balance >= account.starting_balance * (1.0 + target_pct / 100.0)

        # A firm's minimum trading days holds a passing account in place until
        # it has been there long enough to collect. Off unless the firm's YAML
        # sets it, so every figure measured before this existed reproduces.
        if (cleared and self.config.min_trading_days
                and account.trading_days < int(self.config.min_trading_days)):
            cleared = False

        if cleared and account.phase in PROMOTION:
            queue_name, next_phase, waiting_status = PROMOTION[account.phase]
            reason = Reason.P1_PASSED if account.phase == Phase.EVAL1 else Reason.P2_PASSED
            account.phase = next_phase
            account.status = waiting_status
            account.passes += 1
            status_after = waiting_status
            if next_phase == Phase.FUNDED:
                account.starting_balance = self.config.funded_start_balance
            account.balance = account.starting_balance
            account.peak_balance = account.starting_balance
            account.trough_balance = account.starting_balance
            # The day's baseline resets with them, for the same reason: every
            # limit is measured per phase, not over the account's life. Without
            # this a Phase 1 account that cleared at 110k and reset to 100k
            # looked like a 10% intraday loss and was killed by its own pass.
            account.day_start_balance = account.balance
            self.accounts.remove(account)
            getattr(self, queue_name).append(account)

        # --- Payout lock: the compounding mechanic -------------------------
        # The excess goes to locked_payout_total AND to bankroll, which then
        # funds more evaluation fees. That double-entry is why `net_equity`
        # double-counts payouts.
        elif account.phase == Phase.FUNDED and cleared:
            # The excess above the starting balance is the payout. The firm
            # keeps its share; only what the trader receives is recycled into
            # eval fees. At a 100% split this is the gross figure the field
            # guide quotes ($3,000 on a 3% lock of $100K).
            gross = account.balance - account.starting_balance
            locked_payout = gross * (self.config.funded_profit_split_pct / 100.0)
            if locked_payout > 0:
                account.locked_payout += locked_payout
                account.total_payout += locked_payout
                self.locked_payout_total += locked_payout
                self.bankroll += locked_payout
                self.cash_events.append(CashEvent(
                    step=step, day=day, event=CashFlow.PAYOUT,
                    amount=locked_payout, bankroll=self.bankroll))
                # Many firms return the evaluation fee with the FIRST payout.
                # It goes to the bankroll, not to the locked total, because it
                # is a refund of money already spent rather than profit -- and
                # the bankroll is what buys the next evaluation.
                if self.config.eval_fee_refundable and account.total_payout == locked_payout:
                    self.bankroll += self.config.eval_fee
                    self.cash_events.append(CashEvent(
                        step=step, day=day, event=CashFlow.FEE_REFUND,
                        amount=self.config.eval_fee, bankroll=self.bankroll))

            if self.config.profit_reset_after_lock:
                account.balance = account.starting_balance
                account.peak_balance = max(account.peak_balance, account.balance)
                # Same reason as the phase reset above: locking profit is not a
                # loss, and the daily limit must not read it as one.
                account.day_start_balance = account.balance
                reason = Reason.LOCK_RESET
            else:
                account.status = Status.COMPLETED
                status_after = Status.COMPLETED
                reason = Reason.PAID
                self.seating.stand(account.account_id, step, Reason.PAID)

        # --- Failure -------------------------------------------------------
        # The daily limit is checked FIRST and tagged separately. It bites at a
        # smaller loss than the total drawdown does, so an account that trips
        # both on one trade died of the daily one -- and telling them apart is
        # most of what "why do my evaluations fail" means.
        # A PERCENT OF THE INITIAL BALANCE, measured down from the day's
        # opening one. The firms publish it that way and the live side agrees
        # -- see `tradesync.live.copier.fleet.daily_allowance`. Taking the percent of the
        # day's opening instead grants a winning account more room every day
        # it is up, which no firm does.
        daily_pct = self.config.daily_loss_pct
        daily_floor = (account.day_start_balance
                       - account.starting_balance * float(daily_pct) / 100.0
                       if daily_pct else None)
        floor = 1.0 - self.config.fail_pct_for(account.phase) / 100.0

        if daily_floor is not None and account.balance <= daily_floor:
            account.fails += 1
            account.status = Status.FAILED
            status_after = Status.FAILED
            reason = Reason.DAILY_LOSS
            self.seating.stand(account.account_id, step, Reason.DAILY_LOSS)
        elif account.balance <= account.starting_balance * floor:
            account.fails += 1
            account.status = Status.FAILED
            status_after = Status.FAILED
            reason = Reason.BLOWN
            # Guide rule 02: bin it and free the seat, so the backup behind it
            # can be activated on the very next step. "Zero downtime."
            self.seating.stand(account.account_id, step, Reason.BLOWN)

        self.trade_events.append(TradeEvent(
            step=step, day=day, account_id=account.account_id, phase=account.phase,
            status_before=status_before, status_after=status_after, was_trade_taken=True,
            win=win, risk_pct=risk_pct, risk_amount=risk_amount, rr=rr, pnl=pnl,
            balance_before=balance_before, balance_after=account.balance,
            locked_payout=locked_payout, reason=reason, regime=tick.regime,
            market_score=tick.shock, stream_index=index,
            raw_balance_after=raw_balance_after, phase_at_trade=phase_at_trade,
        ))

    def run_all(self) -> None:
        while self.step():
            pass
