"""The HTTP bus against the control host's actual wire shapes.

This file exists because of a live failure. The agent ran for hours logging
"the control host is unreachable" while the same box answered the setup GUI
instantly. Two independent defects, both on this path, neither visible to any
other test:

  1. the bus sent `X-Dashboard-Key`; `wwa/live/auth.py` reads `X-API-Key`, so
     every request 401'd -- mandate, publish, poll and heartbeat alike;
  2. `/factory/mandate` answers `{"mandate": {...}}`, and the envelope was fed
     straight to `Mandate.from_dict`, which read none of its own fields and
     built a version-0 mandate that could never authorise anything.

The suite was 84 tests green throughout, because every one of them runs on
`LocalBus` and `FakeSession`. Nothing asserted what actually goes on the wire.
These do: the headers are checked by NAME against the server's constant, and the
payload shapes are copied from the endpoints in `wwa/live/factory_api.py`.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from prop_hedge.bus.http import HttpBus
from prop_hedge.events import Event, Kind, Side
from prop_hedge.mandate import MandateCache
from prop_hedge.store import Store

# wwa/live/auth.py: KEY_HEADER / NODE_HEADER. If these are ever renamed server
# side, this is the test that should go red.
KEY_HEADER = "X-API-Key"
NODE_HEADER = "X-Node-Id"

MANDATE = {
    "lineage_id": "7", "stage": "eval1", "k_per_percent": 55.0,
    "risk_pct_points": 3.3333333333333335, "max_hedge_lots": 6.0,
    "hedge_ratio": 0.5, "version": 3, "ttl_seconds": 900.0,
    "symbol_map": {"XAUUSD": "XAUUSDr"}, "revoked": False,
    "execute": False, "require_confirm": True, "mirror_brackets": True,
    "basis_alert_points": 30.0, "deadman_seconds": 1800.0,
    "on_basis_blowout": "alert",
}


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False


@pytest.fixture
def wire(tmp_path, monkeypatch):
    """A bus whose urlopen is recorded instead of sent."""
    sent: list = []
    reply: dict = {"body": {}}

    def fake_urlopen(req, timeout=None, context=None):
        sent.append(req)
        return FakeResponse(json.dumps(reply["body"]).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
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


def test_unreachable_host_reads_as_no_mandate(wire, monkeypatch):
    bus, _sent, _reply = wire

    def boom(*_a, **_kw):
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    assert bus.fetch_mandate("7") is None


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
        if lineage_id is None:
            return self.active
        return self.known.get(str(lineage_id))


class Cfg:
    def __init__(self, lineage_id=""):
        self.lineage_id = lineage_id

    def pinned_lineage(self):
        want = (self.lineage_id or "").strip()
        return None if not want or want.lower() == "auto" else want


def test_auto_asks_for_whatever_is_active():
    from prop_hedge.mandate import acquire
    bus = FakeBus(active=dict(MANDATE, lineage_id="9"))
    got = acquire(bus, Cfg("auto"))
    assert got["lineage_id"] == "9"
    assert bus.asked == [None], "a host on auto must not pin anything"


def test_a_dead_pin_falls_through_to_the_active_lineage():
    """Settling or deleting a challenge used to stop the hedge dead: the config
    still named the old id, every fetch came back empty, and the agent refused
    every trade while reporting itself healthy. Three separate evenings."""
    from prop_hedge.mandate import acquire
    bus = FakeBus(active=dict(MANDATE, lineage_id="9"), known={})   # 8 is gone
    cfg = Cfg("8")

    got = acquire(bus, cfg)

    assert got["lineage_id"] == "9", "it must follow rather than refuse"
    assert bus.asked == ["8", None]
    assert cfg.lineage_id == "9", "and re-pin, so the next poll asks directly"


def test_a_live_pin_is_honoured_and_nothing_else_is_asked():
    """Pinning must still mean pinning: a host deliberately tied to one lineage
    does not get silently moved while that lineage is alive."""
    from prop_hedge.mandate import acquire
    bus = FakeBus(active=dict(MANDATE, lineage_id="9"),
                  known={"8": dict(MANDATE, lineage_id="8")})
    cfg = Cfg("8")

    got = acquire(bus, cfg)

    assert got["lineage_id"] == "8"
    assert bus.asked == ["8"], "no fallback when the pin resolves"


def test_no_lineage_at_all_is_still_a_refusal():
    """Following the active lineage must not invent one."""
    from prop_hedge.mandate import acquire
    bus = FakeBus(active=None)
    assert acquire(bus, Cfg("8")) is None
    assert acquire(bus, Cfg("auto")) is None
