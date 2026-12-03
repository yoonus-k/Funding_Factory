"""The prop role: a read-only differ. These tests are mostly about what it
must NOT emit."""

import sys
from pathlib import Path

_root = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(_root))          # checks/, ops/

sys.path.insert(0, str(_root / "src"))  # the packages

import pytest
from dataclasses import replace

from prop_hedge.core.events import Kind, OrderType, Side
from prop_hedge.mt5.fakes import FakeSession
from prop_hedge.mt5.session import ReadOnly
from prop_hedge.roles.prop import PropRole


@pytest.fixture
def term():
    return FakeSession(price=2650.0, balance=100_000.0)


@pytest.fixture
def role(term):
    return PropRole(session=ReadOnly(term), lineage_id="L1",
                    starting_balance=100_000.0, max_loss_pct=0.10)


def kinds(events):
    return [e.kind for e in events]


class TestAdoption:
    def test_first_poll_adopts_without_announcing_fills(self, role, term):
        """Otherwise a restart mid-trade opens a second mirror for every
        position that already has one."""
        term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0,
                             sl=2646.85, tp=2657.56)
        evs = role.poll()
        # Named one at a time, because the point is which events can CREATE a
        # hedge. A restated bracket cannot -- see the class below.
        assert Kind.PROP_ORDER_FILLED not in kinds(evs)
        assert Kind.PROP_ORDER_PLACED not in kinds(evs)
        assert Kind.PROP_CLOSED not in kinds(evs)
        assert kinds(evs)[0] is Kind.PROP_SNAPSHOT
        assert evs[0].open_tickets != ()          # baseline really was seeded

    def test_re_adopting_after_a_reconnect_emits_nothing(self, role, term):
        term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        role.poll()
        term.go_offline()
        assert role.poll() == []                  # silence, not "all closed"
        term.come_back()
        role.adopt()
        assert kinds(role.poll()) == [Kind.PROP_SNAPSHOT]

    def test_offline_never_reports_everything_closed(self, role, term):
        """The bug this prevents: a link blip flattening every hedge."""
        term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        role.poll()
        term.go_offline()
        assert role.poll() == []


class TestEntryStyleIsObserved:
    def test_market_entry_arrives_as_a_market_fill(self, role, term):
        role.poll()
        term.inject_position(ticket=7001, side=Side.BUY, volume=1.0,
                             price_open=2650.0, sl=2646.85, tp=2657.56)
        ev = [e for e in role.poll() if e.kind is Kind.PROP_ORDER_FILLED][0]
        assert ev.order_type is OrderType.MARKET
        assert ev.side is Side.BUY
        assert (ev.price, ev.sl, ev.tp) == (2650.0, 2646.85, 2657.56)

    def test_pending_is_announced_before_it_fills(self, role, term):
        """This is what buys zero entry basis."""
        role.poll()
        term.inject_pending(ticket=7002, side=Side.BUY,
                            order_type=OrderType.LIMIT, volume=1.0,
                            price_open=2645.0, sl=2641.85, tp=2652.56)
        ev = [e for e in role.poll() if e.kind is Kind.PROP_ORDER_PLACED][0]
        assert ev.order_type is OrderType.LIMIT
        assert ev.price == 2645.0

    def test_a_pending_that_triggers_is_a_fill_not_a_cancellation(self, role, term):
        role.poll()
        t = term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                                volume=1.0, price_open=2645.0, sl=2641.85)
        role.poll()
        term.set_price(2644.0)                    # crosses the limit
        evs = role.poll()
        assert Kind.PROP_ORDER_FILLED in kinds(evs)
        assert Kind.PROP_ORDER_CANCELLED not in kinds(evs)
        assert [e for e in evs if e.kind is Kind.PROP_ORDER_FILLED][0].prop_ticket == t


