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

_root = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(_root))          # checks/, ops/

sys.path.insert(0, str(_root / "src"))  # the packages

import pytest

from prop_hedge.bus.base import LocalBus
from prop_hedge.core.events import Event, Kind, OrderType, Side
from prop_hedge.core.mandate import Mandate
from prop_hedge.mt5.fakes import FakeSession
from prop_hedge.mt5.session import OrderResult, ReadOnly
from prop_hedge.roles.hedge import HedgeRole, PairGuard
from prop_hedge.roles.prop import PropRole
from prop_hedge.core.store import Store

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
                               max_hedge_lots=6.0,
                               # See the fixture note in test_hedge_role: the
                               # buffer has its own tests and would otherwise
                               # be restated in every bracket assertion here.
                               mirror_bracket_buffer_pct=0.0,
                               version=1, issued_at=NOW())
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


class TestARestingMirrorIsMaintained:
    """The reported bug, end to end: a pending copies to the hedge and then
    every change to it was dropped on the floor.

    Three distinct faults sat on top of each other, and the order matters --
    fixing any one alone would have changed nothing visible:

    1. `prop._modify_events` never looked at resting orders, so no event.
    2. `session.modify` only knew TRADE_ACTION_SLTP, which cannot address an
       order, so the event would have failed anyway.
    3. the failure was logged as a warning and never retried.
    """

    def _resting(self, rig, price=2600.0, sl=2596.0, tp=2610.0):
        rig.tick()                                    # adopt
        t = rig.prop_term.inject_pending(
            side=Side.BUY, order_type=OrderType.LIMIT, volume=1.0,
            price_open=price, sl=sl, tp=tp)
        rig.tick()
        assert len(rig.hedge_term.pending_orders()) == 1
        return t

    def test_a_moved_stop_reaches_the_resting_mirror(self, rig):
        t = self._resting(rig)
        rig.prop_term.modify(t, sl=2598.0, tp=2610.0)
        rig.tick()
        mirror = rig.hedge_term.pending_orders()[0]
        # Brackets swap: the prop's TP is the hedge's SL.
        assert (mirror.sl, mirror.tp) == (2610.0, 2598.0)
        assert rig.store.get_pair(t).prop_sl == 2598.0

    def test_a_dragged_entry_moves_the_mirror_with_it(self, rig):
        """Both legs must stay reachable by the same move. The mirror of a BUY
        LIMIT is a SELL STOP at the same price, so if the prop order is dragged
        down and ours is not, price can fall through OUR level and stop above
        THEIRS -- a naked short on the personal account."""
        t = self._resting(rig)
        rig.prop_term.modify(t, sl=2586.0, tp=2600.0, price=2590.0)
        rig.tick()
        mirror = rig.hedge_term.pending_orders()[0]
        assert mirror.price_open == 2590.0
        assert (mirror.sl, mirror.tp) == (2600.0, 2586.0)
        pair = rig.store.get_pair(t)
        assert pair.prop_entry == 2590.0
        assert pair.basis_points == 0.0

    def test_both_legs_then_trigger_together_at_the_new_price(self, rig):
        t = self._resting(rig)
        rig.prop_term.modify(t, sl=2586.0, tp=2600.0, price=2590.0)
        rig.tick()
        rig.prop_term.set_price(2589.0)
        rig.hedge_term.set_price(2589.0)
        rig.tick()
        assert len(rig.prop_term.positions()) == 1
        assert len(rig.hedge_term.positions()) == 1    # one position, not one leg
        assert rig.hedge_term.pending_orders() == []

    def test_a_mirror_the_broker_refused_is_put_back_by_the_guard(self, rig):
        """**THE FIX THAT MATTERS MOST.** One send is not a mirror. The event
        path asks once; if that ask fails -- a requote, a busy terminal, a
        momentarily invalid stop -- the hedge was left exiting where the prop
        trade no longer does, permanently and silently, because the only thing
        that knew was one warning in a log.

        The refusal is still announced at the severity it deserves, and the
        guard puts the mirror back without being asked -- here inside the same
        sweep, because the first reconciliation attempt is not held back.
        """
        t = self._resting(rig)
        rig.hedge_term.fail_next = OrderResult(ok=False, retcode=10004,
                                               comment="Requote")
        rig.prop_term.modify(t, sl=2598.0, tp=2610.0)
        rig.tick()

        assert any(a.severity == "critical" and "EXIT PARITY" in a.detail
                   for a in rig.actions)
        mirror = rig.hedge_term.pending_orders()[0]
        assert (mirror.sl, mirror.tp) == (2610.0, 2598.0)
        assert any("reconciliation" in a.detail for a in rig.actions)

    def test_a_mirror_the_broker_will_not_fix_backs_off(self, rig):
        """A condition, not an event. The guard sweeps twenty times a second,
        so a disagreement the broker keeps refusing must not become twenty
        rejected orders a second -- that is the 18 Oct outage, which was a
        close the venue would not take, retried at the poll rate until the
        window stopped responding."""
        t = self._resting(rig)
        clock = [1000.0]
        rig.guard.clock = lambda: clock[0]
        rig.hedge_term.fail_every = OrderResult(ok=False, retcode=10016,
                                                comment="Invalid stops")
        rig.prop_term.modify(t, sl=2598.0, tp=2610.0)
        rig.tick()
        tried = len([c for c in rig.hedge_term.sent if c[0] == "modify"])

        for _ in range(10):                          # the clock has not moved
            rig.tick()
        assert len([c for c in rig.hedge_term.sent if c[0] == "modify"]) == tried
        # The prop SL is the hedge TP: the leg still carries the bracket it
        # was born with, which is the whole complaint.
        assert rig.hedge_term.pending_orders()[0].tp == 2596.0
        assert any(a.severity == "critical" and "will not fix it" in a.detail
                   for a in rig.actions)

        clock[0] += 300.0                            # ...and it comes back to it
        rig.hedge_term.fail_every = None
        rig.tick()
        assert len([c for c in rig.hedge_term.sent if c[0] == "modify"]) > tried
        assert rig.hedge_term.pending_orders()[0].tp == 2598.0

    def test_a_mirror_that_agrees_is_left_alone(self, rig):
        """The guard runs twenty times a second. A check that cannot tell a
        rounded price from a wrong one is the 18 Oct hammering again."""
        t = self._resting(rig)
        rig.prop_term.modify(t, sl=2598.0, tp=2610.0)
        rig.tick()
        before = len([c for c in rig.hedge_term.sent if c[0] == "modify"])
        for _ in range(5):
            rig.tick()
        assert len([c for c in rig.hedge_term.sent if c[0] == "modify"]) == before
        assert rig.store.get_pair(t)                 # and nothing was closed

    def test_a_stop_moved_back_to_a_price_it_already_held_is_not_dropped(self, rig):
        """Break-even, out again, back to break-even. The third key used to be
        byte-identical to the first, so `enqueue` called it a replay."""
        rig.tick()
        t = rig.prop_term.inject_position(side=Side.BUY, volume=1.0,
                                          price_open=2650.0, sl=2646.85,
                                          tp=2657.56)
        rig.tick()
        for sl in (2650.00, 2648.00, 2650.00):
            rig.prop_term.modify(t, sl=sl, tp=2657.56)
            rig.tick()
        assert rig.hedge_term.positions()[0].tp == 2650.00


