"""The trade record: every status, every P&L source, two accounts one ticket."""

import json
import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
os.environ.setdefault("TRADESYNC_DB",
                      os.path.join(tempfile.mkdtemp(), "trades.db"))

from tradesync.live import schema  # noqa: E402
from tradesync.live.hedge import trades  # noqa: E402


@pytest.fixture
def db():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    schema.create_base_tables(c)
    schema.migrate(c)
    c.execute("PRAGMA foreign_keys=OFF")
    c.seq = 0
    return c


class _Conn(sqlite3.Connection):
    seq = 0


@pytest.fixture(autouse=True)
def _conn_class(monkeypatch):
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: real(*a, **{**k, "factory": _Conn}))


def pair(c, ticket=1, account=1, state="closed", **kw):
    row = dict(prop_ticket=ticket, account_id=account, symbol="XAUUSD",
               prop_side="buy", state=state, opened_at="2026-12-01T10:00:00",
               k_at_open=62.0, prop_entry=100.0)
    row.update(kw)
    c.execute(f"INSERT INTO hedge_position ({','.join(row)}) "
              f"VALUES ({','.join('?' * len(row))})", list(row.values()))


def event(c, kind, ticket=1, account=1, **kw):
    c.seq += 1
    c.execute("INSERT INTO factory_event (key, kind, prop_ticket, payload, "
              "source_node, at_ts, received_at) VALUES (?,?,?,?,?,?,?)",
              (f"{kind}:{ticket}:{c.seq}", kind, ticket,
               json.dumps({"lineage_id": str(account), **kw}), "n",
               "2026-12-01T11:00:00+00:00", "2026-12-01T11:00:00"))


HEDGED = dict(hedge_ticket=9, hedge_side="sell", hedge_entry=100.1, lots=0.1)


def one(c):
    (r,) = trades.rows(c)
    return r


def test_a_hedged_trade_reads_the_agents_settled_result(db):
    pair(db, realised_pnl=-62.0, exec_cost=1.0, runon_pnl=-2.0, **HEDGED)
    event(db, "PROP_ORDER_FILLED", volume=1.0, price=100.0, sl=95.0)
    event(db, "PROP_CLOSED", profit=980.0, reason="position no longer open")
    event(db, "PROP_SETTLED", profit=1000.0, exec_cost=7.0, close_price=110.0,
          reason="tp", extra={"commission": -7.0, "swap": 0.0})
    r = one(db)
    assert r["status"] == "hedged"
    assert r["prop"]["source"] == "agent" and r["prop"]["net"] == 993.0
    # The run-on is inside realised_pnl and must not be added again.
    assert r["hedge"]["net"] == -63.0
    assert r["combined"] == 930.0
    assert r["offset_pct"] == pytest.approx(6.2)
    assert r["prop"]["r"] == pytest.approx(993.0 / 500.0)
    assert "+00:00" not in r["prop"]["closed_at"]


def test_an_unsettled_close_is_marked_approximate(db):
    pair(db, realised_pnl=5.0, **HEDGED)
    event(db, "PROP_ORDER_FILLED", volume=1.0, price=100.0)
    event(db, "PROP_CLOSED", profit=-50.0, reason="position no longer open")
    r = one(db)
    assert r["prop"]["source"] == "floating" and r["combined_approx"]


def test_a_partial_close_is_not_a_close(db):
    pair(db, state="open", **HEDGED)
    event(db, "PROP_ORDER_FILLED", volume=1.0, price=100.0)
    event(db, "PROP_CLOSED", volume_closed=0.4, reason="partial close")
    r = one(db)
    assert r["status"] == "open" and len(r["prop"]["partials"]) == 1
    assert r["prop"]["net"] is None


def test_an_unmeasured_hedge_is_none_not_zero(db):
    pair(db, realised_pnl=0.0, note="closed - P&L NOT MEASURED", **HEDGED)
    event(db, "PROP_ORDER_FILLED", volume=1.0)
    event(db, "PROP_CLOSED", profit=1.0, reason="position no longer open")
    r = one(db)
    assert r["status"] == "unmeasured" and r["hedge"]["net"] is None
    assert r["combined"] is None


def test_the_other_statuses(db):
    pair(db, ticket=1, state="closed")                          # cancelled
    event(db, "PROP_ORDER_PLACED", ticket=1, volume=1.0)
    pair(db, ticket=2, state="token", lots=0.01)
    event(db, "PROP_ORDER_FILLED", ticket=2, volume=0.01)
    pair(db, ticket=3, state="refused")
    event(db, "PROP_ORDER_FILLED", ticket=3, volume=1.0)
    pair(db, ticket=4, state="open", **HEDGED)                  # ran on
    event(db, "PROP_ORDER_FILLED", ticket=4, volume=1.0)
    event(db, "PROP_CLOSED", ticket=4, profit=1.0)
    pair(db, ticket=5, state="pending")
    event(db, "PROP_ORDER_PLACED", ticket=5, volume=1.0)
    got = {r["prop"]["ticket"]: r["status"] for r in trades.rows(db)}
    assert got == {1: "never_filled", 2: "token", 3: "refused",
                   4: "hedge_open", 5: "resting"}
    # A row with no mirror has no hedge lots, whatever the column holds.
    assert all(r["hedge"]["lots"] is None for r in trades.rows(db)
               if r["prop"]["ticket"] == 2)
    page = trades.history(db)
    assert page["hidden"] == {"never_filled": 1, "token": 1}
    assert page["total"] == 3 and page["totals"]["trades"] == 3
    assert trades.history(db, status="token")["total"] == 1


def test_two_accounts_may_share_a_ticket(db):
    pair(db, account=1); pair(db, account=2)
    event(db, "PROP_ORDER_FILLED", account=1, volume=1.0)
    event(db, "PROP_ORDER_FILLED", account=2, volume=2.0)
    assert {r["account_id"]: r["prop"]["lots"] for r in trades.rows(db)} \
        == {1: 1.0, 2: 2.0}