class TestClosesAndChanges:
    def test_vanished_position_is_a_close(self, role, term):
        role.poll()
        t = term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        role.poll()
        term.drop(t)
        ev = [e for e in role.poll() if e.kind is Kind.PROP_CLOSED][0]
        assert ev.prop_ticket == t
        assert ev.volume_closed == 1.0

    def test_partial_close_reports_the_closed_portion(self, role, term):
        role.poll()
        t = term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        role.poll()
        term.close(t, lots=0.4)
        ev = [e for e in role.poll() if e.kind is Kind.PROP_CLOSED][0]
        assert ev.volume == 1.0
        assert ev.volume_closed == pytest.approx(0.4)

    def test_cancelled_pending_is_reported(self, role, term):
        role.poll()
        t = term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                                volume=1.0, price_open=2600.0)
        role.poll()
        term.drop(t)
        assert Kind.PROP_ORDER_CANCELLED in kinds(role.poll())

    def test_moved_brackets_are_reported_so_the_mirror_can_follow(self, role, term):
        role.poll()
        t = term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0,
                                 sl=2646.85, tp=2657.56)
        role.poll()
        term.modify(t, sl=2648.00, tp=2660.00)
        ev = [e for e in role.poll() if e.kind is Kind.PROP_MODIFIED][0]
        assert (ev.sl, ev.tp) == (2648.00, 2660.00)

    def test_unchanged_state_emits_only_a_heartbeat(self, role, term):
        role.poll()
        term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        role.poll()
        assert kinds(role.poll()) == [Kind.PROP_SNAPSHOT]


class TestBreach:
    def test_max_loss_breach_is_announced_once(self, role, term):
        """Named, not inferred -- 'everything closed at once' also describes a
        terminal restart."""
        role.poll()
        term._balance = 89_000.0                  # below the 90,000 floor
        evs = role.poll()
        assert Kind.PROP_ACCOUNT_DISABLED in kinds(evs)
        assert Kind.PROP_ACCOUNT_DISABLED not in kinds(role.poll())   # once only

    def test_no_breach_above_the_floor(self, role, term):
        role.poll()
        term._balance = 90_500.0
        assert Kind.PROP_ACCOUNT_DISABLED not in kinds(role.poll())


class TestHeartbeat:
    def test_snapshot_carries_the_authoritative_open_set(self, role, term):
        """PairGuard needs the full set, not a diff -- it is looking for the pair
        no event ever mentioned."""
        role.poll()
        a = term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        b = term.inject_position(side=Side.SELL, volume=1.0, price_open=2651.0)
        snap = [e for e in role.poll() if e.kind is Kind.PROP_SNAPSHOT][0]
        assert set(snap.open_tickets) == {a, b}
        assert snap.balance == 100_000.0


class TestAccountChangedUnderUs:
    """A diff is only meaningful between two pictures of the SAME account.

    On 14 Oct the prop terminal was relogged to a fresh account between
    attempts. The role diffed the old account's positions against the new
    account's and emitted eleven fills for prop tickets that had closed two
    days earlier; the hedge role obeyed and placed eleven real market orders on
    the personal account.
    """

    def test_a_relogin_emits_no_fabricated_closures(self, role, term):
        a = term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        role.poll()                               # baseline: account 9999 holds `a`
        term.relogin(777, balance=100_000.0)      # different account, no positions
        evs = role.poll()
        assert kinds(evs) == [Kind.PROP_SNAPSHOT]
        assert evs[0].open_tickets == ()
        # `a` is gone from the picture, but it did not CLOSE -- it belongs to an
        # account nobody is watching any more. PairGuard retires its hedge from
        # the snapshot; a PROP_CLOSED here would be a claim about a trade this
        # role can no longer see.
        assert Kind.PROP_CLOSED not in kinds(evs)

    def test_a_relogin_emits_no_fabricated_fills(self, role, term):
        """The direction that cost real money: a position on the new account
        reads as a brand-new prop trade to be hedged."""
        role.poll()
        term.relogin(777, balance=100_000.0)
        term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        evs = role.poll()
        assert kinds(evs) == [Kind.PROP_SNAPSHOT]
        assert Kind.PROP_ORDER_FILLED not in kinds(evs)
        # And the baseline really did move on, so the NEXT genuinely new trade
        # on this account is still reported.
        term.inject_position(side=Side.SELL, volume=1.0, price_open=2651.0)
        assert Kind.PROP_ORDER_FILLED in kinds(role.poll())

    def test_a_breach_on_the_old_account_does_not_carry_over(self, role, term):
        role.poll()
        term._balance = 89_000.0
        assert Kind.PROP_ACCOUNT_DISABLED in kinds(role.poll())
        term.relogin(777, balance=100_000.0)
        role.poll()
        term._balance = 89_000.0                  # the NEW account breaches too
        assert Kind.PROP_ACCOUNT_DISABLED in kinds(role.poll())


