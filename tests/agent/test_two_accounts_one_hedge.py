"""Two prop accounts on one hedge process, driven through the real loop.

`run_hedge` routes events in a closure, which is where most of the one-lineage
assumptions lived, so these run it rather than reading its source.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import prop_hedge.__main__ as main_mod
from prop_hedge.core.config import Config
from prop_hedge.core.events import Event, Kind, OrderType, Side
from prop_hedge.core.store import Pair, Store
from prop_hedge.mt5.fakes import FakeSession


def mand(lid, k=60.0, **kw):
    return dict(lineage_id=str(lid), stage="eval1", k_per_percent=k,
                lots_per_prop_lot=k / 1000.0, starting_balance=100000.0,
                max_loss_points=9.0, version=1, ttl_seconds=900.0,
                issued_at=datetime.now(timezone.utc).isoformat(),
                execute=True, require_confirm=False, max_hedge_lots=6.0,
                mirror_bracket_buffer_pct=0.0, **kw)


class Bus:
    last_mandate_answered, last_mandate_reason = True, ""

    def __init__(self, every):
        self.every, self.queue, self.out = every, [], []

    def fetch_mandates(self):
        return list(self.every)

    def fetch_mandate(self, lid=None):
        if lid:
            return next((m for m in self.every if m["lineage_id"] == lid), None)
        return self.every[-1] if self.every else None

    def publish(self, ev):
        self.out.append(ev)
        return True

    def poll(self, handler):
        n = len(self.queue)
        while self.queue:
            handler(self.queue.pop(0))
        return n


class Rig:
    def __init__(self, tmp_path, monkeypatch, every):
        self.bus, self.session = Bus(every), FakeSession(price=2650.0)
        got = {}

        class Sup:
            def __init__(self, **kw):
                got.update(kw)

            def run(self):
                return 0

        monkeypatch.setattr(main_mod, "Supervisor", Sup)
        monkeypatch.setattr(main_mod, "build_bus", lambda cfg, store: self.bus)
        monkeypatch.setattr(main_mod, "_terminal", lambda cfg, r: self.session)
        cfg = Config(role="hedge", node_id="h", state_dir=str(tmp_path),
                     execute=True, require_confirm=False)
        main_mod.run_hedge(cfg)
        self.tick, self.store = got["on_tick"], got["store"]
        self.go()

    def go(self, *evs):
        self.bus.queue += evs
        self.tick(datetime.now(timezone.utc))

    def held(self):
        return len(self.session.positions())


def fill(lid, ticket=5001, volume=1.0, **kw):
    return Event(kind=Kind.PROP_ORDER_FILLED, source_role="prop",
                 prop_ticket=ticket, lineage_id=str(lid), symbol="XAUUSD",
                 side=Side.BUY, order_type=OrderType.MARKET, volume=volume,
                 price=2650.0, sl=2640.0, tp=2660.0, **kw)


def snap(lid, *tickets, at=None):
    return Event(kind=Kind.PROP_SNAPSHOT, source_role="prop",
                 lineage_id=str(lid), open_tickets=tuple(tickets),
                 at=at or datetime.now(timezone.utc) + timedelta(seconds=1))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch, [mand(1), mand(2, 120.0)])


def test_the_same_ticket_on_two_accounts_is_two_hedges(rig):
    rig.go(fill(1), fill(2))
    assert rig.held() == 2
    assert rig.store.get_pair(5001, "1").k_at_open == 60.0
    assert rig.store.get_pair(5001, "2").k_at_open == 120.0
    assert rig.store.get_pair(5001) is None            # no lineage, no guess
    rig.go(Event(kind=Kind.HEDGE_CLOSE_REQUESTED, prop_ticket=5001,
                 extra={"account_id": "2"}))
    assert rig.held() == 1
    assert rig.store.get_pair(5001, "1").state == "open"


def test_one_accounts_newer_snapshot_does_not_close_the_others_hedge(rig):
    """B's fresh snapshot was read as proof that A had been looked at."""
    rig.go(snap(1, at=datetime.now(timezone.utc) - timedelta(seconds=60)))
    rig.go(fill(1))
    rig.go(snap(2))
    rig.go()
    assert rig.held() == 1 and rig.store.get_pair(5001, "1").state == "open"


