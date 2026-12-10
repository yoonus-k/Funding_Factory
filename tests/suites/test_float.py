"""Who reserves what on the shared float, and what one trade would need."""

import os
import sys
import tempfile

import pytest

R = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path[:0] = [os.path.join(R, "src"), os.path.join(R, "checks")]
os.environ.setdefault("TRADESYNC_DB",
                      os.path.join(tempfile.mkdtemp(), "float.db"))

import hedgeparity  # noqa: E402
from tradesync.live.guards import safety  # noqa: E402
from tradesync.live.hedge import factory, hedger  # noqa: E402


def beat(c, usable, **facts):
    factory.heartbeat(c, {"node_id": "h", "role": "hedge",
                          "session_alive": True, "lineage_id": "auto",
                          "broker_login": 999, "balance": usable,
                          "equity": usable, "margin_free": usable, **facts},
                      node_id="h")


def put(c, account_id, balance, equity=None):
    c.execute("UPDATE prop_account SET balance=?, equity=? WHERE account_id=?",
              (balance, balance if equity is None else equity, account_id))


@pytest.fixture
def c():
    """Three open accounts: 100k, +2% target, -1% line, K 600, float 4,000."""
    c = hedgeparity.fresh()
    assert factory.set_policy(c, {"max_lineages": 5, "allocator_enforce": True,
                                  "hedge_ratio": 1.0}, actor="t")["ok"]
    beat(c, 50000.0)
    for _ in range(3):
        assert factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0},
                                    actor="t")["ok"]
    c.execute("UPDATE firm SET eval_p1_target_pct=2, eval_fail_pct=1 "
              "WHERE firm_id='wb'")
    c.execute("UPDATE hedge_ledger SET k_per_percent=600, friction_allowance=0")
    c.execute("UPDATE prop_account SET starting_balance=100000")
    for i in (1, 2, 3):
        put(c, i, 100000.0)
    beat(c, 4000.0)
    return c


def row(c, i):
    return next(x for x in factory.allocation(c)["lineages"]
                if x["account_id"] == i)


def locked(c, i):
    return c.execute("SELECT routing_lock_reason FROM prop_account "
                     "WHERE account_id=?", (i,)).fetchone()[0]


def test_a_dead_account_reserves_nothing_and_blocks_nobody(c):
    """3 Dec: two dead accounts held 3,635 and blocked the live one."""
    put(c, 1, 98968.2)
    put(c, 2, 98973.8)
    out = factory._check_alloc(c)
    assert row(c, 1)["ended"] == "lost" and row(c, 1)["reservation"] == 0
    assert out["committed"] == 1200 and out["verdict"] == "ok"
    assert not row(c, 3)["short"] and locked(c, 3) is None


def test_open_profit_is_not_counted_twice(c):
    put(c, 3, 100000.0, 101600.0)
    assert row(c, 3)["reservation"] == pytest.approx(240)


def test_an_open_loss_still_has_to_be_climbed_back(c):
    put(c, 3, 100000.0, 99500.0)
    assert row(c, 3)["reservation"] == pytest.approx(1500)


def test_a_few_dollars_short_is_not_short(c):
    beat(c, 3590.0)                                   # 3,600 reserved
    assert factory._check_alloc(c)["verdict"] == "tight"
    beat(c, 3400.0)
    assert factory._check_alloc(c)["verdict"] == "over"
    beat(c, 3590.0)                                   # must really fit to end
    assert factory._check_alloc(c)["verdict"] == "over"
    beat(c, 3700.0)
    assert factory._check_alloc(c)["verdict"] != "over"


def legacy_hold(c):
    """The heartbeat hold is the routing-off behaviour (v54): with routing on,
    the per-trade gate in `fleetroute` decides instead."""
    assert factory.set_policy(c, {"factory_route_mode": "off"}, actor="t")["ok"]


