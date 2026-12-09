"""The pairing invariant, exercised against a fake terminal.

    A prop position and its hedge are ONE position. Never hold one leg.

Every test here is a way that invariant could be broken in production. This is
the file to run before touching `roles/hedge.py`.
"""

import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

_root = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(_root))          # checks/, ops/

sys.path.insert(0, str(_root / "src"))  # the packages

import pytest

from prop_hedge.core.events import Event, Kind, OrderType, Side
from prop_hedge.core.mandate import Mandate, MandateCache
from prop_hedge.mt5.fakes import FakeSession
from prop_hedge.mt5.session import (
    OrderResult, ReadOnly, ReadOnlyViolation,
)
from prop_hedge.roles.hedge import HedgeRole, PairGuard
from prop_hedge.core.store import Store

NOW = lambda: datetime.now(timezone.utc)          # noqa: E731


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "agent.db")
    yield s
    s.close()


@pytest.fixture
def mandate():
    # Phase 1 of the model: sunk 600, K 60 on a 100,000 account. hedge_ratio
    # is already inside k_per_percent, exactly as the server issues it.
    #
    # `lots_per_prop_lot` IS NOT OPTIONAL any more. It is K scaled to the
    # account -- 60 x 100 / 100,000 -- and it is the only way a hedge can be
    # sized: the stop-distance fallback assumed a nominal risk per trade, and
    # there is no nominal risk, so `size_hedge` refuses without the factor.
    # **BRACKET BUFFER ZERO IN THIS FIXTURE, DELIBERATELY.** Every test below
    # is about something else -- precision, drift, the dead man, confirmation
    # -- and they assert exact bracket numbers to say so. Leaving the live
    # 0.02% default on would make all of them restate the buffer's arithmetic
    # instead of the thing they are checking. The buffer has its own tests in
    # `TestTheMirrorsBracketsSitBeyondThePropsOwn`.
    return Mandate(lineage_id="L1", stage="eval1", k_per_percent=60.0,
                   lots_per_prop_lot=0.06, starting_balance=100_000.0,
                   max_loss_points=9.0, max_hedge_lots=6.0,
                   mirror_bracket_buffer_pct=0.0,
                   version=1, issued_at=NOW())


@pytest.fixture
def role(store, mandate):
    return HedgeRole(session=FakeSession(price=2650.0), store=store,
                     mandate=mandate, execute=True, require_confirm=False,
                     symbol_map={"XAUUSD": "XAUUSD"})


def prop_market_fill(ticket=5001, side=Side.BUY, price=2650.0,
                     sl=2646.85, tp=2657.56, volume=1.0) -> Event:
    return Event(kind=Kind.PROP_ORDER_FILLED, source_role="prop",
                 prop_ticket=ticket, lineage_id="L1", symbol="XAUUSD",
                 side=side, order_type=OrderType.MARKET, volume=volume,
                 price=price, sl=sl, tp=tp)


def prop_pending(ticket=5002, side=Side.BUY, price=2645.0,
                 sl=2641.85, tp=2652.56) -> Event:
    return Event(kind=Kind.PROP_ORDER_PLACED, source_role="prop",
                 prop_ticket=ticket, lineage_id="L1", symbol="XAUUSD",
                 side=side, order_type=OrderType.LIMIT, volume=1.0,
                 price=price, sl=sl, tp=tp)


# ====================================================================== #
# Opening
# ====================================================================== #

class TestOpening:
    def test_market_fill_opens_an_opposite_hedge(self, role, store):
        acts = role.handle(prop_market_fill())
        assert [a.kind for a in acts] == ["placed"]

        pair = store.get_pair(5001)
        assert pair.state == "open"
        assert pair.prop_side is Side.BUY
        assert pair.hedge_side is Side.SELL          # the whole point
        # LOT FOR LOT, against the prop trade's OWN size. One prop lot of
        # gold is 100 oz, so `lots_per_prop_lot` 0.06 gives 0.06.
        #
        # This assertion used to read 0.63, from the stop-distance fallback:
        # K x a NOMINAL 3.3333% risk, divided by the 315-point stop. That
        # nominal describes a prop trade of 10.58 lots, so a one-lot trade was
        # hedged more than ten times over -- and an over-hedged blow-up pays
        # out MORE than was sunk, which turns failing the challenge into a
        # profit. The fallback is gone; see `sizing.size_hedge`.
        assert pair.lots == pytest.approx(0.06, abs=0.001)

    def test_brackets_are_mirrored_inverted(self, role, store):
        role.handle(prop_market_fill(sl=2646.85, tp=2657.56))
        pair = store.get_pair(5001)
        assert pair.hedge_sl == 2657.56     # where the prop TAKES PROFIT
        assert pair.hedge_tp == 2646.85     # where the prop STOPS OUT

    def test_pending_is_mirrored_as_a_pending_at_the_same_price(self, role, store):
        """Plan 6.0/6.2: entry style is observed, and a pending costs zero basis."""
        role.handle(prop_pending(price=2645.0))
        kind, req = role.session.sent[-1]
        assert kind == "pending"
        assert req["price"] == 2645.0                # the SAME price
        assert req["side"] is Side.SELL
        assert store.get_pair(5002).state == "pending"

    def test_no_stop_is_still_hedged_lot_for_lot(self, role, store):
        """A stop is not needed to SIZE the mirror -- the price move cancels.

        It used to be refused here, which left the prop position completely
        unhedged: strictly worse than hedging it without a mirrored bracket.
        The refusal was really the stop-distance fallback failing, because
        that path divides by the stop; with the fallback gone, the only thing
        a missing stop costs is exit PARITY at the broker.
        """
        acts = role.handle(prop_market_fill(sl=None))
        assert [a.kind for a in acts] == ["placed", "refused"]
        assert store.get_pair(5001).lots == pytest.approx(0.06, abs=0.001)
        assert role.session.sent != []

    def test_a_prop_trade_with_no_stop_says_so_once(self, role, store):
        """**AND IT NEVER DID.** The comment above `stop_points` promises this
        -- "say so once per pair rather than silently" -- and nothing said it,
        on an account that opens at market and sets the stop ten seconds
        later.

        `mirrored_brackets(None, None)` is `(None, None)`, so for those
        seconds the hedge carries no TP and no SL: exit parity does not exist
        and the hedge cannot self-terminate at the broker if this process
        dies. Branch 4 of `PairGuard` justifies closing a hedge on a stale
        prop side with "mirrored brackets mean the hedge will still exit where
        the prop trade would have", and that sentence is simply false here.
        """
        acts = role.handle(prop_market_fill(sl=None))
        said = [a for a in acts if a.kind == "refused"]
        assert len(said) == 1, "once per pair, not once per poll"
        assert said[0].severity == "warning"
        assert "NO STOP" in said[0].detail
        assert "exit parity" in said[0].detail
        # The hedge still went on. A missing stop costs parity, not cover.
        assert any(a.kind == "placed" for a in acts)

    def test_a_prop_trade_with_a_stop_says_nothing(self, role, store):
        acts = role.handle(prop_market_fill())
        assert [a.kind for a in acts] == ["placed"]

    def test_unusable_mandate_refuses_rather_than_guessing_k(self, role, store):
        role.mandate.issued_at = NOW() - timedelta(seconds=10_000)
        acts = role.handle(prop_market_fill())
        assert acts[0].kind == "refused"
        assert "mandate" in acts[0].detail
        assert role.session.sent == []

    def test_a_stood_down_mandate_refuses_immediately(self, role, store):
        """**A MANDATE MUST NOT OUTLIVE THE LINEAGE IT WAS ISSUED FOR.**

        When the host answers "nothing is open" the agent stands down. Before
        that existed, an empty fetch did nothing at all and the cached mandate
        stayed usable until its 900-second TTL ran out -- long enough for the
        operator to reset the demo to 100,000 and start the next challenge,
        whose first trades were then hedged from the DEAD attempt's K. A fresh
        eval1 (K ~72) mirrored at a blown eval2's (~145) is a 2x over-hedge,
        and an over-hedged failure pays out more than was sunk.

        Note the mandate is nowhere near its TTL here. That is the point.
        """
        assert role.mandate.usable
        role.mandate.stood_down = "no active lineage"
        acts = role.handle(prop_market_fill())
        assert [a.kind for a in acts] == ["refused"]
        assert acts[0].severity == "critical"
        assert "no active lineage" in acts[0].detail
        assert role.session.sent == []

    def test_a_fill_for_another_lineage_is_refused(self, role, store):
        """Both roles follow the host on their own refresh clocks, so for up
        to one interval the prop side can be stamping fills for the NEW
        attempt while this side still holds the old one's K. Sizing from it is
        the same 2x over-hedge, silently."""
        ev = prop_market_fill()
        object.__setattr__(ev, "lineage_id", "L2")      # the mandate says L1
        acts = role.handle(ev)
        assert [a.kind for a in acts] == ["refused"]
        assert "lineage L2" in acts[0].detail and "L1" in acts[0].detail
        assert role.session.sent == []

    def test_an_unstamped_fill_is_not_a_mismatch(self, role, store):
        """Only when BOTH name a lineage. An event that names none is not
        evidence of disagreement, and refusing it would leave the prop
        position unhedged over a missing field."""
        ev = prop_market_fill()
        object.__setattr__(ev, "lineage_id", None)
        assert [a.kind for a in role.handle(ev)] == ["placed"]

    def test_a_stand_down_still_closes_what_is_already_open(self, role, store):
        """Refusing a NEW pair is right; abandoning a live one is not.

        The hedge leg of an open pair is the only thing standing between the
        prop position and an unhedged loss, so the guard closes it whatever
        the mandate says. "Stop hedging" must never mean "stop managing".
        """
        role.handle(prop_market_fill())
        assert store.get_pair(5001).state == "open"
        role.mandate.stood_down = "no active lineage"

        guard = PairGuard(role=role)
        # The prop leg is gone, and the guard is the only thing that knows.
        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())
        assert [a.kind for a in acts] == ["closed"], acts
        assert store.get_pair(5001).state == "closed"

    def test_shadow_mode_computes_everything_and_sends_nothing(self, store, mandate):
        r = HedgeRole(session=FakeSession(), store=store, mandate=mandate,
                      execute=False, require_confirm=False)
        r.handle(prop_market_fill())
        assert r.session.sent == []
        pair = store.get_pair(5001)
        assert pair.lots > 0                        # sizing really happened
        assert "shadow" in pair.note

    def test_replayed_fill_does_not_double_hedge(self, role):
        """The failure mode that costs money instantly."""
        role.handle(prop_market_fill())
        role.handle(prop_market_fill())
        assert len([s for s in role.session.sent if s[0] == "market"]) == 1

    def test_basis_over_threshold_warns_but_keeps_the_pair(self, role, store):
        """Closing the hedge alone would CREATE a one-legged position."""
        role.basis_alert_points = 5.0
        role.session.slippage_points = 60.0
        acts = role.handle(prop_market_fill())
        assert "placed" in [a.kind for a in acts]
        assert any("basis" in a.detail for a in acts)
        assert store.get_pair(5001).state == "open"   # still hedged


