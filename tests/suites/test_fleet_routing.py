"""Multi-hedge live: one factory account per signal, the per-trade gate,
missed signals and deadlock, dynamic K on a trailing line, and graduation only
once the lineage has won everything back.

See `docs/plans/multi-hedge/live_implementation_plan.md` and
`src/tradesync/live/hedge/fleetroute.py`.
"""

import os
import sys
import tempfile

import pytest

R = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path[:0] = [os.path.join(R, "src"), os.path.join(R, "checks")]
os.environ.setdefault("TRADESYNC_DB",
                      os.path.join(tempfile.mkdtemp(), "routing.db"))

import hedgeparity  # noqa: E402
from tradesync.live.copier import control  # noqa: E402
from tradesync.live.db import now  # noqa: E402
from tradesync.live.hedge import factory, fleetroute, hedger  # noqa: E402
from tradesync.live.hedge import fleetrules as FR  # noqa: E402


def beat(c, usable):
    factory.heartbeat(c, {"node_id": "h", "role": "hedge",
                          "session_alive": True, "lineage_id": "auto",
                          "broker_login": 999, "balance": usable,
                          "equity": usable, "margin_free": usable},
                      node_id="h")


def policy(c, **kw):
    assert factory.set_policy(c, kw, actor="t")["ok"]


def put(c, aid, balance, equity=None):
    c.execute("UPDATE prop_account SET balance=?, equity=? WHERE account_id=?",
              (balance, balance if equity is None else equity, aid))


@pytest.fixture
def c():
    """Three open lineages on a 100k / +8% / -10% firm, K 60, float 5,000."""
    c = hedgeparity.fresh()
    policy(c, max_lineages=5, allocator_enforce=True, routing="turns",
           gate_cost_pct=0.0, gate_leverage=2000)
    beat(c, 50000.0)
    for _ in range(3):
        assert factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0},
                                    actor="t")["ok"]
    c.execute("UPDATE hedge_ledger SET k_per_percent=60, friction_allowance=0")
    for i in (1, 2, 3):
        put(c, i, 100000.0)
    beat(c, 5000.0)
    return c


_sig = [0]


def signal(c, *, symbol="XAUUSD", buy=True, price=4000.0, sl=3995.0,
           tp=4010.0):
    _sig[0] += 1
    c.execute("INSERT INTO signal (seq, origin, master_ticket, kind, symbol, "
              " order_type, price, sl, tp, received_at, status) "
              "VALUES (NULL,'master',?, 'market', ?, ?, ?, ?, ?, ?, 'open')",
              (1000 + _sig[0], symbol, 0 if buy else 1, price, sl, tp, now()))
    return c.execute("SELECT * FROM signal ORDER BY signal_id DESC LIMIT 1"
                     ).fetchone()


def verdicts(ids, risk=1000.0):
    return [{"account_id": i, "node_id": f"n{i}", "phase": "eval1",
             "seat_index": None, "rotation_offset": None, "decision": "copy",
             "reason": "on_duty", "capped_by": None, "near_fail": None,
             "computed_volume": risk, "computed_risk_pct": 1.0,
             "tp_override": None} for i in ids]


def route(c, sig, ids=(1, 2, 3), risk=1000.0):
    vs = fleetroute.route_signal(c, verdicts(ids, risk), sig, set(ids))
    fleetroute.record(c, sig["signal_id"], vs)
    # what `router.route` writes, so in-flight decisions count as open
    for v in vs:
        c.execute("INSERT INTO routing_decision (signal_id, seq, account_id, "
                  " decision, reason, phase, decided_at, factory_need) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (sig["signal_id"], 0, v["account_id"], v["decision"],
                   v["reason"], "eval1", now(), v.get("factory_need")))
    return vs


def copies(vs):
    return [v["account_id"] for v in vs if v["decision"] == "copy"]


def close(c, sig):
    c.execute("UPDATE signal SET status='closed' WHERE signal_id=?",
              (sig["signal_id"],))


# ---------------------------------------------------------------------------
# One account per signal
# ---------------------------------------------------------------------------

def test_a_signal_goes_to_exactly_one_factory_account(c):
    vs = route(c, signal(c))
    assert copies(vs) == [1]
    skipped = {v["account_id"]: v["reason"] for v in vs if v["decision"] == "skip"}
    assert skipped == {2: "factory_not_chosen", 3: "factory_not_chosen"}
    # the gate's own figures ride on the decision: risk 1% to make 2%, K 60
    chosen = next(v for v in vs if v["decision"] == "copy")
    assert chosen["factory_need"] == pytest.approx(60 * 2 + 60 * 1 * 4000 / (5 * 2000))


