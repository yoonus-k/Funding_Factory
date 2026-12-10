"""The hedge role: mirror prop trades on the personal account, and never hold
one leg.

Two halves, and the split matters:

* `HedgeRole` reacts to events. It opens, modifies and closes pairs as the prop
  role reports them.
* `PairGuard` reacts to STATE. It runs on every poll and compares what the pair
  map says should be live against what the two terminals actually hold.

The second exists because the first is not enough. Every event-driven design
assumes the event arrives; this one assumes it might not -- a dropped
connection, a process restart, a 401, a terminal that went away mid-fill. The
guard is what catches the case where nothing told us anything, which is exactly
the case that leaves a naked gold position running.

    THE PAIRING INVARIANT (plan 4.9)
    A prop position and its hedge are ONE position. Never hold one leg.

It is asymmetric by construction, because plan 4.3 forbids the factory from ever
sending an order to a prop account:

    prop leg gone  -> close the hedge.          Automatic.
    hedge leg gone -> the prop trade is naked.  Alert and notify. We cannot fix it.

A hedge whose prop trade has closed is not reduced risk -- it is a naked
directional position, strictly worse than never having hedged at all.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import floor
from time import monotonic

from prop_hedge.core.events import Event, Kind, OrderType, Side
from prop_hedge.core.mandate import Mandate
from ..mt5.session import OrderResult, Session
from prop_hedge.core.sizing import (
    LotSpec, basis_points, mirrored_brackets, mirrored_order_type, size_hedge,
)
from prop_hedge.core.store import Pair, Store

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


#: How a dead-man close records itself, so the guard can recognise its own
#: provisional decision later. Written in exactly one place and tested in
#: exactly one place -- see `PairGuard.sweep` branch 0.
DEADMAN_NOTE = "dead-man: no prop heartbeat"


def _apart(have: float | None, want: float | None, tol: float) -> bool:
    """Do these two prices disagree by enough to be worth an order?

    Absence is not a price: a bracket the broker is not holding and one it is
    are different things however close the number, and `None` against `None`
    is agreement. Both of those were worth spelling out, because reading a
    missing stop as 0.0 makes every unbracketed hedge look infinitely wrong.
    """
    if have is None and want is None:
        return False
    if have is None or want is None:
        return True
    return abs(float(have) - float(want)) > tol


def mirror_for(prop_sl, prop_tp, prop_side: Side, buffer_pct: float,
               push: float = 0.0):
    """The mirror's brackets, pushed clear of the prop's own.

    **ONE FUNCTION, BECAUSE THERE ARE THREE CALL SITES** -- the open, the
    modification, and `PairGuard`'s reconciliation sweep -- and a buffer
    applied at two of the three would have the guard endlessly "correcting"
    the broker back to the unbuffered numbers. That is the same shape as the
    bug being fixed, so the three share an implementation rather than a
    convention.
    """
    return mirrored_brackets(
        prop_sl=prop_sl, prop_tp=prop_tp,
        prop_is_long=(prop_side is Side.BUY),
        buffer_pct=float(buffer_pct or 0.0), push=float(push or 0.0))


@dataclass(slots=True)
class Action:
    """Something the role did or refused to do, for the ledger and the alert feed."""

    # placed | closed | cancelled | refused | orphan | naked | waiting |
    # resumed
    kind: str
    prop_ticket: int | None = None
    hedge_ticket: int | None = None
    detail: str = ""
    severity: str = "info"         # info | warning | critical
    event: Event | None = None


@dataclass(slots=True)
class HedgeRole:
    session: Session               # the PERSONAL account. Writable.
    store: Store
    mandate: Mandate
    symbol_map: dict[str, str] = field(default_factory=dict)
    require_confirm: bool = True   # Phase 1: nothing goes out without a click
    execute: bool = False          # Phase 0 shadow: compute everything, place nothing
    basis_alert_points: float = 30.0
    max_hedge_lots: float = 6.0
    # alert | close_both  -- what to do when entry basis blows past the threshold
    on_basis_blowout: str = "alert"
    # Last authoritative prop state, from PROP_SNAPSHOT. Held here because a
    # DEFERRED send (Phase 1 confirm) has to know whether the prop leg is still
    # there -- sending into a prop trade that closed while the operator was
    # deciding would open a naked position, which is the one thing this system
    # exists to prevent.
    prop_live: set = field(default_factory=set)
    prop_live_known: bool = False
    # And per lineage: the last snapshot is ONE account's. Asking it about
    # another account's trade answered "gone", and the hedge was not sent.
    prop_live_by: dict = field(default_factory=dict)
    # The broker login this role was CONFIGURED to trade. Checked against the
    # terminal immediately before every send, because the terminal can be
    # relogged under a running agent and an order is not recallable. 0 or None
    # disables the check, which is what the test fakes and shadow runs use.
    expect_login: int | None = None

    # **THE LOT REMAINDER, CARRIED BETWEEN TRADES.** See `sizing.size_hedge`:
    # the hedge is a small multiple of the prop lot (0.0622 at the current K),
    # so the broker's 0.01 step is 16% of it and rounding each trade on its own
    # gave up ~8% of the cover every time. Held here because sizing is a pure
    # function and this is state that belongs to the STAGE.
    #
    # Deliberately not persisted. It is at most half a step -- 0.005 lots --
    # so an agent restart costs a few dollars of coverage once, and a figure
    # written to disk every trade is a figure that can be restored stale into
    # a lineage it does not belong to.
    #
    # Per lineage, or two accounts trading in turn drop each other's every
    # time and the carry never accumulates at all.
    _carry: dict = field(default_factory=dict)
    #: The hedge symbol's spread as last read, per symbol -- see
    #: `bracket_push`. Not persisted: a restart re-reads it once.
    _push: dict = field(default_factory=dict)
    #: Each entry is (carry, basis): what `lots_per_prop_lot` was when the carry was accumulated. The carry
    #: is denominated in hedge lots, and hedge lots scale with K -- so when K
    #: is re-frozen (a new stage, a corrected fee, a new lineage) the dust left
    #: over is dust from a different arithmetic and is dropped rather than
    #: spent on the new stage.

    # ------------------------------------------------------------------ #
    # Brackets

    def _brackets(self, prop_sl, prop_tp, prop_side: Side, symbol=None,
                  fresh: bool = False):
        return mirror_for(prop_sl, prop_tp, prop_side, getattr(
            self.mandate, "mirror_bracket_buffer_pct", 0.0),
            self.bracket_push(symbol, fresh=fresh))

    def bracket_push(self, symbol, *, fresh: bool = False) -> float:
        """How far past the prop's brackets the mirror's sit, in PRICE.

        **MEASURED IN THE HEDGE SYMBOL'S OWN SPREADS, NOT IN PERCENT.** The
        race the push prevents is one spread wide -- the two legs fire on
        opposite sides of it -- plus whatever the two brokers' quotes differ
        by. 0.01% of price is two spreads on gold and about one on GBPJPY,
        i.e. no protection there at all. `mirror_bracket_spreads` spreads is
        right on every symbol with nothing tuned per instrument; the percent
        stays as the floor (`mirrored_brackets`).

        A push that is right costs nothing on average: on a prop win the
        hedge runs on past the prop's exit and that run-on is booked apart
        (`runon_pnl`); on a prop loss the hedge banks its target `push -
        spread - gap` early, which is the margin and nothing more.

        **REMEMBERED PER SYMBOL** so the sweep wants the same brackets the
        open asked for. A new hedge (`fresh`) re-reads the spread; the sweep
        uses what was last read, or reads it once after a restart.
        """
        spreads = float(getattr(self.mandate, "mirror_bracket_spreads", 0.0)
                        or 0.0)
        if not symbol or spreads <= 0:
            return 0.0
        if fresh or symbol not in self._push:
            try:
                bid, ask = self.session.tick(symbol)
                if ask and bid and ask > bid:
                    self._push[symbol] = (float(ask) - float(bid))
            except Exception as exc:
                log.debug("no spread for %s: %s", symbol, exc)
        return spreads * self._push.get(symbol, 0.0)

    # ------------------------------------------------------------------ #
    # Event handling
    # ------------------------------------------------------------------ #
    def handle(self, ev: Event) -> list[Action]:
        match ev.kind:
            case Kind.PROP_ORDER_PLACED:
                return self._on_prop_order(ev)
            case Kind.PROP_ORDER_FILLED:
                return self._on_prop_filled(ev)
            case Kind.PROP_ORDER_CANCELLED:
                return self._on_prop_cancelled(ev)
            case Kind.PROP_MODIFIED:
                return self._on_prop_modified(ev)
            case Kind.PROP_CLOSED:
                return self._on_prop_closed(ev)
            case Kind.PROP_ACCOUNT_DISABLED:
                return self._on_account_disabled(ev)
            case Kind.PROP_SNAPSHOT:
                self.prop_live = set(ev.open_tickets) | set(ev.pending_tickets)
                self.prop_live_known = True
                if ev.lineage_id:
                    self.prop_live_by[str(ev.lineage_id)] = self.prop_live
                return []
            case Kind.HEDGE_CONFIRMED:
                return self._on_confirmed(ev)
            case Kind.HEDGE_CLOSE_REQUESTED:
                return self._on_close_requested(ev)
            case _:
                return []

    # -- opening ---------------------------------------------------------
    def _on_prop_order(self, ev: Event) -> list[Action]:
        """A prop order exists. Mirror it in whatever form it arrived in.

        Plan 6.0: entry style is OBSERVED, not configured. A pending is mirrored
        as a pending at the same price, which costs zero entry basis because both
        legs fill at the same number by construction. A market order is already
        filled by the time we see it, so it arrives as PROP_ORDER_FILLED instead
        and lands in `_on_prop_filled`.
        """
        if self.store.get_pair(ev.prop_ticket, ev.lineage_id):
            return []                                  # replay; already handled

        if ev.order_type is None or not ev.order_type.is_pending:
            return []                                  # market: wait for the fill

        return self._open(ev, at_price=ev.price, order_type=ev.order_type)

    def _on_prop_filled(self, ev: Event) -> list[Action]:
        """A prop position is live.

        Either we already rested a mirrored pending for it (nothing to do -- it
        will trigger at the same price), or this was a market entry we could not
        anticipate and we hedge now, at market, recording the basis.
        """
        existing = self.store.get_pair(ev.prop_ticket, ev.lineage_id)
        if existing:
            # **THE PAIR IS OVER AND THE PROP LEG IS NOT.** The mirror was
            # closed -- at its own stop, by the dead-man, by a margin
            # stop-out -- and this ticket has now filled against nothing. The
            # branch below only handles a pair still waiting for its mirror,
            # so this used to fall through to `return []` and the position ran
            # uncovered for the rest of its life, in silence.
            #
            # Reported, not re-hedged: hedging a position the market has
            # already left is a fresh cost against a mandate that was priced
            # for the first one, and re-hedging is off by decision.
            if existing.state in ("closed", "closing", "refused", "unhedged"):
                return [Action("naked", ev.prop_ticket, existing.hedge_ticket,
                               severity="critical",
                               detail=(f"this prop order filled after its "
                                       f"hedge was already {existing.state} - "
                                       f"the position is UNHEDGED and will "
                                       f"not be hedged automatically. Close "
                                       f"it by hand or accept the exposure"))]
            if existing.state == "pending":
                # **A PRICE THAT MOVED BETWEEN TWO POLLS AND FILLED IN THE
                # SAME ONE.** Normally this is the quiet case: our mirror is
                # resting at the prop order's own price and fills on its own,
                # and recording the prop fill is all that is needed for basis
                # to be measured once ours lands.
                #
                # But a resting order can be dragged and then reached inside
                # one 250ms interval, and then the diff reports only the fill
                # -- there is no longer a resting order for `_modify_events`
                # to compare. The two legs are both live, which is the
                # invariant, but they entered at different numbers and nothing
                # said so. `_recompute_basis` on the control host will show it
                # as basis; this says it at the moment it happens.
                moved = (ev.price is not None and existing.prop_entry is not None
                         and abs(ev.price - existing.prop_entry) > 1e-9)
                was = existing.prop_entry
                existing.prop_entry = ev.price
                self.store.upsert_pair(existing)
                if moved:
                    return [Action("refused", ev.prop_ticket,
                                   existing.hedge_ticket, severity="warning",
                                   detail=(f"the prop order was moved {was} -> "
                                           f"{ev.price} and filled before the "
                                           f"mirror could follow - both legs "
                                           f"are live, at different entries"))]
            return []

        return self._open(ev, at_price=None, order_type=OrderType.MARKET)

    def _open(self, ev: Event, *, at_price: float | None,
              order_type: OrderType) -> list[Action]:
        if not self.mandate.usable:
            # Plan 11: refuse, never guess K. The operator needs to know the prop
            # trade is unhedged -- that is a real exposure, not a quiet skip.
            return [Action("refused", ev.prop_ticket,
                           detail=f"mandate unusable: {self.mandate.why_not}",
                           severity="critical",
                           event=self._refusal(ev, self.mandate.why_not))]

        if (wrong := self._wrong_account()):
            return [Action("refused", ev.prop_ticket, detail=wrong,
                           severity="critical", event=self._refusal(ev, wrong))]

        # **THE FILL AND THE MANDATE MUST BE ABOUT THE SAME ATTEMPT.** Both
        # roles follow the control host independently, on their own refresh
        # clocks, so for up to one refresh interval after a lineage changes
        # the prop side can be stamping fills for the new attempt while this
        # side still holds the old one's K. Sizing from it would be a 2x
        # over-hedge in the common case -- a fresh eval1 (K ~72) mirrored at
        # the blown eval2's (~145) -- and an over-hedged failure pays out more
        # than was sunk, which turns blowing up into a profit.
        #
        # Refusing is loud, visible and recoverable: the next refresh clears
        # it. Guessing is silent and is not.
        mine = str(self.mandate.lineage_id or "")
        theirs = str(ev.lineage_id or "")
        if mine and theirs and mine != theirs:
            why = (f"this fill is for lineage {theirs} and the mandate is for "
                   f"{mine} - refusing rather than sizing from the wrong "
                   f"attempt's K")
            return [Action("refused", ev.prop_ticket, detail=why,
                           severity="critical", event=self._refusal(ev, why))]

        hedge_symbol = self.symbol_map.get(ev.symbol, ev.symbol)
        if self.symbol_map and ev.symbol not in self.symbol_map:
            # Only when a map EXISTS and omits this symbol. An empty map is a
            # legitimate deployment -- two brokers that spell the instrument the
            # same way need no translation, and the tests run that way.
            # Falling through to the prop's own name is a guess, and it is the
            # guess that produced "unknown symbol 'XAUUSDm'" -- a broker error
            # for what is actually a missing line of configuration. Say which.
            return [Action("refused", ev.prop_ticket, severity="critical",
                           detail=(f"no hedge symbol mapped for {ev.symbol!r}. "
                                   f"The control host's symbol map is "
                                   f"{self.symbol_map or '{}'} - add "
                                   f"{ev.symbol}:<name on the hedge broker> to "
                                   f"the factory policy"),
                           event=self._refusal(
                               ev, f"{ev.symbol} is not in the symbol map"))]
        try:
            spec = self.session.symbol_spec(hedge_symbol)
        except Exception as exc:
            return [Action("refused", ev.prop_ticket,
                           detail=f"symbol {hedge_symbol!r}: {exc}",
                           severity="critical", event=self._refusal(ev, str(exc)))]

        ref = at_price if at_price is not None else ev.price

        # A stop is no longer required to SIZE the hedge: lot-proportional
        # sizing mirrors the prop position lot for lot and the price move
        # cancels out (see sizing.lots_from_prop_lots). It is still required for
        # exit PARITY -- `hedge_tp = prop_sl` is what lets the hedge
        # self-terminate at the broker if this process dies. Without it the
        # pairing invariant rests on the agent being alive, with the dead-man as
        # the only backstop, so say so once per pair rather than silently.
        stop_points = (abs(ref - ev.sl) / spec.point
                       if ev.sl is not None and ref is not None else 0.0)

        # WHAT IS ALREADY ON THE BOOK, so the ceiling below is a limit on the
        # total rather than on one trade at a time. See `size_hedge`.
        # **A DAY-COUNT TRADE IS NOT A HEDGING PROBLEM.**
        #
        # Firms require a minimum number of trading days, so an account that
        # has already made its target still has to show up and trade. Those
        # trades are token-sized: at the current factor a 0.01-lot prop trade
        # asks for 0.0006 hedge lots against a 0.01 broker minimum, so nothing
        # can be placed -- and nothing should be, because one ounce of gold
        # cannot move a 10% max loss on a six-figure account.
        #
        # Left to `size_hedge` it came back "below broker minimum", which is a
        # REFUSAL: a critical alert, and a stage that `observe_stage_result`
        # then throws away as a friction sample. Four trading days would have
        # cost four criticals and the measurement.
        #
        # The threshold is on the PROP lots, not on the hedge that falls out
        # of them. "The hedge came out below the minimum" would also be true
        # of a large prop trade if K ever fell far enough, and that is real
        # exposure wearing the same shape.
        token_max = float(getattr(self.mandate, "token_trade_max_lots", 0.0) or 0.0)
        prop_lots = float(ev.volume or 0.0)
        if token_max > 0 and 0 < prop_lots <= token_max:
            why = (f"{prop_lots:g} prop lots is at or under the "
                   f"{token_max:g}-lot day-count threshold - recorded, not "
                   f"hedged")
            return [Action("token", ev.prop_ticket, detail=why,
                           severity="info",
                           event=Event(kind=Kind.HEDGE_TOKEN,
                                       source_role="hedge",
                                       prop_ticket=ev.prop_ticket,
                                       lineage_id=self.mandate.lineage_id,
                                       symbol=ev.symbol, volume=prop_lots,
                                       reason=why))]

        open_lots = self.open_hedge_lots(ev.symbol)

        # A NEW K MEANS THE OLD DUST IS NOT SPENDABLE. See `_carry`.
        lpp = float(self.mandate.lots_per_prop_lot or 0.0)
        line = str(self.mandate.lineage_id or "")
        carry, basis = self._carry.get(line, (0.0, lpp))
        if abs(basis - lpp) > 1e-12:
            carry = 0.0

        sizing = size_hedge(
            k_per_percent=self.mandate.k_per_percent,
            stop_distance_points=stop_points,
            spec=LotSpec(spec.min_lot, spec.max_lot, spec.lot_step,
                         spec.point_value, spec.contract_size),
            max_hedge_lots=min(self.max_hedge_lots, self.mandate.max_hedge_lots),
            prop_lots=float(ev.volume or 0.0),
            lots_per_prop_lot=lpp,
            prop_contract_size=ev.contract_size,
            already_open_lots=open_lots,
            carry=carry,
        )
        # Updated on EVERY outcome, including the refusals: each path decides
        # what it leaves behind, and a refusal that silently kept the old carry
        # would spend the same dust twice.
        self._carry[line] = (float(sizing.carry_out), lpp)
        if not sizing.ok:
            return [Action("refused", ev.prop_ticket, detail=sizing.refusal,
                           severity="critical",
                           event=self._refusal(ev, sizing.refusal))]

        # **CAN THE FLOAT CARRY IT, AS OPPOSED TO MAY IT?** A separate
        # question from the ceiling above, answered from the hedge account's
        # own equity by the control host. `capacity_action` decides what
        # happens next, and it is `warn` by default -- see
        # `Mandate.capacity_action` for why refusing is not obviously safer.
        thin = self._over_capacity(sizing.lots, open_lots, hedge_symbol)
        if thin and self.mandate.capacity_action == "refuse":
            why = f"{thin} - refusing, capacity_action is 'refuse'"
            return [Action("refused", ev.prop_ticket, detail=why,
                           severity="critical",
                           event=self._refusal(ev, why))]
        capacity_warning: list[Action] = []
        if thin:
            capacity_warning = [Action(
                "refused", ev.prop_ticket, severity="warning",
                detail=(f"{thin}. Hedging anyway: an uncovered prop trade is "
                        f"the exposure this system exists to remove. Set "
                        f"capacity_action to 'refuse' on the policy to make "
                        f"this a hard no"))]

        hedge_side = ev.side.opposite
        h_sl, h_tp = self._brackets(ev.sl, ev.tp, ev.side, hedge_symbol,
                                    fresh=True)

        # **A PROP TRADE WITH NO STOP IS A HEDGE WITH NO BRACKETS, AND THAT
        # WAS NEVER ONCE SAID OUT LOUD.** The comment above `stop_points`
        # promises this -- "say so once per pair rather than silently" -- and
        # nothing said it.
        #
        # It is how this account actually trades. Prop 2129870098, 27 Oct:
        # filled 15:00:56.299 at market with no sl and no tp, hedged
        # 15:00:56.533 with `mirrored_brackets(None, None)` -> (None, None),
        # and the stop appeared at 15:01:06.157 -- ten seconds later, followed
        # by two more modifications. For those ten seconds:
        #
        #   * exit parity did not exist. `hedge_tp = prop_sl` is the property
        #     that lets the hedge self-terminate AT THE BROKER if this process
        #     dies, and there was nothing for it to terminate at.
        #   * the hedge had no stop loss of its own at all. One lot of gold,
        #     unbracketed, on a float of about 1,360.
        #
        # The window is not bounded by anything in this system -- it is
        # however long the trader takes to set the stop. `_on_prop_modified`
        # mirrors it the moment it lands, which is the remedy; this is the
        # notice, and it fires once because `_open` runs once per pair.
        unbracketed = []
        if ev.sl is None:
            unbracketed = [Action(
                "refused", ev.prop_ticket, severity="warning",
                detail=("the prop trade has NO STOP, so the mirror is going "
                        "on with no TP and no SL: there is no exit parity and "
                        "the hedge cannot self-terminate at the broker if "
                        "this agent dies. It is mirrored the moment a stop "
                        "appears on the prop leg"))]

        pair = Pair(
            prop_ticket=ev.prop_ticket, symbol=hedge_symbol,
            prop_side=ev.side, hedge_side=hedge_side, order_type=order_type,
            lots=sizing.lots, k_at_open=self.mandate.k_per_percent,
            lineage_id=self.mandate.lineage_id,
            prop_entry=ev.price, prop_sl=ev.sl, prop_tp=ev.tp,
            hedge_sl=h_sl, hedge_tp=h_tp, state="refused",
            detect_latency_ms=(_now() - ev.at).total_seconds() * 1000.0,
        )

        if not self.execute:
            # Phase 0. Everything above is real; only the send is withheld, so
            # shadow mode measures the system rather than a sketch of it.
            pair.state = "closed"
            pair.note = "shadow: not sent"
            self.store.upsert_pair(pair)
            return [Action("refused", ev.prop_ticket, detail="shadow mode",
                           severity="info")]

        if self.require_confirm:
            # Held, not dropped. Everything the send needs is on the pair --
            # lots, side, brackets, order type and the prop's own entry price --
            # so `_on_confirmed` sends exactly what was shown, not a re-derivation.
            pair.state = "pending"
            pair.note = "awaiting operator confirmation"
            self.store.upsert_pair(pair)
            return [Action("refused", ev.prop_ticket,
                           detail=f"held for confirmation: {hedge_side.value} "
                                  f"{sizing.lots} {hedge_symbol}",
                           severity="warning",
                           event=Event(kind=Kind.HEDGE_HELD, source_role="hedge",
                                       prop_ticket=ev.prop_ticket,
                                       lineage_id=self.mandate.lineage_id,
                                       symbol=hedge_symbol, side=hedge_side,
                                       order_type=order_type, volume=sizing.lots,
                                       price=ev.price, sl=h_sl, tp=h_tp,
                                       reason="awaiting operator confirmation"))]

        if (short := self._margin_short(pair)):
            # Asked BEFORE the send, because the answer is knowable and a
            # rejected order is a prop trade uncovered for as long as it takes
            # to notice. `unhedged`, so the guard keeps trying.
            pair.state = "unhedged"
            pair.note = short
            self.store.upsert_pair(pair)
            return [Action("refused", ev.prop_ticket, severity="critical",
                           detail=f"{short} - PROP TRADE IS UNHEDGED, retrying",
                           event=self._refusal(ev, short))]

        sent_at = _now()
        if order_type.is_pending:
            # LIMIT <-> STOP as well as the side: same price, same direction of
            # approach, opposite side. See sizing.mirrored_order_type.
            res = self.session.place_pending(
                symbol=hedge_symbol, side=hedge_side,
                order_type=mirrored_order_type(order_type),
                lots=sizing.lots, price=at_price, sl=h_sl, tp=h_tp,
                comment=f"ph:{ev.prop_ticket}")
        else:
            res = self.session.place_market(
                symbol=hedge_symbol, side=hedge_side, lots=sizing.lots,
                sl=h_sl, tp=h_tp, comment=f"ph:{ev.prop_ticket}")

        if not res.ok:
            # See `place_from_pair`: a transient no leaves the pair in a LIVE
            # state so `PairGuard` keeps trying. `refused` is for the answers
            # that will not change.
            transient = res.retryable or res.venue_shut
            pair.state = "unhedged" if transient else "refused"
            pair.note = f"send failed: {res.comment} (retcode {res.retcode})"
            self.store.upsert_pair(pair)
            return [Action("refused", ev.prop_ticket,
                           detail=(f"{pair.note} - PROP TRADE IS UNHEDGED"
                                   + (", retrying" if transient else "")),
                           severity="critical",
                           event=self._refusal(ev, pair.note))]

        pair.hedge_ticket = res.ticket
        pair.hedge_entry = res.price
        pair.state = "pending" if order_type.is_pending else "open"
        pair.opened_at = sent_at.isoformat()
        pair.fill_latency_ms = (_now() - sent_at).total_seconds() * 1000.0
        pair.note = None
        if pair.prop_entry and pair.hedge_entry:
            pair.basis_points = basis_points(pair.prop_entry, pair.hedge_entry,
                                             spec.point)
        self.store.upsert_pair(pair)

        actions = [Action("placed", ev.prop_ticket, res.ticket,
                          detail=f"{hedge_side.value} {sizing.lots} "
                                 f"{hedge_symbol} @ {res.price}",
                          event=Event(kind=Kind.HEDGE_PLACED,
                                      source_role="hedge",
                                      prop_ticket=ev.prop_ticket,
                                      hedge_ticket=res.ticket,
                                      lineage_id=self.mandate.lineage_id,
                                      symbol=hedge_symbol, side=hedge_side,
                                      order_type=order_type, volume=sizing.lots,
                                      price=res.price, sl=h_sl, tp=h_tp,
                                      basis_points=pair.basis_points,
                                      detect_latency_ms=pair.detect_latency_ms,
                                      fill_latency_ms=pair.fill_latency_ms))]

        actions += unbracketed + capacity_warning
        if pair.basis_points and pair.basis_points > self.basis_alert_points:
            loose = (f"basis {pair.basis_points:.0f} pts over "
                     f"{self.basis_alert_points:.0f} - hedge is loose")
            if self.on_basis_blowout == "close_both":
                # Close the hedge and tell the operator to close the prop leg --
                # which we cannot touch (plan 4.3). This LEAVES A WINDOW in which
                # the prop trade is unhedged, and that is why `alert` is the
                # default: a loose hedge is still a hedge, and closing one leg is
                # the state the pairing invariant exists to forbid.
                actions += self._close_hedge(pair, f"basis blowout: {loose}")
                actions.append(Action(
                    "naked", ev.prop_ticket, res.ticket, severity="critical",
                    detail=(f"{loose}. Hedge CLOSED per on_basis_blowout; the prop "
                            f"trade is now unhedged - close it by hand.")))
            else:
                actions.append(Action(
                    "refused", ev.prop_ticket, res.ticket, severity="warning",
                    detail=loose))
        return actions

    def _on_confirmed(self, ev: Event) -> list[Action]:
        """The operator released a held hedge. Send it now.

        Phase 1 exists so a person sees every size before it reaches a broker.
        The cost is that time passes between sizing and sending, and two things
        can change in it:

        * **The prop leg may be gone.** Sending then creates a naked directional
          position -- strictly worse than never hedging. Refused.
        * **Price has moved.** For a mirrored PENDING that is harmless: it rests
          at the prop order's own price either way. For a MARKET hedge the extra
          basis is real, and it is recorded rather than hidden, because that
          number is what decides whether Phase 2 is worth switching on.

        Lots are NOT re-derived here. They were sized against the stop distance
        when the trade appeared, and the stop has not moved -- re-sizing against
        a newer K would mean the operator approved one number and a different one
        was sent.
        """
        pair = self.store.get_pair(
            ev.prop_ticket, ev.lineage_id or ev.extra.get("account_id"))
        if pair is None:
            return [Action("refused", ev.prop_ticket, severity="warning",
                           detail="confirmed, but this agent has no record of it")]
        if (pair.state not in ("pending", "refused", "unhedged")
                or pair.hedge_ticket):
            return []                                   # already sent, or replayed
        return self.place_from_pair(pair, note="released by the operator")

    def place_from_pair(self, pair: Pair, *, note: str) -> list[Action]:
        """Send the hedge this pair already describes.

        **NOTHING IS RE-DERIVED HERE.** Lots, side, order type, brackets and
        the prop's own entry price were all settled when the trade appeared,
        and re-sizing against a newer K would mean sending something other than
        what was decided -- the operator approved one number in Phase 1, and
        the guard is retrying one specific hedge in Phase 2, not inventing a
        new one.

        Two callers, and they are the same job: the operator releasing a held
        hedge, and `PairGuard` retrying one the broker would not take. The
        second used not to exist, which is how a single requote turned into a
        prop position that ran uncovered for its whole life.
        """
        live, known = self.prop_live, self.prop_live_known
        if pair.lineage_id and self.prop_live_by:
            live = self.prop_live_by.get(str(pair.lineage_id))
            known = live is not None
        if known and pair.prop_ticket not in live:
            self.store.set_state(pair, "closed",
                                 "too late: the prop leg had already gone")
            return [Action("refused", pair.prop_ticket, severity="warning",
                           detail=("the prop trade closed before this hedge "
                                   "could be sent - NOT sent, that would be a "
                                   "naked position"))]

        if not self.execute:
            return [Action("refused", pair.prop_ticket, detail="shadow mode")]

        if (wrong := self._wrong_account()):
            pair.state = "refused"           # a decision, not a transient
            pair.note = wrong
            self.store.upsert_pair(pair)
            return [Action("refused", pair.prop_ticket, detail=wrong,
                           severity="critical")]

        if (short := self._margin_short(pair)):
            # NOT `refused`. The broker is not saying no for ever -- it is
            # saying no at 15:29 on a payrolls Friday, and at 15:36 the same
            # order goes through. See `_margin_short`.
            #
            pair.state = "unhedged"
            pair.note = short
            self.store.upsert_pair(pair)
            return [Action("refused", pair.prop_ticket, severity="critical",
                           detail=f"{short} - PROP TRADE IS UNHEDGED, retrying",
                           event=self._refusal_for(pair, short))]

        sent_at = _now()
        if pair.order_type.is_pending:
            res = self.session.place_pending(
                symbol=pair.symbol, side=pair.hedge_side,
                order_type=mirrored_order_type(pair.order_type),
                lots=pair.lots, price=pair.prop_entry,
                sl=pair.hedge_sl, tp=pair.hedge_tp,
                comment=f"ph:{pair.prop_ticket}")
        else:
            res = self.session.place_market(
                symbol=pair.symbol, side=pair.hedge_side, lots=pair.lots,
                sl=pair.hedge_sl, tp=pair.hedge_tp,
                comment=f"ph:{pair.prop_ticket}")

        if not res.ok:
            # **A TRANSIENT NO IS NOT A DECISION.** `retryable` has existed on
            # `OrderResult` since the beginning, fully documented, and was
            # called by nothing: every failed send wrote `refused`, which is
            # not a live state, so the guard never looked at the pair again.
            # One requote and the prop trade was uncovered for the rest of its
            # life, with a single critical line in a log as the only trace.
            transient = res.retryable or res.venue_shut
            pair.state = "unhedged" if transient else "refused"
            pair.note = f"send failed: {res.comment} (retcode {res.retcode})"
            self.store.upsert_pair(pair)
            return [Action("refused", pair.prop_ticket, severity="critical",
                           detail=(f"{pair.note} - PROP TRADE IS UNHEDGED"
                                   + (", retrying" if transient else "")),
                           event=self._refusal_for(pair, pair.note))]

        pair.hedge_ticket = res.ticket
        pair.hedge_entry = res.price
        pair.state = "pending" if pair.order_type.is_pending else "open"
        pair.opened_at = sent_at.isoformat()
        pair.fill_latency_ms = (_now() - sent_at).total_seconds() * 1000.0
        pair.note = note
        try:
            spec = self.session.symbol_spec(pair.symbol)
            if pair.prop_entry and pair.hedge_entry:
                pair.basis_points = basis_points(pair.prop_entry, pair.hedge_entry,
                                                 spec.point)
        except Exception:
            pass
        self.store.upsert_pair(pair)
        return [Action("placed", pair.prop_ticket, res.ticket,
                       detail=(f"{note}: {pair.hedge_side.value} {pair.lots} "
                               f"{pair.symbol} @ {res.price}"),
                       event=Event(kind=Kind.HEDGE_PLACED, source_role="hedge",
                                   prop_ticket=pair.prop_ticket,
                                   hedge_ticket=res.ticket,
                                   lineage_id=pair.lineage_id, symbol=pair.symbol,
                                   side=pair.hedge_side, order_type=pair.order_type,
                                   volume=pair.lots, price=res.price,
                                   sl=pair.hedge_sl, tp=pair.hedge_tp,
                                   basis_points=pair.basis_points,
                                   detect_latency_ms=pair.detect_latency_ms,
                                   fill_latency_ms=pair.fill_latency_ms))]

    #: How much of the free margin one hedge may consume. The rest is the room
    #: the float needs to survive the move the hedge is there to absorb --
    #: an order that is affordable to the last cent is one adverse tick from a
    #: margin call on the account that is supposed to be the safety net.
    margin_safety_share: float = 0.5

    def open_hedge_lots(self, symbol: str | None = None) -> float:
        """Hedge lots this agent currently has at the broker.

        Read off the pair map rather than off the terminal, because this is
        asked on the path between a fill and a hedge order and the map is a
        local SQLite read. It is also the conservative reading: a pair in
        `closing`, or one being held through the naked grace in `PairGuard`
        branch 2, still counts -- so the ceiling errs towards less exposure,
        which is the direction to err in.
        """
        # **PER SYMBOL WHEN ONE IS NAMED.** A lot is not a unit across
        # instruments -- one lot of USTEC is a fifteenth of a lot of gold in
        # money -- so summing 4.80 GBPJPY with 0.60 gold against one gold-sized
        # ceiling refused a USTEC hedge on a book that was nowhere near full.
        # Both sides go through the map, so XAUUSD and GOLD are one bucket.
        want = self.symbol_map.get(symbol, symbol) if symbol else None
        try:
            return round(sum(float(p.lots or 0.0)
                             for p in self.store.live_pairs()
                             if p.hedge_ticket is not None
                             and (want is None or self.symbol_map.get(
                                 p.symbol, p.symbol) == want)), 2)
        except Exception as exc:
            log.debug("cannot total the open hedge lots: %s", exc)
            return 0.0

    def _notional(self, symbol: str, lots: float, price: float) -> float:
        """Account money a position is worth: lots x the broker's money per
        1.00 of price x price. Tick value, not contract size, so it is right
        whatever currency the symbol is quoted in."""
        spec = self.session.symbol_spec(symbol)
        pv, pt = float(spec.point_value or 0.0), float(spec.point or 0.0)
        per = pv / pt if pv > 0 and pt > 0 else float(spec.contract_size or 0.0)
        return float(lots) * per * float(price)

    def _over_capacity_money(self, lots: float, symbol: str) -> str | None:
        cap = float(getattr(self.mandate, "capacity_notional", 0.0) or 0.0)
        if cap <= 0:
            return None
        try:
            held = sum(self._notional(p.symbol, p.volume, p.price_open)
                       for p in self.session.positions())
            bid, ask = self.session.tick(symbol)
            new = self._notional(symbol, lots, ask or bid)
        except Exception as exc:                    # noqa: BLE001
            log.debug("cannot price the capacity in money: %s", exc)
            return None
        if held + new <= cap:
            return ""
        return (f"{held + new:,.0f} of hedge notional would be open "
                f"({held:,.0f} already + {new:,.0f} now) against a float that "
                f"carries {cap:,.0f} - THE HEDGE ACCOUNT IS THE SAFETY NET AND "
                f"IT IS TOO THIN FOR THIS SIZE")

    def _over_capacity(self, lots: float, open_lots: float,
                       symbol: str | None = None) -> str | None:
        """Would this hedge take the book past what the float can carry?

        The ceiling arrives on the mandate (`Mandate.capacity_lots`) because
        it is derived from the hedge account's equity and the control host is
        where the equity is known for certain. 0 means the host said nothing,
        and a limit nobody set is not a limit.
        """
        # In money first: a lot is not a unit across instruments. "" means
        # priced and fine; None means it could not be priced in money.
        if symbol:
            money = self._over_capacity_money(lots, symbol)
            if money is not None:
                return money or None
        cap = float(self.mandate.capacity_lots or 0.0)
        if cap <= 0:
            return None
        total = round(float(open_lots) + float(lots), 2)
        if total <= cap:
            return None
        return (f"{total:.2f} hedge lots would be open ({open_lots:.2f} "
                f"already + {lots:.2f} now) against a float that carries "
                f"{cap:.2f} - THE HEDGE ACCOUNT IS THE SAFETY NET AND IT IS "
                f"TOO THIN FOR THIS SIZE")

    def _margin_short(self, pair: Pair) -> str | None:
        """Can this account afford the order about to be sent?

        **THE BROKER IS ASKED, NOT THE LEVERAGE.** Exness caps new XAU/XAG at
        1:200 from 15 minutes before a high-impact release to 5 minutes after,
        and it does it by raising the margin requirement -- the account goes on
        reporting leverage 2000 throughout. One lot of gold at 4,057 costs
        202.85 at 1:2000 and 2,028.50 at 1:200; this float carries about 1,160
        of free margin, so inside a news window the hedge it places every day
        cannot be placed at all.

        Finding out by sending is the expensive way: the rejection is a
        critical, the prop trade is uncovered either way, and before
        `place_from_pair` learned to retry it was uncovered permanently.
        Asking first costs one local IPC call.

        A question that cannot be ASKED is not a no. An unknown symbol, a
        missing tick or a terminal that went away all return None, and
        refusing to hedge on that basis would be the check causing the harm it
        exists to prevent -- so the send goes ahead and the broker answers.
        """
        try:
            need = self.session.margin_for(pair.symbol, pair.hedge_side,
                                           pair.lots)
            free = float(self.session.account().margin_free or 0.0)
        except Exception as exc:
            log.debug("cannot price the margin for %s: %s", pair.prop_ticket, exc)
            return None
        if need is None or need <= 0:
            return None
        # **ONLY WHEN THE BROKER WOULD REJECT IT ANYWAY.** This used to
        # withhold the send at `free * margin_safety_share`, which is a
        # different and much stronger claim: it would hold back a hedge the
        # broker was perfectly willing to take, on this process's own opinion
        # about how much room a float should keep. That is not monitoring, it
        # is a veto -- and a veto that is wrong leaves a prop trade uncovered
        # for the sake of a policy nobody asked for.
        #
        # So the send is withheld only when the order CANNOT be filled: the
        # margin exceeds what the account has. Sending that is a guaranteed
        # rejection and a guaranteed critical; not sending it is the same
        # outcome without the noise, and the pair is retried either way.
        #
        # Thin headroom -- `need` over the safety share but under `free` -- is
        # still worth saying, and it is said on the hedge gate where it belongs:
        # a thing to look at, not a thing that stops an order.
        if need <= free:
            return None
        return (f"the hedge broker wants {need:,.2f} margin for {pair.lots} "
                f"{pair.symbol} and this account has {free:,.2f} free. "
                f"Leverage is restricted right now - a news window, the daily "
                f"break, or the float is too thin for this size")

    def _refusal_for(self, pair: Pair, why: str) -> Event:
        """A refusal built from the pair rather than from a triggering event --
        the guard's retries have no event to quote."""
        return Event(kind=Kind.HEDGE_REFUSED, source_role="hedge",
                     prop_ticket=pair.prop_ticket,
                     lineage_id=pair.lineage_id or self.mandate.lineage_id,
                     symbol=pair.symbol, volume=pair.lots, reason=why)

    # -- the prop leg changing or going away -----------------------------
    def _on_prop_modified(self, ev: Event) -> list[Action]:
        """The prop order changed. The mirror changes with it, inverted.

        Brackets swap. The PRICE does not -- a mirrored pending rests at the
        prop order's own price, and that is the whole reason a pending is
        mirrored as a pending (plan 6.2). So when the trader drags a resting
        prop order, all three have to follow, or the two legs end up resting at
        different levels and the market can reach one without the other.

        What the leg actually IS decides what can be asked of it, and the
        broker is asked rather than the pair record: a mirror that has already
        triggered is a position, and a position's entry is history.
        """
        pair = self.store.get_pair(ev.prop_ticket, ev.lineage_id)
        if not pair or pair.hedge_ticket is None or pair.state not in ("open", "pending"):
            return []

        h_sl, h_tp = self._brackets(ev.sl, ev.tp, pair.prop_side,
                                    pair.symbol)
        resting = self._leg_is_resting(pair)
        # Only a resting order has a price to move. `ev.price` is set on every
        # modification of a PENDING order and never on a position's, so this is
        # None for the ordinary trailing-stop case.
        new_price = ev.price if (resting and ev.price is not None) else None
        price_moved = (new_price is not None and pair.prop_entry is not None
                       and abs(new_price - pair.prop_entry) > 1e-9)

        if (h_sl, h_tp) == (pair.hedge_sl, pair.hedge_tp) and not price_moved:
            # Nothing to ask for. This is also what makes a REPLAYED
            # modification safe now that the dedupe key no longer swallows one
            # -- and it is a better guarantee, because it is checked against
            # what the mirror holds rather than against what we have seen.
            return []

        # **THE PROP ORDER MOVED AND OURS CANNOT FOLLOW IT.** The mirror has
        # already filled, so the prop leg will enter somewhere our leg did not.
        # It is still a hedge -- same size, opposite side -- so it is not an
        # emergency, but entry parity is gone and the number belongs on the
        # record rather than in nobody's head. Worse, if that prop order is
        # then cancelled we are holding a position with no counterpart, which
        # is why `_on_prop_cancelled` now closes a triggered mirror.
        drift = []
        if (ev.price is not None and not resting and pair.order_type.is_pending
                and pair.prop_entry is not None
                and abs(ev.price - pair.prop_entry) > 1e-9):
            drift = [Action("refused", ev.prop_ticket, pair.hedge_ticket,
                            severity="warning",
                            detail=(f"the prop order moved {pair.prop_entry} -> "
                                    f"{ev.price} after this mirror had already "
                                    f"triggered - the legs now enter at "
                                    f"different prices and entry parity is "
                                    f"gone. The hedge is still the right size "
                                    f"and side."))]
            pair.prop_entry = ev.price
            self.store.upsert_pair(pair)

        if not self.execute:
            return drift

        res = self.session.modify(pair.hedge_ticket, sl=h_sl, tp=h_tp,
                                  price=new_price)
        if res.ok:
            pair.prop_sl, pair.prop_tp = ev.sl, ev.tp
            pair.hedge_sl, pair.hedge_tp = h_sl, h_tp
            moved = ""
            if price_moved:
                # Both legs rest at the same number again, so the entry basis
                # a mirrored pending is built to have is zero again.
                pair.prop_entry = pair.hedge_entry = new_price
                pair.basis_points = 0.0
                moved = f" price -> {new_price}"
            self.store.upsert_pair(pair)
            return drift + [
                Action("placed", ev.prop_ticket, pair.hedge_ticket,
                       detail=f"brackets -> sl {h_sl} tp {h_tp}{moved}")]

        # **A FAILED MIRROR IS NOT A WARNING AND IT IS NOT OVER.** This used to
        # log one warning and forget the whole thing: the pair kept the old
        # brackets, nothing retried, and the hedge was left self-terminating at
        # a price the prop trade had abandoned -- which is exit parity, the
        # property that makes this safe to run on two hosts at all.
        #
        # So the prop's new truth is RECORDED even though the send failed. The
        # pair then says, durably, "the prop is here and the mirror is there",
        # PairGuard sees the disagreement on its next sweep and keeps trying
        # with a back-off, and this line says so at the severity it deserves.
        pair.prop_sl, pair.prop_tp = ev.sl, ev.tp
        if price_moved:
            pair.prop_entry = new_price
        pair.note = f"mirror failed: {res.comment}"
        self.store.upsert_pair(pair)
        asked = f"sl {h_sl} tp {h_tp}" + (f" price {new_price}"
                                          if new_price is not None else "")
        return drift + [
            Action("refused", ev.prop_ticket, pair.hedge_ticket,
                   severity="critical",
                   detail=(f"could not move the mirror to {asked}: "
                           f"{res.comment}. EXIT PARITY IS LOST until this "
                           f"lands - PairGuard will keep trying."))]

    def _leg_is_resting(self, pair: Pair) -> bool:
        """Is this hedge leg still a resting ORDER, or is it a POSITION?

        **ASK THE BROKER, DO NOT READ THE STATE.** `pair.state` stays
        `pending` from the moment a mirrored order is placed, and nothing ever
        moved it on when that order triggered -- the state described how the
        pair was BORN, not what it is. Every caller below then did the wrong
        thing to a filled position; see `_close_hedge`.

        A read that fails falls back to the state, which is the old behaviour
        and is better than a confident guess: both `cancel` and `close` are
        idempotent, so the wrong choice on a leg that is already gone is
        harmless, and the right choice on a leg that is still there matters.
        """
        if pair.hedge_ticket is None:
            return False
        try:
            if any(p.ticket == pair.hedge_ticket
                   for p in self.session.positions()):
                return False
            if any(o.ticket == pair.hedge_ticket
                   for o in self.session.pending_orders()):
                return True
        except Exception as exc:
            log.debug("cannot tell what leg %s is: %s", pair.hedge_ticket, exc)
        return pair.state == "pending"

    def _on_close_requested(self, ev: Event) -> list[Action]:
        """The operator asked for this mirror to be closed, from the page.

        **THE DOOR THAT DID NOT EXIST.** A hedge could be closed by its
        brackets, by the dead man, or by somebody opening a VNC session to the
        terminal -- and the last one is what this control plane exists to
        replace. It matters more now that a mirror outlives its prop leg by
        default: there is routinely a position open that nothing on the page
        could act on.

        Idempotent by state, not by the event: `factory_event` dedupes
        delivery on its key, but a replay after a restart would still arrive,
        and asking a broker to close a position that is already gone is an
        error that reads like a fault.
        """
        pair = self.store.get_pair(
            ev.prop_ticket, ev.lineage_id or ev.extra.get("account_id"))
        if not pair or pair.hedge_ticket is None:
            return []
        if pair.state in ("closed", "closing"):
            return []
        return self._close_hedge(pair, ev.reason or "closed from the dashboard")

    def _on_prop_closed(self, ev: Event) -> list[Action]:
        """The prop leg is gone, or partly gone. Match it."""
        pair = self.store.get_pair(ev.prop_ticket, ev.lineage_id)
        if not pair or pair.hedge_ticket is None:
            return []

        partial = (ev.volume_closed is not None and ev.volume is not None
                   and ev.volume_closed < ev.volume)
        if partial:
            share = ev.volume_closed / ev.volume
            lots = self._to_step(pair.symbol, pair.lots * share)
            if lots <= 0:
                return []
            return self._reduce_hedge(
                pair, lots, f"partial: {lots} lots to match prop")

        # **THE MIRROR IS NOT UNWOUND WITH THE PROP LEG, BY DEFAULT.**
        #
        # Closing it at market was the old behaviour and it is still available
        # -- `hedge_closes_with_prop` on the policy -- but the operator's
        # decision is to leave it on its own brackets. Its downside is already
        # bounded by the stop that is sitting at the broker, and if price turns
        # back it can still reach its take-profit.
        #
        # What this costs is the ARITHMETIC, not the money: K describes a
        # mirror, and a position with nothing left to mirror is not part of
        # that. So the hedge's price at this moment is reported with the close
        # and the control host books everything after it separately -- see
        # `mirror_exit` and `runon_pnl`.
        if getattr(self.mandate, "hedge_closes_with_prop", False):
            return self._close_hedge(pair, "prop position closed")

        px = None
        try:
            bid, ask = self.session.tick(pair.symbol)
            # The price this leg would CLOSE at: a short buys back at the ask,
            # a long sells at the bid. Using the wrong one would put the whole
            # spread into `runon_pnl` on every pair.
            px = ask if pair.hedge_side is Side.SELL else bid
        except Exception as exc:
            # A price we could not read is not a reason to do anything else.
            # The host treats a missing `mirror_price` as "no run-on", which
            # is the old accounting and the right answer when nothing runs on.
            log.debug("no mirror price for %s: %s", pair.prop_ticket, exc)
        # **THE MIRROR'S RESULT IN MONEY, FROM THE BROKER.** The host used to
        # turn `mirror_price` into money with a contract size of 100 and no
        # currency conversion -- right for gold, and on GBPJPY it booked a
        # 736 USD mirror as 119.04. The open position's own `profit` is the
        # broker's figure at this price, in the account currency, for any
        # symbol. Same basis as `closed_pnl` (commission and swap excluded).
        mirror_pnl = None
        try:
            for p in self.session.positions(pair.symbol):
                if p.ticket == pair.hedge_ticket:
                    mirror_pnl = float(p.profit)
                    break
        except Exception as exc:
            log.debug("no mirror profit for %s: %s", pair.prop_ticket, exc)
        return [Action(
            "ran_on", pair.prop_ticket, severity="info",
            detail=(f"prop leg closed; the mirror is left on its brackets "
                    f"(sl {pair.hedge_sl}, tp {pair.hedge_tp})"),
            event=Event(kind=Kind.HEDGE_RAN_ON, source_role="hedge",
                        prop_ticket=pair.prop_ticket,
                        lineage_id=pair.lineage_id or self.mandate.lineage_id,
                        symbol=pair.symbol,
                        extra={"mirror_price": px,
                               "mirror_pnl": mirror_pnl}))]

    def _to_step(self, symbol: str, lots: float) -> float:
        """A volume the broker will accept, rounded DOWN to its own step.

        `round(x, 2)` was hardcoded here, which is correct for gold today and
        wrong the moment a symbol with a 0.1 step appears -- and rounding to
        NEAREST is the wrong direction besides. A partial reduction that
        rounds UP sheds more hedge than the prop leg shed, leaving the pair
        UNDER-hedged; rounding down leaves it marginally over, which is the
        error the final close then clears. Everywhere else in this system
        rounds volume down for the same family of reasons -- see
        `sizing.size_hedge`.
        """
        try:
            step = float(self.session.symbol_spec(symbol).lot_step or 0.0)
        except Exception as exc:
            log.debug("no lot step for %s: %s", symbol, exc)
            step = 0.0
        if step <= 0:
            return round(float(lots), 2)
        return round(floor(float(lots) / step) * step, 8)

    def _reduce_hedge(self, pair: Pair, lots: float, why: str) -> list[Action]:
        """Shed `lots` from the hedge, and **believe the broker, not the
        arithmetic.**

        This read:

            if self.execute:
                self.session.close(pair.hedge_ticket, lots=lots)
            pair.lots = round(pair.lots - lots, 2)

        The result was not checked. A requote, a shut venue or a busy server
        left the position at the broker completely unchanged while the record
        said it had shrunk -- so from that moment the agent believed it held
        less hedge than it did. That is the OVER-hedged direction, which is
        the one that matters: an over-hedged failure pays out more than was
        sunk, which turns blowing up into a profit and breaks the invariant
        the whole model rests on. And the eventual full close was sized from
        the wrong figure, so the discrepancy survived the pair.

        Nothing reconciled it either: `_reconcile_mirror` compares price and
        brackets, never volume.

        So `pair.lots` moves only on a yes. A no is recorded on the pair as
        `reduce_lots` -- lots the hedge owes -- and `PairGuard` retries it on
        the same back-off ladder as every other unfinished job.
        """
        if not self.execute:
            pair.lots = max(0.0, self._to_step(pair.symbol, pair.lots - lots))
            self.store.upsert_pair(pair)
            return [Action("closed", pair.prop_ticket, pair.hedge_ticket,
                           detail=f"shadow: {why}")]

        res = self.session.close(pair.hedge_ticket, lots=lots)
        if not res.ok:
            pair.reduce_lots = round(float(pair.reduce_lots or 0.0) + lots, 2)
            self.store.upsert_pair(pair)
            shut = res.venue_shut
            return [Action("waiting" if shut else "refused",
                           pair.prop_ticket, pair.hedge_ticket,
                           severity="warning" if shut else "critical",
                           detail=(f"could not shed {lots} lots ({why}): "
                                   f"{res.comment}. The hedge is OVER-SIZED "
                                   f"against the remaining prop position by "
                                   f"that much until this lands - PairGuard "
                                   f"will keep trying"))]

        pair.lots = max(0.0, self._to_step(pair.symbol, pair.lots - lots))
        pair.reduce_lots = 0.0
        self.store.upsert_pair(pair)
        if pair.lots <= 0:
            # The reduction took the whole thing. Nothing is left at the
            # broker, so the pair is settled rather than half-open -- and
            # `_close_hedge` is what books the P&L and tells the control host.
            return self._close_hedge(pair, f"{why} - nothing left to hedge")
        return [Action("closed", pair.prop_ticket, pair.hedge_ticket,
                       detail=why)]

    def _on_prop_cancelled(self, ev: Event) -> list[Action]:
        """The prop order will never become a trade. Neither may ours.

        Two cases, and only the first was handled:

        * **Our mirror is still resting.** Cancel it. A resting hedge for a
          trade that will never happen is a naked position waiting to be
          triggered.
        * **Our mirror has already triggered.** It is a POSITION now, and
          cancelling a position is not a thing -- `cancel` answers "order
          already gone", truthfully, and the pair was marked closed over a
          live unhedged trade. The two legs rest at the same price but at
          different brokers, so one filling without the other is a spread
          apart, not a freak event. It has to be CLOSED, and it has real P&L
          that belongs on the books, which is what `_close_hedge` is for.
        """
        pair = self.store.get_pair(ev.prop_ticket, ev.lineage_id)
        if not pair or pair.hedge_ticket is None:
            return []
        if pair.state not in ("pending", "open"):
            return []

        if not self._leg_is_resting(pair):
            return self._close_hedge(
                pair, "the prop order was cancelled but this mirror had "
                      "already triggered - closing a position with no "
                      "counterpart")

        if self.execute:
            self.session.cancel(pair.hedge_ticket)
        self.store.set_state(pair, "closed", "prop pending cancelled")
        # **AND TELL THE CONTROL HOST.** An `Action` with no `event` never
        # leaves this process. Cancelling the mirror WAS the job, and the only
        # record of it was a line in this agent's own log -- so on the host the
        # pair kept its hedge ticket and its live state indefinitely. Two
        # cancelled orders from 26 October were still drawn as open positions
        # in Live pairs a day later, still counted against `max_lots`, and
        # still read as covered by the naked check.
        #
        # HEDGE_CLOSED at 0.00 is the literal truth for an order that never
        # traded, and `pnl_source` says `cancelled` rather than `none` so it is
        # not mistaken for a hedge nobody managed to measure -- that alert
        # exists for a real position whose P&L was lost, and firing it here
        # would teach the operator to ignore it.
        return [Action("cancelled", ev.prop_ticket, pair.hedge_ticket,
                       detail="prop pending cancelled",
                       event=Event(kind=Kind.HEDGE_CLOSED, source_role="hedge",
                                   prop_ticket=ev.prop_ticket,
                                   hedge_ticket=pair.hedge_ticket,
                                   lineage_id=pair.lineage_id,
                                   symbol=pair.symbol, volume=pair.lots,
                                   profit=0.0, exec_cost=0.0,
                                   reason="the prop order was cancelled and "
                                          "this mirror was still resting, so "
                                          "it was cancelled too - it never "
                                          "traded",
                                   extra={"pnl_source": "cancelled"}))]

    def _on_account_disabled(self, ev: Event) -> list[Action]:
        """Blown or disabled. Every hedge for this lineage loses its counterpart
        at once, so every one of them has to go."""
        out = []
        for pair in self.store.live_pairs():
            if ev.lineage_id and pair.lineage_id != ev.lineage_id:
                continue
            out += self._close_hedge(pair, f"prop account disabled: {ev.reason}")
        return out

    def _close_hedge(self, pair: Pair, why: str) -> list[Action]:
        if pair.hedge_ticket is None:
            self.store.set_state(pair, "closed", why)
            return []
        if not self.execute:
            self.store.set_state(pair, "closed", f"shadow: {why}")
            return []

        # Read the position's P&L BEFORE closing it: once the ticket is gone
        # there is nothing left to ask. `OrderResult` carries no profit, so
        # HEDGE_CLOSED was reporting none -- the ledger booked 0.00 for every
        # settled hedge, `stage_hedge_pnl` never moved, and `close_stage` had
        # nothing to account with. The whole economic measurement was blind.
        realised, held_swap, pnl_source = 0.0, 0.0, "none"
        try:
            for live in self.session.positions():
                if live.ticket == pair.hedge_ticket:
                    realised = float(live.profit or 0.0)
                    held_swap = float(live.swap or 0.0)
                    pnl_source = "position"
                    break
        except Exception as exc:                 # reading must never block a close
            log.debug("could not read P&L before closing %s: %s",
                      pair.hedge_ticket, exc)

        # `closing` first, so a crash between here and the broker's answer leaves
        # a state PairGuard will retry rather than a pair it thinks is settled.
        self.store.set_state(pair, "closing", why)
        # **WHICH REQUEST THIS IS, ASKED OF THE BROKER.** This read
        # `pair.state == "pending"`, and that state is set when a mirrored
        # order is PLACED and was never moved on when the order triggered. So
        # for the entire life of every pending-entry pair, the pair claimed to
        # be a resting order while the broker held a filled position -- and
        # this line then sent TRADE_ACTION_REMOVE for it. The real `cancel`
        # does not find it among the resting orders and answers, perfectly
        # truthfully, "order already gone, ok". The pair was marked `closed`,
        # HEDGE_CLOSED went out with 0.00, and a live gold position stayed on
        # the personal account with its prop counterpart gone: naked, settled
        # on the books, and invisible to the guard, which stops looking at a
        # closed pair. Every hedge entered from a pending order ended that way.
        res: OrderResult = (self.session.cancel(pair.hedge_ticket)
                            if self._leg_is_resting(pair)
                            else self.session.close(pair.hedge_ticket))
        if not res.ok:
            if res.venue_shut:
                # NOT A FAULT. The venue is shut -- a weekend, a session break,
                # a halt -- and nobody can close a position into a shut market,
                # including the operator this would be shouting at. The pair
                # stays `closing`, so this settles itself the moment the market
                # takes it, and `PairGuard` spaces out the attempts until then.
                return [Action("waiting", pair.prop_ticket, pair.hedge_ticket,
                               detail=(f"hedge {pair.hedge_ticket} stays open "
                                       f"until the market reopens ({why}): "
                                       f"{res.comment}"),
                               severity="warning")]
            return [Action("orphan", pair.prop_ticket, pair.hedge_ticket,
                           detail=f"could not close hedge ({why}): {res.comment}",
                           severity="critical")]
        self.store.set_state(pair, "closed", why)

        # WHAT THE ROUND TURN COST, which the control host has never been told.
        # `exec_cost` went out as null on every close, so `friction_accrued`
        # stayed 0, lambda stayed 0, the cost-aware denominator never grossed K
        # up by anything, and the premium the hedge pays could not be separated
        # from the result it produced. Commission lives only on the deals, so it
        # has to be asked for after the position is gone; the swap read off the
        # open position is the fallback when the deal has not filed yet.
        cost = 0.0
        try:
            cost = float(self.session.closed_cost(pair.hedge_ticket) or 0.0)
        except Exception as exc:
            log.debug("could not read the cost of %s: %s", pair.hedge_ticket, exc)
        if cost == 0.0 and held_swap:
            cost = -held_swap

        # AND WHAT IT MADE, from the same deals. The figure read above came off
        # `positions()` before the order went in: it is stale by whatever the
        # market did in the few hundred ms since, and if that read found nothing
        # it is 0.0 -- which is indistinguishable from a hedge that broke even.
        # Lineage 13 reported 242.32 where the broker credited 254.37, then
        # 0.00 where the broker credited 378.14. The settled deal is the only
        # thing that knows, and it is worth the extra call on a path that runs
        # once per pair.
        try:
            settled = self.session.closed_pnl(pair.hedge_ticket)
            if settled is not None:
                realised = float(settled)
                pnl_source = "deal"
        except Exception as exc:
            log.debug("could not read the P&L of %s: %s", pair.hedge_ticket, exc)

        return [Action("closed", pair.prop_ticket, pair.hedge_ticket, detail=why,
                       event=Event(kind=Kind.HEDGE_CLOSED, source_role="hedge",
                                   prop_ticket=pair.prop_ticket,
                                   hedge_ticket=pair.hedge_ticket,
                                   lineage_id=pair.lineage_id,
                                   close_price=res.price, profit=realised,
                                   exec_cost=cost, reason=why,
                                   # WHERE the figure came from, so the control
                                   # host can tell a hedge that broke even from
                                   # one nobody managed to measure. They were
                                   # the same value -- 0.00 -- and the ledger
                                   # booked both.
                                   extra={"pnl_source": pnl_source}))]

    def _wrong_account(self) -> str | None:
        """Is the terminal still logged into the account we were told to trade?

        Asked immediately before every send, not once at startup, because the
        operator can relog the terminal without restarting the agent -- and on
        14 Oct one did, between lineages. An order placed on the wrong account
        cannot be taken back, so one extra `account()` call per send is a cheap
        price: it is a local IPC read against an ~80ms budget for the whole hot
        path.

        A read that FAILS is not a mismatch. The terminal being briefly
        unreadable is ordinary, the dead-man and the mirrored brackets already
        cover it, and refusing to hedge on that basis would leave a prop trade
        naked for the sake of a check.
        """
        if not self.expect_login:
            return None
        try:
            live = int(self.session.account().login or 0)
        except Exception as exc:
            log.debug("cannot read the hedge account to verify it: %s", exc)
            return None
        if not live or live == int(self.expect_login):
            return None
        return (f"the hedge terminal is logged into {live}, not the configured "
                f"{self.expect_login} - NOT placing an order on an account "
                f"this agent was not told to trade")

    def _refusal(self, ev: Event, why: str) -> Event:
        # The TRIGGERING event's lineage, not the mandate's. A refusal belongs
        # to the attempt the prop trade belongs to; stamping the mandate's
        # current lineage files a stale replay against whatever is open now,
        # which is how a refusal from a deleted attempt 12 landed on 14.
        return Event(kind=Kind.HEDGE_REFUSED, source_role="hedge",
                     prop_ticket=ev.prop_ticket,
                     lineage_id=ev.lineage_id or self.mandate.lineage_id,
                     reason=why)