# ====================================================================== #
# The pairing invariant
# ====================================================================== #

class TestPairingInvariant:
    def test_prop_close_closes_the_hedge_when_asked_to(self, role, store):
        role.mandate.hedge_closes_with_prop = True
        role.handle(prop_market_fill())
        hedge_ticket = store.get_pair(5001).hedge_ticket

        acts = role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=5001,
                                 close_price=2657.56, volume=1.0,
                                 volume_closed=1.0))
        assert [a.kind for a in acts] == ["closed"]
        assert hedge_ticket not in {p.ticket for p in role.session.positions()}
        assert store.get_pair(5001).state == "closed"

    def test_by_default_the_mirror_is_left_on_its_brackets(self, role, store):
        """The operator's decision: a mirror whose prop leg has gone still has
        a stop at the broker, and price can still turn back to its target.

        It reports the hedge's price at that moment so the control host can
        tell what mirrored something from what ran on afterwards -- K's
        arithmetic only describes the first.
        """
        assert role.mandate.hedge_closes_with_prop is False
        role.handle(prop_market_fill())
        hedge_ticket = store.get_pair(5001).hedge_ticket

        acts = role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=5001,
                                 close_price=2657.56, volume=1.0,
                                 volume_closed=1.0))
        assert [a.kind for a in acts] == ["ran_on"]
        assert acts[0].severity == "info"
        assert acts[0].event.extra["mirror_price"] is not None
        # Still open, and still counted against the ceiling -- it is using
        # margin whether or not anything is being mirrored.
        assert hedge_ticket in {p.ticket for p in role.session.positions()}
        assert role.open_hedge_lots() > 0

    def test_partial_prop_close_reduces_the_hedge_proportionally(self, role, store):
        role.handle(prop_market_fill(volume=1.0))
        before = store.get_pair(5001).lots

        role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=5001,
                          volume=1.0, volume_closed=0.5))
        after = store.get_pair(5001).lots
        assert after == pytest.approx(before / 2, abs=0.02)
        assert store.get_pair(5001).state in ("open", "pending")

    def test_cancelled_prop_pending_cancels_the_resting_hedge(self, role, store):
        """A resting hedge for a trade that never happens is a naked position
        waiting to be triggered."""
        role.handle(prop_pending())
        role.handle(Event(kind=Kind.PROP_ORDER_CANCELLED, prop_ticket=5002))
        assert role.session.pending_orders() == []
        assert store.get_pair(5002).state == "closed"

    def test_blown_account_closes_every_hedge_in_the_lineage(self, role, store):
        role.handle(prop_market_fill(ticket=1))
        role.handle(prop_market_fill(ticket=2))
        assert len(role.session.positions()) == 2

        acts = role.handle(Event(kind=Kind.PROP_ACCOUNT_DISABLED,
                                 lineage_id="L1", reason="max loss breached"))
        assert len([a for a in acts if a.kind == "closed"]) == 2
        assert role.session.positions() == []

    def test_modified_prop_brackets_move_the_mirror(self, role, store):
        role.handle(prop_market_fill())
        role.handle(Event(kind=Kind.PROP_MODIFIED, prop_ticket=5001,
                          sl=2648.00, tp=2660.00))
        pair = store.get_pair(5001)
        assert (pair.hedge_sl, pair.hedge_tp) == (2660.00, 2648.00)


# ====================================================================== #
# PairGuard — the cases where no event ever arrives
# ====================================================================== #

