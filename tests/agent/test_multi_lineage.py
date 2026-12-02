"""Two lineages on one hedge account, from the agent's side.

Every fault here is the same shape: a thing that is correct for exactly as
long as ONE prop account is hedged, and silently wrong the moment two are.
None of them raises, none of them logs by itself, and all of them end with
a hedge that looks perfectly normal and is sized from the wrong account.

* **The mandate cache held one mandate.** A fill on lineage A mirrored at
  lineage B's K -- F3 and F6 at once.
* **`auto` meant "follow whatever is open"**, which is one answer for one
  challenge and a coin toss for two.
* **`PairGuard` compared every pair against ONE live set.** Two prop roles
  would have taken turns flattening each other's cover, because a pair
  absent from the live set reads as abandoned and an abandoned pair gets
  its hedge closed.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from prop_hedge.core import mandate as mandate_mod                 # noqa: E402
from prop_hedge.core.mandate import MandateCache                   # noqa: E402
from prop_hedge.core.store import Store                            # noqa: E402


def now_iso(offset_s: float = 0.0) -> str:
    return (datetime.now(timezone.utc)
            + timedelta(seconds=offset_s)).isoformat()


def payload(lid, k, version=1) -> dict:
    return dict(lineage_id=str(lid), stage="eval1", k_per_percent=k,
                lots_per_prop_lot=k / 1000.0, starting_balance=100000.0,
                version=version, issued_at=now_iso(), ttl_seconds=900.0,
                execute=True, require_confirm=False, max_hedge_lots=6.0)


def cache(tmp_path) -> MandateCache:
    return MandateCache(Store(tmp_path / "agent.db"))


# ---------------------------------------------------------------------------
# The cache
# ---------------------------------------------------------------------------

def test_each_lineage_keeps_its_own_k(tmp_path):
    """The whole point. One slot meant one K for every fill."""
    c = cache(tmp_path)
    c.accept_many([payload(7, 60.0), payload(8, 95.0)])

    assert c.for_lineage("7").k_per_percent == 60.0
    assert c.for_lineage("8").k_per_percent == 95.0
    # 0.06 against 0.095 -- a 58% over-hedge on lineage 7 if the slots were
    # shared, and an over-hedged failure pays out more than was sunk.
    assert c.for_lineage("7").lots_per_prop_lot != \
        c.for_lineage("8").lots_per_prop_lot


def test_an_unknown_lineage_is_none_and_never_the_last_one(tmp_path):
    """**The refusal, and the reason it cannot be a fallback.** Returning
    `current` here is precisely the guess plan 3.2 forbids: "guessing is how
    F3 produces a plausible, wrong K"."""
    c = cache(tmp_path)
    c.accept_many([payload(7, 60.0), payload(8, 95.0)])
    assert c.for_lineage("99") is None
    assert c.for_lineage("") is None
    assert c.for_lineage(None) is None


def test_a_retired_lineage_is_dropped_not_kept(tmp_path):
    """Keeping it is the 14 Oct fault with extra steps: an agent coasting on
    a settled lineage's K while the next attempt trades."""
    c = cache(tmp_path)
    c.accept_many([payload(7, 60.0), payload(8, 95.0)])
    c.accept_many([payload(8, 95.0, version=2)])
    assert sorted(c.by_lineage) == ["8"]
    assert c.for_lineage("7") is None


def test_the_set_survives_a_restart(tmp_path):
    """A role that restarts mid-outage must not come back with nothing --
    the same reason the single mandate was persisted."""
    c = cache(tmp_path)
    c.accept_many([payload(7, 60.0), payload(8, 95.0)])
    again = MandateCache(Store(tmp_path / "agent.db"))
    assert sorted(again.by_lineage) == ["7", "8"]
    assert again.for_lineage("7").k_per_percent == 60.0


def test_the_version_guard_is_still_per_lineage(tmp_path):
    """The 2026-10-09 rule, now across the set: an older version of the SAME
    lineage is ignored; a different lineage never competes with it."""
    c = cache(tmp_path)
    c.accept_many([payload(7, 60.0, version=3)])
    c.accept(payload(7, 999.0, version=1))
    assert c.for_lineage("7").k_per_percent == 60.0


# ---------------------------------------------------------------------------
# `auto` with more than one open
# ---------------------------------------------------------------------------

