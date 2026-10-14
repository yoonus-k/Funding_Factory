"""The prop role: watch the challenge account, emit events, touch nothing.

It holds a `ReadOnly` session, so every write path raises in our own process
before it can reach a broker (plan 4.3). The factory never sends an order to a
prop account; this role's entire job is to notice things.

DIFFING, NOT LISTENING
----------------------
There is no `OnTradeTransaction` in the MetaTrader5 Python package -- no push
events exist at all (plan 4.7). So each tick we read the full set of positions
and pending orders and diff it against the last one. Everything this role emits
is derived from that diff.

Two consequences worth being honest about:

* **Detection latency is bounded by the poll interval, not by zero.** On market
  entries that is the dominant term in basis (plan 6.4), which is why
  `poll_interval_ms` is configuration and the observed distribution goes on the
  dashboard.
* **A position that opens and closes inside one interval is invisible.** It can
  only happen if the prop trade is held for under ~250 ms, which no manual trade
  is; recorded here because it is a real limit of polling rather than a bug to
  hunt later.

FIRST SNAPSHOT IS NOT A BURST OF FILLS
--------------------------------------
On startup -- or after a reconnect -- everything currently open looks "new". If
that were emitted as PROP_ORDER_FILLED the hedge role would open a mirror for
every position that already has one. So the first diff after a (re)connect is
ADOPTED, not announced: it seeds the baseline and emits nothing. Reconciling the
adopted state against existing hedges is PairGuard's job, and it already does it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic

from ..events import Event, Kind, OrderType, Side
from ..mt5.session import PendingOrder, Position, ReadOnly

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class _Snap:
    """What the prop terminal looked like last time we asked."""

    positions: dict[int, Position] = field(default_factory=dict)
    pendings: dict[int, PendingOrder] = field(default_factory=dict)
    balance: float = 0.0
    equity: float = 0.0
    # WHICH ACCOUNT this picture is of. Every event below is a DIFF of two
    # snapshots, and a diff between two different accounts is fiction -- see
    # `poll`. The login was already being read for the heartbeat and thrown
    # away here, which is precisely how the fiction got out.
    login: int = 0


@dataclass(slots=True)
class PropRole:
    session: ReadOnly
    lineage_id: str
    symbol: str | None = None          # None watches every symbol
    # The firm's max-loss line, so a breach can be announced rather than inferred
    # from positions disappearing. 0 disables the check.
    starting_balance: float = 0.0
    max_loss_pct: float = 0.0

    # How often a snapshot goes out when NOTHING has changed. It only has to
    # keep PairGuard's dead-man fresh, and that is measured in minutes, so this
    # is deliberately far slower than the poll.
    snapshot_seconds: float = 5.0

    _snap: _Snap = field(default_factory=_Snap)
    _adopted: bool = False
    _disabled_sent: bool = False
    _last_snapshot: float = 0.0
    _specs: dict = field(default_factory=dict)

    # ------------------------------------------------------------------ #
    def adopt(self) -> int:
        """Seed the baseline without emitting. Call on connect and reconnect.

        Returns how many live items were adopted, for the log -- an operator
        restarting mid-trade wants to see that number, not silence.
        """
        self._snap = self._read()
        self._adopted = True
        n = len(self._snap.positions) + len(self._snap.pendings)
        log.info("prop role adopted %d live item(s) without emitting "
                 "(PairGuard reconciles them)", n)
        return n

    def set_max_loss(self, pct: float) -> bool:
        """Adopt the firm's max-loss line for the stage that is running.

        The control host owns this number because K is sized from it, and it
        changes at a stage boundary -- eval is one percentage, funded another.
        Returns whether anything moved, for the log.

        Re-arms the announcement: a TIGHTER line can already be breached by the
        balance we are sitting on, and `_breach_event` fires once per account.
        Without this, moving 10% -> 9% on an account already 9.1% down would
        adopt the correct rule and still never say so.
        """
        if pct <= 0 or abs(pct - self.max_loss_pct) <= 1e-9:
            return False
        self.max_loss_pct = float(pct)
        self._disabled_sent = False
        return True

    def _contract_size(self, symbol: str) -> float | None:
        """This broker's contract size, cached. Read rather than configured --
        it is a property of the instrument at this firm, and guessing it is how
        a hedge ends up a hundredth of the size it should be."""
        if symbol not in self._specs:
            try:
                self._specs[symbol] = float(
                    self.session.symbol_spec(symbol).contract_size)
            except Exception as exc:
                log.debug("no contract size for %s: %s", symbol, exc)
                self._specs[symbol] = None
        return self._specs[symbol]

    def _snapshot_due(self) -> bool:
        now = monotonic()
        if now - self._last_snapshot < self.snapshot_seconds:
            return False
        self._last_snapshot = now
        return True

    def poll(self) -> list[Event]:
        """One pass. Returns the events the diff implies, oldest intent first."""
        if not self.session.alive():
            # Say nothing. A role that cannot see the account must not emit
            # "everything closed" -- that would flatten every hedge on a link
            # blip. Staleness is reported by the heartbeat instead, and the
            # dead-man timer is the backstop (plan 11).
            return []

        if not self._adopted:
            self.adopt()
            return [self._snapshot_event(self._snap)]

        now = self._read()

        # THE TERMINAL CAN BE RELOGGED UNDER US, and every event this role
        # emits is a diff of two snapshots. Diff two DIFFERENT accounts and the
        # output is fiction: the old account's open positions read as closures
        # and the new account's read as brand-new fills.
        #
        # That is not hypothetical. On 14 Oct, switching the prop terminal to a
        # fresh account mid-session emitted ELEVEN fabricated fills for prop
        # tickets that had closed two days earlier. The hedge role is
        # event-driven and obedient, so it placed eleven REAL market orders on
        # the personal account and the guard closed them all within 700ms --
        # about $33 of spread and commission for trades nobody asked for, and
        # eleven unhedged gold positions in the window where it could have been
        # far worse. The server's event keys are unique, so its books never saw
        # them; the broker did.
        #
        # So: re-seed, say so loudly, and emit only a snapshot. The hedges that
        # belonged to the old account are then orphans by the normal route --
        # their prop tickets are absent from an authoritative snapshot, and
        # PairGuard closes them, which is exactly right.
        if self._snap.login and now.login and now.login != self._snap.login:
            log.warning("prop terminal changed account: %s -> %s. Re-seeding "
                        "the baseline; emitting no fills or closures for this "
                        "transition (%d position(s), %d pending now).",
                        self._snap.login, now.login,
                        len(now.positions), len(now.pendings))
            self._snap = now
            self._disabled_sent = False
            return [self._snapshot_event(now)]

        out: list[Event] = []

        out += self._pending_events(now)
        out += self._position_events(now)
        out += self._modify_events(now)
        out += self._breach_event(now)

        # A snapshot every poll is 4 a second, for ever: it filled the server's
        # event log at ~350k rows a day and gave the local outbox more work than
        # the link could carry. What PairGuard actually needs is the CURRENT
        # ticket set and a recent timestamp for its dead-man, so send one when
        # something moved, and otherwise a keepalive on a slow clock.
        changed = (now.positions.keys() != self._snap.positions.keys()
                   or now.pendings.keys() != self._snap.pendings.keys())
        self._snap = now
        if changed or self._snapshot_due():
            out.append(self._snapshot_event(now))
        return out

    # ------------------------------------------------------------------ #
    def _read(self) -> _Snap:
        acct = self.session.account()
        return _Snap(
            positions={p.ticket: p for p in self.session.positions(self.symbol)},
            pendings={o.ticket: o for o in self.session.pending_orders(self.symbol)},
            balance=acct.balance, equity=acct.equity, login=int(acct.login or 0))

    def _pending_events(self, now: _Snap) -> list[Event]:
        out = []
        for ticket, o in now.pendings.items():
            if ticket not in self._snap.pendings:
                # A resting prop order. Mirroring it as a pending at the same
                # price is the only way to get zero entry basis (plan 6.2).
                out.append(Event(
                    kind=Kind.PROP_ORDER_PLACED, source_role="prop",
                    prop_ticket=ticket, lineage_id=self.lineage_id,
                    symbol=o.symbol, side=o.side, order_type=o.order_type,
                    volume=o.volume, price=o.price_open, sl=o.sl, tp=o.tp,
                    contract_size=self._contract_size(o.symbol)))

        for ticket, o in self._snap.pendings.items():
            if ticket in now.pendings:
                continue
            if ticket in now.positions:
                continue        # it triggered; handled as a fill below
            # Cancelled or expired. The mirrored pending must go too: a resting
            # hedge for a trade that will never happen is a naked position
            # waiting to be triggered.
            out.append(Event(
                kind=Kind.PROP_ORDER_CANCELLED, source_role="prop",
                prop_ticket=ticket, lineage_id=self.lineage_id,
                symbol=o.symbol, reason="pending gone from the book"))
        return out

    def _position_events(self, now: _Snap) -> list[Event]:
        out = []
        for ticket, p in now.positions.items():
            if ticket in self._snap.positions:
                continue
            was_pending = ticket in self._snap.pendings
            out.append(Event(
                kind=Kind.PROP_ORDER_FILLED, source_role="prop",
                prop_ticket=ticket, lineage_id=self.lineage_id,
                symbol=p.symbol, side=p.side,
                # A ticket we had seen resting arrived as a pending; anything
                # else appeared already filled, i.e. a market entry. This is
                # plan 6.0 -- entry style is READ, never configured.
                order_type=(OrderType.LIMIT if was_pending else OrderType.MARKET),
                volume=p.volume, price=p.price_open, sl=p.sl, tp=p.tp,
                contract_size=self._contract_size(p.symbol)))

        for ticket, p in self._snap.positions.items():
            if ticket in now.positions:
                survivor = now.positions[ticket]
                if survivor.volume < p.volume - 1e-9:
                    out.append(Event(
                        kind=Kind.PROP_CLOSED, source_role="prop",
                        prop_ticket=ticket, lineage_id=self.lineage_id,
                        symbol=p.symbol, volume=p.volume,
                        volume_closed=round(p.volume - survivor.volume, 8),
                        reason="partial close"))
                continue
            # Gone: TP, SL, manual, or the firm force-closing it. We do not know
            # which and it does not matter -- the pairing invariant says the
            # hedge goes either way.
            out.append(Event(
                kind=Kind.PROP_CLOSED, source_role="prop",
                prop_ticket=ticket, lineage_id=self.lineage_id,
                symbol=p.symbol, volume=p.volume, volume_closed=p.volume,
                profit=p.profit, reason="position no longer open"))
        return out

    def _modify_events(self, now: _Snap) -> list[Event]:
        out = []
        for ticket, p in now.positions.items():
            was = self._snap.positions.get(ticket)
            if was is None:
                continue
            if (was.sl, was.tp) != (p.sl, p.tp):
                # The mirror has to move with it, inverted, or exit parity is
                # silently lost halfway through the trade.
                out.append(Event(
                    kind=Kind.PROP_MODIFIED, source_role="prop",
                    prop_ticket=ticket, lineage_id=self.lineage_id,
                    symbol=p.symbol, sl=p.sl, tp=p.tp))
        return out

    def _breach_event(self, now: _Snap) -> list[Event]:
        """Announce a max-loss breach instead of leaving it to be inferred.

        Without this, a blown account looks like "all positions closed at once",
        which is also what a terminal restart looks like. Naming it lets the hedge
        role close the whole lineage deliberately (plan 4.9).
        """
        if self._disabled_sent or self.starting_balance <= 0 or self.max_loss_pct <= 0:
            return []
        floor = self.starting_balance * (1.0 - self.max_loss_pct)
        if now.equity > floor + 1e-9:
            return []
        self._disabled_sent = True
        return [Event(
            kind=Kind.PROP_ACCOUNT_DISABLED, source_role="prop",
            lineage_id=self.lineage_id, balance=now.balance, equity=now.equity,
            reason=(f"equity {now.equity:.2f} at or below the max-loss floor "
                    f"{floor:.2f}"))]

    def _snapshot_event(self, snap: _Snap) -> Event:
        """The heartbeat, carrying the AUTHORITATIVE live set rather than a diff.

        PairGuard reconciles against this because it is specifically looking for
        the pair that no event ever mentioned. It needs BOTH lists: positions and
        still-resting pendings. Sending only positions made a mirrored pending
        look like a pair whose prop leg had vanished, and the guard cancelled it
        on the very next sweep -- caught by the end-to-end rig.
        """
        return Event(
            kind=Kind.PROP_SNAPSHOT, source_role="prop",
            lineage_id=self.lineage_id, balance=snap.balance, equity=snap.equity,
            open_tickets=tuple(sorted(snap.positions)),
            pending_tickets=tuple(sorted(snap.pendings)))
