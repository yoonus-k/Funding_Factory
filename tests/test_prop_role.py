"""The prop role: a read-only differ. These tests are mostly about what it
must NOT emit."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from prop_hedge.events import Kind, OrderType, Side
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
        assert kinds(evs) == [Kind.PROP_SNAPSHOT]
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