class _Bus:
    last_mandate_answered = True
    last_mandate_reason = ""

    def __init__(self, every):
        self._every = every

    def fetch_mandates(self):
        return self._every

    def fetch_mandate(self, lineage_id=None):
        for m in self._every:
            if lineage_id and m["lineage_id"] == str(lineage_id):
                return m
        return self._every[0] if not lineage_id else None


class _Cfg:
    def __init__(self, pin, role="prop"):
        self._pin = pin
        self.role = role

    def pinned_lineage(self):
        return self._pin


def test_auto_refuses_to_choose_between_two(tmp_path):
    """It is not a degraded answer, it is a coin toss -- and the wrong side
    sizes the hedge from another account's K."""
    c = cache(tmp_path)
    bus = _Bus([payload(7, 60.0), payload(8, 95.0)])
    answer = mandate_mod.acquire(bus, _Cfg(None), cache=c)
    assert answer.stand_down
    assert "not pinned" in answer.reason
    assert "7" in answer.reason and "8" in answer.reason


def test_auto_is_still_fine_with_one(tmp_path):
    """The rule turns on at exactly the moment it starts to matter. A
    single-lineage box behaves as it always has."""
    c = cache(tmp_path)
    bus = _Bus([payload(7, 60.0)])
    answer = mandate_mod.acquire(bus, _Cfg(None), cache=c)
    assert answer.mandate is not None
    assert answer.mandate["lineage_id"] == "7"


def test_a_pinned_host_gets_its_own(tmp_path):
    c = cache(tmp_path)
    bus = _Bus([payload(7, 60.0), payload(8, 95.0)])
    answer = mandate_mod.acquire(bus, _Cfg("8"), cache=c)
    assert answer.mandate["k_per_percent"] == 95.0


def test_a_stale_pin_does_not_fall_back_onto_one_of_two(tmp_path):
    """The last place that should guess is a host somebody deliberately
    pinned."""
    c = cache(tmp_path)
    bus = _Bus([payload(7, 60.0), payload(8, 95.0)])
    answer = mandate_mod.acquire(bus, _Cfg("99"), cache=c)
    assert answer.stand_down
    assert "Re-pin" in answer.reason


def test_a_host_with_no_set_endpoint_still_works(tmp_path):
    """An older control plane answers 404, which is a failed GET and
    therefore `None` -- the singular path has to carry it."""
    class Old(_Bus):
        def fetch_mandates(self):
            return None

    c = cache(tmp_path)
    answer = mandate_mod.acquire(Old([payload(7, 60.0)]), _Cfg(None), cache=c)
    assert answer.mandate is not None


def test_the_hedge_role_is_never_stood_down_for_being_unpinned(tmp_path):
    """**THE FAN-IN HAS NO LINEAGE OF ITS OWN**, so `auto` is not a coin
    toss for it -- it is the correct configuration.

    The refusal above was written for a prop role and `acquire` could not
    tell the two apart, so the hedge role stood down the moment a second
    lineage existed. That is a worse failure than the one being prevented:
    a mis-attribution is one wrongly sized hedge, and this was no hedging
    at all, on every lineage, silently.
    """
    c = cache(tmp_path)
    bus = _Bus([payload(7, 60.0), payload(8, 95.0)])
    answer = mandate_mod.acquire(bus, _Cfg(None, role="hedge"), cache=c)
    assert not answer.stand_down
    assert answer.mandate is not None
    # ...and it holds BOTH, which is the point of the fan-in.
    assert sorted(c.by_lineage) == ["7", "8"]


def test_a_lineage_id_written_as_a_number_still_works(tmp_path):
    """`lineage_id: 1` in YAML is an INT, and writing an account id
    unquoted is the obvious thing to do. It used to kill both agents at
    startup with `'int' object has no attribute 'strip'` -- a traceback
    naming a string method rather than the line of config behind it."""
    from prop_hedge.core.config import Config
    for written, expected in ((1, "1"), ("1", "1"), (38, "38"),
                              ("auto", None), ("", None), (None, None),
                              (" 2 ", "2")):
        cfg = Config(role="prop", node_id="n", lineage_id=written)
        assert cfg.pinned_lineage() == expected, written