# ====================================================================== #
# PairGuard
# ====================================================================== #

@dataclass(slots=True)
class PairGuard:
    """Enforces the pairing invariant against reality, every poll.

    `HedgeRole` is event-driven and therefore trusts that events arrive.
    PairGuard trusts nothing: it takes the live pair map, the hedge terminal's
    actual positions, and the prop terminal's last reported open tickets, and
    reconciles all three. It is the only component allowed to close a position
    without being asked.

    Deliberately idempotent -- `close()` on an already-closed ticket succeeds in
    both the real session and the fake, so retrying every poll is free and a
    transient failure simply resolves on the next pass.

    Free only while it SUCCEEDS, though. See `_attempt_close`.
    """

    role: HedgeRole
    deadman_seconds: float = 1800.0
    # How long to wait before trying a refused close again. Doubling from a
    # floor that depends on WHY it was refused: a requote may clear within the
    # second, a shut market will not. See `_attempt_close`.
    retry_soon_seconds: float = 0.25
    retry_shut_seconds: float = 5.0
    retry_max_seconds: float = 60.0
    # A SHUT MARKET REOPENS ON A TIMETABLE, NOT IN THE NEXT MINUTE. Asking a
    # closed venue sixty times an hour all weekend is 1,440 rejected orders
    # to learn something a calendar already knows. The pair still settles on
    # the first attempt after the open, within this interval.
    retry_shut_max_seconds: float = 900.0
    # Injectable so a test can prove the spacing without sleeping through it.
    clock: Callable[[], float] = monotonic
    # How far a bracket or a resting price may sit from where it belongs
    # before the guard calls it wrong, as a MULTIPLE OF THE INSTRUMENT'S POINT.
    # Not a free choice: the two brokers quote to their own precision, so the
    # prop's 2646.855 can only ever be held as 2646.85 or 2646.86 at a
    # two-decimal hedge broker, and a check that called that a disagreement
    # would re-send the same modification twenty times a second for the life of
    # the trade -- the 18 Oct hammering, rebuilt. One point of gold on a 0.7
    # lot hedge is seventy cents; the quiet is worth more.
    bracket_tolerance_points: float = 1.0
    _retry_at: dict[tuple, float] = field(default_factory=dict)
    _retry_in: dict[tuple, float] = field(default_factory=dict)
    # Separate from the close back-off above: a mirror that will not move and a
    # position that will not close are different conditions on the same pair,
    # and sharing one timer would let either hide the other.
    _mirror_at: dict[tuple, float] = field(default_factory=dict)
    _mirror_in: dict[tuple, float] = field(default_factory=dict)
    # And a third, for a hedge that has never been placed. Separate from the
    # other two for the same reason they are separate from each other: a
    # position that will not close, a mirror that will not move and a hedge
    # that will not open are three conditions on one pair, and one shared
    # timer lets any of them hide the others.
    _open_at: dict[tuple, float] = field(default_factory=dict)
    _open_in: dict[tuple, float] = field(default_factory=dict)
    # And a fourth, for a hedge that is too BIG -- a partial close the broker
    # would not take. Same argument as the three above.
    _reduce_at: dict[tuple, float] = field(default_factory=dict)
    _reduce_in: dict[tuple, float] = field(default_factory=dict)
    #: How long a hedge may be gone from a still-open prop position before it
    #: is called naked. See branch 2: exit parity closes both legs at the same
    #: moment, so the first sweep after one of them lands sees exactly the
    #: shape a genuine orphan has. Sixty seconds, matching the control host's
    #: own `_check_naked`, so the two halves of the same judgement agree.
    naked_grace_seconds: float = 60.0
    #: When each pair was FIRST seen with its hedge gone and its prop leg
    #: still open. In memory only, on purpose: a restart has not observed the
    #: condition yet and starting the clock again is the honest reading.
    _naked_since: dict[tuple, float] = field(default_factory=dict)
    #: How many refused closes before a hedge is called STRANDED. With
    #: re-hedging off, "when the prop leg ends the hedge leg ends" is the one
    #: invariant left, and a close that will not land used to back off in
    #: silence for ever. The back-off doubles, so five attempts is already
    #: minutes of a broker saying no.
    stranded_after_tries: int = 5
    _close_tries: dict[tuple, int] = field(default_factory=dict)
    _close_last: dict[tuple, str] = field(default_factory=dict)
    _points: dict[str, float] = field(default_factory=dict)
    # WHEN THIS GUARD STARTED WATCHING. The dead-man is "nothing has reported
    # from the prop side for half an hour", and until this existed a process
    # that had been alive for three milliseconds answered that question YES --
    # because it had never seen a snapshot, and `seen_at is None` was read as
    # infinitely stale. See `_prop_is_stale`.
    _watching_since: float = field(default_factory=monotonic)
    #: Pushed in from the mandate on every refresh, exactly like
    #: `deadman_seconds`. The sweep has to want the SAME brackets the opening
    #: path asked for, or it would spend its life undoing them.
    bracket_buffer_pct: float = 0.0

    def _parity_close_event(self, pair, why: str) -> Event:
        """A `HEDGE_CLOSED` for a mirror that left on its own.

        **THE ORDINARY EXIT REPORTED NOTHING, AND IT IS THE COMMON ONE.**
        When a mirror closes at its own bracket and the prop leg has gone
        too, `sweep` settled the pair locally and moved on -- no event, so
        the control host never learned the hedge had closed, let alone
        for how much. Measured on the rehearsal fleet: eight settled
        pairs, every `realised_pnl` 0.00, `hedge_stage.hedge_pnl` 0.00,
        RECOVERED reading 0.00 with the cover already spent, and the
        journey booking the full fee as the result.

        The money was made and never written down. `closed_pnl` reads it
        from the terminal's own deal history -- the only place that knows
        -- and `pnl_source` says whether we got it, because a hedge that
        broke even and one nobody could measure are both 0.00 and the
        ledger must not book them the same way.
        """
        realised, source = None, "none"
        try:
            # The guard has no session of its own; the role does.
            settled = self.role.session.closed_pnl(pair.hedge_ticket)
            if settled is not None:
                realised, source = float(settled), "deal"
        except Exception as exc:
            log.debug("could not read the P&L of %s: %s",
                      pair.hedge_ticket, exc)
        return Event(kind=Kind.HEDGE_CLOSED, source_role="hedge",
                     prop_ticket=pair.prop_ticket,
                     hedge_ticket=pair.hedge_ticket,
                     lineage_id=pair.lineage_id,
                     profit=realised, reason=why,
                     extra={"pnl_source": source})

    def _how_the_hedge_went(self, pair: Pair) -> tuple[str, str]:
        """Did the mirror exit at its own stop, or for some other reason?

        Returns `(how, why)` where `how` is `"stop"`, `"other"` or
        `"unknown"`. The broker's own realised figure is the witness: a leg
        that exited at its stop realises close to what that stop was worth,
        and one closed anywhere else does not.

        `unknown` is treated as `other` by the caller on purpose. "I could not
        tell" and "it was not the designed exit" deserve the same attention;
        the cheerful reading is the one that gets an operator hurt.
        """
        ticket = pair.hedge_ticket
        if ticket is None or pair.hedge_sl is None or pair.hedge_entry is None:
            return "unknown", "no stop on record to compare against"
        try:
            pnl = self.role.session.closed_pnl(int(ticket))
        except Exception as exc:
            log.debug("cannot read the hedge's realised pnl: %s", exc)
            return "unknown", f"could not read the realised result: {exc}"
        if pnl is None:
            return "unknown", "the broker reported no realised result"

        # What the stop was worth, in money, from the pair's own numbers.
        at_stop = abs(float(pair.hedge_sl) - float(pair.hedge_entry))
        try:
            spec = self.role.session.symbol_spec(pair.symbol)
            per_point = float(spec.point_value or 0.0) / float(spec.point or 1.0)
        except Exception:
            per_point = 0.0
        if at_stop <= 0 or per_point <= 0:
            return "unknown", f"realised {pnl:,.2f}, stop not priceable"
        expected = -abs(at_stop * per_point * float(pair.lots))
        # A fifth of the stop's worth is wide enough for slippage and the
        # swap, and narrow enough that a close at the other bracket, or a
        # hand close part-way, falls outside it.
        if abs(pnl - expected) <= abs(expected) * 0.2:
            return "stop", f"realised {pnl:,.2f} against a stop worth {expected:,.2f}"
        return "other", f"realised {pnl:,.2f}, its stop was worth {expected:,.2f}"

    def mirrors_resting(self) -> list[int]:
        """Prop tickets whose mirror has NOT triggered yet.

        **THE HOST CANNOT WORK THIS OUT AND HAS BEEN GUESSING.**
        `factory._check_naked` reads a non-null `hedge_ticket` as cover, while
        its own docstring says "the thing that makes a prop position safe is a
        position at the hedge broker". A resting order is not one. The two
        legs fill off opposite sides of the book -- a buy limit on the ask, its
        mirrored sell stop on the bid -- so one can trigger without the other,
        and the gap is not theoretical.

        Reported in the heartbeat so the host can tell the difference without
        a schema change and without trusting a state column that means
        something else on its side of the wire.
        """
        try:
            resting = {o.ticket for o in self.role.session.pending_orders()}
        except Exception as exc:
            log.debug("cannot read the hedge terminal's resting orders: %s", exc)
            return []
        return sorted(p.prop_ticket for p in self.role.store.live_pairs()
                      if p.hedge_ticket in resting)

    def sweep(self, *, prop_open_tickets: set[int] | None,
              prop_seen_at: datetime | None,
              prop_pending_tickets: set[int] | None = None,
              live_by_lineage: dict | None = None,
              seen_by_lineage: dict | None = None,
              open_by_lineage: dict | None = None) -> list[Action]:
        """**ONE LIVE SET PER LINEAGE, NOT ONE FOR THE FLEET.**

        The pair arguments above are what a single prop account sends and
        are unchanged. The two maps are what several of them send, and
        without them this function is actively dangerous once there is
        more than one prop role: each `PROP_SNAPSHOT` overwrote a single
        shared set, so the instant account B reported, every one of
        account A's pairs was absent from the live set and the guard read
        them as abandoned -- and the guard's answer to an abandoned pair
        is to CLOSE the hedge. Two prop roles would have taken turns
        flattening each other's cover, every few seconds, silently.

        A lineage that has not reported is treated as UNKNOWN, which is
        exactly what a single-lineage box does before its first snapshot:
        the guard manages nothing it cannot see, rather than assuming the
        worst about it.
        """
        actions: list[Action] = []
        store, session = self.role.store, self.role.session

        # A prop leg is live if it is an open POSITION or a still-resting PENDING.
        # Checking positions alone made every mirrored pending look abandoned and
        # got it cancelled on the next sweep.
        prop_live: set[int] | None = None
        if prop_open_tickets is not None:
            prop_live = set(prop_open_tickets) | set(prop_pending_tickets or ())

        # The ORDERS and POSITIONS themselves, not just their tickets: the
        # mirror is reconciled on its price and brackets further down, and
        # those live on the objects.
        try:
            held = {p.ticket: p for p in session.positions()}
            resting = {o.ticket: o for o in session.pending_orders()}
        except Exception as exc:
            return [Action("orphan", detail=f"cannot read hedge terminal: {exc}",
                           severity="critical")]
        live_hedge, live_pending = held.keys(), resting.keys()
        on_broker = set(live_hedge) | set(live_pending)

        stale = self._prop_is_stale(prop_seen_at)
        fleet_live, fleet_stale = prop_live, stale

        for pair in store.live_pairs():
            # **WHAT THIS PAIR'S OWN PROP ROLE LAST SAID.** With one prop
            # account the maps are empty and these are the fleet-wide
            # figures computed above, which is the behaviour this function
            # has always had.
            if live_by_lineage is not None:
                lid = str(getattr(pair, "lineage_id", "") or "")
                prop_live = live_by_lineage.get(lid) if lid else fleet_live
                seen = (seen_by_lineage or {}).get(lid) if lid else prop_seen_at
                stale = self._prop_is_stale(seen) if lid else fleet_stale
                opened = ((open_by_lineage or {}).get(lid, prop_live)
                          if lid else prop_open_tickets)
            else:
                seen, opened = prop_seen_at, prop_open_tickets
            hedge_alive = pair.hedge_ticket in on_broker if pair.hedge_ticket else False

            # **A MIRROR THAT HAS TRIGGERED IS A POSITION, AND THE PAIR HAS TO
            # SAY SO.** `pending` was written when the order was placed and
            # nothing ever moved it on, so the record disagreed with the broker
            # for the whole life of the trade -- and `_close_hedge` read it to
            # decide between cancelling an order and closing a position. The
            # broker is right here, every sweep, 20 times a second, for free.
            if (pair.state == "pending" and pair.hedge_ticket
                    and pair.hedge_ticket in held):
                store.set_state(pair, "open",
                                "the mirrored order triggered")
                pair.state = "open"

            # 0. **A DEAD-MAN IS A DECISION TAKEN ON MISSING INFORMATION, AND
            #    THE INFORMATION CAN COME BACK.** Branch 4 closes a hedge
            #    because the prop side has stopped reporting -- not because
            #    the prop trade is gone, which is precisely what it cannot
            #    see. Nothing re-examined that once the prop side returned.
            #
            #    16 Oct 2026: the prop agent went quiet for half an hour, the
            #    dead-man fired on a pair whose prop position was open the
            #    whole time, the broker refused every close because the
            #    weekend had started -- and the prop agent came back four
            #    hours later and reported that ticket open, every five
            #    seconds, for two days, while the guard went on trying to
            #    close its hedge. The only thing standing between that and a
            #    live prop position running completely unhedged was that the
            #    market had not opened yet.
            #
            #    So: a snapshot that is CURRENT and still carries this pair's
            #    prop ticket withdraws the decision. The other two reasons a
            #    pair reaches `closing` are evidence of a prop leg that has
            #    GONE -- an explicit PROP_CLOSED, or an absence from a
            #    covering snapshot -- and a closed ticket does not reopen, so
            #    neither of those is provisional and neither is touched here.
            if (pair.state == "closing" and hedge_alive
                    and (pair.note or "").startswith(DEADMAN_NOTE)
                    and prop_live is not None and not stale
                    and pair.prop_ticket in prop_live):
                back = "pending" if pair.hedge_ticket in live_pending else "open"
                store.set_state(pair, back,
                                "the prop side came back and this trade is "
                                "still open - dead-man withdrawn")
                self._retry_at.pop(pair.pk, None)
                self._retry_in.pop(pair.pk, None)
                actions.append(Action(
                    "resumed", pair.prop_ticket, pair.hedge_ticket,
                    severity="warning",
                    detail=("the prop side is reporting again and this trade "
                            "is still open - the dead-man close is withdrawn "
                            "and the pair is hedged again")))
                continue

            # 1. Retry anything we already decided must go -- when the
            #    back-off says it is due, not on every single poll.
            if pair.state == "closing":
                if self.clock() < self._retry_at.get(pair.pk, 0.0):
                    continue
                actions += self._attempt_close(pair, pair.note or "retry close")
                # **A CLOSE THAT WILL NOT LAND IS THE ONE INVARIANT LEFT.**
                # With re-hedging off by decision, "when the prop leg ends the
                # hedge leg ends" is the whole guarantee -- and a refused
                # close used to back off quietly for ever. The operator found
                # out from the Hedge tab, if they looked.
                #
                # A STRANDED HEDGE is the mirror image of a naked prop trade:
                # a live position at the hedge broker with nothing left to
                # cover, taking directional risk on the float in whichever
                # direction the prop leg was not.
                tries = self._close_tries.get(pair.pk, 0) + 1
                self._close_tries[pair.pk] = tries
                if tries == self.stranded_after_tries:
                    actions.append(Action(
                        "orphan", pair.prop_ticket, pair.hedge_ticket,
                        severity="critical",
                        detail=(f"STRANDED HEDGE: {tries} attempts to close "
                                f"this hedge have been refused and the prop "
                                f"leg is gone. It is holding {pair.lots} lots "
                                f"of naked exposure on the float. Last reason: "
                                f"{self._close_last.get(pair.pk) or 'unknown'}")))
                continue

            # 2. The hedge leg vanished on its own -- its SL/TP, margin, or a
            #    manual close. The prop trade is now NAKED and we cannot touch it
            #    (plan 4.3), so this is escalation, not remediation.
            #
            #    **BUT NOT ON THE FIRST SIGHT OF IT.** There was no grace
            #    period here, and exit parity guarantees the two legs close at
            #    the same price at the same moment -- so whichever lands
            #    first, there is a window of up to one snapshot interval in
            #    which the hedge is already gone and the prop ticket is still
            #    in the newest snapshot we hold. EVERY pair that exits
            #    hedge-first therefore raised `PROP TRADE IS UNHEDGED` as a
            #    critical, on a pair that was closing exactly as designed.
            #
            #    That is the most expensive kind of false positive. It is the
            #    one alert that means "you are carrying naked directional risk
            #    right now", and a critical that cries wolf on every ordinary
            #    exit teaches an operator to swipe it away -- so the real one,
            #    when it comes, is swiped away too. The server-side
            #    `_check_naked` already waits before escalating, for the same
            #    reason; this is the agent-side half of the same decision.
            #
            #    The pair is HELD in its live state while the grace runs, not
            #    closed, so nothing is lost by waiting: if the prop leg goes
            #    in the meantime the next sweep settles the pair quietly
            #    through the branch below, and if it is still there when the
            #    grace is up the critical goes out with the delay named in it.
            if pair.hedge_ticket and not hedge_alive:
                naked = (prop_live is not None
                         and pair.prop_ticket in prop_live)
                if not naked:
                    # The prop leg has gone too, or we cannot see it. Either
                    # way there is nothing uncovered and nothing to shout
                    # about: this is the ordinary parity exit.
                    self._naked_since.pop(pair.pk, None)
                    why = "hedge leg closed first"
                    store.set_state(pair, "closed", why)
                    # **AND TELL THE CONTROL HOST WHAT IT MADE.** This
                    # path used to `continue` in silence, so the most
                    # ordinary settlement there is -- both legs gone --
                    # booked nothing: every `realised_pnl` 0.00 and the
                    # attempt reading as the full fee lost.
                    actions.append(Action(
                        "closed", pair.prop_ticket, pair.hedge_ticket,
                        detail=why,
                        event=self._parity_close_event(pair, why)))
                    continue
                first = self._naked_since.setdefault(pair.pk,
                                                     self.clock())
                waited = self.clock() - first
                if waited < self.naked_grace_seconds:
                    continue
                self._naked_since.pop(pair.pk, None)
                store.set_state(pair, "closed",
                                "hedge leg closed first")
                # Same reporting gap on the loud branch: the alert below
                # says the prop is uncovered, and said nothing about what
                # the mirror returned on its way out.
                actions.append(Action(
                    "closed", pair.prop_ticket, pair.hedge_ticket,
                    detail="hedge leg closed first",
                    event=self._parity_close_event(
                        pair, "hedge leg closed first")))
                # **AT ITS OWN STOP, OR SOMETHING ELSE?** The same sentence
                # used to describe both, and they are not the same event. A
                # mirror that exited at its stop did exactly what it was
                # bought to do: the prop leg is winning, the premium is spent,
                # and there is nothing to go and look at. A mirror that went
                # for any other reason -- margin stop-out, the broker, a hand
                # close -- leaves a live prop position uncovered mid-flight,
                # which is a thing to act on now.
                how, why = self._how_the_hedge_went(pair)
                actions.append(Action(
                    "naked", pair.prop_ticket, pair.hedge_ticket,
                    severity=("warning" if how == "stop" else "critical"),
                    detail=(f"the hedge exited at its own stop as designed "
                            f"({why}); the prop position is still open and is "
                            f"now uncovered for the rest of its life"
                            if how == "stop" else
                            f"hedge closed while the prop position is still "
                            f"open, and still open {waited:.0f}s later - PROP "
                            f"TRADE IS UNHEDGED ({why}). The factory cannot "
                            f"close it; close it by hand.")))
                continue

            # 3. The prop leg vanished and no event told us. This is the case the
            #    guard exists for -- and the one place it can do real damage, so
            #    it may only act on a picture of the prop account taken AFTER
            #    this pair existed.
            #
            #    Without that test the guard reads "the ticket is not in the
            #    last snapshot" as "the trade is gone", when it can equally mean
            #    "the snapshot predates the trade". The fill and the snapshot are
            #    two separate posts to the control host and the hedge polls on
            #    its own clock, so a pair is routinely younger than the newest
            #    snapshot in hand. That closed the first live hedge 36ms after it
            #    was placed, while the prop position stayed open for another 37
            #    seconds -- the hedge was gone and the prop trade ran naked.
            if (prop_live is not None and pair.prop_ticket not in prop_live
                    and self._snapshot_covers(pair, seen)):
                actions += self._attempt_close(
                    pair, "prop leg gone (found by reconciliation, no event)")
                continue

            # 3b. **THE HEDGE THAT WAS NEVER PLACED.** The prop leg is live
            #     and there is no hedge against it, because the send was
            #     refused by something that passes: a requote, a busy server,
            #     a shut venue, or -- the one that will actually happen on this
            #     account -- not enough margin because Exness cut gold leverage
            #     to 1:200 for a news release.
            #
            #     This branch did not exist. A failed send wrote `refused`,
            #     which is not a live state, so the loop above never saw the
            #     pair again and the prop position ran uncovered for the rest
            #     of its life on the strength of one transient answer.
            #     `OrderResult.retryable` was already written and was called by
            #     nothing.
            #
            #     Order matters: branch 3 runs first, so a prop leg that has
            #     GONE closes the pair rather than being chased with a hedge
            #     nobody needs any more.
            if pair.state == "unhedged" and not pair.hedge_ticket:
                if self.clock() < self._open_at.get(pair.pk, 0.0):
                    continue
                actions += self._attempt_open(pair)
                continue

            # 3c. **THE HEDGE THAT IS TOO BIG.** The prop leg was partly
            #     closed, the matching partial close of the hedge was refused,
            #     and the pair owes the difference. Until this existed the
            #     refusal was not even noticed: `pair.lots` was decremented
            #     regardless, so the record shrank while the position did not
            #     and the pair was silently OVER-hedged for the rest of its
            #     life -- the direction that makes a blow-up pay out more than
            #     was sunk. See `HedgeRole._reduce_hedge`.
            #
            #     After 3b, because a pair with no hedge at all is the more
            #     urgent of the two, and only while the leg is actually there:
            #     there is nothing to shed from a position that has gone, and
            #     branch 2 deals with that.
            if pair.reduce_lots and hedge_alive:
                if self.clock() < self._reduce_at.get(pair.pk, 0.0):
                    continue
                actions += self._attempt_reduce(pair)
                continue

            # 4. Nothing is reporting from the prop side. Mirrored brackets mean
            #    the hedge will still exit where the prop trade would have, so
            #    this is a backstop and the timeout is generous on purpose.
            if stale and hedge_alive:
                actions += self._attempt_close(
                    pair, f"{DEADMAN_NOTE} for {self.deadman_seconds:.0f}s")
                continue

            # 5. **THE MIRROR ITSELF, AGAINST WHAT THE BROKER ACTUALLY HOLDS.**
            #    Everything above this line reconciles whether a leg EXISTS.
            #    Nothing reconciled what it SAYS -- and a hedge resting at the
            #    wrong price, or carrying the brackets of a stop that was moved
            #    an hour ago, is a leg that exists and does the wrong thing.
            #
            #    This is the same argument that justifies the guard at all. The
            #    event-driven path mirrors a modification once and trusts that
            #    the one send landed; a dropped link, a requote, a momentarily
            #    invalid stop level, or a terminal that was busy is enough to
            #    lose it, and until now losing it was permanent and silent.
            #    Comparing against the broker rather than against our own
            #    record also catches the case no event can: somebody editing
            #    the hedge order by hand in the terminal.
            # 4b. **A RESTING ORDER IS NOT COVER.** The prop leg is a live
            #     POSITION and our mirror is still an ORDER waiting to be
            #     touched. Everything above this line asks whether the hedge
            #     leg EXISTS, and a resting order exists -- so every branch
            #     skipped, and `factory._check_naked` on the host counted a
            #     non-null hedge ticket as covered too. Nothing anywhere said
            #     the position was uncovered.
            #
            #     It is not a freak case, it is the ORDINARY one. The two legs
            #     fill off opposite sides of the book: a prop buy limit fills
            #     on the ask, its mirrored sell stop on the bid, and the bid
            #     reaches any level first. Normally the prop follows a spread
            #     later. A wick that reaches the level and reverses leaves
            #     exactly this shape.
            #
            #     REPORTED, NOT HEDGED. Converting the mirror to a market
            #     order would hedge a position the market has already left, at
            #     a price nobody chose, against a mandate priced for the
            #     original. The spread risk is accepted by decision; being
            #     told about it is not optional. The text is stable while the
            #     condition is, so `_report`'s throttle says it once.
            if (opened is not None
                    and pair.prop_ticket in opened
                    and pair.hedge_ticket in live_pending):
                actions.append(Action(
                    "naked", pair.prop_ticket, pair.hedge_ticket,
                    severity="critical",
                    detail=(f"the prop leg is OPEN and its mirror is still a "
                            f"resting order at {pair.prop_entry} - this "
                            f"position is UNHEDGED until the market comes "
                            f"back to that price, and will not be hedged "
                            f"automatically")))

            if pair.state in ("pending", "open") and hedge_alive:
                actions += self._reconcile_mirror(pair, held, resting)

        # 6. A hedge on the broker that we have no record of. Never ours to
        #    assume -- report it rather than close someone else's position.
        known = {p.hedge_ticket for p in store.live_pairs() if p.hedge_ticket}
        for ticket in on_broker - known:
            if store.pair_by_hedge(ticket) is None:
                actions.append(Action(
                    "orphan", hedge_ticket=ticket, severity="warning",
                    detail=(f"hedge terminal holds {ticket} with no pair record "
                            f"- not closing it automatically")))
        return actions

    def _reconcile_mirror(self, pair: Pair, held: dict,
                          resting: dict) -> list[Action]:
        """Is the hedge leg still saying what the prop leg says?

        The pair record holds the prop side's own numbers -- `prop_sl`,
        `prop_tp`, and for a pending entry `prop_entry` -- and
        `mirrored_brackets` turns them into what the hedge leg must carry. That
        is compared with what the broker is holding RIGHT NOW, and any
        disagreement is re-sent.

        A resting order is compared on its price too, because that is what
        pairs the two legs: they must be reachable by the same move or the
        invariant does not hold. A position is not, because its entry has
        already happened and the difference is basis, which is recorded
        elsewhere and is not a fault.

        The back-off is set on every ATTEMPT and cleared only by AGREEMENT, so
        a broker that answers "done" without applying anything backs off
        instead of being asked again on the next sweep.
        """
        leg = resting.get(pair.hedge_ticket)
        is_order = leg is not None
        if leg is None:
            leg = held.get(pair.hedge_ticket)
        if leg is None:
            return []

        push_for = getattr(self.role, "bracket_push", None)
        want_sl, want_tp = mirror_for(pair.prop_sl, pair.prop_tp,
                                      pair.prop_side,
                                      self.bracket_buffer_pct,
                                      push_for(pair.symbol) if push_for
                                      else 0.0)
        want_price = pair.prop_entry if is_order else None

        # **COMPARE AGAINST THE PRICE WE ASKED FOR, NOT THE PROP BROKER'S.**
        # `Session._px` rounds every outgoing price to the hedge symbol's own
        # digits, because the two brokers do not quote to the same precision.
        # So on a prop firm that carries more decimals than the hedge broker,
        # the leg can only ever hold the rounded value -- and comparing it
        # against the prop side's unrounded number is a disagreement that no
        # number of re-sends can fix.
        #
        # **WHAT THIS DOES AND DOES NOT PREVENT, stated precisely, because
        # the first version of this comment overstated it.**
        #
        # Rounding to the symbol's own DIGITS moves a price by at most
        # point/2, and `bracket_tolerance_points` is 1.0 x point -- so a digit
        # mismatch is always within HALF the tolerance and can never make this
        # branch re-send, however many digits the prop side carries. The
        # earlier claim that two digits would walk through it was simply
        # wrong: the ratio is 1:2 independent of the gap.
        #
        # What CAN outrun it is a `trade_tick_size` coarser than two points,
        # which `_px` also snaps to. Then the broker holds a value up to
        # tick/2 away from the prop side's number, the comparison below calls
        # it a disagreement, and the guard asks again on the next sweep: at
        # 50ms that is twenty modifications a second for the life of the
        # trade, which is the 18 October hammering rebuilt.
        #
        # Either way, comparing against the price we ASKED for rather than the
        # prop broker's spelling is the correct comparison, and leaning on the
        # tolerance to absorb our own unit error is backwards -- that
        # tolerance exists for the two brokers' quote noise.
        px = getattr(self.role.session, "_px", None)
        if px is not None:
            try:
                want_sl = px(pair.symbol, want_sl)
                want_tp = px(pair.symbol, want_tp)
                want_price = px(pair.symbol, want_price)
            except Exception as exc:
                log.debug("cannot round the wanted prices for %s: %s",
                          pair.prop_ticket, exc)

        tol = self._tolerance(pair.symbol)

        # **AND THE VOLUME, WHICH NOTHING HAS EVER COMPARED.** Everything
        # below reconciles what the leg SAYS; this is what it IS. A failed
        # partial close used to decrement the record and leave the position
        # alone, and no check anywhere would have found the difference --
        # `_reduce_hedge` now makes that case impossible, but a hand edit in
        # the terminal or a partial fill still can, and over-hedged is the
        # direction that breaks the model.
        #
        # REPORTED, NOT ACTED ON. Closing the difference automatically means
        # trusting our own record over the broker's position, and if the
        # record is the thing that is wrong that trade is irreversible. The
        # operator and the dashboard get the number; a reduction only ever
        # happens from a prop close that asked for one.
        drift: list[Action] = []
        held_volume = float(getattr(leg, "volume", 0.0) or 0.0)
        if held_volume and abs(held_volume - float(pair.lots)) > 1e-9:
            over = held_volume > float(pair.lots)
            drift = [Action(
                "refused", pair.prop_ticket, pair.hedge_ticket,
                severity="warning",
                detail=(f"the broker holds {held_volume} lots on this hedge "
                        f"and the record says {pair.lots} - "
                        + ("OVER-hedged by " if over else "UNDER-hedged by ")
                        + f"{abs(held_volume - float(pair.lots)):.2f}. Not "
                          f"corrected automatically: closing the difference "
                          f"means trusting this record over the broker's own "
                          f"position"))]
            # The text is stable while the condition is, so `_report`'s
            # `Standing` throttle says it once every five minutes rather than
            # twenty times a second. See `__main__._SAID`.

        wrong = []
        if _apart(leg.sl, want_sl, tol):
            wrong.append(f"sl {leg.sl} should be {want_sl}")
        if _apart(leg.tp, want_tp, tol):
            wrong.append(f"tp {leg.tp} should be {want_tp}")
        if want_price is not None and _apart(leg.price_open, want_price, tol):
            wrong.append(f"resting at {leg.price_open} should be {want_price}")

        if not wrong:
            self._mirror_at.pop(pair.pk, None)
            self._mirror_in.pop(pair.pk, None)
            return drift
        if self.clock() < self._mirror_at.get(pair.pk, 0.0):
            return drift

        says = "; ".join(wrong)
        wait = min(max(self._mirror_in.get(pair.pk, 0.0) * 2.0,
                       self.retry_soon_seconds), self.retry_max_seconds)
        self._mirror_in[pair.pk] = wait
        self._mirror_at[pair.pk] = self.clock() + wait

        if not self.role.execute:
            return [Action("refused", pair.prop_ticket, pair.hedge_ticket,
                           severity="warning",
                           detail=f"shadow: the mirror has drifted - {says}")]

        try:
            res = self.role.session.modify(pair.hedge_ticket, sl=want_sl,
                                           tp=want_tp, price=want_price)
        except Exception as exc:
            # ONE PAIR MUST NOT TAKE THE SWEEP DOWN WITH IT -- the same reason
            # `_attempt_close` catches: every other pair goes unexamined.
            return [Action("refused", pair.prop_ticket, pair.hedge_ticket,
                           severity="critical",
                           detail=f"re-mirroring raised ({says}): {exc!r}")]
        if res.ok:
            return [Action("placed", pair.prop_ticket, pair.hedge_ticket,
                           severity="warning",
                           detail=(f"the mirror had drifted and was put back "
                                   f"by reconciliation, not by an event - "
                                   f"{says}"))]
        return [Action("refused", pair.prop_ticket, pair.hedge_ticket,
                       severity="critical",
                       detail=(f"the mirror is wrong and the broker will not "
                               f"fix it - {says}: {res.comment}. This hedge "
                               f"will not exit where the prop trade would."))]

    def _tolerance(self, symbol: str) -> float:
        """One point of this instrument, read once and remembered.

        Read rather than configured for the same reason the contract size is:
        it is a property of the symbol at this broker, and a guess here is
        either a check that never fires or one that never stops firing.
        """
        if symbol not in self._points:
            try:
                self._points[symbol] = float(
                    self.role.session.symbol_spec(symbol).point)
            except Exception as exc:
                log.debug("no point size for %s: %s", symbol, exc)
                self._points[symbol] = 0.0
        return (self._points[symbol] or 1e-6) * self.bracket_tolerance_points

    def _attempt_close(self, pair: Pair, why: str) -> list[Action]:
        """Close it -- and if the broker would not take it, space out the retry.

        The class docstring calls retrying every poll free. It is free only
        while the close succeeds. A refused close leaves the pair in `closing`,
        so branch 1 picks it up on the next sweep, and at the hedge agent's
        50ms poll that is **twenty order requests a second** for as long as the
        condition lasts.

        18 Oct 2026, a Sunday. A dead-man close fired on a pair whose prop side
        had stopped reporting; Exness answered "Market closed" to every attempt;
        the pair sat in `closing` emitting twenty identical critical lines a
        second for hours. The broker was being hammered with a request it had
        already refused, the log held nothing but that one line, and the window
        went to Not Responding.

        Nothing about the INTENT changes: the pair stays `closing`, which is
        durable across a restart, and the hedge closes the moment the venue
        takes it. Only the hammering stops.
        """
        ticket, pk = pair.prop_ticket, pair.pk
        try:
            acts = self.role._close_hedge(pair, why)
        except Exception as exc:
            # ONE PAIR MUST NOT TAKE THE SWEEP DOWN WITH IT. Raising from here
            # abandoned the whole loop, so every OTHER pair went unexamined
            # until somebody fixed whatever broke this one -- and a guard
            # silently doing nothing is the exact failure it exists to
            # prevent. `_close_hedge` marks the pair `closing` before it
            # touches the broker, so the intent survives this; treat it as a
            # refused close, report it, back off, come back to it.
            acts = [Action("orphan", ticket, pair.hedge_ticket,
                           detail=f"close raised ({why}): {exc!r}",
                           severity="critical")]
        stuck = next((a for a in acts if a.kind in ("orphan", "waiting")), None)
        if stuck is None:
            self._retry_at.pop(pk, None)
            self._retry_in.pop(pk, None)
            # It landed. The attempt count is about CONSECUTIVE refusals, so
            # a success is the thing that resets it -- otherwise a pair that
            # failed four times months apart reads as stranded.
            self._close_tries.pop(pk, None)
            self._close_last.pop(pk, None)
            return acts
        # The broker's own words, kept for the stranded report. Branch 1 says
        # "five attempts refused"; without this it cannot say what by.
        self._close_last[pk] = (stuck.detail or stuck.kind)[:160]
        shut = stuck.kind == "waiting"
        base = self.retry_shut_seconds if shut else self.retry_soon_seconds
        ceiling = self.retry_shut_max_seconds if shut else self.retry_max_seconds
        wait = min(max(self._retry_in.get(pk, 0.0) * 2.0, base), ceiling)
        self._retry_in[pk] = wait
        self._retry_at[pk] = self.clock() + wait
        return acts

    def _attempt_open(self, pair: Pair) -> list[Action]:
        """Try again to place the hedge this pair has never had.

        The same shape as `_attempt_close`, and for the same reason: retrying
        on every sweep is free only while it SUCCEEDS. At 50ms that is twenty
        order requests a second, and the conditions this exists for last
        minutes -- an Exness news window is twenty-five of them end to end. So
        the spacing doubles from a quarter second to a minute, and a shut
        venue gets the slower ladder because a closed market reopens on a
        timetable rather than in the next quarter second.

        A success clears the ladder. The pair leaves `unhedged` by its own
        route -- `place_from_pair` writes `open` or `pending` when the order
        lands, and `closed` if the prop leg went away while we were trying.
        """
        ticket, pk = pair.prop_ticket, pair.pk
        try:
            acts = self.role.place_from_pair(pair, note="placed by retry")
        except Exception as exc:
            # ONE PAIR MUST NOT TAKE THE SWEEP DOWN WITH IT. Same contract as
            # `_attempt_close`: every other pair goes unexamined otherwise.
            acts = [Action("refused", ticket, severity="critical",
                           detail=f"retrying the hedge raised: {exc!r}")]
        placed = any(a.kind == "placed" for a in acts)
        if placed:
            self._open_at.pop(pk, None)
            self._open_in.pop(pk, None)
            return acts
        # A SHUT VENUE IS NOT A REQUOTE. The pair's own note says which,
        # because `place_from_pair` wrote it there a moment ago.
        shut = "market closed" in (pair.note or "").lower()
        base = self.retry_shut_seconds if shut else self.retry_soon_seconds
        ceiling = self.retry_shut_max_seconds if shut else self.retry_max_seconds
        wait = min(max(self._open_in.get(pk, 0.0) * 2.0, base), ceiling)
        self._open_in[pk] = wait
        self._open_at[pk] = self.clock() + wait
        return acts

    def _attempt_reduce(self, pair: Pair) -> list[Action]:
        """Shed the lots this pair owes, and space out the retry.

        The same shape as `_attempt_close` and `_attempt_open`, for the same
        reason: at a 50ms poll an unconditional retry is twenty rejected
        orders a second, and the conditions this exists for -- a requote
        storm, a shut venue -- last minutes.

        `_reduce_hedge` is what clears `reduce_lots`, on a yes from the
        broker and nowhere else, so success takes the pair out of this branch
        by itself.
        """
        ticket, pk = pair.prop_ticket, pair.pk
        owed = float(pair.reduce_lots or 0.0)
        try:
            pair.reduce_lots = 0.0           # re-set by the call if it fails
            acts = self.role._reduce_hedge(
                pair, owed, f"retrying a refused reduction of {owed} lots")
        except Exception as exc:
            # ONE PAIR MUST NOT TAKE THE SWEEP DOWN WITH IT. Same contract as
            # the other two: put the debt back and come round again.
            pair.reduce_lots = owed
            self.role.store.upsert_pair(pair)
            acts = [Action("refused", ticket, pair.hedge_ticket,
                           severity="critical",
                           detail=f"shedding {owed} lots raised: {exc!r}")]
        done = not float(pair.reduce_lots or 0.0)
        if done:
            self._reduce_at.pop(pk, None)
            self._reduce_in.pop(pk, None)
            return acts
        shut = any(a.kind == "waiting" for a in acts)
        base = self.retry_shut_seconds if shut else self.retry_soon_seconds
        ceiling = self.retry_shut_max_seconds if shut else self.retry_max_seconds
        wait = min(max(self._reduce_in.get(pk, 0.0) * 2.0, base), ceiling)
        self._reduce_in[pk] = wait
        self._reduce_at[pk] = self.clock() + wait
        return acts

    @staticmethod
    def _snapshot_covers(pair, seen_at: datetime | None) -> bool:
        """Was the prop account looked at AFTER this pair was created?

        Only then does the ticket's absence mean anything. A missing
        `opened_at` is treated as not covered: refusing to close on incomplete
        information is the safe direction here, because the mirrored brackets
        still take the hedge out where the prop trade would have exited, and
        the dead-man is the long-stop behind that.
        """
        if seen_at is None or not pair.opened_at:
            return False
        try:
            born = datetime.fromisoformat(pair.opened_at)
        except ValueError:
            return False
        if born.tzinfo is None:
            born = born.replace(tzinfo=timezone.utc)
        # `>=`, not `>`. Windows' clock moves in ~15ms steps, so a pair created
        # and a snapshot taken in the same tick carry the identical timestamp:
        # strict `>` would read every one of those as "cannot tell" and never
        # close. Equality means the two are within one tick of each other, which
        # is contemporaneous enough to act on -- and if it is not, the next sweep
        # 250ms later has an unambiguously newer snapshot. What this still rules
        # out is the case that actually bit: a snapshot from BEFORE the prop
        # trade existed, which is hundreds of milliseconds older, not fifteen.
        return seen_at >= born

    def _prop_is_stale(self, seen_at: datetime | None) -> bool:
        """Has the prop side stopped reporting for longer than the dead-man?

        **A PROCESS THAT HAS JUST STARTED HAS NOT OBSERVED ANYTHING.** This
        used to return True whenever no snapshot had been seen -- including
        on the first sweep after a restart, when "no snapshot yet" means only
        that the first one is still milliseconds away. The pair map is on
        disk and survives a restart, so the first sweep found live pairs,
        found `stale` True, and closed every one of them with "no prop
        heartbeat for 1800s" from a process whose own age was a few
        milliseconds.

        22 Oct 2026, 17:07:34: the hedge agent was restarted. Its first event
        -- seq 1 -- was a HEDGE_CLOSED on prop 2106031631 with exactly that
        note. The prop position stayed open and ran UNHEDGED, which is the
        one state this whole system exists to prevent, caused by the guard
        that exists to prevent it.

        So the clock starts when this guard started watching. A fresh process
        waits out the full interval before concluding anything, and on a
        healthy link the first snapshot lands within a poll. What the
        dead-man was built for -- the prop host dying and staying dead -- is
        unaffected: half an hour of silence is half an hour of silence
        whether or not we saw the beginning of it.
        """
        if seen_at is None:
            return (self.clock() - self._watching_since) > self.deadman_seconds
        return (_now() - seen_at).total_seconds() > self.deadman_seconds