class TestPairGuard:
    def test_closes_a_hedge_whose_prop_leg_vanished_silently(self, role, store):
        """The case the guard exists for: the prop trade is gone and nothing
        told us."""
        role.handle(prop_market_fill())
        guard = PairGuard(role=role)

        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())
        assert any(a.kind == "closed" for a in acts)
        assert role.session.positions() == []
        assert "no event" in store.get_pair(5001).note

    def test_leaves_a_healthy_pair_alone(self, role, store):
        role.handle(prop_market_fill())
        guard = PairGuard(role=role)
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
        assert [a for a in acts if a.kind in ("closed", "naked")] == []
        assert len(role.session.positions()) == 1

    def test_hedge_closing_first_escalates_because_we_cannot_close_the_prop(
            self, role, store):
        """Asymmetric by construction: plan 4.3 forbids touching the prop side.

        **AFTER THE GRACE, NOT ON FIRST SIGHT.** See the next test for why the
        delay is the point.
        """
        role.handle(prop_market_fill())
        hedge_ticket = store.get_pair(5001).hedge_ticket
        role.session.drop(hedge_ticket)              # its SL hit, or margin call

        clock = [1000.0]
        guard = PairGuard(role=role, clock=lambda: clock[0])
        guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
        clock[0] += guard.naked_grace_seconds + 1
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())

        naked = [a for a in acts if a.kind == "naked"]
        assert len(naked) == 1
        assert naked[0].severity == "critical"
        assert "UNHEDGED" in naked[0].detail

    def test_a_parity_exit_reports_the_settled_pnl(self, role, store,
                                                   monkeypatch):
        """Runs the guard: the first version read an attribute PairGuard does
        not have, and a source-reading test passed over it."""
        role.handle(prop_market_fill())
        role.session.drop(store.get_pair(5001).hedge_ticket)
        monkeypatch.setattr(type(role.session), "closed_pnl",
                            lambda self, t: 598.4, raising=False)
        acts = PairGuard(role=role).sweep(prop_open_tickets=set(),
                                          prop_seen_at=NOW())
        ev = next(a.event for a in acts if a.kind == "closed" and a.event)
        assert ev.kind == Kind.HEDGE_CLOSED
        assert ev.profit == 598.4
        assert ev.extra["pnl_source"] == "deal"

    def test_a_parity_exit_does_not_raise_the_naked_critical(self, role, store):
        """**THE FALSE POSITIVE THAT WAS FIRING ON EVERY NORMAL EXIT.**

        Exit parity closes both legs at the same price at the same moment, so
        whichever lands first there is a window of up to one snapshot interval
        in which the hedge is gone and the prop ticket is still in the newest
        snapshot we hold. That is indistinguishable, in that instant, from a
        genuine orphan -- and branch 2 had no grace period, so it raised
        `PROP TRADE IS UNHEDGED` as a critical on every pair that exited
        hedge-first.

        An alarm that cries wolf on an ordinary exit is worse than no alarm:
        it is the one that means "you are carrying naked directional risk
        right now", and it trains you to swipe it away.
        """
        role.handle(prop_market_fill())
        hedge_ticket = store.get_pair(5001).hedge_ticket
        role.session.drop(hedge_ticket)

        clock = [1000.0]
        guard = PairGuard(role=role, clock=lambda: clock[0])

        # Within the grace, the prop leg still showing: HELD, not escalated,
        # and the pair is left live so nothing is lost by waiting.
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
        assert [a for a in acts if a.kind == "naked"] == []
        assert store.get_pair(5001).state in ("open", "pending")

        # The prop leg lands a moment later -- which is what parity means.
        clock[0] += 1.0
        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())
        assert [a for a in acts if a.kind == "naked"] == []
        assert store.get_pair(5001).state == "closed"

    def test_deadman_closes_when_the_prop_side_stops_reporting(self, role, store):
        role.handle(prop_market_fill())
        guard = PairGuard(role=role, deadman_seconds=60.0)

        acts = guard.sweep(prop_open_tickets={5001},
                           prop_seen_at=NOW() - timedelta(seconds=120))
        assert any("dead-man" in a.detail for a in acts)
        assert role.session.positions() == []

    def test_deadman_is_generous_enough_not_to_fire_on_a_blip(self, role, store):
        role.handle(prop_market_fill())
        guard = PairGuard(role=role, deadman_seconds=1800.0)
        acts = guard.sweep(prop_open_tickets={5001},
                           prop_seen_at=NOW() - timedelta(seconds=300))
        assert not any("dead-man" in a.detail for a in acts)

    def test_a_shut_venue_is_a_third_answer(self, role, store):
        """`ok` and `retryable` were the only two, and neither fits."""
        from prop_hedge.mt5.session import OrderResult
        shut = OrderResult(ok=False, retcode=10018, comment="Market closed")
        assert shut.venue_shut and not shut.retryable
        # Some gateways pass the text through without the retcode.
        assert OrderResult(ok=False, retcode=10006,
                           comment="Market is closed").venue_shut
        # A real rejection stays a real rejection.
        assert not OrderResult(ok=False, retcode=10014,
                               comment="Invalid volume").venue_shut
        # 10027 is the terminal's Algo Trading button, not "too many requests".
        # Resending cannot fix it; waiting for someone to switch it on can.
        off = OrderResult(ok=False, retcode=10027, comment="AutoTrading off")
        assert off.venue_shut and not off.retryable
        assert OrderResult(ok=False, retcode=10024, comment="busy").retryable

    def test_one_pair_that_raises_does_not_abandon_the_others(self, role, store):
        """The guard going quiet is the failure it exists to prevent.

        `session.close()` reads a tick before it sends, and a terminal can
        raise on either. That exception came straight out of `sweep`, so every
        pair after the broken one went unchecked -- for as long as the cause
        lasted.
        """
        role.handle(prop_market_fill())
        role.handle(prop_market_fill(ticket=5002))
        t = [1000.0]
        guard = PairGuard(role=role, clock=lambda: t[0])

        boom, real = [2], role.session.close

        def flaky(ticket, *, lots=None):
            if boom[0]:
                boom[0] -= 1
                raise RuntimeError("terminal went away mid-close")
            return real(ticket, lots=lots)

        role.session.close = flaky
        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())

        # Both were attempted, and both were reported -- not one, then silence.
        assert len([a for a in acts if a.kind == "orphan"]) == 2
        assert store.get_pair(5001).state == "closing"
        assert store.get_pair(5002).state == "closing"

        t[0] += 5.0
        guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())
        assert role.session.positions() == []

    def test_unknown_broker_position_is_reported_never_closed(self, role, store):
        """It might be someone else's trade. Reporting is correct; closing is not."""
        role.session.inject_position(side=Side.BUY, volume=0.5, price_open=2650.0)
        guard = PairGuard(role=role)
        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())

        orphans = [a for a in acts if a.kind == "orphan"]
        assert len(orphans) == 1
        assert "not closing it automatically" in orphans[0].detail
        assert len(role.session.positions()) == 1

    def test_an_unmapped_symbol_is_reported_as_configuration(self, store, mandate):
        """A second prop broker suffixed gold as XAUUSDm. The control host's map
        still said XAUUSD only, and `apply_to` replaces the local map wholesale,
        so the lookup fell through to the prop's own name and the hedge broker
        answered "unknown symbol 'XAUUSDm'" -- a broker error standing in for a
        missing line of policy, while the connect-time log still showed the
        local map resolving perfectly."""
        role = HedgeRole(session=FakeSession(price=2650.0), store=store,
                         mandate=mandate, execute=True, require_confirm=False,
                         symbol_map={"XAUUSD": "XAUUSD"})
        unmapped = Event(kind=Kind.PROP_ORDER_FILLED, source_role="prop",
                         prop_ticket=7001, lineage_id="L1", symbol="XAUUSDm",
                         side=Side.BUY, order_type=OrderType.MARKET,
                         volume=1.0, price=2650.0, sl=2646.85, tp=2657.56)
        acts = role.handle(unmapped)

        assert [a.kind for a in acts] == ["refused"]
        assert role.session.positions() == [], "nothing may be sent on a guess"
        # It must name the symbol, the map it checked, and what to do about it.
        detail = acts[0].detail
        assert "XAUUSDm" in detail and "symbol map" in detail

    def test_an_empty_map_still_passes_through(self, store, mandate):
        """Two brokers that spell the instrument identically need no map, and
        that deployment must keep working."""
        role = HedgeRole(session=FakeSession(price=2650.0), store=store,
                         mandate=mandate, execute=True, require_confirm=False,
                         symbol_map={})
        acts = role.handle(prop_market_fill(ticket=7003))
        assert [a.kind for a in acts] == ["placed"]

    def test_a_closed_hedge_reports_what_it_made(self, role, store):
        """`OrderResult` carries no profit, so HEDGE_CLOSED reported none and the
        ledger booked 0.00 for every settled hedge. `stage_hedge_pnl` never
        moved and `close_stage` had nothing to account with -- the economic
        measurement the whole model rests on was blind."""
        role.handle(prop_market_fill())
        pair = store.get_pair(5001)
        for pos in role.session.positions():
            if pos.ticket == pair.hedge_ticket:
                role.session.set_profit(pos.ticket, 42.5)
                break

        guard = PairGuard(role=role)
        acts = guard.sweep(prop_open_tickets=set(),
                           prop_seen_at=NOW() + timedelta(seconds=1))

        closed = [a for a in acts if a.kind == "closed" and a.event]
        assert closed, "the close must be reported at all"
        assert closed[0].event.profit == pytest.approx(42.5)

    def test_the_settled_deal_beats_the_reading_taken_before_the_close(
            self, role, store):
        """The pre-close reading is stale, and sometimes it is nothing.

        It comes off `positions()` a few hundred ms before the order goes in. On
        lineage 13 one pair reported 242.32 where the broker credited 254.37 and
        the next reported 0.00 where the broker credited 378.14 -- the ledger
        was short by 390 on the one number the model is judged by.
        """
        role.handle(prop_market_fill())
        pair = store.get_pair(5001)
        for pos in role.session.positions():
            if pos.ticket == pair.hedge_ticket:
                role.session.set_profit(pos.ticket, 242.32)   # what it looked like
                break
        role.session.settled_pnl = 254.37                     # what it was

        guard = PairGuard(role=role)
        acts = guard.sweep(prop_open_tickets=set(),
                           prop_seen_at=NOW() + timedelta(seconds=1))
        closed = [a for a in acts if a.kind == "closed" and a.event]
        assert closed[0].event.profit == pytest.approx(254.37)

    def test_a_deal_that_has_not_filed_yet_keeps_the_earlier_reading(
            self, role, store):
        """MT5 files the closing deal within milliseconds, but not
        synchronously with the order result. An empty answer must not turn a
        242.32 reading into a zero -- that is the failure this replaced.
        """
        role.handle(prop_market_fill())
        pair = store.get_pair(5001)
        for pos in role.session.positions():
            if pos.ticket == pair.hedge_ticket:
                role.session.set_profit(pos.ticket, 242.32)
                break
        role.session.settled_pnl = None

        guard = PairGuard(role=role)
        acts = guard.sweep(prop_open_tickets=set(),
                           prop_seen_at=NOW() + timedelta(seconds=1))
        closed = [a for a in acts if a.kind == "closed" and a.event]
        assert closed[0].event.profit == pytest.approx(242.32)

    def test_a_closed_hedge_reports_what_it_cost(self, role, store):
        """Commission and swap, which went out as null on every close.

        The control host folds `exec_cost` into the friction estimator, which
        grosses K up so a FAIL returns the sunk cost NET. Reporting nothing left
        lambda at zero, so cost-aware sizing was switched on and measuring
        nothing -- and the premium the hedge pays could not be told apart from
        the result it produced.
        """
        role.session.round_turn_cost = 7.25
        role.handle(prop_market_fill())

        guard = PairGuard(role=role)
        acts = guard.sweep(prop_open_tickets=set(),
                           prop_seen_at=NOW() + timedelta(seconds=1))

        closed = [a for a in acts if a.kind == "closed" and a.event]
        assert closed, "the close must be reported at all"
        assert closed[0].event.exec_cost == pytest.approx(7.25)

    def test_the_swap_is_the_fallback_when_the_deal_has_not_filed_yet(
            self, role, store):
        """MT5 files the closing deal within milliseconds, but not
        synchronously with the order result, so `history_deals_get` can answer
        empty. The swap carried on the position is the one cost that IS readable
        before the close, so it beats reporting nothing.
        """
        role.handle(prop_market_fill())
        pair = store.get_pair(5001)
        role.session.round_turn_cost = 0.0
        for pos in role.session.positions():
            if pos.ticket == pair.hedge_ticket:
                role.session._positions[pos.ticket] = replace(pos, swap=-1.5)
                break

        guard = PairGuard(role=role)
        acts = guard.sweep(prop_open_tickets=set(),
                           prop_seen_at=NOW() + timedelta(seconds=1))
        closed = [a for a in acts if a.kind == "closed" and a.event]
        assert closed[0].event.exec_cost == pytest.approx(1.5),             "a swap CHARGE of 1.5 is a cost of 1.5, not -1.5"

    def test_a_snapshot_older_than_the_pair_cannot_close_it(self, role, store):
        """The first live hedge died 36ms after it was placed.

        The prop fill and the prop snapshot are two separate posts to the
        control host, and the hedge role polls on its own clock, so it routinely
        places a hedge while the newest snapshot it holds still predates the
        trade. The guard read "ticket not in the last snapshot" as "the trade is
        gone" and closed the hedge -- leaving the prop position, which lived
        another 37 seconds, completely unhedged.

        An absence only means something if the account was looked at AFTER the
        pair existed.
        """
        before = NOW() - timedelta(seconds=5)       # the last keepalive
        role.handle(prop_market_fill())             # ...and then the fill
        guard = PairGuard(role=role)

        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=before)

        assert not any("prop leg gone" in (a.detail or "") for a in acts),             "closed a hedge on a snapshot taken before the trade existed"
        assert store.get_pair(5001).state == "open"
        assert len(role.session.positions()) == 1, "the hedge must still be there"

    def test_a_snapshot_newer_than_the_pair_still_closes_it(self, role, store):
        """The other half: the guard must not become decorative. A genuinely
        newer snapshot that lacks the ticket is the case it exists for."""
        role.handle(prop_market_fill())
        guard = PairGuard(role=role)

        acts = guard.sweep(prop_open_tickets=set(),
                           prop_seen_at=NOW() + timedelta(seconds=1))

        assert any("prop leg gone" in (a.detail or "") for a in acts)
        assert role.session.positions() == []

    def test_closing_state_is_retried_until_it_lands(self, role, store):
        """And on a back-off, not on every single poll.

        The retry was unconditional, which is free while it succeeds and
        twenty rejected orders a second while it does not.
        """
        role.handle(prop_market_fill())
        t = [1000.0]
        guard = PairGuard(role=role, clock=lambda: t[0])

        from prop_hedge.mt5.session import OrderResult
        role.session.fail_next = OrderResult(ok=False, retcode=10031,
                                             comment="connection lost")
        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())
        assert any(a.kind == "orphan" for a in acts)
        assert store.get_pair(5001).state == "closing"       # not lost

        # The very next poll, 50ms later. Nothing is sent: the broker said no
        # 50ms ago and nothing has changed since.
        t[0] += 0.05
        before = len(role.session.closed)
        assert guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW()) == []
        assert len(role.session.closed) == before

        # Once the back-off is up it goes, and the intent survived the wait.
        t[0] += 1.0
        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())
        assert any(a.kind == "closed" for a in acts)
        assert role.session.positions() == []

    def test_the_prop_side_coming_back_withdraws_the_dead_man(self, role, store):
        """The one that would have un-hedged a live prop position.

        18 Oct 2026. The prop agent went quiet for half an hour on the 16th,
        the dead-man fired on a pair whose prop position was open throughout,
        and the broker refused every close because the weekend had begun. The
        prop agent came back four hours later and reported that ticket OPEN,
        every five seconds, for two days -- and the guard went on trying to
        close its hedge, because nothing re-examines a dead-man. The only
        thing between that and a naked prop position was the market being
        shut. It would have closed on the Monday open.
        """
        role.handle(prop_market_fill())
        t = [1000.0]
        guard = PairGuard(role=role, deadman_seconds=60.0, clock=lambda: t[0])

        from prop_hedge.mt5.session import OrderResult
        role.session.fail_every = OrderResult(ok=False, retcode=10018,
                                              comment="Market closed")

        # The prop side goes quiet. The dead-man fires -- correctly: it cannot
        # see whether the trade is still there, and a hedge whose prop leg may
        # have gone is a naked directional position.
        acts = guard.sweep(prop_open_tickets={5001},
                           prop_seen_at=NOW() - timedelta(seconds=120))
        assert [a.kind for a in acts] == ["waiting"]
        assert store.get_pair(5001).state == "closing"

        # ...and now it comes back, reporting the trade still open.
        t[0] += 600.0
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())

        resumed = [a for a in acts if a.kind == "resumed"]
        assert len(resumed) == 1
        assert "still open" in resumed[0].detail
        assert store.get_pair(5001).state == "open"
        assert "dead-man withdrawn" in store.get_pair(5001).note

        # THE PROOF: the market opens, and the hedge is NOT closed.
        role.session.fail_every = None
        t[0] += 1000.0
        before = len(role.session.closed)
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
        assert [a for a in acts if a.kind == "closed"] == []
        assert len(role.session.closed) == before
        assert len(role.session.positions()) == 1

    def test_a_dead_man_still_stands_when_the_trade_really_went(self, role, store):
        """The other half: withdrawing it must not make the guard decorative.

        A prop side that comes back and does NOT report the ticket is
        evidence the trade is gone, which is the case the dead-man exists
        for. The hedge goes.
        """
        role.handle(prop_market_fill())
        t = [1000.0]
        guard = PairGuard(role=role, deadman_seconds=60.0, clock=lambda: t[0])

        # The market is shut, so the dead-man's close is deferred rather than
        # landing -- which is the only way a pair sits in `closing` long
        # enough for the prop side to come back and be reconsidered at all.
        from prop_hedge.mt5.session import OrderResult
        role.session.fail_every = OrderResult(ok=False, retcode=10018,
                                              comment="Market closed")
        guard.sweep(prop_open_tickets={5001},
                    prop_seen_at=NOW() - timedelta(seconds=120))
        assert store.get_pair(5001).state == "closing"

        t[0] += 600.0
        role.session.fail_every = None
        acts = guard.sweep(prop_open_tickets=set(), prop_seen_at=NOW())
        assert any(a.kind == "closed" for a in acts)
        assert role.session.positions() == []

    def test_a_close_the_prop_side_asked_for_is_never_withdrawn(self, role, store):
        """Only the dead-man is provisional.

        An explicit PROP_CLOSED, or an absence from a covering snapshot, is
        evidence that the prop leg has GONE -- and a closed ticket does not
        reopen. A snapshot that still lists it is then stale or wrong, and
        acting on it would hold a naked hedge open.
        """
        role.mandate.hedge_closes_with_prop = True
        role.handle(prop_market_fill())
        t = [1000.0]
        guard = PairGuard(role=role, deadman_seconds=1800.0, clock=lambda: t[0])

        from prop_hedge.mt5.session import OrderResult
        role.session.fail_every = OrderResult(ok=False, retcode=10018,
                                              comment="Market closed")
        # The prop role says the trade closed, and the close is refused.
        role.handle(Event(kind=Kind.PROP_CLOSED, source_role="prop",
                          prop_ticket=5001, lineage_id="L1"))
        assert store.get_pair(5001).state == "closing"

        t[0] += 600.0
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
        assert [a for a in acts if a.kind == "resumed"] == []
        assert store.get_pair(5001).state == "closing"

    def test_a_shut_market_is_waited_out_not_shouted_about(self, role, store):
        """18 Oct 2026, a Sunday.

        A dead-man close fired on a pair whose prop side had stopped
        reporting. Exness answered "Market closed" to every attempt, the pair
        stayed in `closing`, and branch 1 retried it on the next poll -- 50ms
        later, and the one after that. Twenty rejected orders a second, each
        logged as a critical, for hours: the broker hammered with a request it
        had already refused, a log holding one line and nothing else, and a
        window that stopped responding.
        """
        role.handle(prop_market_fill())
        t = [1000.0]
        guard = PairGuard(role=role, deadman_seconds=60.0, clock=lambda: t[0])

        from prop_hedge.mt5.session import OrderResult
        role.session.fail_every = OrderResult(ok=False, retcode=10018,
                                              comment="Market closed")

        stale = NOW() - timedelta(seconds=120)
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=stale)
        waiting = [a for a in acts if a.kind == "waiting"]
        assert len(waiting) == 1
        assert "until the market reopens" in waiting[0].detail
        # Not a critical. Nobody can close into a shut market, including the
        # operator this would be waking up.
        assert waiting[0].severity == "warning"
        assert waiting[0].kind != "orphan"
        # The INTENT survives: this closes itself the moment the venue takes it.
        assert store.get_pair(5001).state == "closing"

        # Two further seconds of polling at 50ms -- forty sweeps, which is what
        # produced forty critical lines and forty rejected orders.
        sent = len(role.session.closed)
        said = 0
        for _ in range(40):
            t[0] += 0.05
            said += len(guard.sweep(prop_open_tickets={5001},
                                    prop_seen_at=stale))
        assert said == 0
        assert len(role.session.closed) == sent

        # And when the market opens, nobody has to do anything.
        t[0] += 10.0
        role.session.fail_every = None
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=stale)
        assert any(a.kind == "closed" for a in acts)
        assert role.session.positions() == []

    def test_the_back_off_stretches_rather_than_pinning_at_the_floor(
            self, role, store):
        """A condition that lasts an hour should not be asked about 3600 times."""
        role.handle(prop_market_fill())
        t = [1000.0]
        guard = PairGuard(role=role, deadman_seconds=60.0, clock=lambda: t[0])

        from prop_hedge.mt5.session import OrderResult
        role.session.fail_every = OrderResult(ok=False, retcode=10018,
                                              comment="Market closed")
        stale = NOW() - timedelta(seconds=120)

        acts = []
        for _ in range(60 * 60 * 20):          # an hour at a 50ms poll
            t[0] += 0.05
            acts += guard.sweep(prop_open_tickets={5001}, prop_seen_at=stale)
        stranded = [a for a in acts if "STRANDED HEDGE" in (a.detail or "")]
        attempts = len(acts) - len(stranded)
        # 72,000 polls. Unbounded this was 72,000 orders and 72,000
        # criticals. A SHUT MARKET gets the wider ceiling, because it reopens
        # on a timetable and not in the next minute: asking a closed venue
        # sixty times an hour all weekend is 1,440 rejected orders to learn
        # something a calendar already knows.
        assert attempts == 11
        # And ONE report that it is stranded, on the fifth refusal -- not one
        # per attempt. "The close will not land" is a thing to say once; the
        # whole point of the back-off is that repeating it is the failure.
        assert len(stranded) == 1, [a.detail for a in stranded]
        assert guard.retry_shut_max_seconds == 900.0
        assert guard.retry_max_seconds == 60.0

    def test_survives_a_restart_because_the_pair_map_is_on_disk(
            self, tmp_path, mandate):
        """A role that came back with an empty map would see its own live hedges
        as strangers and refuse to manage them."""
        db = tmp_path / "agent.db"
        session = FakeSession(price=2650.0)

        s1 = Store(db)
        r1 = HedgeRole(session=session, store=s1, mandate=mandate,
                       execute=True, require_confirm=False)
        r1.handle(prop_market_fill())
        hedge_ticket = s1.get_pair(5001).hedge_ticket
        s1.close()

        s2 = Store(db)                                  # fresh process
        r2 = HedgeRole(session=session, store=s2, mandate=mandate,
                       execute=True, require_confirm=False)
        assert s2.get_pair(5001).hedge_ticket == hedge_ticket

        acts = PairGuard(role=r2).sweep(prop_open_tickets=set(),
                                        prop_seen_at=NOW())
        assert any(a.kind == "closed" for a in acts)
        s2.close()