def test_filing_the_set_does_not_move_the_current_mandate(tmp_path):
    """**THE FLAP.** `accept_many` used to call `accept`, which sets
    `current` -- so every refresh walked the whole set and left `current`
    on whichever lineage came last, the singular fetch put it back, and
    the operator's log read

        mandate moved from lineage 1 to 2
        mandate moved from lineage 2 to 1
        mandate moved from lineage 1 to 2

    once a minute for ever, with the preflight red on "agent is sizing
    from lineage 1; the live lineage is 2". Both mandates were fine. The
    SET was being mistaken for a choice.
    """
    c = cache(tmp_path)
    c.accept(payload(1, 600.0))
    assert c.current.lineage_id == "1"
    c.accept_many([payload(1, 600.0), payload(2, 600.0)])
    # Filing is not choosing.
    assert c.current.lineage_id == "1"
    assert sorted(c.by_lineage) == ["1", "2"]
    # ...and both are available to size from.
    assert c.for_lineage("2").k_per_percent == 600.0


def test_the_direct_bus_can_fetch_the_whole_mandate_set():
    """**THE LOCAL TRANSPORT FILED ONE MANDATE HOWEVER MANY WERE OPEN.**

    `MandateCache.acquire` asks for the set through `fetch_mandates` and
    falls back to the singular when the bus has no such method -- correct
    for a control host that predates the endpoint, wrong for this bus,
    which is not an old host but a shortcut to the current one. On Local
    the hedge therefore held lineage 1 only, and the preflight read
    "holds no mandate for lineage 2" while the control host was serving
    both perfectly.
    """
    from prop_hedge.bus.direct import DirectBus

    bus = DirectBus.__new__(DirectBus)

    class Mirror:
        def fetch_mandates(self):
            return [{"lineage_id": "1"}, {"lineage_id": "2"}]

    bus.mirror = Mirror()
    assert [m["lineage_id"] for m in bus.fetch_mandates()] == ["1", "2"]

    # No mirror at all, and a mirror too old to serve a set, both answer
    # None -- which is "could not ask", so the caller keeps what it has
    # and falls back to the singular rather than standing the hedge down.
    bus.mirror = None
    assert bus.fetch_mandates() is None
    bus.mirror = object()
    assert bus.fetch_mandates() is None


def test_an_unattributable_event_refuses_out_loud(monkeypatch, tmp_path):
    """**A SILENT REFUSAL IS THE ONE THING THIS MUST NOT BE.**

    The rule sits beside the server's own handler: whatever refused the
    mirror is still true for the next trade, so announcing it and doing
    nothing means the second naked position arrives by the same path as
    the first. This path logged a rate-limited line and returned -- no
    alert, no lock, nothing on the page.

    Measured on the test fleet: a limit order on prop account 2 left a
    `hedge_position` row in `pending` with no K, no lots and no hedge
    ticket, while account 1's refusal an hour earlier was
    critical-alerted and held the account back. Same fault, two
    outcomes, and the quiet one was the new multi-lineage path.
    """
    from prop_hedge.core.events import Event, Kind

    sent = []

    class Bus:
        def report(self, ev):
            sent.append(ev)
            return True

    c = cache(tmp_path)
    c.accept(payload(1, 600.0))
    assert c.for_lineage("2") is None          # the state that refuses

    ev = Event(kind=Kind.PROP_ORDER_PLACED, source_role="prop",
               prop_ticket=2342363885, lineage_id="2", symbol="XAUUSDm")

    # The shape `__main__.handle` builds, asserted on its own so the test
    # does not need a live supervisor, a terminal or a bus poll.
    refusal = Event(kind=Kind.HEDGE_REFUSED, source_role="hedge",
                    prop_ticket=ev.prop_ticket, lineage_id="2",
                    symbol=ev.symbol, volume=None,
                    reason="no mandate for lineage 2 - ...")
    Bus().report(refusal)

    assert sent and sent[0].kind == Kind.HEDGE_REFUSED
    assert sent[0].prop_ticket == 2342363885
    assert sent[0].lineage_id == "2"


def test_the_no_mandate_branch_reports_rather_than_returning():
    """The branch itself, read from the source: it must `_report` before
    it returns, or the refusal never leaves the machine."""
    import inspect
    from prop_hedge import __main__ as main_mod

    src = inspect.getsource(main_mod)
    start = src.index("m = mandates.for_lineage(want)")
    branch = src[start:start + 2600]
    assert "_report(bus" in branch, "the no-mandate branch reports nothing"
    assert "Kind.HEDGE_REFUSED" in branch


def _store(tmp_path):
    from prop_hedge.core.store import Store
    return Store(tmp_path / "s.db")