def test_a_short_float_holds_nobody_and_a_refusal_still_does(c):
    """9 Dec: the reservation monitors and never holds an account -- with
    routing off as well as on. A refused hedge is a different lock and
    stays until someone lifts it."""
    legacy_hold(c)
    beat(c, 2500.0)
    out = factory._check_alloc(c)
    assert out["verdict"] == "over"
    assert locked(c, 3) is None and not row(c, 3)["short"]
    c.execute("UPDATE prop_account SET broker_login='300' WHERE account_id=3")
    factory.ingest(c, [{"kind": "HEDGE_REFUSED", "key": "HEDGE_REFUSED:7",
                        "prop_ticket": 7, "lineage_id": "3",
                        "reason": "margin"}], node_id="h")
    assert locked(c, 3) == safety.REFUSAL_LOCK_REASON
    beat(c, 4000.0)
    factory._check_alloc(c)
    assert locked(c, 3) == safety.REFUSAL_LOCK_REASON


def test_routing_on_holds_nobody_on_the_heartbeat(c):
    """With routing on, a short float holds no account: the gate decides per
    signal, and the alert still says the float is short."""
    beat(c, 2500.0)
    out = factory._check_alloc(c)
    assert out["verdict"] == "over"
    assert locked(c, 3) is None and not row(c, 3)["short"]
    assert c.execute("SELECT 1 FROM alert WHERE dedupe_key='hedge_overcommitted'"
                     " AND cleared_at IS NULL").fetchone() is not None


def test_a_hold_the_allocator_wrote_in_the_old_words_is_lifted_too(c):
    safety.lock_account(c, 3, safety.REFUSAL_LOCK_REASON, actor="allocator")
    safety.lock_account(c, 2, safety.REFUSAL_LOCK_REASON, actor="factory")
    factory._check_alloc(c)
    assert locked(c, 3) is None
    assert locked(c, 2) == safety.REFUSAL_LOCK_REASON


def test_a_short_account_is_still_authorised(c):
    """A short float neither blocks nor revokes: the mandate is whole."""
    legacy_hold(c)
    beat(c, 2500.0)
    factory._check_alloc(c)
    m = next(m for m in hedger.mandates(c)
             if str(m["lineage_id"]) == "3")
    assert not m["blocked"] and not m["revoked"] and m["k_per_percent"] == 600


def test_the_calculator_prices_one_trade(c):
    p = factory.float_plan(c, {"account_id": 3, "risk_pct": 0.5, "rr": 2})
    assert p["hedge_cost"] == 600 and p["hedge_gain"] == 300
    assert p["others"] == 2400 and p["after"] == 1000 and p["fits"]
    assert p["max_reward_pct"] == pytest.approx(2.67)
    # 3% asked, 2% left: the evaluation's take profit is trimmed at the
    # target plus the 0.2% buffer, so the hedge is charged 2.2%, not 3%.
    p = factory.float_plan(c, {"account_id": 3, "risk_pct": 2, "reward_pct": 3})
    assert p["charged_pct"] == pytest.approx(2.2) and p["after"] == pytest.approx(280)
    assert {"past_target", "past_line"} <= set(p["notes"])
    assert factory.float_plan(c, {"account_id": 3, "full": True})["need"] == 1200


def test_the_calculator_adds_margin_at_this_accounts_own_ratio(c):
    beat(c, 4000.0, margin_per_prop_lot=100.0, lots_per_prop_lot=0.3)
    p = factory.float_plan(c, {"account_id": 3, "reward_pct": 1, "lots": 2})
    assert p["hedge_lots"] == 1.2 and p["margin"] == 400 and p["need"] == 1000


def test_reserving_for_one_trade(c):
    assert factory.float_reserve(c, {"account_id": 3, "risk_pct": 0.5, "rr": 2,
                                     "mode": "trade"})["ok"]
    assert row(c, 3)["reservation"] == 600
    assert row(c, 3)["full_reservation"] == 1200
    put(c, 3, 100000.0, 100400.0)                     # 0.4 of the 1.0 is paid
    assert row(c, 3)["reservation"] == pytest.approx(360)
    put(c, 3, 100400.0)                               # closed: next one is whole
    assert row(c, 3)["reservation"] == 600
    assert factory.float_reserve(c, {"account_id": 3, "mode": "full"})["ok"]
    assert row(c, 3)["reservation"] == pytest.approx(960)


