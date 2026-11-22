"""Local mode: the prop role talking straight to the hedge role.

`DirectBus` existed for months, read as finished, and had never been run. It had
four defects, every one of which only shows up when the path is actually
exercised:

  1. no `fetch_mandate` and no `heartbeat`, so the hedge role got no mandate and
     refused every trade while the dashboard showed both agents dead;
  2. inbound events went through `store.enqueue`, joining the send queue;
  3. snapshots were queued, so stale state could be replayed at PairGuard;
  4. a failed direct send was never recovered -- the docstring claimed the peer
     would catch up from the control host, and nothing ever asked it to.

These run two real buses over loopback, because that is the only way the gap
between "reads as finished" and "works" gets closed.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

import pytest

from prop_hedge.bus.direct import DirectBus
from prop_hedge.core.events import Event, Kind, Side
from prop_hedge.core.store import Store

MANDATE = {"lineage_id": "9", "stage": "eval1", "k_per_percent": 75.0,
           "max_hedge_lots": 6.0,
           "lots_per_prop_lot": 0.075, "version": 1}

PROP_PORT, HEDGE_PORT = 8791, 8792


class FakeMirror:
    """Stands in for the http bus. Records what the control host is asked."""

    def __init__(self, mandate=None, answered=True):
        self.mandate = mandate
        # **WHETHER THE CONTROL HOST ANSWERED AT ALL**, which is a different
        # fact from what it answered with. `HttpBus` sets this in four places
        # and `DirectBus` did not forward it -- see the stand-down tests at
        # the bottom of this file.
        self.last_mandate_answered = answered
        self.heartbeats: list = []
        self.published: list = []
        self.drained = 0
        self.closed = False
        self.inbox: list = []          # events the control host would hand back
        self.mandate_calls: list = []
        self.polls = 0

    def fetch_mandate(self, lineage_id=None):
        self.mandate_calls.append(lineage_id)
        return self.mandate

    def heartbeat(self, payload):
        self.heartbeats.append(payload)
        return True

    def publish(self, ev):
        self.published.append(ev)
        return True

    def poll(self, handler):
        self.polls += 1
        n = 0
        for ev in self.inbox:
            handler(ev)
            n += 1
        self.inbox = []
        return n

    def drain(self):
        self.drained += 1
        return 0

    def close(self):
        self.closed = True


def fill(ticket=5001) -> Event:
    return Event(kind=Kind.PROP_ORDER_FILLED, source_role="prop",
                 prop_ticket=ticket, lineage_id="9", symbol="XAUUSD",
                 side=Side.BUY, volume=4.0, price=2650.0, sl=2646.0, tp=2658.0)


@pytest.fixture
def pair(tmp_path):
    """A prop bus and a hedge bus, pointed at each other over loopback."""
    mirror_p, mirror_h = FakeMirror(), FakeMirror(mandate=MANDATE)
    prop = DirectBus(bind=f"127.0.0.1:{PROP_PORT}",
                     peer=f"http://127.0.0.1:{HEDGE_PORT}",
                     store=Store(tmp_path / "p.db"), role="prop",
                     secret="s3cret", mirror=mirror_p)
    hedge = DirectBus(bind=f"127.0.0.1:{HEDGE_PORT}", peer="",
                      store=Store(tmp_path / "h.db"), role="hedge",
                      secret="s3cret", mirror=mirror_h)
    yield prop, hedge, mirror_p, mirror_h
    prop.close()
    hedge.close()


def unsent(bus) -> int:
    return bus.store.conn.execute(
        "SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]


# --------------------------------------------------------------------------- #
# authority and monitoring do not move
# --------------------------------------------------------------------------- #
def test_the_mandate_still_comes_from_the_control_host(pair):
    """The showstopper. Without this the hedge role has no sizing authority and
    refuses every trade -- local mode would look like a dead hedge."""
    _prop, hedge, _mp, mirror_h = pair

    got = hedge.fetch_mandate("9")

    assert got is not None, "local mode must still get a mandate"
    assert got["k_per_percent"] == 75.0
    assert got["lots_per_prop_lot"] == 0.075
    assert mirror_h.mandate_calls == ["9"], "it must ask the control host"


def test_heartbeats_still_reach_the_control_host(pair):
    """Monitoring is unchanged in local mode. Without this the dashboard shows
    both agents as dead while they run perfectly."""
    _prop, hedge, _mp, mirror_h = pair

    assert hedge.heartbeat({"role": "hedge", "lineage_id": "9"}) is True
    assert mirror_h.heartbeats == [{"role": "hedge", "lineage_id": "9"}]


def test_the_ledger_still_gets_every_event(pair):
    """Queued locally and pushed by `drain` on its own schedule -- off the hot
    path, but not skipped."""
    prop, _hedge, _mp, _mh = pair
    prop.publish(fill())
    assert unsent(prop) == 1, "it must be queued for the control host"
    prop.drain()
    assert _mp.drained == 1


# --------------------------------------------------------------------------- #
# the hot path
# --------------------------------------------------------------------------- #
def test_a_fill_reaches_the_hedge_role_without_the_control_host(pair):
    prop, hedge, _mp, _mh = pair
    prop.publish(fill(7001))

    seen: list = []
    hedge.poll(seen.append)

    assert [e.prop_ticket for e in seen] == [7001]


def test_a_received_event_is_not_queued_for_sending(pair):
    prop, hedge, _mp, _mh = pair
    prop.publish(fill(7002))
    hedge.poll(lambda _e: None)

    assert unsent(hedge) == 0, "a received event is not ours to deliver"


def test_a_fill_is_handled_once_even_if_it_arrives_twice(pair):
    """At-least-once delivery: a retried POST must not open a second hedge."""
    prop, hedge, _mp, _mh = pair
    ev = fill(7003)
    prop.publish(ev)
    prop.publish(ev)

    seen: list = []
    hedge.poll(seen.append)

    assert len(seen) == 1


def test_snapshots_are_never_queued(pair):
    """State, not a transition. A replayed snapshot tells PairGuard about a
    ticket set that no longer exists, and it acts on exactly that."""
    prop, hedge, _mp, _mh = pair
    snap = Event(kind=Kind.PROP_SNAPSHOT, source_role="prop", lineage_id="9",
                 open_tickets=(1, 2))
    prop.publish(snap)

    assert prop.store.conn.execute(
        "SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    seen: list = []
    hedge.poll(seen.append)
    assert [e.kind for e in seen] == [Kind.PROP_SNAPSHOT], "still delivered"


# --------------------------------------------------------------------------- #
# the catch-up path
# --------------------------------------------------------------------------- #
def test_a_failed_direct_send_is_recovered_from_the_control_host(pair):
    """The peer was down, so the event never arrived over loopback. It is in
    the prop host's outbox and the control host will have it; the hedge role has
    to ASK, which is what nothing used to do."""
    prop, hedge, _mp, mirror_h = pair
    prop.peer = "http://127.0.0.1:1"          # nothing listening

    assert prop.publish(fill(7004)) is False
    assert unsent(prop) == 1, "kept for the ledger"

    seen: list = []
    assert hedge.poll(seen.append) == 0, "nothing arrived directly"

    # The control host has it, and the slow clock is due on the next pass.
    mirror_h.inbox = [fill(7004)]
    hedge._last_mirror_poll = 0.0
    hedge.poll(seen.append)

    assert [e.prop_ticket for e in seen] == [7004]


def test_the_catch_up_is_not_a_second_hot_path(pair):
    """It runs on a slow clock. Asking the control host every poll would put it
    straight back in the way, which is the thing local mode exists to avoid."""
    _prop, hedge, _mp, mirror_h = pair
    hedge._last_mirror_poll = 0.0
    hedge.poll(lambda _e: None)               # this one is due

    before = mirror_h.polls
    assert before == 1, "the due pass should have asked once"
    for _ in range(20):
        hedge.poll(lambda _e: None)
    assert mirror_h.polls == before, "20 polls must not be 20 round trips"


def test_closing_closes_the_mirror_too(pair, tmp_path):
    _prop, _hedge, _mp, mirror_h = pair
    bus = DirectBus(bind="127.0.0.1:8793", peer="",
                    store=Store(tmp_path / "x.db"), role="hedge",
                    secret="", mirror=mirror_h)
    bus.close()
    assert mirror_h.closed


# --------------------------------------------------------------------------- #
# the stand-down, over the bus that actually runs in production
# --------------------------------------------------------------------------- #
def test_the_direct_bus_forwards_whether_the_host_answered(pair):
    """**THE ONE-LINE HOLE THAT DISABLED THE STAND-DOWN IN PRODUCTION.**

    `5e6f6bc` fixed a serious bug: a lineage settles, the operator resets the
    demo and starts the next challenge, and for up to 900 seconds the agent is
    still hedging from the DEAD attempt's K. A fresh eval1 (K ~72) mirrored at
    a blown eval2's (~145) is a 2x over-hedge -- and an over-hedged failure
    pays out MORE than was sunk, which turns blowing up into a profit. That is
    the one invariant the whole model rests on.

    The fix distinguishes three answers, and the distinction is carried
    entirely by `last_mandate_answered`:

        answered + a mandate   -> use it
        answered + no mandate  -> STAND DOWN
        not answered           -> the host is unreachable; keep the cache

    `HttpBus` sets the flag. `DirectBus` forwarded `last_mandate_reason` and
    stopped, so `mandate._answered()` -- which reads it with
    `getattr(bus, ..., False)` -- got the default, for ever. `stand_down` is
    `answered and mandate is None`, so it could never be true.

    And `agents/hedge.yaml` and `agents/prop.yaml` both say `bus: direct`. The
    fix was live in the code and inert in the deployment.
    """
    _prop, hedge, _mp, mirror_h = pair
    assert hedge.last_mandate_answered is True

    mirror_h.last_mandate_answered = False
    assert hedge.last_mandate_answered is False, (
        "a bus that cannot answer must not look like a host saying 'nothing "
        "is open' -- that is the difference between keeping the cache and "
        "standing down")


def test_a_settled_lineage_stands_the_agent_down_over_the_direct_bus(pair):
    """The behaviour, end to end, over the transport the agents run.

    A test over `HttpBus` passed throughout the window in which this was
    broken, which is the general lesson: **a safety behaviour proved against
    one transport is not proved for the deployment.**
    """
    from prop_hedge.core.mandate import acquire

    class Cfg:
        lineage_id = "auto"

        def pinned_lineage(self):
            return None

    _prop, hedge, _mp, mirror_h = pair
    cfg = Cfg()

    answer = acquire(hedge, cfg)
    assert answer.mandate is not None
    assert answer.stand_down is False

    # The lineage settles: the host answers, and the answer is "nothing".
    mirror_h.mandate = None
    mirror_h.last_mandate_answered = True
    assert acquire(hedge, cfg).stand_down is True, (
        "the host said there is nothing open, so the cached K belongs to an "
        "attempt that has ended")

    # And the other direction: the host is simply unreachable.
    mirror_h.last_mandate_answered = False
    assert acquire(hedge, cfg).stand_down is False, (
        "a dropped link is not a settled lineage")
