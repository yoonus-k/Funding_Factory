"""The HTTP bus against the control host's actual wire shapes.

This file exists because of a live failure. The agent ran for hours logging
"the control host is unreachable" while the same box answered the setup GUI
instantly. Two independent defects, both on this path, neither visible to any
other test:

  1. the bus sent `X-Dashboard-Key`; `tradesync/live/auth.py` reads `X-API-Key`, so
     every request 401'd -- mandate, publish, poll and heartbeat alike;
  2. `/factory/mandate` answers `{"mandate": {...}}`, and the envelope was fed
     straight to `Mandate.from_dict`, which read none of its own fields and
     built a version-0 mandate that could never authorise anything.

The suite was 84 tests green throughout, because every one of them runs on
`LocalBus` and `FakeSession`. Nothing asserted what actually goes on the wire.
These do: the headers are checked by NAME against the server's constant, and the
payload shapes are copied from the endpoints in `tradesync/live/factory_api.py`.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest

import fakehttp
from prop_hedge.bus.http import HttpBus
from prop_hedge.core.events import Event, Kind, Side
from prop_hedge.core.mandate import MandateCache
from prop_hedge.core.store import Store

# tradesync/live/auth.py: KEY_HEADER / NODE_HEADER. If these are ever renamed server
# side, this is the test that should go red.
KEY_HEADER = "X-API-Key"
NODE_HEADER = "X-Node-Id"

MANDATE = {
    "lineage_id": "7", "stage": "eval1", "k_per_percent": 55.0,
    "max_hedge_lots": 6.0,
    "hedge_ratio": 0.5, "version": 3, "ttl_seconds": 900.0,
    "symbol_map": {"XAUUSD": "XAUUSDr"}, "revoked": False,
    "execute": False, "require_confirm": True, "mirror_brackets": True,
    "basis_alert_points": 30.0, "deadman_seconds": 1800.0,
    "on_basis_blowout": "alert",
}


@pytest.fixture
def wire(tmp_path, monkeypatch):
    """A bus whose requests are recorded instead of sent.

    The seam is `http.client`, not `urllib`: the transport keeps one pooled
    connection now, because a fresh TLS handshake per request was ~230ms of
    every ~350ms round trip, and a market fill crosses this path twice.

    `reply` steers it -- `body` is the JSON answered, `raise` fails every call,
    `fail_once` fails the next one only.
    """
    reply: dict = {"body": {}}

    def handler(_sent):
        if reply.get("raise"):
            raise OSError(reply["raise"])
        if reply.pop("fail_once", False):
            raise OSError("server closed the connection")
        return 200, json.dumps(reply["body"]).encode()

    sent = fakehttp.install(monkeypatch, handler)
    bus = HttpBus(base_url="https://sync.example/", node_id="hedge-pc-1",
                  dashboard_key="SEKRIT", store=Store(tmp_path / "s.db"),
                  role="hedge")
    return bus, sent, reply


# --------------------------------------------------------------------------- #
# headers
# --------------------------------------------------------------------------- #
def test_requests_carry_the_header_the_server_reads(wire):
    bus, sent, reply = wire
    reply["body"] = {"mandate": MANDATE}
    bus.fetch_mandate("7")

    # urllib stores header names capitalize()d, so compare case-insensitively
    # rather than hard-coding its normalisation.
    hdr = {k.lower(): v for k, v in sent[-1].header_items()}
    assert hdr[KEY_HEADER.lower()] == "SEKRIT"
    assert hdr[NODE_HEADER.lower()] == "hedge-pc-1"
    # The old spelling must not come back under any name but the server's.
    assert "x-dashboard-key" not in hdr


def test_every_verb_authenticates(wire):
    """Not just the mandate: a 401 on publish loses fills silently, because
    `_flush_one` only marks them failed and retries later."""
    bus, sent, reply = wire
    ev = Event(kind=Kind.PROP_ORDER_FILLED, at=datetime.now(timezone.utc),
               prop_ticket=1, symbol="XAUUSD", side=Side.BUY, volume=0.5)
    reply["body"] = {}
    bus.publish(ev)
    reply["body"] = {"events": [], "cursor": "9"}
    bus.poll(lambda _e: None)
    bus.heartbeat({"role": "hedge"})

    assert len(sent) == 3
    for req in sent:
        hdr = {k.lower(): v for k, v in req.header_items()}
        assert hdr[KEY_HEADER.lower()] == "SEKRIT"


# --------------------------------------------------------------------------- #
# the mandate envelope
# --------------------------------------------------------------------------- #
def test_mandate_envelope_is_unwrapped(wire):
    bus, _sent, reply = wire
    reply["body"] = {"mandate": MANDATE}

    got = bus.fetch_mandate("7")
    assert got is not None
    # The failure mode was a dict that looked fine and carried nothing.
    assert got["version"] == 3
    assert got["k_per_percent"] == 55.0
    assert got["symbol_map"] == {"XAUUSD": "XAUUSDr"}
    assert "mandate" not in got


def test_no_active_lineage_reads_as_no_mandate(wire):
    """{"mandate": null, "reason": ...} is truthy. Returned as-is it became a
    version-0 Mandate, which is indistinguishable from a live one that has not
    arrived yet -- so the agent could never tell "nothing to hedge" from "link
    is down"."""
    bus, _sent, reply = wire
    reply["body"] = {"mandate": None, "reason": "no active lineage"}
    assert bus.fetch_mandate() is None