def test_turns_go_round_and_a_busy_account_is_passed_over(c):
    # different instruments: one open trade per symbol is a separate rule
    s1 = signal(c)
    assert copies(route(c, s1)) == [1]
    s2 = signal(c, symbol="EURUSD", price=1.1, sl=1.099, tp=1.102)
    assert copies(route(c, s2)) == [2]          # 1 is still in its trade
    close(c, s1)
    close(c, s2)
    assert copies(route(c, signal(c))) == [3]
    s4 = signal(c, symbol="GBPJPY", price=190.0, sl=189.5, tp=191.0)
    assert copies(route(c, s4)) == [1]           # round again


def test_a_signal_while_every_account_is_busy_is_missed_not_stacked(c):
    policy(c, max_open_per_symbol=9)
    for _ in range(3):
        route(c, signal(c, symbol="XAUUSD"))
    vs = route(c, signal(c))
    assert copies(vs) == []
    assert {v["reason"] for v in vs} == {"factory_busy"}
    m = c.execute("SELECT reason FROM factory_missed ORDER BY id DESC").fetchone()
    assert m["reason"] == "all_busy"


def test_a_trade_that_does_not_fit_goes_to_one_that_does(c):
    # account 1 aims far: K 60 x 2% = 120 plus margin; make 1's K huge
    c.execute("UPDATE hedge_ledger SET k_per_percent=3000 WHERE account_id=1")
    vs = route(c, signal(c))
    assert copies(vs) == [2]
    assert next(v for v in vs if v["account_id"] == 1)["reason"] == \
        "factory_float_short"


def test_nothing_fits_records_a_miss_and_says_how_much_to_add(c):
    beat(c, 100.0)
    vs = route(c, signal(c))
    assert copies(vs) == []
    assert {v["reason"] for v in vs} == {"factory_float_short"}
    alert = c.execute("SELECT * FROM alert WHERE dedupe_key='factory_deadlock' "
                      "AND cleared_at IS NULL").fetchone()
    assert alert is not None and alert["severity"] == "critical"
    import json
    add = json.loads(alert["detail"])["add"]
    assert add == pytest.approx(144.0 - 100.0)      # one trade's need less free
    assert fleetroute.card(c)["deadlock_add"] == pytest.approx(add)
    # money arrives: the next signal routes and the deadlock clears
    beat(c, 5000.0)
    assert copies(route(c, signal(c))) == [1]
    assert c.execute("SELECT 1 FROM alert WHERE dedupe_key='factory_deadlock' "
                     "AND cleared_at IS NULL").fetchone() is None


def test_open_trades_hold_float_so_two_together_must_both_fit(c):
    # Each trade needs 144 (120 + 24 of margin at 1:2000). 250 carries one,
    # and once it is open the second no longer fits.
    beat(c, 250.0)
    assert copies(route(c, signal(c))) == [1]
    vs = route(c, signal(c, symbol="EURUSD", price=1.1, sl=1.099, tp=1.102))
    assert copies(vs) == []
    assert {v["reason"] for v in vs if v["account_id"] != 1} == \
        {"factory_float_short"}


def test_one_open_trade_per_symbol_and_never_opposite_at_one_firm(c):
    s = signal(c)
    assert copies(route(c, s)) == [1]
    vs = route(c, signal(c))                    # gold again
    assert copies(vs) == [] and {v["reason"] for v in vs} == {"factory_symbol_cap"}
    policy(c, max_open_per_symbol=3)
    vs = route(c, signal(c, buy=False))         # sell gold, same firm
    assert copies(vs) == []
    assert {v["reason"] for v in vs if v["account_id"] != 1} == \
        {"factory_firm_opposite"}
    # another instrument in the same session goes to another account
    assert copies(route(c, signal(c, symbol="GBPJPY", price=190.0,
                                  sl=189.5, tp=191.0))) == [2]


def test_a_stale_float_approves_nothing(c):
    policy(c, gate_stale_seconds=0.0)
    vs = route(c, signal(c))
    assert copies(vs) == []
    assert {v["reason"] for v in vs} == {"factory_float_unknown"}


def test_the_operator_override_goes_first_once_and_is_still_gated(c):
    assert fleetroute.set_override(c, 3)["ok"]
    assert copies(route(c, signal(c))) == [3]
    c.execute("UPDATE signal SET status='closed'")
    assert copies(route(c, signal(c))) == [1]   # spent; turns resume after 3
    c.execute("UPDATE signal SET status='closed'")
    c.execute("UPDATE hedge_ledger SET k_per_percent=9000 WHERE account_id=3")
    assert fleetroute.set_override(c, 3)["ok"]
    assert copies(route(c, signal(c))) == [2]   # 3 does not fit; next in turn


