"""The live router orders a fleet exactly as the simulator does.

`src/tradesync/live/hedge/fleetrules.py` is a second implementation of the
simulator's routing (`docs/plans/research/hedge_engine.js`: `rank`, `tight`,
`needFor`, `nextTrade`). Two implementations drift unless something holds them
together; this does. Random fleets are fed to both -- the simulator through its
`_routeProbe` -- and every rule must give the same order and the same need.
Change a rule in one and this fails until the other has it.
"""

import json
import os
import random
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(__file__)
ROOT = os.path.join(HERE, "..", "..")
sys.path[:0] = [os.path.join(ROOT, "src")]

from tradesync.live.hedge import fleetrules as R  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")

ENGINE = os.path.join(ROOT, "docs", "plans", "research", "hedge_engine.js")

PROBE = r"""
const E = require(process.argv[1]);
const specs = JSON.parse(require('fs').readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(specs.map((s) => E._routeProbe(s))));
"""


def _fleets(n=60, seed=11):
    rnd = random.Random(seed)
    out = []
    for f in range(n):
        accts = []
        for i in range(rnd.randint(2, 7)):
            two = rnd.random() < 0.5
            phases = [{"target": rnd.choice([5, 6, 8, 10]),
                       "risk": rnd.choice([1, 1.5, 2, 3]),
                       "rr": rnd.choice([1, 1.5, 2, 3])}
                      for _ in range(2 if two else 1)]
            pi = rnd.randint(0, len(phases))          # len = funded
            target = (phases[pi]["target"] if pi < len(phases)
                      else rnd.choice([2, 3, 4]))
            accts.append({
                "id": rnd.randint(1, 40) * 10 + i,
                "pi": pi, "phases": phases,
                "funded": {"risk": rnd.choice([0.5, 1, 1.5]),
                           "rr": rnd.choice([1, 2, 3])},
                "prop": round(rnd.uniform(-3, target), 2),
                "target": target,
                "k": round(rnd.uniform(20, 300), 2),
                "live": rnd.random() > 0.15})
        ids = [a["id"] for a in accts]
        out.append({
            "order": None, "tightAt": rnd.choice([1.5, 2, 3, 5]),
            "streak": rnd.choice([1, 2, 3]), "floor": 0,
            "bal": round(rnd.uniform(200, 9000), 2),
            "cost": rnd.choice([0, 2.3, 5.13]),
            "last": rnd.choice(ids + [None]), "run": rnd.randint(0, 4),
            "accounts": accts})
    return out


def _py(spec):
    """The same fleet, as the live router builds it."""
    accts = []
    for s in spec["accounts"]:
        funded = s["pi"] >= len(s["phases"])
        x = s["funded"] if funded else s["phases"][s["pi"]]
        live = s.get("live", True)
        stake = x["risk"] if live else 0.0
        take = min(stake * x["rr"], s["target"] - s["prop"]) if live else 0.0
        if stake <= 1e-9 or take <= 1e-6:
            stake = take = 0.0
        later = [(y["target"], y["risk"] * y["rr"])
                 for y in s["phases"][s["pi"] + 1:]] if not funded else []
        accts.append(R.Account(
            account_id=s["id"], phase="funded" if funded else "eval1",
            k=s["k"], stake=stake, take=take, progress=s["prop"],
            goal=s["target"], risk=x["risk"], rr=x["rr"], later=later,
            live=live))
    return accts


@pytest.fixture(scope="module")
def cases():
    specs = []
    for f in _fleets():
        for order in R.ORDERS:
            if order == "random":
                continue                      # different generators
            specs.append(dict(f, order=order))
    r = subprocess.run(["node", "-e", PROBE, ENGINE], input=json.dumps(specs),
                       capture_output=True, text=True, encoding="utf-8",
                       timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    return list(zip(specs, json.loads(r.stdout)))


def test_every_rule_orders_every_fleet_the_same(cases):
    bad = []
    for spec, js in cases:
        st = R.RouteState(last=spec["last"], run=spec["run"])
        # The simulator's tight compares the bank balance less the floor.
        order, _ = R.rank(_py(spec), spec["order"], st, free=spec["bal"],
                          tight_at=spec["tightAt"], streak=spec["streak"],
                          cost_pct=spec["cost"])
        got = [a.account_id for a in order]
        if got != js["order"]:
            bad.append((spec["order"], got, js["order"]))
    assert not bad, f"{len(bad)} of {len(cases)} differ, e.g. {bad[:3]}"


def test_the_need_of_every_next_trade_is_the_same(cases):
    for spec, js in cases[::7]:
        for a in _py(spec):
            want = js["needs"][str(a.account_id)]
            if not a.live:
                continue                    # the probe sizes these regardless
            if a.stake > 0:
                assert want is not None
                assert R.need_of(a, spec["cost"]) == pytest.approx(want, rel=1e-9)
            else:
                assert want is None


def test_a_planted_bug_is_caught():
    """The test above must be able to fail: swap closest's tie-break."""
    specs = [dict(f, order="closest") for f in _fleets(30, seed=3)]
    r = subprocess.run(["node", "-e", PROBE, ENGINE], input=json.dumps(specs),
                       capture_output=True, text=True, encoding="utf-8",
                       timeout=300)
    js = json.loads(r.stdout)
    differ = 0
    for spec, j in zip(specs, js):
        order, _ = R.rank(_py(spec), "spread",
                          R.RouteState(spec["last"], spec["run"]),
                          free=spec["bal"], tight_at=spec["tightAt"],
                          streak=spec["streak"], cost_pct=spec["cost"])
        differ += [a.account_id for a in order] != j["order"]
    assert differ > 10