def test_unreachable_host_reads_as_no_mandate(wire):
    bus, _sent, reply = wire
    reply["raise"] = "connection refused"
    assert bus.fetch_mandate("7") is None


# --------------------------------------------------------------------------- #
# connection reuse
# --------------------------------------------------------------------------- #
def test_one_connection_serves_every_request(wire):
    """The latency fix. A new connection per call meant a full TLS handshake
    per call -- ~230ms of every ~350ms round trip to the control host."""
    bus, sent, reply = wire
    reply["body"] = {"mandate": MANDATE}

    for _ in range(5):
        bus.fetch_mandate("7")

    assert len(sent) == 5
    assert len(sent.connections) == 1, "a connection per request is the bug"


def test_a_dropped_connection_is_reopened_once(wire):
    """A pooled connection the server has since closed fails on the NEXT
    request rather than at close time, so one reopen is expected traffic and
    must not surface as an outage."""
    bus, sent, reply = wire
    reply["body"] = {"mandate": MANDATE}
    assert bus.fetch_mandate("7") is not None          # opens connection 1

    reply["fail_once"] = True
    assert bus.fetch_mandate("7") is not None, "a stale connection must retry"
    assert len(sent.connections) == 2, "it should have reopened exactly once"


def test_a_real_outage_still_reads_as_unreachable(wire):
    """One retry, and only one -- the rest is the outbox's job."""
    bus, _sent, reply = wire
    reply["raise"] = "no route to host"
    assert bus.fetch_mandate("7") is None
    assert bus.heartbeat({"role": "hedge"}) is False


def test_the_unwrapped_mandate_is_one_the_cache_accepts(wire, tmp_path):
    """End of the chain: what the wire yields must actually authorise a hedge.
    Both bugs stopped exactly here, in different ways."""
    bus, _sent, reply = wire
    reply["body"] = {"mandate": MANDATE}
    cache = MandateCache(Store(tmp_path / "m.db"))

    m = cache.accept(bus.fetch_mandate("7"))
    assert m.version == 3
    assert m.usable, m.why_not
    assert m.symbol_map["XAUUSD"] == "XAUUSDr"


# --------------------------------------------------------------------------- #
# back-off
# --------------------------------------------------------------------------- #
def test_a_failed_fetch_is_not_retried_every_tick(tmp_path):
    """At a 250ms poll this was four requests and four log lines a second, for
    as long as the outage lasted."""
    cache = MandateCache(Store(tmp_path / "b.db"), refresh_seconds=60.0)
    assert cache.needs_refresh()          # nothing cached yet

    cache.mark_attempt()                  # ... and it failed
    assert not cache.needs_refresh()


def test_the_standing_warning_is_throttled(tmp_path):
    cache = MandateCache(Store(tmp_path / "w.db"))
    assert cache.should_warn()
    assert not cache.should_warn()
    assert cache.should_warn(every=0.0)


# --------------------------------------------------------------------------- #
# following the active lineage
# --------------------------------------------------------------------------- #
class FakeBus:
    """Answers like /factory/mandate: by id, and without one."""

    def __init__(self, active: dict | None, known: dict | None = None):
        self.active, self.known = active, known or {}
        self.asked: list = []

    def fetch_mandate(self, lineage_id=None):
        self.asked.append(lineage_id)
        # The real transports set this: it is how `acquire` tells "the host
        # says nothing is open" from "I could not reach the host", and it
        # stands the hedge down only on the first.
        self.last_mandate_answered = True
        if lineage_id is None:
            got = self.active
        else:
            got = self.known.get(str(lineage_id))
        self.last_mandate_reason = "" if got else "no active lineage"
        return got


class Cfg:
    def __init__(self, lineage_id=""):
        self.lineage_id = lineage_id

    def pinned_lineage(self):
        want = (self.lineage_id or "").strip()
        return None if not want or want.lower() == "auto" else want


def test_auto_asks_for_whatever_is_active():
    from prop_hedge.core.mandate import acquire
    bus = FakeBus(active=dict(MANDATE, lineage_id="9"))
    got = acquire(bus, Cfg("auto"))
    assert got.mandate["lineage_id"] == "9"
    assert bus.asked == [None], "a host on auto must not pin anything"


