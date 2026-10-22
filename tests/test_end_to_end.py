"""Both roles wired together over a bus, against two fake terminals.

This is the test that would have caught every integration mistake the unit tests
cannot see: an event the prop role emits in a shape the hedge role does not
handle, a pending that gets mirrored twice, a reconnect that looks like a burst of
fills. It runs the real loop body -- prop.poll -> bus -> hedge.handle ->
guard.sweep -- with nothing stubbed but the terminals themselves.
"""

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from prop_hedge.bus.base import LocalBus
from prop_hedge.events import Event, Kind, OrderType, Side
from prop_hedge.mandate import Mandate
from prop_hedge.mt5.fakes import FakeSession
from prop_hedge.mt5.session import ReadOnly
from prop_hedge.roles.hedge import HedgeRole, PairGuard
from prop_hedge.roles.prop import PropRole
from prop_hedge.store import Store

NOW = lambda: datetime.now(timezone.utc)          # noqa: E731


class Rig:
    """Both roles, two terminals, one bus. `tick()` is the supervisor's loop body."""

    def __init__(self, tmp_path, *, execute=True, confirm=False, ratio_k=60.0):
        self.prop_term = FakeSession(price=2650.0, balance=100_000.0, label="prop")
        self.hedge_term = FakeSession(price=2650.0, balance=3_000.0, label="hedge")
        self.bus = LocalBus()

        self.prop = PropRole(session=ReadOnly(self.prop_term), lineage_id="L1",
                             starting_balance=100_000.0, max_loss_pct=0.10)

        self.store = Store(tmp_path / "hedge.db")
        # `lots_per_prop_lot` is K scaled to the account, and it is the ONLY
        # way a hedge can be sized now: the stop-distance fallback assumed a
        # nominal risk per trade, and there is no nominal risk.
        self.mandate = Mandate(lineage_id="L1", stage="eval1",
                               k_per_percent=ratio_k,
                               lots_per_prop_lot=ratio_k * 100.0 / 100_000.0,
                               starting_balance=100_000.0, max_loss_points=9.0,
                               max_hedge_lots=6.0, version=1, issued_at=NOW())
        self.hedge = HedgeRole(session=self.hedge_term, store=self.store,
                               mandate=self.mandate, execute=execute,
                               require_confirm=confirm,
                               symbol_map={"XAUUSD": "XAUUSD"})
        self.guard = PairGuard(role=self.hedge)

        self.prop_tickets: set[int] | None = None
        self.prop_pendings: set[int] | None = None
        self.prop_seen = None
        self.actions: list = []

    def tick(self):
        for ev in self.prop.poll():
            self.bus.publish(ev)

        def handle(ev):
            if ev.kind is Kind.PROP_SNAPSHOT:
                self.prop_tickets = set(ev.open_tickets)
                self.prop_pendings = set(ev.pending_tickets)
                self.prop_seen = ev.at
                return
            self.actions += self.hedge.handle(ev)

        self.bus.poll(handle)
        self.actions += self.guard.sweep(prop_open_tickets=self.prop_tickets,
                                         prop_pending_tickets=self.prop_pendings,
                                         prop_seen_at=self.prop_seen)
        return self.actions

    def kinds(self):
        return [a.kind for a in self.actions]

    def close(self):
        self.store.close()


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.close()