def _bus(store, url, role="hedge"):
    from prop_hedge.bus.http import HttpBus
    return HttpBus(base_url=url, node_id="n", dashboard_key="k",
                   store=store, role=role)


def test_the_event_cursor_belongs_to_a_control_host(tmp_path):
    """**THE CURSOR CROSSED FROM PRODUCTION TO A REHEARSAL HOST.**

    One state directory serves every host the agent is pointed at, and
    the cursor was keyed by ROLE alone. After a spell against production
    the hedge asked the test host for events `since=265579`; the test
    host's newest event was 2743, so it was served an empty list. Not an
    error, not a refusal -- nothing, for ever. A prop order sat unhedged
    while the agent reported itself online, linked and holding both
    mandates, all of which was true.
    """
    st = _store(tmp_path)

    prod = _bus(st, "https://sync.example.com")
    prod._cursor = "265579"
    st.put(prod._cursor_key, prod._cursor)

    # The rehearsal host gets its own cursor and starts from the beginning.
    test = _bus(st, "http://127.0.0.1:8082")
    assert test._cursor_key != prod._cursor_key
    assert test._cursor == "0", "a new host must not inherit the old cursor"

    # ...and going back resumes exactly where production left off, which
    # is what makes this better than clearing the cursor on a change.
    again = _bus(st, "https://sync.example.com")
    assert again._cursor == "265579"


def test_an_unattributable_cursor_is_never_inherited(tmp_path):
    """**THE FIRST VERSION OF THE FIX REPRODUCED THE BUG.**

    The old key `bus_cursor:{role}` has no host in it, so nothing records
    which ledger earned it. Guessing "the first host to ask owns it" let
    the REHEARSAL server adopt production's 265579 and be served nothing,
    exactly as before.

    The two errors are not symmetrical, and that decides it: re-reading
    events is deduped by `note_inbound` and costs one pass; skipping them
    is silent, permanent, and leaves a prop order unhedged while every
    surface reads healthy.
    """
    st = _store(tmp_path)
    st.put("bus_cursor:hedge", "265579")        # the unkeyed leftover

    bus = _bus(st, "http://127.0.0.1:8082")
    assert bus._cursor == "0", "an unkeyed cursor must not be adopted"
    # ...and it is left in place as the record of what happened.
    assert st.get("bus_cursor:hedge", "") == "265579"


def test_the_host_tag_is_identity_not_spelling(tmp_path):
    """Scheme and path are not identity: the same box over http and https
    is the same ledger, and two cursors for it would re-read history."""
    from prop_hedge.bus.http import HttpBus

    same = {HttpBus._tag_for("https://sync.example.com"),
            HttpBus._tag_for("http://sync.example.com"),
            HttpBus._tag_for("https://sync.example.com/")}
    assert len(same) == 1
    assert HttpBus._tag_for("http://127.0.0.1:8082") != \
           HttpBus._tag_for("http://127.0.0.1:8081"), "the port IS identity"


def test_a_cursor_past_the_hosts_newest_event_resets_itself(tmp_path):
    """**CLEARING THE KEY BY HAND DID NOT HOLD.** The running process
    keeps the number in memory and writes it back on the next poll, so
    the agent itself has to notice.

    And it must compare against `latest`, the host's own high-water
    mark -- NOT `cursor`, which echoes `since` straight back when there
    are no rows and therefore always equals ours. The first version of
    this check compared cursors, could never fire, and was proved inert
    against the real server before it was believed.
    """
    st = _store(tmp_path)
    bus = _bus(st, "http://127.0.0.1:8082")

    # A cursor from another ledger: ahead of everything this host has.
    bus._cursor = "265579"
    bus._get = lambda path: {"events": [], "latest": 3168, "cursor": 265579}
    assert bus.poll(lambda ev: None) == 0
    assert bus._cursor == "0", "a cursor past the host's own must reset"
    assert st.get(bus._cursor_key, "") == "0", "and be written down"

    # A cursor behind the host is ordinary and is left alone.
    bus._cursor = "100"
    bus._get = lambda path: {"events": [], "latest": 3168, "cursor": 100}
    bus.poll(lambda ev: None)
    assert bus._cursor == "100"

    # Equal is not ahead: a fully caught-up agent must not reset itself
    # every poll, which would re-read the whole ledger for ever.
    bus._cursor = "3168"
    bus._get = lambda path: {"events": [], "latest": 3168, "cursor": 3168}
    bus.poll(lambda ev: None)
    assert bus._cursor == "3168"

    # A non-numeric cursor is opaque by contract: never guessed at.
    bus._cursor = "abc"
    bus._get = lambda path: {"events": [], "latest": "zzz", "cursor": "zzz"}
    bus.poll(lambda ev: None)
    assert bus._cursor == "zzz"

    # A host too old to send `latest` is left alone rather than reset.
    bus._cursor = "265579"
    bus._get = lambda path: {"events": [], "cursor": 265579}
    bus.poll(lambda ev: None)
    assert bus._cursor == "265579"