def test_adaptive_turns_while_comfortable_closest_when_tight(c):
    policy(c, routing="adaptive", tight_at=3.0)
    put(c, 3, 106000.0)                          # 3 is nearest its 8%
    vs = route(c, signal(c))
    assert copies(vs) == [1] and vs[0]["factory_rule"] == "turns"
    close(c, signal(c))
    c.execute("UPDATE signal SET status='closed'")
    beat(c, 700.0)                               # 3 x (3 x 240) > 700
    vs = route(c, signal(c))
    assert vs[0]["factory_rule"] == "closest"
    assert copies(vs) == [3]


def test_every_routing_rule_routes(c):
    for order in FR.ORDERS:
        c.execute("UPDATE signal SET status='closed'")
        policy(c, routing=order)
        assert len(copies(route(c, signal(c)))) == 1, order


def test_shadow_records_the_pick_and_copies_to_all(c):
    policy(c, factory_route_mode="shadow")
    vs = route(c, signal(c))
    assert copies(vs) == [1, 2, 3]
    assert {v["factory_shadow"] for v in vs} == {1}


def test_off_is_the_old_copy_all(c):
    policy(c, factory_route_mode="off")
    assert copies(route(c, signal(c))) == [1, 2, 3]


def test_the_card_shows_each_accounts_next_trade_and_who_is_next(c):
    assert fleetroute.set_plan(c, {"account_id": 2, "risk_pct": 2,
                                   "rr": 3})["ok"]
    card = fleetroute.card(c)
    row = {r["account_id"]: r for r in card["accounts"]}
    assert row[2]["risk_pct"] == 2 and row[2]["rr"] == 3 and row[2]["typed"]
    assert row[2]["need"] == pytest.approx(60 * 6, rel=0.01)   # + margin
    assert card["next"] in (1, 2, 3) and card["known"]
    assert len(card["orders"]) == len(FR.ORDERS)
    assert fleetroute.set_plan(c, {"account_id": 2, "clear": True})["ok"]
    assert not {r["account_id"]: r for r in fleetroute.card(c)["accounts"]}[2]["typed"]



def _need(c, aid, risk, rr):
    assert fleetroute.set_plan(c, {"account_id": aid, "risk_pct": risk, "rr": rr})["ok"]
    return {r["account_id"]: r for r in fleetroute.card(c)["accounts"]}[aid]["need"]


def test_an_evaluations_need_stops_at_its_target_but_a_funded_one_follows_the_rr(c):
    """An evaluation's take profit is trimmed at its target (plus the buffer),
    so past it a bigger R asks nothing more of the float. A FUNDED one is
    never trimmed: its trade runs to the master's take profit and the hedge
    pays the whole move, so "needs" must follow the R typed on the card. It
    did not -- it was capped at the climb left for every stage."""
    put(c, 2, 107500.0)                   # 0.5% left to an 8% target
    assert _need(c, 2, 1, 2) == pytest.approx(_need(c, 2, 1, 3))
    assert _need(c, 2, 1, 3) == pytest.approx(60 * 1 * (0.5 + 0.2), rel=0.05)
    funded(c, 1)
    c.execute("UPDATE hedge_ledger SET k_per_percent=60 WHERE account_id=1")
    two, three = _need(c, 1, 1, 2), _need(c, 1, 1, 3)
    assert three > two
    assert three - two == pytest.approx(60 * 1, rel=0.05)


def test_one_risk_the_card_and_fleet_read_and_write_the_same_value(c):
    """The card's risk IS the account's risk: typing it on the card changes
    what the copier sizes with (and Fleet shows), and changing it in Fleet
    changes the card. There used to be a second, factory-only copy."""
    assert fleetroute.set_plan(c, {"account_id": 2, "risk_pct": 1.5, "rr": 2})["ok"]
    assert c.execute("SELECT risk_pct FROM prop_account WHERE account_id=2"
                     ).fetchone()[0] == pytest.approx(1.5)
    assert control.account_risk(c, 2, 0.75, actor="t")["ok"]
    row = {r["account_id"]: r for r in fleetroute.card(c)["accounts"]}[2]
    assert row["risk_pct"] == pytest.approx(0.75) and row["rr"] == 2
    # ...and the reservation follows it without being re-saved.
    al = {r["account_id"]: r for r in factory.allocation(c)["lineages"]}[2]
    assert al["reserve_risk_pct"] == pytest.approx(0.75)