class TestMarketEntryLifecycle:
    def test_open_then_close_leaves_nothing_behind(self, rig):
        rig.tick()                                    # adopt (emits no fills)

        t = rig.prop_term.inject_position(side=Side.BUY, volume=1.0,
                                          price_open=2650.0, sl=2646.85,
                                          tp=2657.56)
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1
        hedge_pos = rig.hedge_term.positions()[0]
        assert hedge_pos.side is Side.SELL
        assert (hedge_pos.sl, hedge_pos.tp) == (2657.56, 2646.85)

        rig.prop_term.drop(t)                         # prop hit TP, say
        rig.tick()
        assert rig.hedge_term.positions() == []       # the pairing invariant
        assert rig.store.get_pair(t).state == "closed"

    def test_brackets_can_be_moved_more_than_once(self, rig):
        """Trailing a stop, then trailing it again.

        Reported as an asymmetry that was not one: move the prop TP and the
        hedge SL follows, then move the prop SL and nothing happens. The cause
        was the dedupe key -- PROP_MODIFIED was keyed on kind+ticket alone, so
        every modification after the FIRST looked like a replay and was dropped
        before it ever left the prop host. Whichever bracket moved second was
        the one that appeared broken.

        That makes break-even moves and trailing stops silently stop mirroring
        for the life of the trade, and exit parity is lost without a single
        error anywhere.
        """
        rig.tick()
        t = rig.prop_term.inject_position(side=Side.SELL, volume=1.0,
                                          price_open=2650.0, sl=2653.15,
                                          tp=2642.44)
        rig.tick()
        hedge = rig.hedge_term.positions()[0]
        assert (hedge.sl, hedge.tp) == (2642.44, 2653.15)

        # 1. move the TP  -> the hedge SL must follow
        rig.prop_term.modify(t, sl=2653.15, tp=2640.00)
        rig.tick()
        hedge = rig.hedge_term.positions()[0]
        assert hedge.sl == 2640.00, "hedge SL did not follow the prop TP"
        assert hedge.tp == 2653.15

        # 2. now move the SL -> the hedge TP must follow. This is the one that
        #    silently did nothing.
        rig.prop_term.modify(t, sl=2650.00, tp=2640.00)     # to break-even
        rig.tick()
        hedge = rig.hedge_term.positions()[0]
        assert hedge.tp == 2650.00, "hedge TP did not follow the prop SL"
        assert hedge.sl == 2640.00

        # 3. and again, because "twice" was never the limit -- "more than once"
        #    was.
        rig.prop_term.modify(t, sl=2648.00, tp=2635.00)
        rig.tick()
        hedge = rig.hedge_term.positions()[0]
        assert (hedge.sl, hedge.tp) == (2635.00, 2648.00)

    def test_an_identical_modify_is_still_deduped(self, rig):
        """The dedupe must survive the fix: a REPLAYED modify -- same brackets,
        same ticket -- must not be sent to the broker twice."""
        rig.tick()
        t = rig.prop_term.inject_position(side=Side.SELL, volume=1.0,
                                          price_open=2650.0, sl=2653.15,
                                          tp=2642.44)
        rig.tick()
        rig.prop_term.modify(t, sl=2653.15, tp=2640.00)
        rig.tick()
        sent = len([c for c in rig.hedge_term.sent if c[0] == "modify"])

        ev = Event(kind=Kind.PROP_MODIFIED, source_role="prop", prop_ticket=t,
                   lineage_id="L1", symbol="XAUUSD", sl=2653.15, tp=2640.00)
        rig.bus.publish(ev)
        rig.bus.publish(ev)
        rig.tick()

        assert len([c for c in rig.hedge_term.sent if c[0] == "modify"]) == sent

    def test_nothing_happens_on_an_idle_tick(self, rig):
        rig.tick()
        rig.prop_term.inject_position(side=Side.BUY, volume=1.0,
                                      price_open=2650.0, sl=2646.85, tp=2657.56)
        rig.tick()
        before = list(rig.hedge_term.sent)
        for _ in range(5):
            rig.tick()
        assert rig.hedge_term.sent == before          # no churn, no re-sizing