# ====================================================================== #
# The read-only guarantee
# ====================================================================== #

class TestARestartIsNotADeadProp:
    """**A PROCESS THAT HAS JUST STARTED HAS NOT OBSERVED ANYTHING.**

    The pair map is on disk, so the first sweep after a restart finds every
    live pair. `prop_seen_at` is None at that moment -- the first snapshot is
    still milliseconds away -- and `_prop_is_stale` read that as infinitely
    stale. So the guard closed every live hedge with "no prop heartbeat for
    1800s", from a process whose own age was a few milliseconds, and left the
    prop positions running NAKED.

    22 Oct 2026, 17:07:34. The hedge agent was restarted; its first event,
    seq 1, was a HEDGE_CLOSED on prop 2106031631 carrying exactly that note.
    The prop position stayed open for the rest of the session with nothing
    behind it.
    """

    class Clock:
        def __init__(self, t=1000.0):
            self.t = t

        def __call__(self):
            return self.t

    def test_the_first_sweep_after_a_restart_closes_nothing(self, role, store):
        role.handle(prop_market_fill())
        assert store.get_pair(5001).state == "open"

        # A brand-new guard, exactly as a restart builds one: the pair map
        # came off disk and not one snapshot has arrived yet.
        clock = self.Clock()
        guard = PairGuard(role=role, clock=clock, _watching_since=clock())

        acts = guard.sweep(prop_open_tickets=None, prop_seen_at=None)
        assert [a.kind for a in acts] == [], acts
        assert store.get_pair(5001).state == "open"
        assert role.session.sent == [] or all(
            k != "close" for k, _ in role.session.sent)

    def test_it_still_fires_when_the_prop_side_really_is_dead(
            self, role, store):
        """Half an hour of silence is half an hour of silence, whether or not
        this process saw the beginning of it."""
        role.handle(prop_market_fill())
        clock = self.Clock()
        guard = PairGuard(role=role, deadman_seconds=1800.0, clock=clock,
                          _watching_since=clock())

        clock.t += 1799.0
        assert guard.sweep(prop_open_tickets=None, prop_seen_at=None) == []
        assert store.get_pair(5001).state == "open"

        clock.t += 2.0
        acts = guard.sweep(prop_open_tickets=None, prop_seen_at=None)
        assert [a.kind for a in acts] == ["closed"], acts
        assert "dead-man" in store.get_pair(5001).note

    def test_a_snapshot_that_arrives_resets_the_question(self, role, store):
        """Once the prop side reports, staleness is measured from ITS clock
        and the guard's own start time is irrelevant."""
        role.handle(prop_market_fill())
        clock = self.Clock()
        guard = PairGuard(role=role, deadman_seconds=1800.0, clock=clock,
                          _watching_since=clock())
        clock.t += 5000.0            # long past the dead-man, with no snapshot
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
        assert [a.kind for a in acts] == [], acts
        assert store.get_pair(5001).state == "open"