def test_fleet_cannot_move_a_factory_accounts_stage_out_from_under_its_hedge(c):
    out = control.account_set(c, 2, {"phase": "eval2"}, actor="t")
    assert not out.get("ok", True) and "factory" in out["error"]
    assert control.account_set(c, 2, {"label": "renamed"}, actor="t").get("ok", True)


def _open(c, key):
    return c.execute("SELECT 1 FROM alert WHERE dedupe_key=? AND cleared_at IS NULL",
                     (key,)).fetchone() is not None


def test_a_routing_error_clears_once_routing_works_again(c, monkeypatch):
    real = fleetroute._route
    monkeypatch.setattr(fleetroute, "_route",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    route(c, signal(c))
    assert _open(c, "factory_route_error")
    monkeypatch.setattr(fleetroute, "_route", real)
    route(c, signal(c, symbol="EURUSD"))
    assert not _open(c, "factory_route_error")


def test_a_login_conflict_clears_once_the_login_is_fixed(c):
    c.execute("UPDATE prop_account SET broker_login='111' WHERE account_id=2")
    body = {"broker_login": "222", "lineage_id": "2"}
    factory._adopt_prop_login(c, "prop-2", body)
    assert _open(c, "node_login_conflict:prop-2")
    c.execute("UPDATE prop_account SET broker_login='222' WHERE account_id=2")
    factory._adopt_prop_login(c, "prop-2", body)
    assert not _open(c, "node_login_conflict:prop-2")


def test_the_attempt_card_reads_the_trailing_line(c):
    """The attempt card's distance to the line is the same trailing line
    Fleet shows, not the static max-loss less the drawdown."""
    c.execute("UPDATE firm SET eval1_dd_kind='close', dd_stops_at_start=0 "
              " WHERE firm_id='wb'")
    c.execute("UPDATE hedge_ledger SET dd_peak=104000 WHERE account_id=1")
    put(c, 1, 103000.0)
    lin = factory.state(c, 1)["lineage"]
    fail = hedger.stage_params(c, c.execute("SELECT * FROM firm WHERE firm_id='wb'"
                                            ).fetchone(), "eval1").mll_points
    # line = 104,000 - fail% of 100,000; 103,000 sits (fail - 1)% above it
    assert lin["to_max_loss_pct"] == pytest.approx(fail - 1.0, abs=0.01)


def test_the_payout_rr_reads_the_risk_typed_on_the_card(c):
    funded(c, 1)
    assert fleetroute.set_plan(c, {"account_id": 1, "risk_pct": 2.5, "rr": 2})["ok"]
    plan = hedger.payout_plan(c, 1)
    assert plan is not None and plan["risk_pct"] == pytest.approx(2.5)


def test_the_calculator_charges_a_funded_trade_its_whole_move(c):
    put(c, 2, 107500.0)
    ev = factory.float_plan(c, {"account_id": 2, "risk_pct": 1, "rr": 3})
    assert ev["ok"] and "past_target" in ev["notes"]
    assert ev["charged_pct"] == pytest.approx(0.7, abs=0.01)
    funded(c, 1)
    fu = factory.float_plan(c, {"account_id": 1, "risk_pct": 1, "rr": 3})
    assert fu["ok"] and fu["charged_pct"] == pytest.approx(3.0)


# ---------------------------------------------------------------------------
# Dynamic K on a trailing line
# ---------------------------------------------------------------------------

def trailing(c, kind):
    assert control.firm_set(c, "wb", {"eval1_dd_kind": kind})["ok"]
    # a fresh stage so the ledger knows its line
    hedger.start_stage(c, 1, "eval1", fresh=True)
    c.execute("UPDATE hedge_ledger SET k_per_percent=60, friction_allowance=0, "
              " sunk_cost=600, stage_hedge_pnl=0, friction_accrued=0 "
              " WHERE account_id=1")


def test_a_winning_flat_close_moves_the_line_and_re_strikes_k(c):
    trailing(c, "close")
    assert c.execute("SELECT drawdown_is_trailing FROM firm").fetchone()[0] == 1
    m0 = hedger.mandate(c, "1")
    assert m0["dynamic_k"]
    # the account won 2% and the hedge lost 2 x 60 = 120: owed is 720
    put(c, 1, 102000.0)
    c.execute("UPDATE hedge_ledger SET stage_hedge_pnl=-120 WHERE account_id=1")
    out = hedger.restrike_check(c, 1, flat=True)
    assert out["applied"]
    led = hedger.read_ledger(c, 1)
    assert led["dd_line"] == pytest.approx(92000.0)
    # room back to the full 10%: K = 720 / 10 = 72, and a fall to the line
    # returns exactly what is owed
    assert led["k_per_percent"] == pytest.approx(72.0)
    assert led["k_per_percent"] * (102000 - 92000) / 1000 == pytest.approx(720)
    assert hedger.mandate(c, "1")["version"] == m0["version"] + 1


def test_not_flat_waits_and_a_loss_never_re_strikes(c):
    trailing(c, "close")
    put(c, 1, 101000.0)
    out = hedger.restrike_check(c, 1, flat=False)
    assert out["pending"] and hedger.mandate(c, "1")["restrike_due"]
    k0 = hedger.read_ledger(c, 1)["k_per_percent"]
    assert hedger.read_ledger(c, 1)["k_per_percent"] == k0
    assert hedger.restrike_check(c, 1, flat=True)["applied"]
    k1 = hedger.read_ledger(c, 1)["k_per_percent"]
    put(c, 1, 99500.0)                           # a loss
    assert hedger.restrike_check(c, 1, flat=True) is None
    assert hedger.read_ledger(c, 1)["k_per_percent"] == k1


def test_the_line_stops_at_the_starting_balance(c):
    trailing(c, "close")
    put(c, 1, 115000.0)
    c.execute("UPDATE firm SET eval_p1_target_pct=20")
    hedger.restrike_check(c, 1, flat=True)
    assert hedger.read_ledger(c, 1)["dd_line"] == pytest.approx(100000.0)


def test_eod_moves_once_a_day(c):
    trailing(c, "eod")
    put(c, 1, 103000.0)
    assert hedger.restrike_check(c, 1, flat=True) is None   # same day
    c.execute("UPDATE hedge_ledger SET last_eod_day='2000-01-01'")
    assert hedger.restrike_check(c, 1, flat=True)["applied"]


def test_shadow_restrike_logs_and_leaves_k(c):
    trailing(c, "close")
    policy(c, restrike_mode="shadow")
    put(c, 1, 102000.0)
    c.execute("UPDATE hedge_ledger SET stage_hedge_pnl=-120 WHERE account_id=1")
    hedger.restrike_check(c, 1, flat=True)
    assert hedger.read_ledger(c, 1)["k_per_percent"] == 60
    row = c.execute("SELECT * FROM hedge_restrike").fetchone()
    assert row["applied"] == 0 and row["new_k"] > 60


def test_a_firm_edited_to_trailing_reaches_the_mandate_at_once(c):
    assert not hedger.mandate(c, "2")["dynamic_k"]
    assert control.firm_set(c, "wb", {"eval1_dd_kind": "eod"})["ok"]
    assert hedger.mandate(c, "2")["dynamic_k"]


def test_a_static_firm_never_re_strikes(c):
    put(c, 1, 104000.0)
    assert hedger.restrike_check(c, 1, flat=True) is None
    assert not hedger.mandate(c, "1")["dynamic_k"]


def test_reconciliation_accepts_an_applied_re_strike(c):
    trailing(c, "close")
    stage = hedger.open_stage(c, 1)["stage_id"]
    for t, k in ((1, 60.0), (2, 72.0)):
        c.execute("INSERT INTO hedge_position (prop_ticket, account_id, "
                  " state, k_at_open, stage_id) VALUES (?,?,?,?,?)",
                  (t, 1, "closed", k, stage))
    put(c, 1, 102000.0)
    hedger.restrike_check(c, 1, flat=True)
    rep = factory.ledger_reconciliation(c)
    i5 = next(x for x in rep["detail"] if x["invariant"] == "I5")
    assert i5["ok"], i5


# ---------------------------------------------------------------------------
# Graduation: only once everything is back
# ---------------------------------------------------------------------------

def funded(c, aid=1):
    c.execute("UPDATE prop_account SET phase='funded' WHERE account_id=?", (aid,))
    hedger.start_stage(c, aid, "funded", fresh=True)


def test_a_payout_that_does_not_clear_the_stake_keeps_the_hedge(c):
    funded(c)
    out = factory.graduate(c, {"account_id": 1, "net": 100.0, "gross": 125.0},
                           actor="t")
    assert out["ok"] and out["graduated"] is False and out["still_owed"] > 0
    led = hedger.read_ledger(c, 1)
    assert led["retired_at"] is None and not led["revoked"]
    assert led["k_per_percent"] > 0 and led["payouts_taken"] == 1
    assert 1 in hedger.open_lineages(c)


def test_a_payout_that_clears_it_graduates(c):
    funded(c)
    out = factory.graduate(c, {"account_id": 1, "net": 5000.0,
                               "gross": 6250.0}, actor="t")
    assert out["ok"] and out["graduated"] is True
    assert 1 not in hedger.open_lineages(c)
