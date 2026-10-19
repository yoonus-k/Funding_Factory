"""A deal list without the closing deal in it is not a measurement.

19 Oct 2026, hedge 2585303399. A 0.34-lot gold position carried over a
weekend and closed at the Monday open was recorded as `profit 0.00,
exec_cost 2.38, pnl_source "deal"`. The broker had credited **360.19**.

MT5 files the closing deal within milliseconds of answering the order, but
not synchronously with it, so the read taken straight after the close came
back holding only the ENTRY deal. An entry deal's profit is always zero and
its commission is half a round turn -- and both were summed and booked as
though they were the whole thing. The guard was `if not deals`, which only
catches an empty list.

The cost: the float's books were short by exactly 360.19, the attempt it
belonged to reported a 36% recovery against every other stage's 95%, and
`mean blown hedged` -- the number this whole system is judged by -- moved
from -19.49 to -80.21 on one unmeasured trade.
"""

from __future__ import annotations

from prop_hedge.mt5.session import Mt5Session


class Deal:
    """One MT5 history deal, as much of it as the readers touch.

    Commission, swap and fee are NEGATIVE when they take money, which is how
    the broker books them -- `closed_cost` negates the sum so a cost comes
    back positive, which is the sign the friction estimator divides by K.
    """

    def __init__(self, entry: int, profit: float = 0.0,
                 commission: float = 0.0, swap: float = 0.0, fee: float = 0.0):
        self.entry = entry
        self.profit = profit
        self.commission = commission
        self.swap = swap
        self.fee = fee


ENTRY_IN, ENTRY_OUT = 0, 1


class FakeMt5:
    """The package's own surface, for the two calls these readers make."""

    def __init__(self, filings):
        # One list per successive call, so a test can say "the closing deal
        # arrives on the third read" -- which is what actually happens.
        self.filings = list(filings)
        self.calls = 0

    def history_deals_get(self, **kw):
        self.calls += 1
        index = min(self.calls - 1, len(self.filings) - 1)
        return self.filings[index]


def session(filings, wait=0.0) -> Mt5Session:
    s = Mt5Session(terminal_path="x", label="t")
    s._mt5 = FakeMt5(filings)
    s.deal_wait_seconds = wait
    return s


def test_a_settled_round_turn_is_measured():
    s = session([[Deal(ENTRY_IN, commission=-1.19),
                  Deal(ENTRY_OUT, profit=360.19, commission=-1.19)]])
    assert s.closed_pnl(1) == 360.19
    assert s.closed_cost(1) == 2.38            # a cost comes back positive


def test_only_the_entry_deal_is_not_an_answer():
    """The 19 Oct bug, exactly.

    Profit zero and half the commission, which read as a hedge that broke
    even and cost 2.38. It made 360.19.
    """
    s = session([[Deal(ENTRY_IN, commission=-1.19)]], wait=0.0)
    assert s.closed_pnl(1) is None, "None lets the caller fall back; 0.0 is a lie"
    assert s.closed_cost(1) == 0.0, "half a round turn is worse than none of it"


def test_no_deals_at_all_is_not_an_answer_either():
    s = session([[]], wait=0.0)
    assert s.closed_pnl(1) is None
    assert s.closed_cost(1) == 0.0


def test_it_waits_a_moment_for_the_closing_deal():
    """Because it normally arrives in milliseconds, and this runs once."""
    late = [[Deal(ENTRY_IN, commission=-1.19)],
            [Deal(ENTRY_IN, commission=-1.19)],
            [Deal(ENTRY_IN, commission=-1.19),
             Deal(ENTRY_OUT, profit=360.19, commission=-1.19)]]
    s = session(late, wait=2.0)
    assert s.closed_pnl(1) == 360.19
    assert s._mt5.calls >= 3


def test_a_reversal_settles_the_position_too():
    """DEAL_ENTRY_INOUT and OUT_BY close a position as surely as OUT."""
    for entry in (2, 3):
        s = session([[Deal(ENTRY_IN), Deal(entry, profit=12.5)]])
        assert s.closed_pnl(1) == 12.5


def test_a_broker_that_books_commission_as_a_fee_is_still_counted():
    """Exness puts it in `fee` rather than `commission`."""
    s = session([[Deal(ENTRY_IN, fee=-1.19),
                  Deal(ENTRY_OUT, profit=100.0, fee=-1.19, swap=-0.40)]])
    assert s.closed_cost(1) == 2.78            # 1.19 + 1.19 + 0.40 of swap
    assert s.closed_pnl(1) == 100.0, "profit must not double-count the cost"


def test_a_terminal_that_raises_says_nothing_rather_than_zero():
    class Angry:
        def history_deals_get(self, **kw):
            raise RuntimeError("IPC recv failed")

    s = Mt5Session(terminal_path="x", label="t")
    s._mt5 = Angry()
    assert s.closed_pnl(1) is None
    assert s.closed_cost(1) == 0.0