@pytest.mark.parametrize("body", [
    {}, {"account_id": 99, "rr": 2, "risk_pct": 1}, {"account_id": 3},
    {"account_id": 3, "rr": 2}, {"account_id": 3, "reward_pct": "nan"}])
def test_nonsense_is_refused(c, body):
    assert not factory.float_plan(c, body)["ok"]
    assert not factory.float_reserve(c, {**body, "mode": "trade"})["ok"]


def test_every_account_is_told_what_to_do_and_only_its_own(c):
    """3 Dec: account 3's "book the stage" lit the buttons of 1 and 2."""
    put(c, 1, 98968.2)
    put(c, 2, 100500.0)
    put(c, 3, 102100.0)
    want = {(1, "settle_blown"), (3, "book_stage")}
    for shown in (1, 2, 3):
        got = factory.state(c, focus=shown)["next_step"]
        assert {(s["account_id"], s["id"]) for s in got
                if s["id"] in ("settle_blown", "book_stage")} == want
        assert len([s for s in got if s["button"] == "btn-factory-passed"]) == 1


def test_the_server_says_when_its_code_changed(monkeypatch):
    from tradesync.live import build
    monkeypatch.setattr(build, "_asked", (0.0, False))
    assert build.stale() is False
    monkeypatch.setattr(build, "_asked", (0.0, False))
    monkeypatch.setattr(build, "_loaded", 1.0)
    assert build.stale() is True


def test_the_purchase_says_whether_its_payout_can_win_it_back(c):
    """3 Dec: a 1% funded max loss made that impossible, said only after."""
    c.execute("UPDATE firm SET funded_fail_pct=1, eval_p2_target_pct=0 "
              "WHERE firm_id='wb'")
    body = {"firm_id": "wb", "fee": 600, "carried_in": 0}
    tight = factory.open_preview(c, body)["funded"]
    assert tight["impossible"] and tight["costs"] > tight["pays"]
    c.execute("UPDATE firm SET funded_fail_pct=10, eval_fail_pct=10 "
              "WHERE firm_id='wb'")
    wide = factory.open_preview(c, body)["funded"]
    assert not wide["impossible"] and wide["break_even_pct"] > 0


def test_an_untagged_deposit_is_the_factorys_when_there_is_no_ladder(c):
    """9 Dec: a $8,000 deposit with no firm was dropped from the factory's
    bankroll while the fees it paid were kept: -8,000 available."""
    from tradesync.live.hedge import factory as f
    c.execute("INSERT INTO cash_flow (kind, amount, currency, at_ts, entered_by)"
              " VALUES ('deposit', 8000, 'USD', '2026-12-08T20:00:00', 't')")
    assert f._factory_bankroll(c)["deposited"] == 8000


def test_risk_past_the_daily_limit_is_a_status_pill(c):
    """It is a pill on the hedge gate, not a line on the payout card."""
    from tradesync.live.hedge import rules
    c.execute("UPDATE firm SET daily_loss_pct=2.5 WHERE firm_id='wb'")
    c.execute("UPDATE prop_account SET risk_pct=5 WHERE account_id=3")
    assert not any("daily limit" in x for x in rules.account_rules(c, 3)["warnings"])
    acct = c.execute("SELECT * FROM prop_account WHERE account_id=3").fetchone()
    rows = []
    factory._trading_rows(c, lambda *a, **k: rows.append((a, k)), {}, {},
                          acct, venue=False)
    risk = [r for r in rows if r[0][0] == "risk_size"]
    assert risk and risk[0][1].get("warn")