class TestTheBreachLineComesFromTheHost:
    """The percentage this role declares an account dead at is the SAME number
    K is sized from -- K = sunk / (MLL% - friction) -- so it is issued with the
    mandate rather than kept as a local copy that has to be held equal by hand.

    On 14 Oct they were not equal. The firm's evaluation limit is 9%, set below
    the broker's 10% because a 4% trade and a 5% trade use it up; `prop.yaml`
    said 10%. Attempt 14 failed at -9.162% and this role said nothing, because
    by its own copy of the rules the account was still alive.
    """

    def test_a_tighter_line_is_adopted_and_announced(self, role, term):
        role.poll()
        term._balance = 90_500.0              # dead at 9%, alive at 10%
        assert Kind.PROP_ACCOUNT_DISABLED not in kinds(role.poll())
        assert role.set_max_loss(0.09) is True
        assert Kind.PROP_ACCOUNT_DISABLED in kinds(role.poll())

    def test_adopting_the_same_line_changes_nothing(self, role):
        assert role.set_max_loss(0.10) is False

    def test_a_silent_host_leaves_the_local_setting_standing(self, role, term):
        """`max_loss_points` defaults to 0 on a mandate that does not carry it
        -- an older control host, or a fetch that has not landed yet. Taking
        that literally would declare every account dead immediately."""
        assert role.set_max_loss(0.0) is False
        assert role.max_loss_pct == 0.10
        role.poll()
        term._balance = 95_000.0
        assert Kind.PROP_ACCOUNT_DISABLED not in kinds(role.poll())

    def test_the_announcement_re_arms_so_a_tightened_line_is_not_lost(
            self, role, term):
        """The breach fires once per account. A line that tightens onto a
        balance already past it has to be able to say so -- otherwise the role
        adopts the correct rule and stays silent for ever."""
        role.poll()
        term._balance = 89_000.0
        assert Kind.PROP_ACCOUNT_DISABLED in kinds(role.poll())
        assert Kind.PROP_ACCOUNT_DISABLED not in kinds(role.poll())
        role.set_max_loss(0.05)
        assert Kind.PROP_ACCOUNT_DISABLED in kinds(role.poll())


class TestARestingOrderChanges:
    """**A PENDING ORDER IS NOT WRITTEN ONCE.** The diff asked positions what
    had moved and never asked the resting orders, so every edit to a prop
    pending after the moment it appeared was invisible -- which is how the
    mirror ended up holding brackets, and a price, that the prop order had
    abandoned.
    """

    def test_a_moved_stop_on_a_resting_order_is_reported(self, role, term):
        role.poll()
        t = term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                                volume=1.0, price_open=2600.0, sl=2596.0,
                                tp=2610.0)
        role.poll()
        term.modify(t, sl=2598.0, tp=2610.0)
        ev = [e for e in role.poll() if e.kind is Kind.PROP_MODIFIED][0]
        assert (ev.sl, ev.tp) == (2598.0, 2610.0)
        assert ev.prop_ticket == t

    def test_a_dragged_entry_price_is_reported(self, role, term):
        """The dangerous one. Two legs resting at different levels can be
        reached by the market one at a time, which is exactly one leg."""
        role.poll()
        t = term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                                volume=1.0, price_open=2600.0, sl=2596.0,
                                tp=2610.0)
        role.poll()
        term.modify(t, sl=2596.0, tp=2610.0, price=2590.0)
        ev = [e for e in role.poll() if e.kind is Kind.PROP_MODIFIED][0]
        assert ev.price == 2590.0

    def test_the_price_rides_on_every_modification_of_an_order(self, role, term):
        """Even when it is the stop that moved: the hedge side cannot re-send a
        pending modification without a price, and the broker rejects price 0."""
        role.poll()
        t = term.inject_pending(side=Side.SELL, order_type=OrderType.STOP,
                                volume=1.0, price_open=2600.0, sl=2604.0,
                                tp=2590.0)
        role.poll()
        term.modify(t, sl=2602.0, tp=2590.0)
        ev = [e for e in role.poll() if e.kind is Kind.PROP_MODIFIED][0]
        assert ev.price == 2600.0
        assert ev.order_type is OrderType.STOP

    def test_an_untouched_order_says_nothing(self, role, term):
        """The diff runs four times a second: a resting order that nobody has
        touched must not produce an event, or the mirror is re-sent for ever."""
        role.poll()
        term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                            volume=1.0, price_open=2600.0, sl=2596.0)
        role.poll()
        assert kinds(role.poll()) == [Kind.PROP_SNAPSHOT]

    def test_a_partial_fill_is_not_read_as_a_resize(self, role, term):
        """`volume_current` falling means part of the order became a position,
        and the position diff reports that. It is not a modification."""
        role.poll()
        t = term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                                volume=1.0, price_open=2600.0, sl=2596.0)
        role.poll()
        term._pendings[t] = replace(term._pendings[t], volume=0.4)
        assert Kind.PROP_MODIFIED not in kinds(role.poll())


