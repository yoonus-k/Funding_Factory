"""The event contract between the prop role and the hedge role.

One shape, whatever the transport (`bus.http` or `bus.direct`) and whatever host
each role runs on. Events are frozen dataclasses so a handler cannot mutate what
another handler will see, and every one carries the identity needed to make
delivery idempotent.

IDEMPOTENCY
-----------
`Event.key` is `(kind, prop_ticket)` and it is the whole deduplication story.
Roles buffer to local disk and replay on reconnect (plan 4.8), so the same fill
WILL arrive twice; a replayed PROP_ORDER_FILLED that opened a second hedge is the
one bug in this system that costs real money instantly. The store refuses a
duplicate key before any handler sees it.

Note `PROP_SNAPSHOT` has no ticket: it is a heartbeat, every one is new, and it
is keyed on its timestamp instead.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict, fields
from itertools import count
from datetime import datetime, timezone
from enum import Enum
from typing import Any, ClassVar

# Monotonic within the process, for events that must never be deduplicated.
_SEQ = count(1)


class Kind(str, Enum):
    # ---- emitted by the prop role (read-only; plan 4.3) -------------------
    PROP_ORDER_PLACED = "PROP_ORDER_PLACED"
    PROP_ORDER_FILLED = "PROP_ORDER_FILLED"
    PROP_ORDER_CANCELLED = "PROP_ORDER_CANCELLED"
    PROP_MODIFIED = "PROP_MODIFIED"
    PROP_CLOSED = "PROP_CLOSED"
    #: The closing deal has filed: what the trade really made. Its own kind
    #: because PROP_CLOSED must go out at once -- it closes the hedge -- and
    #: the deal lands later.
    PROP_SETTLED = "PROP_SETTLED"
    PROP_SNAPSHOT = "PROP_SNAPSHOT"
    PROP_ACCOUNT_DISABLED = "PROP_ACCOUNT_DISABLED"

    # ---- emitted by the hedge role ---------------------------------------
    # The operator released a hedge that was held for confirmation (Phase 1).
    # Server -> hedge role, over the same bus as everything else: a second
    # polling endpoint would be a second place for "is this pair live?" to be
    # answered, and they would disagree.
    # Held for the operator (Phase 1). NOT a refusal: a refusal means this will
    # never be hedged, a hold means it is waiting for a click. Conflating them
    # put the pair in a non-live state where the dashboard never drew it.
    HEDGE_HELD = "HEDGE_HELD"
    HEDGE_CONFIRMED = "HEDGE_CONFIRMED"
    HEDGE_PLACED = "HEDGE_PLACED"
    HEDGE_CLOSED = "HEDGE_CLOSED"
    HEDGE_REFUSED = "HEDGE_REFUSED"
    #: A prop trade deliberately left unhedged because it is too small to be
    #: worth hedging -- a day-count trade placed to satisfy a firm's minimum
    #: trading days. Distinct from HEDGE_REFUSED, which is a critical: this is
    #: an expected, recorded, harmless state and must not alert.
    HEDGE_TOKEN = "HEDGE_TOKEN"
    #: The prop leg closed and the mirror was LEFT RUNNING on its own
    #: brackets. Carries the hedge's price at that moment, which is where the
    #: mirror ends and a position nobody is hedging begins.
    #:
    #: **ITS OWN KIND, NOT A SECOND PROP_CLOSED.** `factory.ingest` dedupes on
    #: (kind, prop_ticket), so a PROP_CLOSED from this side would be swallowed
    #: by the prop role's own -- or, arriving first, would overwrite
    #: `prop_exit` with the null this side does not know.
    HEDGE_RAN_ON = "HEDGE_RAN_ON"
    #: The operator asked, from the dashboard, for one mirror to be closed
    #: now. Server-originated, like HEDGE_CONFIRMED -- the control host holds
    #: no terminal, so it puts the instruction on the bus and this agent acts.
    HEDGE_CLOSE_REQUESTED = "HEDGE_CLOSE_REQUESTED"


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"

    @property
    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY


class OrderType(str, Enum):
    """What the prop order actually is, read off the order rather than configured.

    Plan 6.0: entry style is observed per order. A pending is mirrored as a
    pending at the same price (zero entry basis); a market order is already
    filled by the time we see it, so the hedge reacts and we record the basis.
    """

    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"

    @property
    def is_pending(self) -> bool:
        return self is not OrderType.MARKET


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class Event:
    kind: Kind
    at: datetime = field(default_factory=utcnow)
    # Set by the role that produced it, so the server can measure clock drift
    # between hosts rather than guess at it (plan 4.8).
    source_role: str = ""

    # Assigned ONCE, at construction. `key` used to call next(_SEQ) on every
    # read, which made it a different string each time it was asked for: the
    # outbox INSERTed under one key and then marked the row sent under another,
    # so nothing was ever marked sent, the queue grew without bound, and the
    # 10-second drain re-posted 200 rows forever -- starving the heartbeat until
    # the dashboard showed both agents stale. A key has to be a property OF the
    # event, not of the moment you asked.
    seq: int = field(default_factory=lambda: next(_SEQ))

    prop_ticket: int | None = None
    hedge_ticket: int | None = None
    lineage_id: str | None = None

    # Entry basis, in the HEDGE broker's points, measured by the only party
    # that knows that broker's digits. The control host used to recompute it
    # from the two prices against a hardcoded 0.01 point, which is 2-decimal
    # gold; the Exness raw symbol is 3-decimal, so the same fill read 316 in the
    # agent's log and 31.6 in the ledger -- and every threshold, alert and
    # readiness gate downstream was built on the wrong one of those.
    basis_points: float | None = None

    # The PROP broker's contract size for this symbol. Lot-proportional sizing
    # assumes one prop lot and one hedge lot move the same money; if the two
    # brokers disagree -- a mini or micro contract on either side -- the hedge is
    # out by that ratio with nothing to show for it. Sent so the hedge host can
    # scale instead of assuming.
    contract_size: float | None = None

    symbol: str | None = None
    side: Side | None = None
    order_type: OrderType | None = None
    volume: float | None = None
    price: float | None = None
    sl: float | None = None
    tp: float | None = None

    # PROP_CLOSED / HEDGE_CLOSED
    close_price: float | None = None
    volume_closed: float | None = None
    profit: float | None = None
    exec_cost: float | None = None
    # HOW LONG THE MIRROR TOOK, in milliseconds. `detect` is from the prop
    # fill's own timestamp to the moment this agent saw it; `fill` is from
    # sending the hedge to the broker's answer. Both are measured on every
    # pair and were stored only in the agent's local `pair` row -- so the
    # control host's columns for them were NULL on all 21 live pairs, and the
    # Economics tab's four latency cards read 0 ms for a fleet that had been
    # trading for a week. The one number that says whether the hedge is
    # keeping up, and nothing could see it.
    detect_latency_ms: float | None = None
    fill_latency_ms: float | None = None

    # PROP_SNAPSHOT
    balance: float | None = None
    equity: float | None = None
    open_tickets: tuple[int, ...] = ()        # prop POSITIONS currently open
    pending_tickets: tuple[int, ...] = ()     # prop PENDING orders still resting

    # HEDGE_REFUSED, and any event that needs to explain itself
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def dedupe(self) -> bool:
        """Whether seeing this key again means "already handled, skip".

        True for anything that describes a TRANSITION -- a fill, a close, a
        cancellation. Replaying one of those must not act twice.

        False for PROP_SNAPSHOT, which describes STATE. Every snapshot must be
        applied: it carries the authoritative open-ticket set that PairGuard
        reconciles against, so dropping one as a "duplicate" leaves the guard
        working from a stale picture -- and the guard is the only thing watching
        for the pair no event ever mentioned.
        """
        return self.kind is not Kind.PROP_SNAPSHOT

    @property
    def ephemeral(self) -> bool:
        """True for events that must NOT be queued for later delivery.

        A snapshot is the prop account as it is RIGHT NOW. Holding one in an
        outbox and replaying it after an outage hands the hedge role a ticket
        set that is minutes stale -- and PairGuard acts on exactly that set, so
        a replayed snapshot can cancel live mirrors. The next snapshot carries
        the current truth a few seconds later, which is strictly better than a
        confident account of the past.
        """
        return self.kind is Kind.PROP_SNAPSHOT

    @property
    def key(self) -> str:
        """Primary key in the outbox, and the dedupe key where `dedupe` is True.

        Snapshots get a process-unique counter rather than a timestamp. They were
        keyed on `at.isoformat()`, which looked unique and is not: Windows'
        system clock has ~15 ms granularity, so two polls inside one tick produced
        the SAME key and the second heartbeat was silently discarded as a
        duplicate. The end-to-end rig caught it; a 250 ms poll interval would have
        hidden it most of the time and lost a heartbeat occasionally, which is the
        worst kind of bug to find in production.
        """
        if self.kind is Kind.PROP_SNAPSHOT:
            return f"{self.kind.value}:{self.at.isoformat()}:{self.seq}"

        # REPEATABLE TRANSITIONS. Kind-plus-ticket is only unique for events that
        # can happen ONCE to a position: placed, filled, cancelled. Two others
        # can happen repeatedly, and keying them this way made every one after
        # the first look like a replay -- `enqueue` returned False and `publish`
        # reported success without sending anything.
        #
        # It showed up as an asymmetry that is not one: move the prop TP and the
        # hedge SL follows, then move the prop SL and nothing happens. The second
        # modification was dropped, whichever bracket it touched. Trailing stops
        # and break-even moves were silently ignored for the life of the trade.
        if self.kind is Kind.PROP_MODIFIED:
            # **AND A BRACKET CAN COME BACK TO A VALUE IT ALREADY HELD.**
            # Keying on the VALUES fixed the first-order bug above and left a
            # second one of the same shape: move the stop to break-even, move
            # it out again, move it back to break-even -- the third key is
            # byte-identical to the first, `enqueue` returns False, and the
            # hedge is left holding the brackets of the SECOND move for the
            # rest of the trade. A stop that oscillates is the normal life of
            # a managed trade, not a corner case.
            #
            # So: unique per sighting. Replay safety does NOT come from the
            # key here, it comes from the handler -- `_on_prop_modified`
            # returns nothing when the mirror already holds the brackets being
            # asked for, so a replayed modification sends no order. That is a
            # stronger guarantee than the key ever gave, because it is checked
            # against what we believe the broker holds rather than against
            # what we happen to have seen before.
            #
            # `price` is in here as well: on a PENDING order it is the third
            # thing the trader can change, and it moves the mirror.
            return (f"{self.kind.value}:{self.prop_ticket}:{self.price}:"
                    f"{self.sl}:{self.tp}:{self.seq}")
        if self.kind is Kind.PROP_CLOSED and self.volume_closed is not None:
            # `volume` is what was open BEFORE this close, so it strictly
            # decreases across successive partials: two equal-sized chunks off
            # the same position still get different keys.
            return (f"{self.kind.value}:{self.prop_ticket}:"
                    f"{self.volume}:{self.volume_closed}")
        if self.kind in (Kind.HEDGE_CLOSE_REQUESTED, Kind.HEDGE_CONFIRMED):
            # A request may be made twice: the first can be refused by the
            # broker. Acting twice is prevented by the pair's state.
            return f"{self.kind.value}:{self.prop_ticket}:{self.at.isoformat()}"

        return f"{self.kind.value}:{self.prop_ticket}"

    # -- wire format -------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["kind"] = self.kind.value
        d["at"] = self.at.isoformat()
        d["side"] = self.side.value if self.side else None
        d["order_type"] = self.order_type.value if self.order_type else None
        d["open_tickets"] = list(self.open_tickets)
        d["pending_tickets"] = list(self.pending_tickets)
        # The key is a PROPERTY, so `asdict` never carried it and the control
        # host fell back to computing `kind:ticket` itself -- reproducing the
        # same collision server-side even once the agent stopped making it.
        # Sending it keeps one definition of identity across the wire.
        d["key"] = self.key
        return d

    # Fields this class knows. Anything else on the wire is ignored rather than
    # fatal -- see from_dict.
    _FIELDS: ClassVar[frozenset] = frozenset()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Event":
        """Decode, tolerating fields this version has never heard of.

        The server and the two agents deploy separately, so a newer sender will
        eventually include a key an older receiver does not have. Passing it
        straight to the constructor raised TypeError and killed the decode --
        which, for the hedge role, means it stops hedging because of a field it
        did not need. Unknown keys are dropped; missing ones keep their defaults.
        """
        known = {f.name for f in fields(cls)}
        d = {k: v for k, v in d.items() if k in known}
        d["kind"] = Kind(d["kind"])
        d["at"] = datetime.fromisoformat(d["at"])
        if d.get("side"):
            d["side"] = Side(d["side"])
        if d.get("order_type"):
            d["order_type"] = OrderType(d["order_type"])
        d["open_tickets"] = tuple(d.get("open_tickets") or ())
        d["pending_tickets"] = tuple(d.get("pending_tickets") or ())
        return cls(**d)
