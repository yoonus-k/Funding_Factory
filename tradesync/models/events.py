"""Everything the simulation emits.

These dataclasses are the contract between the engine, the SQLite ledger (whose
DDL is generated from them) and every chart. Adding a field here changes the
stored schema, so it needs a migration in `tradesync.store.ledger`.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MarketTick:
    """One trade in the trader's single, continuous trade stream.

    Every account live at this step gets THIS tick. One trader placing one trade
    cannot win it on one account and lose it on another at the same moment --
    including the decision to take the setup at all (`taken`), which is made once
    by the trader, not once per account.
    """

    regime: str
    win: bool
    rr: float
    shock: float
    p_win: float
    taken: bool = True


@dataclass
class TradeEvent:
    """One account's outcome at one step -- including the steps it sat out.

    Rest and skip rows are real rows with `was_trade_taken=False`. The grid needs
    them to draw a solid run of cells rather than a bar with dots floating in it.
    """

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
    """A movement on the fee bankroll: an evaluation bought, or a payout locked."""

    step: int
    day: int
    event: str
    amount: float
    bankroll: float


@dataclass
class EquityEvent:
    """System-level snapshot, one per step.

    `net_equity` double-counts each payout (it was already added to `bankroll`).
    Both the CLI and the dashboard do this consistently so comparisons stay
    valid, but it is not a real cash figure.
    """

    step: int
    day: int
    bankroll: float
    locked_payout_total: float
    active_balance_total: float
    net_equity: float