def test_a_late_close_request_for_an_ended_lineage_is_acted_on(rig):
    rig.go(fill(1))
    rig.bus.every = [mand(2, 120.0)]
    rig.store.put("x", "y")
    # The set is refetched when an unknown lineage trades.
    rig.go(fill(9, ticket=1))
    rig.go(Event(kind=Kind.HEDGE_CLOSE_REQUESTED, prop_ticket=5001,
                 extra={"account_id": "1"},
                 reason="the lineage blew"))
    assert rig.held() == 0


def test_a_challenge_bought_a_moment_ago_is_hedged_not_refused(rig):
    rig.bus.every.append(mand(3, 90.0))
    rig.go(fill(3, ticket=7))
    assert rig.held() == 1
    assert not [e for e in rig.bus.out if e.kind is Kind.HEDGE_REFUSED]


def test_a_fill_that_names_no_challenge_is_refused_with_two_open(rig):
    rig.go(fill(""))
    assert rig.held() == 0
    assert [e.kind for e in rig.bus.out] == [Kind.HEDGE_REFUSED]


def test_the_lot_remainder_survives_the_other_account_trading(rig):
    rig.go(fill(1, 1, 0.62), fill(2, 2, 0.31), fill(1, 3, 0.62))
    a = [rig.store.get_pair(t, "1").lots for t in (1, 3)]
    # 0.0372 twice is 0.0744: three and then four hundredths, never 3 and 3.
    assert sum(a) == pytest.approx(0.07)


def test_a_confirmed_hedge_is_judged_on_its_own_account(rig):
    """The last snapshot was the other account's, so this one read as gone."""
    rig.go(fill(1))
    p = rig.store.get_pair(5001, "1")
    rig.session.close(p.hedge_ticket)
    p.hedge_ticket, p.state = None, "unhedged"
    rig.store.upsert_pair(p)
    rig.go(snap(1, 5001), snap(2))
    assert rig.store.get_pair(5001, "1").state == "open"


def test_an_old_store_is_rebuilt_and_keeps_its_pairs(tmp_path):
    db = tmp_path / "a.db"
    c = sqlite3.connect(db)
    c.execute("""CREATE TABLE pair (prop_ticket INTEGER PRIMARY KEY,
        hedge_ticket INTEGER, lineage_id TEXT, symbol TEXT NOT NULL,
        prop_side TEXT NOT NULL, hedge_side TEXT NOT NULL,
        order_type TEXT NOT NULL, lots REAL NOT NULL, k_at_open REAL NOT NULL,
        prop_entry REAL, hedge_entry REAL, basis_points REAL, prop_sl REAL,
        prop_tp REAL, hedge_sl REAL, hedge_tp REAL, state TEXT NOT NULL,
        note TEXT, opened_at TEXT, closed_at TEXT, detect_latency_ms REAL,
        fill_latency_ms REAL)""")
    for t, lid in ((1, "4"), (2, None)):
        c.execute("INSERT INTO pair (prop_ticket, hedge_ticket, lineage_id, "
                  "symbol, prop_side, hedge_side, order_type, lots, k_at_open, "
                  "state) VALUES (?,9,?,'X','buy','sell','market',.1,60,'open')",
                  (t, lid))
    c.commit()
    c.close()
    for _ in range(2):                                 # and opens again
        s = Store(db)
        assert s.get_pair(1).lineage_id == "4"
        assert s.get_pair(2, "7").hedge_ticket == 9    # unnamed: ticket is it
        assert len(s.live_pairs()) == 2
        s.close()


def test_one_accounts_state_does_not_move_the_others(tmp_path):
    s = Store(tmp_path / "a.db")
    for lid in ("1", "2"):
        s.upsert_pair(Pair(5, "X", Side.BUY, Side.SELL, OrderType.MARKET, .1,
                           60, "open", hedge_ticket=1, lineage_id=lid))
    s.set_state(s.get_pair(5, "1"), "closed")
    assert s.get_pair(5, "2").state == "open"
    s.close()


def test_the_outbox_keeps_both_and_empties(tmp_path):
    s = Store(tmp_path / "a.db")
    a, b = fill(1), fill(2)
    assert s.note_inbound(a) and s.note_inbound(b)
    assert not s.note_inbound(a) and not s.note_inbound(b)      # replays
    s.close()
    s = Store(tmp_path / "b.db")
    assert s.enqueue(a) and s.enqueue(b) and not s.enqueue(b)
    for ev in s.unsent():
        s.mark_event_sent(ev)
    assert s.unsent() == []
    s.close()
