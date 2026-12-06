"""Firm Lab: the number a real fee is spent on, so it is held to the ledger."""

import os
import random
import sys
import tempfile

import pytest

R = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path[:0] = [os.path.join(R, "src"), os.path.join(R, "checks")]
os.environ.setdefault("TRADESYNC_DB",
                      os.path.join(tempfile.mkdtemp(), "lab.db"))

import hedgeparity  # noqa: E402
from tradesync.live.hedge import firmlab as lab  # noqa: E402
from tradesync.live.hedge import hedger  # noqa: E402


def prof(steps=((10.0, 10.0),), *, fmll=10.0, **over):
    """(target, max loss) per step, no daily limit, static."""
    funded = dict(lab.FUNDED, mll=fmll, dll=0.0, risk=1.0)
    funded.update(over.pop("funded", {}))
    step = over.pop("step", {})
    body = dict(lab.DEFAULT, friction=0.0, payout_cushion=0.0, fee=600.0,
                steps=[dict(lab.STEP, target=t, mll=m, dll=0.0, **step)
                       for t, m in steps], funded=funded)
    body.update(over)
    return lab.clean(body)


def test_the_workbook():
    """8/5 targets, 10% loss, 600 fee: 60, 108, 162 and +294 at 3%."""
    p = prof(((8.0, 10.0), (5.0, 10.0)), funded={"min_payout": 3.0})
    pl = lab.plan(p)
    assert [r["k"] for r in pl["rows"]] == pytest.approx([60, 108])
    assert [r["cost"] for r in pl["rows"]] == pytest.approx([480, 540])
    assert pl["owed"] == pytest.approx(1620) and pl["k_funded"] == pytest.approx(162)
    assert [r["fail_returns"] for r in pl["rows"]] == pytest.approx([600, 1080])
    assert pl["climb"] == pytest.approx(3.0) and pl["net"] == pytest.approx(294)


def test_it_sizes_exactly_as_the_live_ledger_does():
    c = hedgeparity.fresh()
    c.execute("UPDATE firm SET eval_p1_target_pct=8, eval_p2_target_pct=5, "
              "eval_fail_pct=10, eval2_fail_pct=9, funded_fail_pct=7")
    firm = c.execute("SELECT * FROM firm").fetchone()
    owed = 600.0
    for stage, mll in (("eval1", 10.0), ("eval2", 9.0), ("funded", 7.0)):
        q = hedger.quote(c, firm, stage, sunk_cost=owed, start_balance=100000.0)
        assert lab.k_for(prof(), owed, mll) == pytest.approx(q["k_per_percent"])
        owed += q["expected_pass_cost"]


def test_the_score_is_the_whole_question():
    """Q above 1 is exactly when a break-even climb exists."""
    rnd = random.Random(3)
    for _ in range(400):
        p = prof([(rnd.uniform(2, 12), rnd.uniform(1, 12))
                  for _ in range(rnd.randint(0, 3))],
                 fmll=rnd.uniform(.5, 12), fee=rnd.uniform(50, 1500),
                 friction=rnd.uniform(0, 12))
        pl = lab.plan(p)
        assert (pl["score"] > 1) == pl["possible"]
        g, s = pl["g"], p["fee"]
        for st in p["steps"]:
            s *= 1 + g * st["target"] / st["mll"]
        assert pl["owed"] == pytest.approx(s)
        assert pl["score"] == pytest.approx(800 * p["funded"]["mll"] / (g * s))


def test_break_even_is_break_even():
    p = prof(((8.0, 8.0),), friction=5.0)
    pl = lab.plan(p)
    assert pl["net"] == pytest.approx(0, abs=1e-6)


def test_the_users_own_test_firm_can_never_pay():
    p = prof(((2.0, 1.0),), fmll=1.0, friction=7.27)
    pl = lab.plan(p)
    assert not pl["possible"] and pl["score"] < 1
    assert lab.judge(p)["plan"]["verdict"] == "bad"
    assert pl["fixes"]["min_funded_mll"] > 1 and pl["fixes"]["max_fee"] < 600


@pytest.mark.parametrize("name", ["max_fee", "min_funded_mll", "min_split",
                                  "max_target_share", "min_step_mll"])
def test_a_fix_is_the_boundary(name):
    p = prof(((10.0, 6.0),), fmll=6.0, friction=5.0)
    v = lab.fixes(p)[name]

    def at(x):
        if name == "max_fee":
            return dict(p, fee=x)
        if name == "min_funded_mll":
            return dict(p, funded=dict(p["funded"], mll=x))
        if name == "min_split":
            return dict(p, funded=dict(p["funded"], split=x))
        key = "target" if name == "max_target_share" else "mll"
        return dict(p, steps=[dict(s, **{key: s["target"] * x if key == "target"
                                         else x}) for s in p["steps"]])
    worse = 1.01 if name.startswith("max") else 0.99
    assert lab._works(at(v)) and not lab._works(at(v * worse))