def test_a_dead_pin_falls_through_to_the_active_lineage():
    """Settling or deleting a challenge used to stop the hedge dead: the config
    still named the old id, every fetch came back empty, and the agent refused
    every trade while reporting itself healthy. Three separate evenings."""
    from prop_hedge.core.mandate import acquire
    bus = FakeBus(active=dict(MANDATE, lineage_id="9"), known={})   # 8 is gone
    cfg = Cfg("8")

    got = acquire(bus, cfg)

    assert got.mandate["lineage_id"] == "9", "it must follow rather than refuse"
    assert bus.asked == ["8", None]
    # **AND STOP PINNING.** This used to write "9" back, which pins the host
    # again -- to a number that goes stale the moment attempt 9 settles, and
    # then the same fallback runs on the next lineage, and the next. Every
    # cycle spends a refresh interval asking for a dead id. A pin just shown
    # to be stale is evidence against pinning, not for a different pin.
    assert cfg.lineage_id == "auto"


def test_a_live_pin_is_honoured_and_nothing_else_is_asked():
    """Pinning must still mean pinning: a host deliberately tied to one lineage
    does not get silently moved while that lineage is alive."""
    from prop_hedge.core.mandate import acquire
    bus = FakeBus(active=dict(MANDATE, lineage_id="9"),
                  known={"8": dict(MANDATE, lineage_id="8")})
    cfg = Cfg("8")

    got = acquire(bus, cfg)

    assert got.mandate["lineage_id"] == "8"
    assert bus.asked == ["8"], "no fallback when the pin resolves"
    assert cfg.lineage_id == "8", "a pin that WORKS is left alone"


def test_no_lineage_at_all_is_still_a_refusal():
    """Following the active lineage must not invent one.

    And it is a STAND-DOWN, not a shrug: the host answered, so the agent
    stops hedging now rather than coasting on the cached mandate until its
    900-second TTL runs out. Fifteen minutes is long enough for the operator
    to reset the demo and start the next challenge.
    """
    from prop_hedge.core.mandate import acquire
    bus = FakeBus(active=None)
    for cfg in (Cfg("8"), Cfg("auto")):
        got = acquire(bus, cfg)
        assert got.mandate is None
        assert got.stand_down is True


# --------------------------------------------------------------------------- #
# the stream stays in order
# --------------------------------------------------------------------------- #
def _ev(kind, ticket):
    from prop_hedge.core.events import Event, Side
    return Event(kind=kind, source_role="hedge", prop_ticket=ticket,
                 hedge_ticket=ticket + 1, lineage_id="7", symbol="XAUUSDr",
                 side=Side.SELL, volume=0.35, price=2650.0)


def test_a_new_event_does_not_jump_the_queue(wire):
    """**EVENTS COULD ARRIVE OUT OF ORDER AFTER AN OUTAGE, STRUCTURALLY.**

    `publish` sent each new event immediately even while older ones sat
    unsent, and left `drain` to catch up afterwards. So an outage did not
    merely delay the stream, it REORDERED it -- and the control host has
    already met one: a `HEDGE_PLACED` arriving nine minutes after the
    `HEDGE_CLOSED` for the same ticket, which resurrected a settled pair.
    That one case is handled on the server; the ordering was a property of
    the transport, so every handler written since has had to know it.

    With the queue drained in order first, an event can still arrive LATE but
    it cannot arrive before something that was queued ahead of it.
    """
    from prop_hedge.core.events import Kind
    bus, sent, reply = wire

    # The link is down: the first event queues and nothing goes out.
    reply["raise"] = "connection refused"
    assert bus.publish(_ev(Kind.HEDGE_PLACED, 9001)) is False

    # Still down, and a second event is published. It must not be posted
    # ahead of the first.
    assert bus.publish(_ev(Kind.HEDGE_CLOSED, 9001)) is False

    # The link comes back and the next publish drains in order. Everything
    # recorded before this line was an attempt that RAISED, so the delivered
    # stream is what follows.
    reply.pop("raise")
    reply["body"] = {"ok": True}
    before = len(sent)
    assert bus.publish(_ev(Kind.HEDGE_PLACED, 9002)) is True

    posted = [s.json() for s in sent[before:] if s.path.endswith("/events")]
    kinds = [e["events"][0]["kind"] for e in posted]
    assert kinds == ["HEDGE_PLACED", "HEDGE_CLOSED", "HEDGE_PLACED"], kinds
    assert [e["events"][0]["prop_ticket"] for e in posted] == [9001, 9001, 9002]


def test_an_empty_queue_is_still_one_post(wire):
    """The common path must not get slower. Nothing is queued, so there is
    nothing to drain and the event goes straight out."""
    from prop_hedge.core.events import Kind
    bus, sent, reply = wire
    reply["body"] = {"ok": True}
    before = len(sent)
    assert bus.publish(_ev(Kind.HEDGE_PLACED, 9100)) is True
    assert len([x for x in sent[before:] if x.path.endswith("/events")]) == 1
