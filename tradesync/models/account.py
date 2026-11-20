"""One trading account, from purchase to payout or blow-up."""

from __future__ import annotations

from dataclasses import dataclass

from tradesync.models.enums import Phase, Status


@dataclass
class AccountState:
    """Mutable state of a single account.

    `purchased_step` and `start_step` are deliberately separate. The opening
    batch is BOUGHT together -- all the fees leave the bankroll at trade 0 -- but
    STARTED on a ladder, one rung apart. Owning three evaluations does not mean
    trading all three today, and starting them together would make them one
    account wearing three hats, since every account live on a trade takes that
    trade.

    `start_step` is re-dated on every promotion, because every level ladders its
    entrants. It therefore answers "when is this account next due to trade", NOT
    "when was a given stint scheduled to begin". For the latter ask the tenancy:
    `Occupancy.start_step`, which is what the calendar draws.
    """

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
    # Appended last on purpose: the ledger generates its DDL from field order,
    # so a trailing field is a plain ADD COLUMN migration.
    purchased_step: int = 0
    # Which seat at its level this account occupies. -1 = not seated. The seat,
    # not the account id, sets `rotation_offset` -- see engine/seating.py.
    seat: int = -1
    # --- the firm rules the live system found (Phase 6) -------------------
    # Balance at the start of the current day, which is what a daily loss limit
    # is measured against. A day is `step // trades_per_day`, the one place that
    # field is load-bearing rather than decorative.
    day_start_balance: float = 0.0
    last_trade_day: int = -1
    # Distinct days this account has traded on -- the min_trading_days input.
    # Counted rather than derived because the account is the thing the rule
    # applies to and it is asked on every passing trade.
    trading_days: int = 0

    # -- derived ---------------------------------------------------------
    def drawdown_pct(self) -> float:
        if self.peak_balance <= 0:
            return 0.0
        return max(0.0, (self.peak_balance - self.balance) / self.peak_balance)

    def active(self, step: int) -> bool:
        """Trading at this step: in an active status, started, and off cooldown."""
        return (self.status in Status.ACTIVE
                and step >= self.next_active_step
                and step >= self.start_step)

    def pending(self, step: int) -> bool:
        """Bought and paid for, but its scheduled start has not arrived yet."""
        return self.status in Status.ACTIVE and step < self.start_step

    def is_evaluation(self) -> bool:
        return Phase.is_evaluation(self.phase)

    @property
    def wait_steps(self) -> int:
        """How long this account sat on the shelf between purchase and first trade."""
        return max(0, int(self.start_step) - int(self.purchased_step))
