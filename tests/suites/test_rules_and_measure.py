"""v55: the firm's rules against an account's record, buying a challenge only
when the float carries its first trade, what each lineage drew from the
float, the four numbers measured live, and Firm Lab's new mechanisms."""

import os
import sys
import tempfile

import pytest

R = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path[:0] = [os.path.join(R, "src"), os.path.join(R, "checks")]
os.environ.setdefault("TRADESYNC_DB",
                      os.path.join(tempfile.mkdtemp(), "rules.db"))

import hedgeparity  # noqa: E402
from tradesync.live.copier import control  # noqa: E402
from tradesync.live.db import now  # noqa: E402
from tradesync.live.hedge import factory, firmlab, fleetroute, hedger, measure, rules  # noqa: E402


def beat(c, usable):
    factory.heartbeat(c, {"node_id": "h", "role": "hedge",
                          "session_alive": True, "lineage_id": "auto",
                          "broker_login": 999, "balance": usable,
                          "equity": usable, "margin_free": usable},
                      node_id="h")


@pytest.fixture
def c():
    c = hedgeparity.fresh()
    assert factory.set_policy(c, {"max_lineages": 5, "allocator_enforce": True,
                                  "gate_cost_pct": 0.0},
                              actor="t")["ok"]
    beat(c, 50000.0)
    assert factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0},
                                actor="t")["ok"]
    c.execute("UPDATE hedge_ledger SET k_per_percent=60, friction_allowance=0")
    c.execute("UPDATE prop_account SET balance=100000, equity=100000")
    beat(c, 5000.0)
    return c


def trade(aid, net, day, hour=12):
    return {"account_id": aid, "closed_at": f"{day}T{hour:02d}:00:00",
            "prop": {"net": net}}


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def test_consistency_by_day_and_what_more_is_needed(c):
    assert control.firm_set(c, "wb", {"eval_consistency_pct": 40,
                                      "consistency_basis": "day"})["ok"]
    rows = [trade(1, 600, "2099-01-01"), trade(1, 300, "2099-01-01", 15),
            trade(1, 300, "2099-01-02"), trade(1, -100, "2099-01-03")]
    r = rules.account_rules(c, 1, rows)
    cons = r["consistency"]
    # best day 900 of 1,100 = 81.8%; at 40% the total must be 2,250
    assert cons["score_pct"] == pytest.approx(81.82, abs=0.01)
    assert not cons["ok"] and cons["more_needed"] == pytest.approx(1150)
    assert r["trading_days"]["done"] == 3
    assert r["warnings"]


def test_consistency_by_trade_counts_the_best_single_trade(c):
    assert control.firm_set(c, "wb", {"eval_consistency_pct": 40,
                                      "consistency_basis": "trade"})["ok"]
    rows = [trade(1, 600, "2099-01-01"), trade(1, 300, "2099-01-01", 15),
            trade(1, 300, "2099-01-02")]
    cons = rules.account_rules(c, 1, rows)["consistency"]
    assert cons["best"] == 600 and cons["score_pct"] == pytest.approx(50.0)


def test_min_days_time_limit_risk_cap_and_day_cap(c):
    assert control.firm_set(c, "wb", {"min_trading_days": 5, "eval_max_days": 30,
                                      "eval_max_risk_pct": 0.5,
                                      "day_cap_pct": 50})["ok"]
    r = rules.account_rules(c, 1, [{"account_id": 1, "closed_at": now(),
                                     "prop": {"net": 5000}}])
    assert r["trading_days"] == {"done": 1, "min": 5, "ok": False}
    assert r["time_limit"]["days"] == 30 and r["time_limit"]["ok"]
    assert r["max_risk"]["limit_pct"] == 0.5 and not r["max_risk"]["ok"]
    # 50% of an 8% target on 100k is 4,000 a day; 5,000 today is over
    assert r["day_cap"]["cap"] == pytest.approx(4000) and not r["day_cap"]["ok"]


def test_no_rule_no_tile(c):
    r = rules.account_rules(c, 1, [])
    assert r["consistency"]["limit_pct"] is None and r["consistency"]["ok"]
    assert r["time_limit"] is None
    assert r["max_risk"] is None and r["warnings"] == []


def test_consistency_scored_without_a_firm_limit(c):
    rows = [trade(1, 600, "2099-01-01"), trade(1, 200, "2099-01-02")]
    cons = rules.account_rules(c, 1, rows)["consistency"]
    assert cons["limit_pct"] is None and cons["score_pct"] == pytest.approx(75.0)
    assert cons["ok"] and cons["more_needed"] is None
    assert [p["net"] for p in cons["series"]] == [600, 200]


def test_firm_set_refuses_an_unknown_basis(c):
    assert not control.firm_set(c, "wb", {"consistency_basis": "week"})["ok"]


# ---------------------------------------------------------------------------
# Buying a challenge
# ---------------------------------------------------------------------------