class TestPropSideIsReadOnly:
    """Plan 4.3: the factory NEVER sends an order to a prop account."""

    @pytest.mark.parametrize("call", [
        lambda s: s.place_market(symbol="XAUUSD", side=Side.BUY, lots=1.0,
                                 sl=None, tp=None, comment=""),
        lambda s: s.place_pending(symbol="XAUUSD", side=Side.BUY,
                                  order_type=OrderType.LIMIT, lots=1.0,
                                  price=2650.0, sl=None, tp=None, comment=""),
        lambda s: s.modify(1, sl=1.0, tp=2.0),
        lambda s: s.close(1),
        lambda s: s.cancel(1),
    ])
    def test_every_write_raises(self, call):
        prop = ReadOnly(FakeSession())
        with pytest.raises(ReadOnlyViolation):
            call(prop)

    def test_reads_still_work(self):
        prop = ReadOnly(FakeSession(balance=100_000.0))
        assert prop.account().balance == 100_000.0
        assert prop.positions() == []


# ====================================================================== #
# Phase 1: hold for confirmation, then send
# ====================================================================== #

class TestConfirmFlow:
    @pytest.fixture
    def held(self, store, mandate):
        """A role in Phase 1: everything sized, nothing sent."""
        r = HedgeRole(session=FakeSession(price=2650.0), store=store,
                      mandate=mandate, execute=True, require_confirm=True,
                      symbol_map={"XAUUSD": "XAUUSD"})
        r.handle(prop_market_fill())
        return r

    def test_nothing_reaches_the_broker_until_confirmed(self, held, store):
        assert held.session.sent == []
        pair = store.get_pair(5001)
        assert pair.state == "pending"
        assert pair.hedge_ticket is None
        assert pair.lots > 0                     # but it WAS sized

    def test_confirm_sends_exactly_what_was_shown(self, held, store):
        shown = store.get_pair(5001).lots
        acts = held.handle(Event(kind=Kind.HEDGE_CONFIRMED, prop_ticket=5001))

        assert [a.kind for a in acts] == ["placed"]
        assert len(held.session.positions()) == 1
        pair = store.get_pair(5001)
        assert pair.state == "open"
        # NOT re-derived: the operator approved a number, that number went out.
        assert pair.lots == shown
        assert held.session.positions()[0].side is Side.SELL
        assert (pair.hedge_sl, pair.hedge_tp) == (2657.56, 2646.85)

    def test_confirming_after_the_prop_trade_closed_is_refused(self, held, store):
        """The window Phase 1 opens: sending now would be a NAKED position."""
        held.handle(Event(kind=Kind.PROP_SNAPSHOT, open_tickets=(), pending_tickets=()))
        acts = held.handle(Event(kind=Kind.HEDGE_CONFIRMED, prop_ticket=5001))

        assert held.session.sent == []           # nothing went out
        assert acts[0].kind == "refused"
        assert "naked position" in acts[0].detail
        assert store.get_pair(5001).state == "closed"

    def test_confirm_still_sends_while_the_prop_leg_is_live(self, held, store):
        held.handle(Event(kind=Kind.PROP_SNAPSHOT, open_tickets=(5001,)))
        held.handle(Event(kind=Kind.HEDGE_CONFIRMED, prop_ticket=5001))
        assert len(held.session.positions()) == 1

    def test_a_replayed_confirm_does_not_double_send(self, held):
        held.handle(Event(kind=Kind.PROP_SNAPSHOT, open_tickets=(5001,)))
        held.handle(Event(kind=Kind.HEDGE_CONFIRMED, prop_ticket=5001))
        held.handle(Event(kind=Kind.HEDGE_CONFIRMED, prop_ticket=5001))
        assert len([s for s in held.session.sent if s[0] == "market"]) == 1

    def test_confirming_something_unknown_warns_rather_than_guessing(self, held):
        acts = held.handle(Event(kind=Kind.HEDGE_CONFIRMED, prop_ticket=9999))
        assert acts[0].kind == "refused"
        assert "no record" in acts[0].detail

    def test_a_held_pending_is_mirrored_at_the_prop_price_not_the_market(
            self, store, mandate):
        """Price moved while the operator decided. A PENDING does not care."""
        r = HedgeRole(session=FakeSession(price=2650.0), store=store,
                      mandate=mandate, execute=True, require_confirm=True)
        r.handle(prop_pending(price=2645.0))
        r.session.set_price(2680.0)              # market ran away
        r.handle(Event(kind=Kind.PROP_SNAPSHOT, pending_tickets=(5002,)))
        r.handle(Event(kind=Kind.HEDGE_CONFIRMED, prop_ticket=5002))

        resting = r.session.pending_orders()
        assert len(resting) == 1
        assert resting[0].price_open == 2645.0   # the prop order's own price


# ====================================================================== #
# on_basis_blowout
# ====================================================================== #

class TestBasisBlowout:
    def _role(self, store, mandate, policy):
        r = HedgeRole(session=FakeSession(price=2650.0), store=store,
                      mandate=mandate, execute=True, require_confirm=False,
                      basis_alert_points=5.0, on_basis_blowout=policy)
        r.session.slippage_points = 60.0         # a bad fill
        return r

    def test_alert_keeps_the_pair(self, store, mandate):
        """The default. A loose hedge is still a hedge."""
        r = self._role(store, mandate, "alert")
        acts = r.handle(prop_market_fill())
        assert "placed" in [a.kind for a in acts]
        assert len(r.session.positions()) == 1
        assert store.get_pair(5001).state == "open"

    def test_close_both_closes_the_hedge_and_escalates(self, store, mandate):
        """Opt-in, and it deliberately leaves the prop trade unhedged -- which is
        why it is not the default."""
        r = self._role(store, mandate, "close_both")
        acts = r.handle(prop_market_fill())

        assert r.session.positions() == []
        naked = [a for a in acts if a.kind == "naked"]
        assert len(naked) == 1
        assert naked[0].severity == "critical"
        assert "close it by hand" in naked[0].detail


# ====================================================================== #
# The mandate must actually DRIVE the agent
# ====================================================================== #

class TestMandateDrivesTheAgent:
    """Carrying settings on the mandate and then ignoring them is how the
    dashboard's execute toggle came to do nothing."""

    def _rig(self, store, *, local_execute=True, local_confirm=False):
        from prop_hedge.core.config import Config
        cfg = Config(execute=local_execute, require_confirm=local_confirm)
        role = HedgeRole(session=FakeSession(), store=store,
                         mandate=Mandate(), execute=local_execute,
                         require_confirm=local_confirm)
        guard = PairGuard(role=role)
        cache = MandateCache(store)
        return cfg, role, guard, cache

    def _payload(self, **over):
        base = dict(lineage_id="L1", stage="eval1", k_per_percent=60.0,
                    version=2,
                    issued_at=NOW().isoformat(), ttl_seconds=900.0,
                    execute=True, require_confirm=False,
                    basis_alert_points=12.0, deadman_seconds=600.0,
                    max_hedge_lots=4.0, on_basis_blowout="close_both",
                    symbol_map={"XAUUSD": "XAUUSDm"})
        base.update(over)
        return base

    def test_server_settings_reach_the_running_role(self, store):
        cfg, role, guard, cache = self._rig(store)
        cache.accept(self._payload())
        cache.apply_to(role, guard, cfg)

        assert role.basis_alert_points == 12.0
        assert role.max_hedge_lots == 4.0
        assert role.on_basis_blowout == "close_both"
        assert role.symbol_map == {"XAUUSD": "XAUUSDm"}
        assert guard.deadman_seconds == 600.0

    def test_the_server_can_force_shadow(self, store):
        """Local YAML says live; the dashboard says shadow. Shadow wins."""
        cfg, role, guard, cache = self._rig(store, local_execute=True)
        cache.accept(self._payload(execute=False))
        cache.apply_to(role, guard, cfg)
        assert role.execute is False

    def test_a_parked_host_cannot_be_switched_live_from_a_browser(self, store):
        """Local YAML says shadow; the dashboard says live. Shadow still wins."""
        cfg, role, guard, cache = self._rig(store, local_execute=False)
        cache.accept(self._payload(execute=True))
        cache.apply_to(role, guard, cfg)
        assert role.execute is False

    def test_both_agreeing_is_the_only_way_orders_go_out(self, store):
        cfg, role, guard, cache = self._rig(store, local_execute=True)
        cache.accept(self._payload(execute=True))
        cache.apply_to(role, guard, cfg)
        assert role.execute is True

    def test_either_side_can_demand_confirmation(self, store):
        cfg, role, guard, cache = self._rig(store, local_confirm=True)
        cache.accept(self._payload(require_confirm=False))
        cache.apply_to(role, guard, cfg)
        assert role.require_confirm is True          # local still demands it

    def test_a_revoked_mandate_forces_shadow(self, store):
        cfg, role, guard, cache = self._rig(store, local_execute=True)
        cache.accept(self._payload(execute=True, revoked=True))
        cache.apply_to(role, guard, cfg)
        assert role.execute is False