class TestATriggeredMirrorIsAPosition:
    """`pair.state` said `pending` from the moment a mirrored order was placed
    and nothing ever moved it on. So for the whole life of every
    pending-entry pair the record claimed a resting order while the broker
    held a filled position -- and the close path read that record to choose
    between cancelling an order and closing a position.
    """

    def _both_filled(self, rig):
        rig.tick()
        t = rig.prop_term.inject_pending(
            side=Side.BUY, order_type=OrderType.LIMIT, volume=1.0,
            price_open=2600.0, sl=2596.0, tp=2610.0)
        rig.tick()
        rig.prop_term.set_price(2599.0)
        rig.hedge_term.set_price(2599.0)
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1
        return t

    def test_the_pair_is_promoted_when_the_mirror_triggers(self, rig):
        t = self._both_filled(rig)
        assert rig.store.get_pair(t).state == "open"

    def test_the_prop_closing_closes_the_hedge_rather_than_cancelling_it(self, rig):
        """The bug: `cancel` on a filled position answers "order already gone,
        ok", the pair was marked settled, HEDGE_CLOSED went out at 0.00 -- and
        a live gold position stayed on the personal account with its prop
        counterpart gone. Naked, booked as closed, and invisible to the guard,
        which stops looking at a closed pair."""
        t = self._both_filled(rig)
        rig.prop_term.drop(t)
        rig.tick()
        assert rig.hedge_term.positions() == []       # the pairing invariant
        assert rig.store.get_pair(t).state == "closed"

    def test_a_cancelled_prop_order_closes_a_mirror_that_already_filled(self, rig):
        """The legs rest at the same number at DIFFERENT brokers, so one
        filling without the other is a spread apart, not a freak event. The
        prop order is then withdrawn and we are holding a position with
        nothing against it."""
        rig.tick()
        t = rig.prop_term.inject_pending(
            side=Side.BUY, order_type=OrderType.LIMIT, volume=1.0,
            price_open=2600.0, sl=2596.0, tp=2610.0)
        rig.tick()
        rig.hedge_term.set_price(2599.0)              # ours fills, theirs does not
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1
        rig.prop_term.drop(t)                         # and the prop order is pulled
        rig.tick()
        assert rig.hedge_term.positions() == []
        assert rig.store.get_pair(t).state == "closed"


