"""Which challenge a terminal is on."""

import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
os.environ.setdefault("TRADESYNC_DB",
                      os.path.join(tempfile.mkdtemp(), "match.db"))

from tradesync.live import schema  # noqa: E402
from tradesync.live.hedge import factory, hedger  # noqa: E402


@pytest.fixture
def db(monkeypatch):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    schema.create_base_tables(c)
    schema.migrate(c)
    c.execute("PRAGMA foreign_keys=OFF")
    monkeypatch.setattr(hedger, "open_lineages", lambda conn: [
        r[0] for r in conn.execute("SELECT account_id FROM prop_account "
                                   "WHERE closed_at IS NULL ORDER BY 1")])
    return c


def acct(c, i, login, closed=None):
    c.execute("INSERT INTO prop_account (account_id, firm_id, label, phase, "
              "status, starting_balance, broker_login, broker_server, closed_at, created_at, "
              "updated_at) VALUES (?,'f','x','eval1','eval1',100000,?,'s',?,'x','x')",
              (i, login, closed))


def beat(c, node, login):
    cols = {r[1] for r in c.execute("PRAGMA table_info(factory_heartbeat)")}
    row = dict(node_id=node, role="prop", facts=json.dumps(
        {"broker_login": login}),
        last_ping=datetime.now(timezone.utc).replace(tzinfo=None).isoformat())
    assert set(row) <= cols
    c.execute(f"INSERT INTO factory_heartbeat ({','.join(row)}) VALUES (?,?,?,?)",
              list(row.values()))


def ask(c, login, want="auto", node="me"):
    return factory.match_lineage(c, {"login": login, "lineage_id": want,
                                     "node_id": node})


def test_nothing_open(db):
    assert ask(db, "10")["account_id"] is None


def test_login_decides_over_auto_and_over_a_wrong_pick(db):
    acct(db, 1, "10")
    acct(db, 2, "20")
    assert ask(db, "20")["account_id"] == 2
    r = ask(db, "20", "1")
    assert r["account_id"] == 2 and r["state"] == "warn"


def test_the_screenshot_a_pick_that_does_not_exist_is_not_the_other_one(db):
    acct(db, 1, "10")
    r = ask(db, "20", "2")
    assert r["account_id"] is None and "does not exist" in r["reason"]


def test_auto_never_takes_a_challenge_another_terminal_is_running(db):
    acct(db, 1, "10")
    beat(db, "other", "10")
    r = ask(db, "20")
    assert r["account_id"] is None and r["mute"] == "always"


def test_a_new_login_after_a_pass_still_hedges_and_says_so(db):
    acct(db, 1, "10")
    r = ask(db, "11")
    assert r["account_id"] == 1 and r["state"] == "warn"


def test_two_without_logins_must_be_picked_once(db):
    acct(db, 1, "pending-1")
    acct(db, 2, "pending-2")
    assert ask(db, "20")["account_id"] is None
    assert ask(db, "20", "2")["account_id"] == 2


def test_one_without_a_login_and_two_terminals_is_not_a_guess(db):
    acct(db, 1, "pending-1")
    assert ask(db, "20")["account_id"] == 1
    beat(db, "other", "30")
    assert ask(db, "20")["account_id"] is None


def test_an_ended_account_keeps_its_own_id(db):
    acct(db, 1, "10", closed="x")
    acct(db, 2, "20")
    r = ask(db, "10", "1")
    assert r["account_id"] is None and r["ended_account"] == 1
    assert r["mute"] == ""