class TestTheAccountItWasToldToTrade:
    """An order is not recallable, so the account is verified per send.

    The terminal can be relogged under a running agent -- which is how eleven
    orders were placed on a brand-new personal account on 14 Oct for prop
    trades that had closed two days earlier.
    """

    def test_a_relogged_terminal_refuses_rather_than_places(self, store, mandate):
        term = FakeSession(price=2650.0, login=111)
        role = HedgeRole(session=term, store=store, mandate=mandate,
                         execute=True, require_confirm=False,
                         symbol_map={"XAUUSD": "XAUUSD"}, expect_login=111)
        assert role.handle(prop_market_fill(ticket=7001))[0].kind == "placed"

        term.relogin(222)
        acts = role.handle(prop_market_fill(ticket=7002))
        assert [a.kind for a in acts] == ["refused"]
        assert acts[0].severity == "critical"
        assert "222" in acts[0].detail and "111" in acts[0].detail
        # Refused LOUDLY, not silently skipped: a refusal is a prop trade
        # running unhedged and the operator has to be told.
        assert acts[0].event is not None
        assert acts[0].event.kind is Kind.HEDGE_REFUSED
        assert len(term.sent) == 1                # nothing went to account 222

    def test_an_unreadable_terminal_is_not_treated_as_the_wrong_one(
            self, store, mandate):
        """Refusing to hedge because a read failed would leave the prop trade
        naked for the sake of a check. The dead-man covers that case."""
        term = FakeSession(price=2650.0, login=111)
        role = HedgeRole(session=term, store=store, mandate=mandate,
                         execute=True, require_confirm=False,
                         symbol_map={"XAUUSD": "XAUUSD"}, expect_login=111)

        def boom():
            raise RuntimeError("terminal busy")

        term.account = boom
        assert role.handle(prop_market_fill(ticket=7003))[0].kind == "placed"

    def test_no_configured_login_disables_the_check(self, role):
        """FakeSession answers 9999; the default fixture configures nothing."""
        assert role.expect_login is None
        assert role.handle(prop_market_fill(ticket=7004))[0].kind == "placed"


class TestRefusalsBelongToTheRightAttempt:
    def test_a_refusal_carries_the_triggering_events_lineage(self, store, mandate):
        """Not the mandate's. A stale prop event replayed after an attempt has
        been deleted would otherwise be filed against whatever is open now --
        which is how a refusal from attempt 12 landed on attempt 14, counted in
        its stage record and raised as a critical against it."""
        term = FakeSession(price=2650.0)
        role = HedgeRole(session=term, store=store, mandate=mandate,
                         execute=True, require_confirm=False,
                         symbol_map={"XAUUSD": "XAUUSD"})
        assert mandate.lineage_id == "L1"
        stale = replace(prop_market_fill(ticket=7005), lineage_id="L-OLD")
        # Refuse for a reason the role controls: a symbol outside the map.
        acts = role.handle(replace(stale, symbol="EURUSD"))
        assert [a.kind for a in acts] == ["refused"]
        assert acts[0].event.lineage_id == "L-OLD"

    def test_a_refusal_falls_back_to_the_mandate_when_the_event_is_silent(
            self, role):
        acts = role.handle(replace(prop_market_fill(ticket=7006),
                                   symbol="EURUSD", lineage_id=None))
        assert acts[0].event.lineage_id == "L1"


# ====================================================================== #
# What the float can carry, and what the broker actually did
# ====================================================================== #

class TestAFailedReductionIsNotAReduction:
    """**THE RESULT OF A PARTIAL CLOSE WAS NEVER READ.**

        if self.execute:
            self.session.close(pair.hedge_ticket, lots=lots)
        pair.lots = round(pair.lots - lots, 2)

    A requote, a shut venue or a busy server left the position at the broker
    completely unchanged while the record said it had shrunk. From that moment
    the agent believed it held LESS hedge than it did -- the OVER-hedged
    direction, which is the one that matters: an over-hedged failure pays out
    more than was sunk, so blowing up becomes profitable. The eventual full
    close was then sized from the wrong figure, and nothing anywhere
    reconciled volume: `_reconcile_mirror` compares price and brackets.
    """

    def test_a_refused_partial_close_leaves_the_record_alone(self, role, store):
        role.handle(prop_market_fill(volume=1.0))
        before = store.get_pair(5001).lots
        role.session.fail_every = OrderResult(
            ok=False, retcode=10004, comment="Requote")

        acts = role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=5001,
                                 volume=1.0, volume_closed=0.5))

        pair = store.get_pair(5001)
        assert pair.lots == before, (
            "the broker refused, so nothing was shed and the record must "
            "not pretend otherwise")
        assert pair.reduce_lots > 0, "the debt is remembered, not lost"
        assert acts[0].severity == "critical"
        assert "OVER-SIZED" in acts[0].detail

    def test_the_guard_finishes_what_the_broker_refused(self, role, store):
        role.handle(prop_market_fill(volume=1.0))
        before = store.get_pair(5001).lots
        role.session.fail_every = OrderResult(
            ok=False, retcode=10004, comment="Requote")
        role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=5001,
                          volume=1.0, volume_closed=0.5))

        role.session.fail_every = None               # the requote passes
        clock = [1000.0]
        guard = PairGuard(role=role, clock=lambda: clock[0])
        clock[0] += 120.0
        guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())

        pair = store.get_pair(5001)
        assert pair.reduce_lots == 0.0
        assert pair.lots == pytest.approx(before / 2, abs=0.02)

    def test_a_shut_venue_is_a_warning_not_a_critical(self, role, store):
        """Nobody can shed a lot into a closed market, including the operator
        this would be shouting at. Same three-answer rule as everywhere else."""
        role.handle(prop_market_fill(volume=1.0))
        role.session.fail_every = OrderResult(
            ok=False, retcode=10018, comment="Market closed")

        acts = role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=5001,
                                 volume=1.0, volume_closed=0.5))
        assert acts[0].kind == "waiting"
        assert acts[0].severity == "warning"
        assert store.get_pair(5001).reduce_lots > 0

    def test_the_broker_holding_a_different_volume_is_reported(self, role, store):
        """A hand edit in the terminal, or a partial fill. Reported, NOT
        corrected: closing the difference means trusting this record over the
        broker's own position, and if the record is what is wrong that trade
        is irreversible."""
        role.handle(prop_market_fill(volume=1.0))
        pair = store.get_pair(5001)
        pair.lots = round(pair.lots / 2, 2)          # the record drifts
        store.upsert_pair(pair)

        guard = PairGuard(role=role)
        acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
        said = [a for a in acts if "OVER-hedged" in a.detail]
        assert len(said) == 1
        assert said[0].severity == "warning"
        assert len(role.session.positions()) == 1, "nothing was closed"


class TestTheCeilingIsOnTheWholeBook:
    """**`max_hedge_lots` WAS PER TRADE AND NOTHING SUMMED THE HEDGES.**

    Three concurrent prop positions produced three independent hedges, each
    measured against the same 6.00 ceiling, with no limit on the total -- so
    the number the system treats as its safety limit permitted 18 lots. One
    lot of gold is $100 of P&L per $1.00 of gold; at the ceiling it is $600,
    against a float of about $1,360. A $2.27 move liquidates it, and the
    float's liquidation makes every prop position naked at the same instant.
    """

    def test_a_second_hedge_counts_the_first(self, role, store):
        role.mandate.max_hedge_lots = 0.10
        role.max_hedge_lots = 0.10
        # 1.0 prop lot at 0.06 per lot -> 0.06 hedge lots. Fits.
        assert [a.kind for a in role.handle(prop_market_fill(ticket=8001))] \
            == ["placed"]
        # The same again would make 0.12, over the 0.10 ceiling.
        acts = role.handle(prop_market_fill(ticket=8002))
        assert acts[0].kind == "refused"
        assert "already open" in acts[0].detail
        assert "room left" in acts[0].detail

    def test_the_refusal_names_both_figures(self, role, store):
        """"over ceiling 6.00" on a 0.06-lot hedge reads as a bug until you
        know what else is open."""
        role.mandate.max_hedge_lots = 0.10
        role.max_hedge_lots = 0.10
        role.handle(prop_market_fill(ticket=8003))
        acts = role.handle(prop_market_fill(ticket=8004))
        assert "0.10" in acts[0].detail and "0.06" in acts[0].detail

    def test_open_lots_are_read_off_the_pair_map(self, role, store):
        role.mandate.hedge_closes_with_prop = True
        assert role.open_hedge_lots() == 0.0
        role.handle(prop_market_fill(ticket=8005))
        assert role.open_hedge_lots() == pytest.approx(0.06, abs=0.001)
        role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=8005,
                          volume=1.0, volume_closed=1.0))
        assert role.open_hedge_lots() == 0.0

    def test_the_ceiling_is_counted_per_symbol(self, role, store):
        """A lot of GBPJPY is not a lot of gold: another symbol's hedges do
        not use up this one's ceiling. Names go through the map, so two prop
        spellings of one instrument share a bucket."""
        role.handle(prop_market_fill(ticket=8010))
        assert role.open_hedge_lots("XAUUSD") == pytest.approx(0.06, abs=0.001)
        assert role.open_hedge_lots("USTEC") == 0.0
        role.symbol_map = {"XAUUSD": "XAUUSDr", "GOLD": "XAUUSDr"}
        assert role.open_hedge_lots("GOLD") == pytest.approx(0.06, abs=0.001)

    def test_a_mirror_left_running_still_occupies_the_ceiling(self, role, store):
        """**IT IS STILL USING MARGIN.** The prop leg going away does not free
        a lot at the hedge broker, so a run-on mirror has to go on counting
        against `max_hedge_lots` until its own brackets fire. Counting it out
        early is how three of them end up open against a ceiling of one."""
        role.handle(prop_market_fill(ticket=8006))
        role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=8006,
                          volume=1.0, volume_closed=1.0))
        assert role.open_hedge_lots() == pytest.approx(0.06, abs=0.001)