class TestPendingEntryLifecycle:
    def test_mirrored_pending_fills_at_the_same_price(self, rig):
        """The property that buys zero entry basis."""
        rig.tick()
        rig.prop_term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                                     volume=1.0, price_open=2645.0,
                                     sl=2641.85, tp=2652.56)
        rig.tick()
        resting = rig.hedge_term.pending_orders()
        assert len(resting) == 1
        assert resting[0].price_open == 2645.0        # the SAME price
        assert resting[0].side is Side.SELL

        # Price crosses: both sides fill at their own resting price.
        rig.prop_term.set_price(2644.0)
        rig.hedge_term.set_price(2644.0)
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1
        assert rig.hedge_term.positions()[0].price_open == 2645.0

    def test_cancelled_prop_pending_removes_the_resting_hedge(self, rig):
        rig.tick()
        t = rig.prop_term.inject_pending(side=Side.BUY,
                                        order_type=OrderType.LIMIT, volume=1.0,
                                        price_open=2600.0, sl=2596.0, tp=2606.0)
        rig.tick()
        assert len(rig.hedge_term.pending_orders()) == 1

        rig.prop_term.drop(t)
        rig.tick()
        assert rig.hedge_term.pending_orders() == []   # not left armed
        assert "cancelled" in rig.kinds()

    def test_a_pending_is_mirrored_once_not_twice(self, rig):
        """It is announced as PLACED and later as FILLED; only one hedge."""
        rig.tick()
        rig.prop_term.inject_pending(side=Side.BUY, order_type=OrderType.LIMIT,
                                     volume=1.0, price_open=2645.0, sl=2641.85)
        rig.tick()
        rig.prop_term.set_price(2644.0)
        rig.tick()
        assert len([s for s in rig.hedge_term.sent
                    if s[0] in ("pending", "market")]) == 1


class TestBreachClosesEverything:
    def test_blown_prop_account_flattens_the_whole_lineage(self, rig):
        rig.tick()
        rig.prop_term.inject_position(side=Side.BUY, volume=1.0,
                                      price_open=2650.0, sl=2646.85, tp=2657.56)
        rig.prop_term.inject_position(side=Side.SELL, volume=1.0,
                                      price_open=2651.0, sl=2654.0, tp=2645.0)
        rig.tick()
        assert len(rig.hedge_term.positions()) == 2

        rig.prop_term._balance = 89_000.0             # under the max-loss floor
        rig.tick()
        assert rig.hedge_term.positions() == []


class TestReconnect:
    def test_a_reconnect_does_not_duplicate_live_hedges(self, rig):
        """The bug a naive differ would ship: everything open looks new."""
        rig.tick()
        rig.prop_term.inject_position(side=Side.BUY, volume=1.0,
                                      price_open=2650.0, sl=2646.85, tp=2657.56)
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1

        rig.prop_term.go_offline()
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1   # NOT flattened on a blip

        rig.prop_term.come_back()
        rig.prop.adopt()
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1   # NOT duplicated either

    def test_prop_closing_while_offline_is_caught_on_return(self, rig):
        """No event will ever describe this close. PairGuard is the only thing
        that notices."""
        rig.tick()
        t = rig.prop_term.inject_position(side=Side.BUY, volume=1.0,
                                          price_open=2650.0, sl=2646.85,
                                          tp=2657.56)
        rig.tick()

        rig.prop_term.go_offline()
        rig.prop_term.drop(t)                         # closed in the dark
        rig.tick()

        rig.prop_term.come_back()
        rig.prop.adopt()
        rig.tick()
        assert rig.hedge_term.positions() == []
        assert any("reconciliation" in a.detail for a in rig.actions)


class TestShadowMode:
    def test_phase_zero_computes_everything_and_places_nothing(self, tmp_path):
        r = Rig(tmp_path, execute=False)
        try:
            r.tick()
            r.prop_term.inject_position(side=Side.BUY, volume=1.0,
                                        price_open=2650.0, sl=2646.85,
                                        tp=2657.56)
            r.tick()
            assert r.hedge_term.sent == []            # nothing reached a broker
            pairs = r.store.conn.execute("SELECT * FROM pair").fetchall()
            assert len(pairs) == 1
            assert pairs[0]["lots"] > 0               # but sizing really ran
            assert pairs[0]["hedge_sl"] == 2657.56    # and brackets were computed
        finally:
            r.close()