class TestBracketsThatMovedWhileTheAgentWasDown:
    """**A DIFF HAS NOTHING TO DIFF AGAINST AFTER A RESTART.** A stop moved
    while the agent was not running was reported nowhere: the first snapshot
    adopted the new value as the baseline, so no modification was ever emitted,
    and the hedge went on holding the brackets it was placed with. The pair map
    outlives the process, so the hedge side could not spot it either -- its own
    record and the broker agreed with each other, and both were wrong.
    """

    def test_adoption_restates_what_is_already_there(self, role, term):
        term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0,
                             sl=2646.85, tp=2657.56)
        term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                            volume=1.0, price_open=2600.0, sl=2596.0)
        evs = [e for e in role.poll() if e.kind is Kind.PROP_MODIFIED]
        assert len(evs) == 2
        assert {(e.sl, e.tp) for e in evs} == {(2646.85, 2657.56), (2596.0, None)}
        # ...and the resting one carries its price, which is the other half of
        # what pairs the two legs.
        assert [e.price for e in evs if e.order_type is OrderType.LIMIT] == [2600.0]

    def test_it_is_said_once_per_process_not_once_per_reconnect(self, role, term):
        """A flapping link must not become an event per blip. Inside a running
        process the previous snapshot is still there, so the ordinary diff
        already covers whatever moved during the outage."""
        term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0,
                             sl=2646.85, tp=2657.56)
        assert Kind.PROP_MODIFIED in kinds(role.poll())
        for _ in range(3):
            term.go_offline(); role.poll()
            term.come_back(); role.adopt()
            assert Kind.PROP_MODIFIED not in kinds(role.poll())

    def test_an_empty_account_restates_nothing(self, role, term):
        assert kinds(role.poll()) == [Kind.PROP_SNAPSHOT]


class TestTheSettledResult:
    DEAL = {"profit": -1247.22, "commission": -4.79, "swap": 0.0,
            "close_price": 3857.51, "reason": "sl"}

    def test_the_close_goes_out_first_and_the_result_follows(self, role, term):
        role.poll()
        t = term.inject_position(side=Side.BUY, volume=0.78, price_open=2650.0)
        role.poll()
        term.drop(t)
        first = role.poll()                      # deals not filed yet
        assert Kind.PROP_CLOSED in kinds(first)
        assert Kind.PROP_SETTLED not in kinds(first)

        term.settled_deal = self.DEAL
        role._unsettled[t] = (*role._unsettled[t][:4], 0.0)
        ev = next(e for e in role.poll() if e.kind is Kind.PROP_SETTLED)
        assert (ev.prop_ticket, ev.profit, ev.reason) == (t, -1247.22, "sl")
        assert ev.exec_cost == pytest.approx(4.79)
        assert Kind.PROP_SETTLED not in kinds(role.poll())

    def test_a_failing_read_holds_nothing_up(self, role, term, monkeypatch):
        role.poll()
        t = term.inject_position(side=Side.BUY, volume=1.0, price_open=2650.0)
        role.poll()
        def boom(_t): raise RuntimeError("terminal busy")
        monkeypatch.setattr(term, "settled", boom)
        term.drop(t)
        assert Kind.PROP_CLOSED in kinds(role.poll())
        assert t in role._unsettled


class TestReadingTheDeals:
    def _session(self, deals):
        from types import SimpleNamespace as NS
        from prop_hedge.mt5.session import Mt5Session
        s = Mt5Session.__new__(Mt5Session)
        s._mt5 = NS(history_deals_get=lambda position: deals)
        return s

    def _deal(self, entry, volume, price, profit=0.0, commission=0.0, reason=0):
        from types import SimpleNamespace as NS
        return NS(entry=entry, volume=volume, price=price, profit=profit,
                  commission=commission, swap=0.0, fee=0.0, reason=reason,
                  time_msc=0)

    def test_a_partial_close_still_filing_is_not_a_result(self):
        d = [self._deal(0, 1.0, 100.0), self._deal(1, 0.4, 110.0, 4.0)]
        assert self._session(d).settled(1) is None

    def test_both_closing_deals_are_summed(self):
        d = [self._deal(0, 1.0, 100.0, commission=-1.0),
             self._deal(1, 0.4, 110.0, 4.0, -0.5),
             self._deal(1, 0.6, 120.0, 12.0, -0.5, reason=5)]
        got = self._session(d).settled(1)
        assert got["profit"] == 16.0 and got["commission"] == -2.0
        assert got["close_price"] == pytest.approx(116.0)