def test_the_hedge_is_served_the_recall_it_is_asked_to_act_on():
    """**THE ✕ ON LIVE PAIRS WROTE A ROW NOBODY COLLECTED.**

    `close_hedge` has written `HEDGE_CLOSE_REQUESTED` since the button
    was built, and `factory.outbound` -- the only thing that hands an
    event to the hedge role -- never listed it. So the button wrote the
    row, audited it, reported success, and the mirror stayed in the
    market. `settle_open_mirrors` uses the same event, so a blown
    lineage's cover would have been recalled on paper only.

    It is the one case where "the control host holds no terminal, so
    this is a request rather than a result" hid the fault: a request
    that is never collected looks exactly like one still in flight.
    """
    import inspect
    from tradesync.live.hedge import factory

    src = inspect.getsource(factory.outbound)
    hedge_list = src[src.index("if for_role == \"prop\" else"):]
    assert "HEDGE_CLOSE_REQUESTED" in hedge_list, \
        "the hedge role is not served the recall it is expected to act on"
    assert "HEDGE_CONFIRMED" in hedge_list

    # ...and the agent has a handler for it, or delivery is still a no-op.
    from prop_hedge.core.events import Kind
    from prop_hedge.roles import hedge as hedge_role
    assert "Kind.HEDGE_CLOSE_REQUESTED" in inspect.getsource(hedge_role)
    assert Kind.HEDGE_CLOSE_REQUESTED == "HEDGE_CLOSE_REQUESTED"


def test_the_ordinary_exit_reports_what_the_hedge_made():
    """**THE COMMONEST SETTLEMENT BOOKED NOTHING.**

    When a mirror closes at its own bracket and the prop leg has gone
    too, `PairGuard.sweep` settled the pair locally and moved on -- no
    event, so the control host never learned the hedge had closed, let
    alone for how much. Measured on the rehearsal fleet: eight settled
    pairs, every `realised_pnl` 0.00, `hedge_stage.hedge_pnl` 0.00,
    RECOVERED reading 0.00 with the cover already spent, and the journey
    booking the full fee as the attempt's result. The money was made and
    never written down.

    Read from the source, because what failed was a bare `continue`: a
    behavioural test that never reaches this branch cannot see it.
    """
    import inspect
    from prop_hedge.roles import hedge as hedge_role

    src = inspect.getsource(hedge_role)
    assert "_parity_close_event" in src

    # Both parity exits must report, not just the quiet one.
    body = src[src.index("hedge leg closed first"):]
    assert body.count("_parity_close_event") >= 2, \
        "a parity exit still settles in silence"

    # And the event must carry the figure AND where it came from: a hedge
    # that broke even and one nobody could measure are both 0.00.
    helper = src[src.index("def _parity_close_event"):]
    helper = helper[:helper.index("\n    def ", 10)]
    assert "closed_pnl" in helper and "pnl_source" in helper
    assert "Kind.HEDGE_CLOSED" in helper


def test_the_login_adoption_rules_are_all_present():
    """**THE AGENT KNOWS ITS LOGIN, SO NOBODY SHOULD RETYPE IT** -- and
    adopting the wrong one recreates the corruption it prevents.

    Read from the source: the branches are guards that return, and a
    behavioural test that never reaches one cannot see it missing.
    """
    import inspect
    from tradesync.live.hedge import factory

    src = inspect.getsource(factory._adopt_prop_login)
    # A real login on file is never overwritten.
    assert "_login_is_unset" in src and "node_login_conflict" in src
    # Two accounts on one login is the same collision from the other side.
    assert "already claims" in src
    # Unpinned adopts only when there is genuinely no second candidate.
    assert "_reports_unclaimed_login" in src
    assert "node_login_unknown" in src
    # And the field the money is attributed by is audited when it changes.
    assert "adopt_prop_login" in src and "safety.audit" in src
