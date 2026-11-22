"""The transport between roles, swappable because latency is a real trade-off.

    http    prop -> control host -> hedge     2 hops.  Hosts apart. Pendings.
    direct  prop -> hedge, control told in parallel.  1 hop.  Colocated. Market.

Both carry the same events and both reach the control host; `direct` does not
bypass the ledger, it stops the ledger being *in the way* of a fill (plan 4.4).

DELIVERY CONTRACT
-----------------
At-least-once, never exactly-once. The network does not offer exactly-once and
pretending otherwise is how a replayed fill opens a second hedge. Every consumer
deduplicates on `Event.key` through `Store.enqueue`, so at-least-once is enough.

Publishing must not raise. A control host that is down has to degrade to the local
outbox and keep hedging -- refusing to trade because a dashboard is unreachable
would turn a cosmetic outage into an unhedged prop trade.
"""

from __future__ import annotations

import logging
from typing import Callable, Protocol

from prop_hedge.core.events import Event

log = logging.getLogger(__name__)

Handler = Callable[[Event], None]


class Bus(Protocol):
    def publish(self, ev: Event) -> bool:
        """Best effort. False means "queued locally, not delivered yet"."""
        ...

    def drain(self) -> int:
        """Retry whatever is queued. Returns how many got through."""
        ...

    def poll(self, handler: Handler) -> int:
        """Deliver inbound events to `handler`. Returns how many were handled."""
        ...

    def close(self) -> None: ...


class LocalBus:
    """In-process, for tests and for a single-host deployment where one process
    runs nothing but the hedge role fed from a file or a queue.

    Not a toy: it is the reference implementation of the contract above, and the
    thing the role tests run against.
    """

    def __init__(self) -> None:
        self._inbox: list[Event] = []
        self.published: list[Event] = []
        self._seen: set[str] = set()

    def publish(self, ev: Event) -> bool:
        self.published.append(ev)
        self._inbox.append(ev)
        return True

    def drain(self) -> int:
        return 0

    def poll(self, handler: Handler) -> int:
        n = 0
        pending, self._inbox = self._inbox, []
        for ev in pending:
            # The dedupe a real consumer gets from Store.enqueue, so tests see
            # the same at-least-once-with-dedupe behaviour as production.
            # Snapshots describe STATE and are always applied -- see Event.dedupe.
            if ev.dedupe:
                if ev.key in self._seen:
                    continue
                self._seen.add(ev.key)
            handler(ev)
            n += 1
        return n

    def close(self) -> None:
        pass