class TestTheHostIsToldWhenAMirrorIsCancelled:
    """An `Action` with no `event` never leaves this process.

    Cancelling the mirror was the whole job, and the only record of it was a
    line in the agent's own log -- so on the control host the pair kept its
    hedge ticket and its live state indefinitely. Two cancelled orders from 26
    October 2026 were still drawn as open positions in Live pairs a day later,
    still counted against `max_lots`, and still read as covered by the naked
    check.
    """

    def _cancelled(self, rig):
        rig.tick()                                    # adopt
        t = rig.prop_term.inject_pending(
            side=Side.BUY, order_type=OrderType.LIMIT, volume=1.0,
            price_open=2600.0, sl=2596.0, tp=2610.0)
        rig.tick()
        assert len(rig.hedge_term.pending_orders()) == 1
        rig.prop_term.drop(t)                         # the trader cancels it
        rig.tick()
        return t

    def test_the_mirror_is_cancelled_at_the_broker(self, rig):
        t = self._cancelled(rig)
        assert rig.hedge_term.pending_orders() == []
        assert rig.store.get_pair(t).state == "closed"

    def test_and_the_host_is_told(self, rig):
        t = self._cancelled(rig)
        events = [a.event for a in rig.actions if a.event is not None]
        closed = [e for e in events
                  if e.kind is Kind.HEDGE_CLOSED and e.prop_ticket == t]
        assert closed, "nothing reportable left the agent, so the control "                        "host's pair stays open for ever"
        ev = closed[-1]
        assert ev.profit == 0.0                       # it never traded
        # NOT 'none'. `pnl_source: none` raises `hedge_unmeasured`, which is
        # for a real position whose P&L was lost; firing it for an order that
        # never traded teaches the operator to ignore it.
        assert (ev.extra or {}).get("pnl_source") == "cancelled"


