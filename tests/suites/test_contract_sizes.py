"""The float prices a trade with the contract size the BROKER reported.

A guess of 100 (gold) priced a 25-lot Nasdaq hedge at 105,230 of the float
instead of ~1,036, and every other account read FLOAT SHORT (10 Dec 2026)."""
import json
import sqlite3

from tradesync.live.hedge import fleetroute as F


def _db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE factory_event (event_id INTEGER PRIMARY KEY, kind TEXT, payload TEXT)")
    for sym, size in (("XAUUSDm", 100.0), ("USTECm", 1.0)):
        c.execute("INSERT INTO factory_event (kind, payload) VALUES (?, ?)",
                  ("PROP_ORDER_FILLED", json.dumps({"symbol": sym, "contract_size": size})))
    return c


def test_a_reported_contract_beats_the_gold_guess():
    c = _db()
    assert F.contract_of({}, "USTECm", c) == 1.0
    assert F.contract_of({}, "XAUUSD", c) == 100.0


def test_a_typed_contract_still_wins_and_an_unseen_symbol_is_gold():
    c = _db()
    assert F.contract_of({"symbol_contracts": "USTECm:5"}, "USTECm", c) == 5.0
    assert F.contract_of({}, "US30m", c) == 100.0
    assert F.contract_of({}, "USTECm") == 100.0