def test_with_no_friction_a_static_death_returns_everything():
    """The invariant the hedge exists for, over thousands of random paths."""
    p = prof(((8.0, 10.0), (5.0, 10.0)))
    s = lab.simulate(p, chains=1500)
    assert s["graduated"] > 0.99 and s["hole_p95"] == pytest.approx(0, abs=1e-6)
    assert s["net_p05"] == pytest.approx(0, abs=1.0)    # break-even, every time


def test_the_pass_rate_is_the_barrier_law():
    """No edge: P(pass) = max loss / (max loss + target), whatever the risk."""
    p = prof(((8.0, 10.0),), funded={"min_payout": 4.0}, fee=100.0)
    s = lab.simulate(p, chains=4000)
    chance = 10 / 18 * 10 / 14
    assert 1 / s["attempts"] == pytest.approx(chance, rel=0.05)


def test_friction_makes_chop_cost_and_the_stress_test_sees_it():
    """The formula says yes to a product whose average chain loses money."""
    p = dict(lab.TEMPLATES[3], friction=8.0)
    a = lab.judge(p)
    assert a["sim"]["net_mean"] < 0 and a["plan"]["verdict"] == "bad"


def trail(steps=((10.0, 10.0),), kind=lab.EOD, lock=0, risk=2.0, rr=1.0, **over):
    """One win a day, so a day is `risk x rr` points."""
    part = {"dd": kind, "lock": lock, "risk": risk, "rr": rr}
    over.setdefault("funded", {})
    over["funded"] = {**part, **over["funded"]}
    return prof(steps, step=part, trades_per_day=1, **over)


def test_the_dynamic_k_by_hand():
    """Five days of 2% on a 10% line: every day adds 2/10 of what is owed."""
    pl = lab.plan(trail())
    r = pl["rows"][0]
    assert r["k"] == pytest.approx(60) and r["strikes"] == 4
    assert r["k_last"] == pytest.approx(60 * 1.2 ** 4)
    assert r["cost"] == pytest.approx(600 * (1.2 ** 5 - 1))
    assert r["chance"] == pytest.approx((10 / 12) ** 5)


def test_one_big_day_is_the_static_price_and_many_small_ones_compound():
    one = lab.plan(trail(risk=10.0))["owed"]
    assert one == pytest.approx(lab.plan(prof(((10.0, 10.0),)))["owed"])
    many = lab.plan(trail(risk=0.02))["owed"]
    assert many == pytest.approx(600 * 2.718281828, rel=0.002)
    assert one < lab.plan(trail(risk=5.0))["owed"] < many


def test_a_line_that_stops_at_the_start_stops_compounding():
    """Past the lock the room grows with the account: 2 points on 10, 12, 14."""
    free = lab.plan(trail(((16.0, 10.0),)))["owed"]
    held = lab.plan(trail(((16.0, 10.0),), lock=1))["owed"]
    assert free == pytest.approx(600 * 1.2 ** 8)
    assert held == pytest.approx(600 * 1.2 ** 5 * 1.2 * (14 / 12) * (16 / 14))


@pytest.mark.parametrize("lock", [0, 1])
def test_re_struck_at_the_close_every_death_returns_everything(lock):
    """The invariant, on a line that moves, over thousands of random paths."""
    s = lab.simulate(trail(((10.0, 10.0),), lock=lock, rr=2.0), chains=1500)
    assert s["hole_p95"] == pytest.approx(0, abs=1e-6)
    assert s["graduated"] > 0.99 and s["net_p05"] >= -1.0


def test_intraday_keeps_a_piece_and_the_page_says_how_much():
    p = trail(kind=lab.INTRADAY, rr=2.0)
    assert lab.simulate(p, chains=1500)["hole_p95"] >= 0
    a = lab.judge(p)
    assert a["plan"]["rows"][0]["trailing"] > 0
    assert any("inside a trade" in w["title"] for w in a["plan"]["warnings"])


def test_a_trailing_payout_really_clears_what_is_owed():
    for kind in (lab.EOD, lab.CLOSE, lab.INTRADAY):
        for cons in (0.0, 40.0):
            p = trail(kind=kind, rr=2.0, funded={"consistency": cons})
            pl = lab.plan(p)
            assert pl["net"] == pytest.approx(0, abs=3)
            near = lab._reach(p)(pl["owed"])
            assert near == pytest.approx(pl["climb"], abs=0.03)


def test_a_trailing_product_is_never_just_works():
    """The live hedge freezes K, so it is named until it does not."""
    a = lab.judge(dict(lab.TEMPLATES[0]))
    assert a["plan"]["verdict"] == "dynamic" and a["plan"]["dynamic"]


def test_the_float_is_the_clean_run_and_nothing_else():
    p = prof(((10.0, 6.0),), fmll=6.0, payout_cushion=1.0)
    a = lab.judge(p)
    # 600/6 x 10 = 1,000 to pass; 1,600/6 x 4% = 1,066.67 to the payout.
    assert a["need"]["float"] == pytest.approx(1000 + 1600 / 6 * 4)
    assert lab.judge(dict(p, accounts=3))["need"]["float"] == \
        pytest.approx(3 * a["need"]["float"])