class TestAHedgeTheBrokerWouldNotTakeIsRetried:
    """**AUDIT FINDING F2.** `OrderResult.retryable` existed from the first
    commit, fully documented, and was called by nothing. A failed send wrote
    `refused`, which is not in LIVE_STATES, so `PairGuard` iterated
    `live_pairs()` and never saw the pair again -- one requote and the prop
    position ran uncovered for the rest of its life, with a single critical
    line in a log as the only trace.
    """

    def _market(self, rig):
        rig.tick()                                    # adopt
        t = rig.prop_term.inject_position(
            side=Side.BUY, volume=1.0, price_open=2650.0,
            sl=2646.85, tp=2657.56)
        rig.tick()                                    # see it, try to hedge it
        return t

    def test_a_requote_leaves_the_pair_live_not_refused(self, rig):
        """`fail_every`, so it never lands and the intermediate state is
        observable. `refused` here is what left the prop trade uncovered for
        good."""
        rig.hedge_term.fail_every = OrderResult(ok=False, retcode=10004,
                                                comment="Requote")
        t = self._market(rig)
        pair = rig.store.get_pair(t)
        assert pair.state == "unhedged", (
            "a transient no must stay in a state the guard revisits")
        assert pair.hedge_ticket is None
        assert any(a.severity == "critical" and "UNHEDGED" in a.detail
                   for a in rig.actions), "nobody was told"

    def test_the_first_retry_is_not_held_back(self, rig):
        """One requote does not even cost a sweep: the back-off starts only
        once an attempt has failed, so the guard heals this inside the same
        tick the fill arrived in."""
        rig.hedge_term.fail_next = OrderResult(ok=False, retcode=10004,
                                               comment="Requote")
        t = self._market(rig)
        assert len(rig.hedge_term.positions()) == 1
        assert rig.store.get_pair(t).state == "open"

    def test_and_the_guard_places_it_once_the_broker_relents(self, rig):
        rig.hedge_term.fail_every = OrderResult(ok=False, retcode=10004,
                                                comment="Requote")
        t = self._market(rig)
        assert rig.hedge_term.positions() == []       # nothing went out
        rig.hedge_term.fail_every = None              # the requote clears
        rig.guard.clock = lambda: 1e9                 # past the back-off
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1, (
            "the prop trade is still uncovered")
        pair = rig.store.get_pair(t)
        assert pair.state == "open"
        assert pair.hedge_ticket is not None

    def test_a_permanent_refusal_is_not_retried(self, rig):
        """`refused` is a decision and `unhedged` is an unfinished job. An
        invalid volume does not become valid by asking again, and a pair that
        retried it for ever would hide the one that can be fixed."""
        rig.hedge_term.fail_next = OrderResult(ok=False, retcode=10014,
                                               comment="Invalid volume")
        t = self._market(rig)
        assert rig.store.get_pair(t).state == "refused"
        rig.guard.clock = lambda: 1e9
        rig.tick()
        assert rig.hedge_term.positions() == []

    def test_the_retry_backs_off(self, rig):
        """Twenty order requests a second is what the 18 Oct hammering was.
        An Exness news window is twenty-five minutes end to end."""
        now = [1000.0]
        rig.guard.clock = lambda: now[0]
        rig.hedge_term.fail_every = OrderResult(ok=False, retcode=10004,
                                                comment="Requote")
        t = self._market(rig)
        assert rig.store.get_pair(t).state == "unhedged"
        sent = len(rig.hedge_term.sent)
        for _ in range(20):                           # a second of sweeps
            now[0] += 0.05
            rig.tick()
        assert len(rig.hedge_term.sent) - sent <= 3, (
            "the guard is hammering a broker that already said no")

    def test_a_prop_leg_that_goes_away_is_not_chased(self, rig):
        """Branch 3 runs first on purpose: a hedge for a trade that no longer
        exists is a naked position, which is the thing this all exists to
        prevent."""
        rig.hedge_term.fail_next = OrderResult(ok=False, retcode=10004,
                                               comment="Requote")
        t = self._market(rig)
        rig.prop_term.drop(t)
        rig.guard.clock = lambda: 1e9
        rig.tick()
        assert rig.hedge_term.positions() == []
        assert rig.store.get_pair(t).state == "closed"


