"""The hedge simulator's engine, and that Firm Lab says the same.

The cases live in `hedge_engine_cases.js` and run under node against the very
file the page loads. Two engines in two languages, so the second half matters:
the same product has to come out the same from both.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(__file__)
sys.path[:0] = [os.path.join(HERE, "..", "..", "src")]

from tradesync.live.hedge import firmlab as lab  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")


@pytest.fixture(scope="module")
def ran():
    r = subprocess.run(
        ["node", os.path.join(HERE, "hedge_engine_cases.js")],
        capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout)


def test_every_engine_case(ran):
    assert len(ran["out"]) >= 45
    assert {k: v for k, v in ran["out"].items() if v} == {}


def _profile(p, t):
    def step(x, with_target):
        d = {"mll": x["mll"], "dll": x["dll"], "dd": x["dd"],
             "lock": x["lock"], "consistency": x["cons"],
             "min_days": x["minDays"], "max_risk": x["maxRisk"],
             "risk": x["risk"], "rr": x["rr"]}
        if with_target:
            d.update(target=x["target"], max_days=x["maxDays"])
        return d
    f = p["funded"]
    return lab.clean({
        **lab.DEFAULT, "size": p["size"], "fee": p["fee"],
        "steps": [step(x, True) for x in p["phases"]],
        "funded": {**step(f, False), "split": f["split"],
                   "min_payout": f["minPay"], "max_payout": f["maxPay"],
                   "buffer": f["buffer"], "cycle_days": f["cycle"],
                   "refund": f["refund"]},
        "friction": t["cost"], "payout_cushion": t["cushion"],
        "trades_per_day": t["tpd"], "hedge_ratio": t["ratio"]})


@pytest.mark.parametrize("name", ["ftmo", "fn1", "fn2", "fp2"])
def test_firm_lab_and_the_simulator_agree(ran, name):
    x = ran["cmp"][name]
    p = _profile(x["product"], x["trade"])
    pl = lab.plan(p)
    # The arithmetic, to the cent (a trailing target is off a 0.02 grid).
    assert pl["owed"] == pytest.approx(x["owed"], abs=0.01)
    assert pl["score"] == pytest.approx(x["score"], rel=1e-9)
    assert pl["climb"] == pytest.approx(x["climb"], abs=0.025)
    assert pl["float_clean"] == pytest.approx(x["float"], rel=0.01)
    # The random half, within what 3,000 chains can tell apart.
    s = lab.simulate(p, chains=3000, budget=60)
    assert s["attempts"] == pytest.approx(x["attempts"], rel=0.07)
    assert s["float_p50"] == pytest.approx(x["p50"], rel=0.05)
    assert s["float_p95"] == pytest.approx(x["p95"], rel=0.12)
    assert s["net_mean"] == pytest.approx(x["net"], abs=90)
    assert s["hole_p95"] == pytest.approx(x["hole"], rel=0.3, abs=30)


def test_the_page_loads():
    """Runs the page's scripts on a fake DOM and presses its main buttons. A
    syntax check cannot see a name used before it is defined, and that blanks
    the page."""
    page = os.path.join(HERE, "..", "..", "docs", "plans", "research",
                        "hedge_simulator.html")
    r = subprocess.run(["node", os.path.join(HERE, "hedge_page_load.js"), page, "--smoke"],
                       capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]


ENGINE = os.path.join(HERE, "..", "..", "docs", "plans", "research", "hedge_engine.js")


@pytest.mark.parametrize("script", ["hedge_settings_inert.js", "hedge_firm_rules.js"])
def test_settings_are_wired_and_rules_hold(script):
    """Every setting on the page must move a result where it should, and every
    firm rule must hold in what the engine actually did. A lever that is not
    connected, or one connected to the wrong thing, looks fine on the page."""
    r = subprocess.run(["node", os.path.join(HERE, script), os.path.abspath(ENGINE)],
                       capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert r.returncode == 0, (r.stdout + r.stderr)[-2000:]