class TestTheFloatIsNotBottomless:
    """**F1: THE ONE THAT CAN TAKE EVERYTHING.**

    27 Oct: hedge equity $1,362.48 with one lot of gold open -- $100 of P&L
    per $1.00 of gold, so $13.62 of adverse movement to zero, against prop
    entries spanning $54.54 in that same session. The hedge loses exactly when
    the prop account WINS, so the float is drained by a prop winning streak:
    the scenario nobody watches for trouble in. And nothing read `equity` or
    `margin_free` for any purpose at all -- the preflight row literally called
    "can the hedge account carry it" printed the two numbers and passed
    unconditionally.

    `capacity_lots` is the control host's answer, derived from that equity.
    The agent applies it; `capacity_action` decides how hard.
    """

    def test_a_hedge_over_capacity_still_goes_on_by_default(self, role, store):
        """**AND THAT IS DELIBERATE.** Refusing converts a thin float into no
        insurance at all, and an uncovered prop trade is the exposure this
        system exists to remove. Which is worse depends on the float and on
        how the account is traded, and that is the operator's call."""
        role.mandate.capacity_lots = 0.01
        acts = role.handle(prop_market_fill(ticket=8101))
        assert [a.kind for a in acts] == ["placed", "refused"]
        warn = acts[1]
        assert warn.severity == "warning"
        assert "TOO THIN" in warn.detail
        assert "capacity_action" in warn.detail
        assert store.get_pair(8101).hedge_ticket is not None

    def test_refuse_means_refuse(self, role, store):
        role.mandate.capacity_lots = 0.01
        role.mandate.capacity_action = "refuse"
        acts = role.handle(prop_market_fill(ticket=8102))
        assert acts[0].kind == "refused"
        assert acts[0].severity == "critical"
        assert "TOO THIN" in acts[0].detail
        assert role.session.positions() == []

    def test_capacity_counts_what_is_already_open(self, role, store):
        role.mandate.capacity_lots = 0.10
        role.mandate.capacity_action = "refuse"
        assert [a.kind for a in role.handle(prop_market_fill(ticket=8103))] \
            == ["placed"]
        acts = role.handle(prop_market_fill(ticket=8104))
        assert acts[0].kind == "refused"
        assert "0.06 already" in acts[0].detail

    def test_a_ceiling_nobody_set_is_not_a_ceiling(self, role, store):
        """0 is what an older control plane sends, and a limit nobody set must
        never become a refusal."""
        role.mandate.capacity_lots = 0.0
        role.mandate.capacity_action = "refuse"
        assert [a.kind for a in role.handle(prop_market_fill(ticket=8105))] \
            == ["placed"]


# ====================================================================== #
# The prop broker and the hedge broker do not quote to the same precision
# ====================================================================== #

class TestTheHedgeBrokerQuotesToItsOwnPrecision:
    """**THE WHOLE PATH, WITH THE TWO BROKERS DISAGREEING ON DECIMALS.**

    Everything else in this file runs against a fake whose gold is
    2-decimal, and every stop in the helpers above is already 2-decimal, so
    the question has never been asked. Production is the other way round --
    `XAUUSDr` is 3-decimal, measured 30 Oct -- and the live prop account is an
    Exness STANDARD account, also 3-decimal, which is why nothing has bitten.

    That pairing is a rehearsal. The real prop side is a firm (FundedNext,
    FTMO, Funding Pips) quoting gold to two or three decimals depending on the
    firm and the server. The dangerous combination is a prop leg carrying MORE
    digits than the hedge broker can hold: `mirrored_brackets` is a straight
    swap, so `sl=2646.855` is handed to a broker whose tick is 0.01.

    MT5 answers 10015 INVALID_PRICE or 10016 INVALID_STOPS. **Neither is in
    `_RETRYABLE` nor `_VENUE_SHUT`**, so `_open` writes `refused` -- not a
    live state -- `PairGuard` never looks at the pair again, and the prop
    position runs uncovered for the rest of its life. That is audit finding
    F2's failure mode, reachable by signing up with a different prop firm.
    """

    def test_a_three_decimal_prop_stop_reaches_a_two_decimal_hedge_broker(
            self, role, store):
        """The mirror goes on, and it goes on with prices the broker can
        hold."""
        acts = role.handle(prop_market_fill(sl=2646.855, tp=2657.561))
        assert [a.kind for a in acts] == ["placed"], acts

        held = role.session.positions()[0]
        # Swapped AND rounded: hedge_tp is where the prop STOPS OUT.
        assert held.sl == 2657.56, held.sl
        assert held.tp == 2646.86, held.tp

    def test_the_guard_does_not_chase_a_precision_the_broker_cannot_hold(
            self, role, store):
        """**THE HAMMERING, REBUILT OUT OF DECIMAL PLACES.**

        The pair record holds the PROP side's own numbers, and
        `_reconcile_mirror` turns them into what the hedge leg must carry.
        Comparing that against the broker's leg without rounding is a
        disagreement no number of re-sends can fix: the broker holds the only
        value it can, and the guard asks again on the next sweep. At 50ms that
        is twenty modifications a second for the life of the trade -- which is
        exactly what happened on 18 October for a different reason.

        `bracket_tolerance_points` absorbs ONE digit of difference, which is
        why this has never been seen. It is not a defence: the tolerance
        exists for the two brokers' quote noise, and leaning on it to hide our
        own unit error means a two-digit instrument walks straight through.
        """
        role.handle(prop_market_fill(sl=2646.855, tp=2657.561))
        sent_on_open = len(role.session.sent)

        guard = PairGuard(role=role)
        for _ in range(5):
            acts = guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
            assert [a for a in acts if a.kind == "placed"] == [], (
                "the mirror is where it belongs; re-sending it is the "
                "18 October hammering")
        assert len(role.session.sent) == sent_on_open, (
            "not one modification should have been sent")

    def test_a_coarse_tick_is_the_case_that_can_outrun_the_tolerance(self, store):
        """**THE ONE VERSION OF THIS THAT THE TOLERANCE CANNOT ABSORB.**

        The arithmetic, because the first version of this test could not fail
        and the comment above it was wrong:

          * rounding to the symbol's own DIGITS moves a price by at most
            point/2, and `bracket_tolerance_points` is 1.0 x point -- so a
            digit mismatch is always within HALF the tolerance and can never
            make the guard re-send, however many digits the prop side carries;
          * snapping to a `trade_tick_size` COARSER THAN TWO POINTS moves it
            by up to tick/2, which exceeds the tolerance.

        In the second case a guard that compares against the prop broker's
        unrounded number asks for a price the broker cannot hold -- on every
        sweep, twenty times a second, for the life of the trade. That is the
        18 October hammering rebuilt out of price precision.

        Measured on `XAUUSDr` 30 Oct: tick == point == 0.001, so this account
        is in the safe case and the real prop firms are the unknown. A symbol
        quoting five decimals and trading in half-pips is the shape here.
        """
        from prop_hedge.mt5.session import SymbolSpec

        # Quotes to 3 decimals, but only trades in multiples of 0.05 --
        # fifty times the point, so rounding moves a price by up to 0.025
        # against a tolerance of 0.001.
        coarse = SymbolSpec(name="XAUUSD", point=0.001, digits=3, min_lot=0.01,
                            max_lot=200.0, lot_step=0.01, contract_size=100.0,
                            point_value=1.0, tick_size=0.05)
        role = HedgeRole(session=FakeSession(price=2650.0, spec=coarse),
                         store=store, mandate=Mandate(
                             lineage_id="L1", stage="eval1", k_per_percent=60.0,
                             lots_per_prop_lot=0.06, starting_balance=100_000.0,
                             max_loss_points=9.0, max_hedge_lots=6.0,
                             mirror_bracket_buffer_pct=0.0,
                             version=1, issued_at=NOW()),
                         execute=True, require_confirm=False,
                         symbol_map={"XAUUSD": "XAUUSD"})

        role.handle(prop_market_fill(sl=2646.843, tp=2657.561))
        held = role.session.positions()[0]
        # 2657.561 -> nearest 0.05 is 2657.55; 2646.843 -> 2646.85.
        assert held.sl == 2657.55, held.sl
        assert held.tp == 2646.85, held.tp

        sent_on_open = len(role.session.sent)
        guard = PairGuard(role=role)
        for _ in range(5):
            guard.sweep(prop_open_tickets={5001}, prop_seen_at=NOW())
        assert len(role.session.sent) == sent_on_open, (
            "the broker holds the only price it can; asking again is the "
            "hammering this rounding exists to prevent")

    def test_a_mirrored_pending_rests_where_the_broker_can_rest_it(
            self, role, store):
        """A pending that the broker will not accept is a prop trade with no
        mirror at all -- and the price is the one field that pairs the two
        legs, so it cannot simply be dropped."""
        acts = role.handle(prop_pending(price=2645.004, sl=2641.858,
                                       tp=2652.561))
        assert [a.kind for a in acts] == ["placed"], acts
        resting = role.session.pending_orders()[0]
        assert resting.price_open == 2645.0
        assert resting.sl == 2652.56
        assert resting.tp == 2641.86

    def test_a_trailing_stop_is_mirrored_at_the_brokers_precision(
            self, role, store):
        """`_on_prop_modified` is the path that runs most often -- a trailing
        stop moves every few seconds -- and every one of those is a price
        crossing from one broker to the other."""
        role.handle(prop_market_fill(sl=2646.855, tp=2657.561))
        role.handle(Event(kind=Kind.PROP_MODIFIED, source_role="prop",
                          prop_ticket=5001, lineage_id="L1", symbol="XAUUSD",
                          sl=2648.123, tp=2657.561, seq=1))
        held = role.session.positions()[0]
        assert held.tp == 2648.12, held.tp

    def test_an_invalid_stop_is_retried_not_abandoned(self, role, store):
        """**F2 FOR A RETCODE CLASS NOBODY HAD ENUMERATED.**

        10015 INVALID_PRICE and 10016 INVALID_STOPS were in neither
        `_RETRYABLE` nor `_VENUE_SHUT`, so `_open` wrote `refused` -- not a
        live state -- `PairGuard` never looked at the pair again, and the prop
        position ran uncovered for the rest of its life.

        They are reached by ordinary conditions, not by a bug: a bracket
        closer to the market than the broker's `trade_stops_level` (0 on
        XAUUSDr, not zero everywhere), a price inside the freeze level, or a
        price the broker cannot represent. A mirrored stop sits wherever the
        PROP trade's stop happens to be, so nothing on our side controls the
        distance. Each clears as the market moves away.
        """
        role.session.fail_every = OrderResult(
            ok=False, retcode=10016, comment="Invalid stops")
        acts = role.handle(prop_market_fill(ticket=5401))

        pair = store.get_pair(5401)
        assert pair.state == "unhedged", (
            "refused is terminal; this pair must stay in the live set")
        assert "retrying" in acts[0].detail
        assert acts[0].severity == "critical"

        # ...and the guard gets it in once the stop is placeable.
        role.session.fail_every = None
        clock = [1000.0]
        guard = PairGuard(role=role, clock=lambda: clock[0])
        clock[0] += 120.0
        guard.sweep(prop_open_tickets={5401}, prop_seen_at=NOW())
        assert store.get_pair(5401).state == "open"
        assert store.get_pair(5401).hedge_ticket is not None

    def test_our_own_bugs_stay_permanent(self, role, store):
        """10014 INVALID_VOLUME is a sizing fault and no amount of waiting
        fixes it. Retrying it forever would be a critical a minute for ever."""
        role.session.fail_every = OrderResult(
            ok=False, retcode=10014, comment="Invalid volume")
        role.handle(prop_market_fill(ticket=5402))
        assert store.get_pair(5402).state == "refused"

    def test_a_prop_leg_with_no_stop_still_sends_no_brackets(self, role, store):
        """Rounding must not turn an absent bracket into a 0.0 one. A hedge
        with sl=0.0 is not unbracketed, it is a stop at zero."""
        role.handle(prop_market_fill(sl=None, tp=None))
        held = role.session.positions()[0]
        assert held.sl is None and held.tp is None