def test_one_accounts_red_row_benches_it_not_the_factory():
    """9 Dec: #2 lost its day and the whole strip read BLOCKED while #3-#5
    could trade. A per-account red row takes that account out; the factory
    is BLOCKED only by a shared failure or when every account is out."""
    from tradesync.live.hedge import factory

    def row(key, label, state, value=""):
        return {"key": key, "label": label, "state": state, "value": value,
                "detail": "", "fix": ""}
    pol = {"execute": 1}
    rows = [row("daily_loss:2", "daily loss #2", "bad", "day LOST"),
            row("daily_loss:3", "daily loss #3", "ok"),
            row("margin", "margin", "ok")]
    g = factory._gate(rows, pol)
    assert g["state"] == "degraded" and g["out"] == [2]
    assert g["blockers"] == 0 and "#2 out" in g["headline"]
    assert {x["label"]: x["state"] for x in g["groups"]}["daily loss"] == "warn"

    rows[1] = row("daily_loss:3", "daily loss #3", "bad", "day LOST")
    assert factory._gate(rows, pol)["state"] == "blocked"   # everyone is out

    rows[1] = row("daily_loss:3", "daily loss #3", "ok")
    rows[2] = row("margin", "margin", "bad")
    assert factory._gate(rows, pol)["state"] == "blocked"   # shared failure


def test_friction_is_charged_as_a_share_of_the_cover(c):
    """9 Dec: the allowance is stored in % POINTS; 0.9955 of a 5-point cover
    is a 20% surcharge, and it was charged as 99.55%."""
    c.execute("UPDATE hedge_ledger SET friction_allowance=0.2, cover_points=2 "
              "WHERE account_id=3")
    assert row(c, 3)["friction"] == pytest.approx(0.1)
    assert row(c, 3)["reservation"] == pytest.approx(600 * 2 * 1.1)


def test_a_short_float_does_not_refuse_a_purchase(c):
    """9 Dec: the reservation monitors. Buying puts nothing on the float;
    the per-trade gate decides, so the purchase goes through and says so."""
    beat(c, 500.0)
    assert factory.allocation(c)["verdict"] == "over"
    out = factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0}, actor="t")
    assert out["ok"] and "over-committed" in out["warning"]


def test_a_pass_with_a_refused_hedge_books_what_it_cost(c):
    """9 Dec: account 4's only trade was refused, so its hedge spent 0 --
    and the pass booked K x climb = 600 into sunk anyway, doubling its
    funded K. With a refusal, the pass is booked at the real cost."""
    hedger.bump_stage(c, 3, refusals=1)
    out = hedger.close_stage(c, 3, outcome="passed")
    assert out["booked_pass_cost"] == 0.0
    # Without a refusal nothing changes: at least what K promised.
    climb = c.execute("SELECT climb_points FROM hedge_ledger "
                      "WHERE account_id=2").fetchone()[0]
    c.execute("UPDATE hedge_ledger SET stage_hedge_pnl=-650 WHERE account_id=2")
    assert hedger.close_stage(c, 2, outcome="passed")["booked_pass_cost"] \
        == pytest.approx(max(600 * climb, 650))


def test_a_settled_account_takes_its_state_alerts_with_it(c):
    """9 Dec: #5 was settled and its daily-breach alert stayed critical."""
    safety.raise_alert(c, "hedge_daily_breach", "critical", "day lost",
                       "hedge_daily_breach:3:x", account_id=3)
    safety.raise_alert(c, "lineage_cover_settling", "warn", "mirrors open",
                       "lineage_cover_settling:3", account_id=3)
    assert factory._clear_ended_account_alerts(c, 3) == 1
    open_kinds = {r[0] for r in c.execute(
        "SELECT kind FROM alert WHERE account_id=3 AND cleared_at IS NULL")}
    assert open_kinds == {"lineage_cover_settling"}


def test_a_closed_account_does_not_raise_its_daily_breach_again(c):
    """10 Dec: #3 and #4 were settled, and the next prop heartbeat raised
    the daily breach straight back, critical, on a closed account."""
    safety.raise_alert(c, "hedge_daily_breach", "critical", "day lost",
                       "hedge_daily_breach:3:x", account_id=3)
    c.execute("UPDATE prop_account SET closed_at='2026-12-10T16:00:00' "
              "WHERE account_id=3")
    factory._check_daily(c, 3)
    assert c.execute("SELECT COUNT(*) FROM alert WHERE account_id=3 "
                     "AND kind='hedge_daily_breach' "
                     "AND cleared_at IS NULL").fetchone()[0] == 0
