"""The outbox, and the snapshot cadence that fills it.

Written after a live failure that 92 green tests did not see. Three defects,
one chain:

  1. `Event.key` was a property that called `next(_SEQ)` on every read, so it
     returned a different string each time. The outbox INSERTed under one key
     and `mark_sent` updated under another, matching no row -- so nothing was
     EVER marked sent.
  2. Every unsent row was therefore re-posted by `drain()` every 10 seconds,
     forever, in a growing batch. The supervisor loop is single threaded, so
     the heartbeat was starved and the dashboard showed both agents stale while
     they were in fact running perfectly.
  3. Underneath it, the prop role emitted a snapshot on EVERY poll -- four a
     second, each a persisted row locally and on the server.

Nothing above is visible in a test that runs a handful of ticks and never looks
at the queue afterwards, which is exactly what the end-to-end rig did. These
assert the properties that were violated: a key is stable, the queue drains to
empty, state is not replayed, and an idle account is quiet.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from prop_hedge.bus.http import HttpBus
from prop_hedge.events import Event, Kind, Side
from prop_hedge.mt5.fakes import FakeSession
from prop_hedge.mt5.session import ReadOnly
from prop_hedge.roles.prop import PropRole
from prop_hedge.store import Store


class FakeResponse:
    def __init__(self, body=b"{}"):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


@pytest.fixture
def bus(tmp_path, monkeypatch):
    posted = []

    def fake_urlopen(req, timeout=None, context=None):
        posted.append(json.loads(req.data.decode()) if req.data else None)
        return FakeResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    store = Store(tmp_path / "o.db")
    b = HttpBus(base_url="https://x.test", node_id="n1", dashboard_key="k",
                store=store, role="prop")
    return b, store, posted


def unsent(store):
    return store.conn.execute(
        "SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]


# --------------------------------------------------------------------------- #
# the key
# --------------------------------------------------------------------------- #
def test_a_key_does_not_change_when_you_read_it_twice():
    """The whole bug in one line."""
    snap = Event(kind=Kind.PROP_SNAPSHOT, lineage_id="8")
    assert snap.key == snap.key == snap.key


def test_two_snapshots_still_get_different_keys():
    """...while keeping the property the counter was introduced for: Windows'
    ~15ms clock makes two polls share a timestamp, and keying on that alone
    silently dropped the second one."""
    a = Event(kind=Kind.PROP_SNAPSHOT, at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    b = Event(kind=Kind.PROP_SNAPSHOT, at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert a.key != b.key


def test_the_key_survives_the_wire():
    """It has to: the server dedupes on it, so a key that is regenerated on
    decode would make every replay look like a new event."""
    ev = Event(kind=Kind.PROP_ORDER_FILLED, prop_ticket=11, symbol="XAUUSD",
               side=Side.BUY, volume=0.1)
    assert Event.from_dict(ev.to_dict()).key == ev.key

    snap = Event(kind=Kind.PROP_SNAPSHOT, lineage_id="8")
    assert Event.from_dict(snap.to_dict()).key == snap.key


# --------------------------------------------------------------------------- #
# the queue
# --------------------------------------------------------------------------- #
def test_a_delivered_event_leaves_the_queue(bus):
    b, store, posted = bus
    ev = Event(kind=Kind.PROP_ORDER_FILLED, prop_ticket=42, symbol="XAUUSD",
               side=Side.BUY, volume=0.5)
    assert b.publish(ev)
    assert len(posted) == 1
    assert unsent(store) == 0, "delivered and still queued: mark_sent missed"


def test_the_queue_does_not_grow_while_the_link_is_up(bus):
    b, store, _posted = bus
    for ticket in range(25):
        b.publish(Event(kind=Kind.PROP_ORDER_FILLED, prop_ticket=ticket,
                        symbol="XAUUSD", side=Side.BUY, volume=0.1))
    assert unsent(store) == 0
    # And a drain has nothing to do, rather than 25 posts to repeat.
    assert b.drain() == 0


def test_a_failed_send_is_kept_and_retried(bus, monkeypatch):
    """The other half: the queue exists so a fill is never lost."""
    b, store, _posted = bus
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    ev = Event(kind=Kind.PROP_ORDER_FILLED, prop_ticket=7, symbol="XAUUSD",
               side=Side.BUY, volume=0.1)
    assert not b.publish(ev)
    assert unsent(store) == 1

    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *a, **k: FakeResponse())
    assert b.drain() == 1
    assert unsent(store) == 0


def test_a_snapshot_is_never_queued(bus):
    """State, not a transition. A replayed snapshot tells the hedge role about
    a ticket set that no longer exists, and PairGuard acts on exactly that."""
    b, store, posted = bus
    b.publish(Event(kind=Kind.PROP_SNAPSHOT, lineage_id="8",
                    open_tickets=(1, 2)))
    assert len(posted) == 1, "it should still be sent"
    assert store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_a_lost_snapshot_is_not_retried(bus, monkeypatch):
    b, store, _posted = bus
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert not b.publish(Event(kind=Kind.PROP_SNAPSHOT, lineage_id="8"))
    assert store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert b.drain() == 0


# --------------------------------------------------------------------------- #
# the cadence
# --------------------------------------------------------------------------- #
def make_role(session=None):
    session = session or FakeSession(balance=100_000.0)
    return PropRole(session=ReadOnly(session), lineage_id="8"), session


def test_an_idle_account_is_quiet():
    """Four snapshots a second, for ever, was ~350k server rows a day."""
    role, _session = make_role()
    role.adopt()
    role.snapshot_seconds = 60.0           # nothing is due during this test

    # One keepalive on the first pass is expected and wanted -- the server
    # should learn the ticket set immediately. What must not happen is forty.
    emitted = [ev for _ in range(40) for ev in role.poll()]
    assert len(emitted) <= 1, f"an idle account emitted {len(emitted)} event(s)"


def test_a_change_is_reported_at_once():
    """The cadence must not cost latency: the hedge is placed off the fill, and
    the snapshot is what PairGuard reconciles against."""
    role, session = make_role()
    role.adopt()
    role.snapshot_seconds = 60.0

    role.poll()                            # let the first keepalive go out
    session.inject_position(ticket=501, symbol="XAUUSD", side=Side.BUY,
                            volume=0.5, price_open=2400.0, sl=2390.0, tp=2420.0)
    kinds = [ev.kind for ev in role.poll()]
    assert Kind.PROP_ORDER_FILLED in kinds
    assert Kind.PROP_SNAPSHOT in kinds, "the guard needs the new ticket set now"


def test_the_keepalive_still_fires():
    """The dead-man has to be fed even when nothing happens for hours."""
    role, _session = make_role()
    role.adopt()
    role.snapshot_seconds = 0.0            # everything is due

    assert any(ev.kind is Kind.PROP_SNAPSHOT for ev in role.poll())


# --------------------------------------------------------------------------- #
# inbound is not outbound
# --------------------------------------------------------------------------- #
def test_a_received_event_is_not_queued_for_sending(bus):
    """The hedge role polls the control host, so everything the prop role sends
    arrives here. Queuing those for delivery made the agent post the server's
    own events back to it, and report hundreds unsent while fully up to date."""
    b, store, posted = bus
    ev = Event(kind=Kind.PROP_ORDER_FILLED, prop_ticket=77, symbol="XAUUSD",
               side=Side.BUY, volume=0.1)

    seen = []
    import json as _json
    import urllib.request

    def reply(req, timeout=None, context=None):
        if req.get_method() == "GET":
            return FakeResponse(_json.dumps(
                {"events": [ev.to_dict()], "cursor": "1"}).encode())
        posted.append(_json.loads(req.data.decode()))
        return FakeResponse()

    urllib.request.urlopen = reply
    assert b.poll(seen.append) == 1
    assert len(seen) == 1, "it must still reach the handler"
    assert unsent(store) == 0, "a received event is not ours to deliver"
    assert b.drain() == 0


def test_a_received_event_is_handled_once(bus, monkeypatch):
    """The dedupe the row exists for in the first place."""
    b, store, _posted = bus
    ev = Event(kind=Kind.PROP_ORDER_FILLED, prop_ticket=78, symbol="XAUUSD",
               side=Side.BUY, volume=0.1)
    import json as _json
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: FakeResponse(
        _json.dumps({"events": [ev.to_dict()], "cursor": "1"}).encode()))

    seen = []
    b.poll(seen.append)
    b.poll(seen.append)
    assert len(seen) == 1