def test_admission_shown_always_refused_only_when_switched_on(c):
    # The allocator's own climb check is a separate, older gate: keep it out
    # of the way by holding nothing on the open lineages.
    c.execute("UPDATE hedge_ledger SET k_per_percent=0")
    beat(c, 100.0)
    prev = factory.open_preview(c, {"firm_id": "wb", "carried_in": 0})
    assert prev["admission"]["fits"] is False and not prev["blocked"]
    assert factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0},
                                actor="t")["ok"]
    c.execute("UPDATE hedge_ledger SET k_per_percent=0")
    assert factory.set_policy(c, {"admit_next_trade": True}, actor="t")["ok"]
    out = factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0}, actor="t")
    assert not out["ok"] and "first trade needs" in out["reason"]
    beat(c, 50000.0)
    assert factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0},
                                actor="t")["ok"]


# ---------------------------------------------------------------------------
# Drawn, and the payout's refill
# ---------------------------------------------------------------------------

def test_a_payout_refills_what_the_lineage_drew_first(c):
    c.execute("INSERT INTO hedge_position (prop_ticket, account_id, state, "
              " realised_pnl, exec_cost) VALUES (1, 1, 'closed', -700, 20)")
    assert fleetroute.drawn(c)[1]["drawn"] == 720
    split = fleetroute.refill(c, 1, 1000)
    assert split == {"drawn": 720, "to_float": 720, "to_bankroll": 280}
    assert fleetroute.refill(c, 1, 300)["to_float"] == 300


def test_graduate_says_how_the_payout_splits(c):
    c.execute("UPDATE prop_account SET phase='funded' WHERE account_id=1")
    hedger.start_stage(c, 1, "funded", fresh=True)
    c.execute("INSERT INTO hedge_position (prop_ticket, account_id, state, "
              " realised_pnl, exec_cost) VALUES (2, 1, 'closed', -400, 0)")
    out = factory.graduate(c, {"account_id": 1, "net": 5000.0, "gross": 6250.0},
                           actor="t")
    assert out["refill"]["to_float"] == 400
    assert out["refill"]["to_bankroll"] == 4600


# ---------------------------------------------------------------------------
# Measured live
# ---------------------------------------------------------------------------

def test_measured_cost_refusals_and_the_simulator_form(c):
    stamp = now()
    # 0.1 lots of gold, a $5 stop: $50 at the stop; $1.15 cost = 2.3%
    c.execute("INSERT INTO hedge_position (prop_ticket, account_id, state, "
              " symbol, lots, prop_entry, prop_sl, exec_cost, opened_at, "
              " closed_at) VALUES (10, 1, 'closed', 'XAUUSD', 0.1, 4000, "
              " 3995, 1.15, ?, ?)", (stamp, stamp))
    c.execute("INSERT INTO hedge_position (prop_ticket, account_id, state, "
              " opened_at) VALUES (11, 1, 'refused', ?)", (stamp,))
    m = measure.measured(c)
    assert m["cost_pct"] == pytest.approx(2.3)
    assert m["refuse_pct"] == pytest.approx(50.0) and m["refuse_n"] == 2
    assert m["gap_chance_pct"] is None         # nothing measured, not 0
    assert m["simulator"]["source"] == "live"
    assert m["simulator"]["t"] == {"cost": 2.3, "refuse": 50.0}


# ---------------------------------------------------------------------------
# Dynamic K: auto
# ---------------------------------------------------------------------------

def test_on_is_read_as_auto(c):
    assert factory.set_policy(c, {"restrike_mode": "on"}, actor="t")["ok"]
    assert hedger.policy(c)["restrike_mode"] == "auto"
    assert not factory.set_policy(c, {"restrike_mode": "always"}, actor="t")["ok"]
    assert not factory.set_policy(c, {"routing": "fastest"}, actor="t")["ok"]


# ---------------------------------------------------------------------------
# Firm Lab: what the simulator had and it did not
# ---------------------------------------------------------------------------

def lab(**over):
    p = firmlab.clean(dict(firmlab.TEMPLATES[2], **over))
    return firmlab.simulate(p, chains=400, seed=3, budget=30)


def test_refusals_and_gaps_cost_the_chain():
    base = lab()
    worse = lab(refuse_pct=10, gap_chance_pct=20, gap_size_pct=80)
    assert worse["net_mean"] < base["net_mean"]
    assert worse["hole_p95"] >= base["hole_p95"]


def test_payout_lag_adds_days_not_money():
    p = dict(firmlab.TEMPLATES[2])
    p["funded"] = dict(p["funded"], pay_lag_days=10)
    a, b = lab(), firmlab.simulate(firmlab.clean(p), chains=400, seed=3, budget=30)
    assert b["days_p50"] >= a["days_p50"] + 9
    assert b["net_mean"] == pytest.approx(a["net_mean"])


def test_defaults_change_nothing():
    """New settings at their defaults leave every seeded answer as it was."""
    p = dict(firmlab.TEMPLATES[2])
    for k in ("refuse_pct", "gap_chance_pct", "gap_size_pct", "max_attempts",
              "consistency_basis"):
        p.pop(k, None)
    assert lab() == firmlab.simulate(firmlab.clean(p), chains=400, seed=3,
                                     budget=30)


def test_use_in_factory_carries_every_rule():
    p = firmlab.clean(dict(firmlab.TEMPLATES[0], consistency_basis="trade"))
    row = firmlab.firm_row(p)
    assert row["eval1_dd_kind"] == "eod" and row["funded_dd_kind"] == "eod"
    assert row["eval_consistency_pct"] == 50 and row["consistency_basis"] == "trade"
    assert row["payout_cycle_days"] == 14