class TestTheBrokerIsAskedWhatTheHedgeWouldCost:
    """Exness caps new XAU/XAG at 1:200 around high-impact news, and does it
    by raising the MARGIN REQUIREMENT server-side -- `account_info().leverage`
    reports 2000 throughout. One lot of gold at 4,057 costs 202.85 at 1:2000
    and 2,028.50 at 1:200, against about 1,160 of free margin on this float.

    **AND IT IS ASKED WITH `order_check`, NOT `order_calc_margin`.**
    `order_calc_margin` is a LOCAL formula: the terminal reads the symbol spec
    and the account leverage and divides for itself. On this broker
    `margin_initial` is 0.0, so it reduces to notional / account_leverage and
    returns the account tier for ever -- measured 28 Oct 2026, a flat 1:2000
    at every size from 0.01 to 5 lots, one minute before an FOMC release. It
    cannot report a restriction at all.

    `order_check` validates the request the agent would actually send and
    returns the broker's verdict with the figure. See `Session.margin_quote`.
    """

    def _thin(self, rig, restriction):
        # Thin enough that a 10x margin rule makes the order UNFILLABLE,
        # not merely uncomfortable: the send is withheld only when the
        # broker could not fill it anyway. See `_margin_short`.
        rig.hedge_term._balance = 60.0
        rig.hedge_term.restriction = restriction
        rig.tick()                                    # adopt
        t = rig.prop_term.inject_position(
            side=Side.BUY, volume=1.0, price_open=2650.0,
            sl=2646.85, tp=2657.56)
        rig.tick()
        return t

    def test_an_affordable_hedge_goes_out(self, rig):
        t = self._thin(rig, 1.0)
        assert len(rig.hedge_term.positions()) == 1
        assert rig.store.get_pair(t).state == "open"

    def test_a_news_window_stops_it_before_the_send(self, rig):
        """Asked BEFORE sending, because the answer is already knowable: this
        order cannot be filled, so sending it buys a guaranteed rejection and
        a guaranteed critical. The pair is retried either way."""
        t = self._thin(rig, 10.0)                     # 1:2000 -> 1:200
        assert rig.hedge_term.positions() == [], (
            "the order went to a broker that was always going to refuse it")
        pair = rig.store.get_pair(t)
        assert pair.state == "unhedged"               # live, so it is retried
        assert "margin" in (pair.note or "").lower()

    def test_and_it_lands_once_the_window_passes(self, rig):
        t = self._thin(rig, 10.0)
        assert rig.store.get_pair(t).state == "unhedged"
        rig.hedge_term.restriction = 1.0              # the release is 5 min old
        rig.guard.clock = lambda: 1e9
        rig.tick()
        assert len(rig.hedge_term.positions()) == 1
        assert rig.store.get_pair(t).state == "open"

    def test_a_question_that_cannot_be_asked_is_not_a_no(self, rig):
        """An unknown symbol, a missing tick, a terminal that went away. The
        check refusing to hedge on its own failure would be the check causing
        the harm it exists to prevent."""
        rig.hedge_term.margin_unavailable = True
        t = self._thin(rig, 1.0)
        assert len(rig.hedge_term.positions()) == 1
        assert rig.store.get_pair(t).state == "open"

    def test_the_quote_says_where_its_answer_came_from(self, rig):
        """"The server said so" and "we worked it out" are different claims,
        and the dashboard draws them differently -- a locally-computed margin
        is an amber there, because it is the number that was wrong for a
        fortnight."""
        q = rig.hedge_term.margin_quote("XAUUSDr", Side.SELL, 1.0)
        assert q.source == "server"
        assert q.accepted is True
        assert q.margin and q.margin > 0

    def test_a_priced_order_can_still_be_refused(self, rig):
        """**THE CASE `order_calc_margin` COULD NEVER REPORT.** It has no
        verdict to give: it returns a number whether or not the broker would
        take the order. A refusal found at send time is a prop position left
        uncovered while we find out."""
        rig.hedge_term.margin_refuses = True
        q = rig.hedge_term.margin_quote("XAUUSDr", Side.SELL, 1.0)
        assert q.margin and q.margin > 0, "it was priced perfectly"
        assert q.accepted is False
        assert q.retcode == 10019
        assert "No money" in q.comment

    def test_a_question_that_cannot_be_asked_has_no_verdict(self, rig):
        rig.hedge_term.margin_unavailable = True
        q = rig.hedge_term.margin_quote("XAUUSDr", Side.SELL, 1.0)
        assert q.margin is None
        assert q.accepted is None, (
            "unknown must never be reported as the broker saying yes or no")

    def test_the_account_reports_its_leverage_and_margin_level(self, rig):
        rig.hedge_term._balance = 1400.0
        rig.hedge_term.margin_used = 200.0
        acct = rig.hedge_term.account()
        assert acct.leverage == 2000
        assert acct.margin_free == 1200.0
        # Equity over margin: the number the broker liquidates on.
        assert round(acct.margin_level) == 700