def test_a_payout_cap_below_what_is_owed_is_refused():
    p = prof(((8.0, 10.0),), funded={"max_payout": 0.5})
    a = lab.judge(p)
    assert a["plan"]["verdict"] == "bad" and a["need"]["float"] is None


def test_a_profit_buffer_is_climbed_and_not_paid():
    base = lab.plan(prof(((8.0, 10.0),)))
    kept = lab.plan(prof(((8.0, 10.0),), funded={"buffer": 2.0}))
    assert kept["climb"] > base["climb"] + 2 and kept["net"] == pytest.approx(0)


def test_a_refund_and_an_activation_fee_are_counted():
    base = lab.plan(prof(((8.0, 10.0),)))
    assert lab.plan(prof(((8.0, 10.0),), activation_fee=150.0))["owed"] == \
        pytest.approx(base["owed"] + 150)
    assert lab.plan(prof(((8.0, 10.0),), funded={"refund": 100.0}))["climb"] < \
        base["climb"]


@pytest.mark.parametrize("change, word", [
    ({"step": {"risk": 5.0}}, "daily limit"),
    ({"step": {"max_risk": 1.0}}, "over the firm"),
    ({"hedge_forbidden": 1}, "forbid"), ({"hedge_ratio": 1.5}, "more than full")])
def test_rules_that_lose_money_say_do_not_use(change, word):
    body = prof(((8.0, 10.0),), **change)
    body["steps"][0]["dll"] = 4.0
    a = lab.judge(body)
    assert a["plan"]["verdict"] == "bad"
    assert any(word in w["title"] for w in a["plan"]["warnings"])


@pytest.mark.parametrize("bad", [
    {"fee": "x"}, {"size": 0}, {"fee": -1}, {"friction": 60}, {"steps": "no"},
    {"funded": None}, {"funded": dict(lab.FUNDED, mll=0)},
    {"funded": dict(lab.FUNDED, split=120)}, {"size": float("nan")},
    {"steps": [dict(lab.STEP, target=0)]}, {"steps": [dict(lab.STEP)] * 4}])
def test_nonsense_is_refused_not_repaired(bad):
    assert not lab.judge(dict(lab.DEFAULT, **bad))["ok"]


def test_every_template_and_no_steps_answers_in_json():
    import json
    for t in [*lab.TEMPLATES, dict(lab.DEFAULT, steps=[]),
              dict(lab.DEFAULT, fee=0)]:
        a = lab.judge(t)
        assert a["ok"], a
        json.dumps(a, allow_nan=False)


def test_the_same_product_answers_the_same_twice():
    p = lab.clean(lab.TEMPLATES[0])
    assert lab.simulate(p, chains=200) == lab.simulate(p, chains=200)


def test_kept_products_round_trip():
    c = hedgeparity.fresh()
    out = lab.save(c, {"profile": lab.TEMPLATES[2]}, now="t")
    assert out["ok"]
    got = lab.listing(c)["profiles"]
    assert len(got) == 1 and got[0]["plan"]["verdict"] in ("good", "warn", "bad")
    again = lab.save(c, {"profile": dict(lab.TEMPLATES[2], name="Z"),
                         "profile_id": out["profile_id"]}, now="t")
    assert again["profile_id"] == out["profile_id"]
    assert lab.listing(c)["profiles"][0]["name"] == "Z"
    assert lab.delete(c, out["profile_id"])["ok"]
    assert not lab.delete(c, out["profile_id"])["ok"]


def test_saved_products_are_moved_to_the_clean_run():
    import json
    import sqlite3

    from tradesync.live import schema
    c = sqlite3.connect(":memory:")
    c.execute(schema.V52[0])
    c.execute("INSERT INTO firm_profile (name, body, updated_at) VALUES (?,?,?)",
              ("x", json.dumps({"friction": 7.27, "fee": 600}), "t"))
    c.execute(schema.V53[0])
    assert json.loads(c.execute("SELECT body FROM firm_profile").fetchone()[0]) \
        == {"friction": 0.0, "fee": 600}


def test_on_each_close_strikes_per_trade_and_returns_everything():
    """Balance trailing: the line stands still inside a trade, so a death
    returns everything, and K is re-struck once per winning TRADE -- the
    same clean climb as intraday, dearer than end of day at 2 a day."""
    p = trail(kind=lab.CLOSE, rr=2.0)
    s = lab.simulate(p, chains=1500)
    assert s["hole_p95"] == pytest.approx(0, abs=1e-6)
    a = lab.judge(p)
    assert a["plan"]["verdict"] == "dynamic"
    assert a["plan"]["rows"][0]["trailing"] == pytest.approx(0)
    assert not any("inside a trade" in w["title"] for w in a["plan"]["warnings"])
    def owed(kind):
        return lab.plan(lab.clean(dict(trail(kind=kind, rr=2.0),
                                       trades_per_day=2)))["owed"]
    assert owed(lab.CLOSE) == pytest.approx(owed(lab.INTRADAY))
    assert owed(lab.CLOSE) > owed(lab.EOD)