class TestDayCountTrades:
    """A trade placed only to make a firm's minimum trading days is not a
    hedging problem, and must not be reported as one."""

    def test_a_token_trade_is_tagged_not_refused(self, role, store):
        role.mandate.token_trade_max_lots = 0.02
        acts = role.handle(prop_market_fill(ticket=9001, volume=0.01))
        assert [a.kind for a in acts] == ["token"]
        assert acts[0].severity == "info"
        assert acts[0].event.kind is Kind.HEDGE_TOKEN
        # Nothing was sent to the broker.
        assert role.session.positions() == []

    def test_an_ordinary_trade_is_untouched(self, role, store):
        role.mandate.token_trade_max_lots = 0.02
        acts = role.handle(prop_market_fill(ticket=9002, volume=1.0))
        assert [a.kind for a in acts] == ["placed"]

    def test_the_threshold_is_on_prop_lots_not_on_the_hedge(self, role, store):
        """**THE DISTINCTION THAT KEEPS THIS SAFE.** "the hedge came out below
        the broker minimum" would also be true of a LARGE prop trade if K ever
        fell far enough, and that is real exposure. So a big trade with a tiny
        factor still refuses loudly rather than being called a token."""
        role.mandate.token_trade_max_lots = 0.02
        role.mandate.lots_per_prop_lot = 0.0001      # 5 prop lots -> 0.0005
        acts = role.handle(prop_market_fill(ticket=9003, volume=5.0))
        assert [a.kind for a in acts] == ["refused"]
        assert acts[0].severity == "critical"
        assert "below broker minimum" in acts[0].detail

    def test_turning_it_off_restores_the_refusal(self, role, store):
        role.mandate.token_trade_max_lots = 0.0
        acts = role.handle(prop_market_fill(ticket=9004, volume=0.01))
        assert [a.kind for a in acts] == ["refused"]


class TestClosingAMirrorFromTheDashboard:
    """The door that did not exist: a hedge could be closed by its brackets,
    by the dead man, or by somebody on a VNC session clicking the terminal."""

    def test_the_request_closes_the_leg(self, role, store):
        role.handle(prop_market_fill())
        hedge_ticket = store.get_pair(5001).hedge_ticket
        acts = role.handle(Event(kind=Kind.HEDGE_CLOSE_REQUESTED,
                                 source_role="server", prop_ticket=5001,
                                 reason="closed by operator"))
        assert [a.kind for a in acts] == ["closed"]
        assert hedge_ticket not in {p.ticket for p in role.session.positions()}

    def test_a_replay_after_the_close_does_nothing(self, role, store):
        """`factory_event` dedupes delivery, but a restart can still replay it,
        and asking a broker to close a position that is gone reads as a fault."""
        role.handle(prop_market_fill())
        role.handle(Event(kind=Kind.HEDGE_CLOSE_REQUESTED, prop_ticket=5001))
        again = role.handle(Event(kind=Kind.HEDGE_CLOSE_REQUESTED, prop_ticket=5001))
        assert again == []

    def test_an_unknown_pair_is_ignored(self, role, store):
        assert role.handle(Event(kind=Kind.HEDGE_CLOSE_REQUESTED,
                                 prop_ticket=999999)) == []

    def test_it_closes_a_mirror_that_outlived_its_prop_leg(self, role, store):
        """The case it exists for: run-on is the default, so the position is
        open with nothing left to mirror."""
        role.handle(prop_market_fill())
        ran = role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=5001,
                                close_price=2657.56, volume=1.0,
                                volume_closed=1.0))
        assert [a.kind for a in ran] == ["ran_on"]
        assert role.open_hedge_lots() > 0
        acts = role.handle(Event(kind=Kind.HEDGE_CLOSE_REQUESTED, prop_ticket=5001))
        assert [a.kind for a in acts] == ["closed"]
        assert role.open_hedge_lots() == 0.0


class TestThePushIsMeasuredInSpreads:
    """9 Dec 2026: 0.01% of price is two spreads on gold and about one on
    GBPJPY, so the push now comes from the hedge symbol's OWN live spread and
    the percent is only its floor."""

    def _role(self, store, spreads, pct=0.0, spread_points=9.0):
        m = Mandate(lineage_id="L1", stage="eval1", k_per_percent=60.0,
                    lots_per_prop_lot=0.06, starting_balance=100_000.0,
                    max_loss_points=9.0, max_hedge_lots=6.0,
                    mirror_bracket_buffer_pct=pct,
                    mirror_bracket_spreads=spreads,
                    version=1, issued_at=NOW())
        return HedgeRole(session=FakeSession(price=2650.0,
                                             spread_points=spread_points),
                         store=store, mandate=m, execute=True,
                         require_confirm=False,
                         symbol_map={"XAUUSD": "XAUUSD"})

    def test_two_spreads_past_each_bracket_on_a_long(self, store):
        role = self._role(store, spreads=2.0)  # quoted spread 0.10 -> 0.20
        role.handle(prop_market_fill(sl=2646.85, tp=2657.56))
        pair = store.get_pair(5001)
        assert pair.hedge_sl == pytest.approx(2657.76)
        assert pair.hedge_tp == pytest.approx(2647.05)

    def test_a_short_pushes_both_brackets_down(self, store):
        role = self._role(store, spreads=2.0)
        role.handle(prop_market_fill(side=Side.SELL, sl=2657.56, tp=2646.85))
        pair = store.get_pair(5001)
        assert pair.hedge_sl == pytest.approx(2646.65)
        assert pair.hedge_tp == pytest.approx(2657.36)

    def test_the_percent_is_the_floor(self, store):
        # 0.02% of 2657.56 is 0.53, more than two 0.10 spreads.
        role = self._role(store, spreads=2.0, pct=0.02)
        role.handle(prop_market_fill(sl=2646.85, tp=2657.56))
        assert store.get_pair(5001).hedge_sl == pytest.approx(
            2657.56 * 1.0002, abs=0.01)

    def test_the_sweep_wants_what_the_open_asked_for(self, store):
        role = self._role(store, spreads=2.0)
        role.handle(prop_market_fill(sl=2646.85, tp=2657.56))
        sent = len(role.session.sent)
        acts = PairGuard(role=role).sweep(prop_open_tickets={5001},
                                          prop_seen_at=NOW())
        assert not any("should be" in (a.detail or "") for a in acts)
        assert len(role.session.sent) == sent        # nothing re-sent

    def test_the_ran_on_event_carries_the_brokers_money(self, store):
        role = self._role(store, spreads=0.0)
        role.handle(prop_market_fill())
        hedge_ticket = store.get_pair(5001).hedge_ticket
        role.session.set_profit(hedge_ticket, -123.45)
        acts = role.handle(Event(kind=Kind.PROP_CLOSED, prop_ticket=5001,
                                 close_price=2657.56, volume=1.0,
                                 volume_closed=1.0))
        assert acts[0].event.extra["mirror_pnl"] == pytest.approx(-123.45)
