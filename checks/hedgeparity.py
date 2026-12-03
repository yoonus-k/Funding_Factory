"""The live hedge ledger against the MQL5 simulator. The simulator is the oracle.

    python checks/hedgeparity.py

There are three implementations of the same arithmetic and only this file stops
them drifting:

    MQL5 Prop_Hedge simulator   the invariants.  THE ORACLE.
    tradesync/live/hedger.py          the live ledger: sunk cost, K, friction
    prop_hedge/sizing.py        one formula on the agent: lots from K

Same convention as `checks/parity.py` and `checks/doctrine.py`: **when the two
disagree, the simulator is right and the live code is wrong**, because the
simulator is the thing carrying the invariants and it has been run against real
backtests. A failure here is not a tolerance to widen.

The oracle's numbers are transcribed from `Desktop\\Prop_hedge.xlsx` and from runs
of `PropHedgeSimulator.mq5` -- they are not recomputed here, because a check that
derives its own expectation from the code under test proves nothing.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
# The agent lives in the Prop_Hedge repo beside this one.
AGENT = ROOT.parent / "Prop_Hedge"
if AGENT.exists():
    sys.path.insert(0, str(AGENT))

from tradesync.live import schema
from tradesync.live.hedge import factory, hedger

FAILURES: list[str] = []

# ---------------------------------------------------------------------------
# THE ORACLE. Desktop\Prop_hedge.xlsx, rows 9-12, with the funded target at the
# sheet's own 5% lock. Transcribed, never derived.
# ---------------------------------------------------------------------------
ORACLE = {
    #  stage     sunk in   K     Hedge/Trade  PASS cost  FAIL gain  risk%    RR
    "eval1":  dict(sunk=600.0,  k=60.0,  per_trade=200.0, pass_cost=480.0,
                   fail_gain=600.0,  risk=10 / 3, rr=2.4),
    "eval2":  dict(sunk=1080.0, k=108.0, per_trade=360.0, pass_cost=540.0,
                   fail_gain=1080.0, risk=10 / 3, rr=1.5),
    "funded": dict(sunk=1620.0, k=162.0, per_trade=324.0, pass_cost=810.0,
                   fail_gain=1620.0, risk=2.0,    rr=2.5),
}
# A full journey: -600 fee, premiums 480 + 540 + 810, payout 5% x 0.8 of 100k.
ORACLE_JOURNEY_NET = -600.0 - 480.0 - 540.0 - 810.0 + 4000.0      # +1570


def check(label: str, got, want, tol: float = 0.005) -> None:
    ok = abs(float(got) - float(want)) <= tol
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}: {float(got):.4f}"
          + ("" if ok else f"   ORACLE SAYS {float(want):.4f}"))
    if not ok:
        FAILURES.append(f"{label}: live {got!r} vs oracle {want!r}")


def fresh() -> sqlite3.Connection:
    conn = sqlite3.connect(Path(tempfile.mkdtemp()) / "parity.db")
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    schema.ensure(conn)
    conn.execute("""INSERT INTO firm (firm_id,label,eval_fee,eval_start_balance,
                        eval_p1_target_pct,eval_p2_target_pct,eval_fail_pct,
                        funded_start_balance,funded_lock_pct,funded_fail_pct,
                        funded_profit_split_pct,daily_loss_pct,updated_at)
                    VALUES ('wb','Workbook',600,100000,8,5,10,
                            100000,5,10,80,5,'x')""")
    # Friction OFF: the workbook assumes none, so this is the configuration in
    # which the two MUST agree exactly. Friction is checked separately, in
    # factorycheck, where the question is whether it is absorbed rather than
    # whether it matches a sheet that does not model it.
    r = factory.set_policy(conn, {"hedge_ratio": 1.0, "cost_aware_sizing": False,
                                  "execute": False, "require_confirm": False,
                                  "max_lineages": 1, "allocator_enforce": False},
                           actor="parity")
    assert r["ok"], r
    return conn


def settle(conn, acct: int, pnl: float) -> None:
    """One settled hedge round turn, as production records it."""
    n = conn.execute("SELECT COALESCE(MAX(prop_ticket),9000)+1 n "
                     "FROM hedge_position").fetchone()["n"]
    conn.execute("INSERT INTO hedge_position (prop_ticket, account_id, state, "
                 "realised_pnl) VALUES (?,?,'closed',?)", (n, acct, pnl))
    hedger.observe_trade(conn, acct, hedge_pnl=pnl, exec_cost=0.0)


# ---------------------------------------------------------------------------

def test_stage_by_stage():
    print("\nSTAGE PARAMETERS AND K, against the sheet")
    conn = fresh()
    acct = int(factory.open_lineage(conn, {"firm_id": "wb"},
                                    actor="parity")["account_id"])
    firm = conn.execute("SELECT * FROM firm").fetchone()

    for stage in ("eval1", "eval2", "funded"):
        o = ORACLE[stage]
        led = hedger.read_ledger(conn, acct)
        p = hedger.stage_params(conn, firm, stage)

        print(f"  -- {stage}")
        check(f"{stage} sunk in", led["sunk_cost"], o["sunk"])
        check(f"{stage} K (Hedge/%)", led["k_per_percent"], o["k"])
        # THE WORKBOOK'S PER-TRADE FIGURE, from the workbook's own risk.
        # `risk` is a column of the oracle, which is what the MQL5 backtest
        # was run at -- it is no longer a setting on this side, because the
        # trader sizes each trade on its own merits. K times whatever that
        # trade turns out to be is the cover, and the oracle's risk is simply
        # one value of "whatever".
        check(f"{stage} K x the workbook's risk == its Hedge/Trade",
              led["k_per_percent"] * o["risk"], o["per_trade"])
        check(f"{stage} PASS cost", led["k_per_percent"] * p.target_points,
              o["pass_cost"])
        # The identity the whole model rests on: FAIL gain == the sunk cost.
        check(f"{stage} FAIL gain == sunk", led["k_per_percent"] * p.mll_points,
              o["fail_gain"])

        if stage == "funded":
            break
        settle(conn, acct, -o["pass_cost"])
        assert factory.advance(conn, {"outcome": "passed"},
                               actor="parity")["ok"]


def test_fail_nets_zero_at_every_stage():
    print("\nA FAIL NETS $0, at every stage")
    for upto, stage in ((0, "eval1"), (1, "eval2"), (2, "funded")):
        conn = fresh()
        acct = int(factory.open_lineage(conn, {"firm_id": "wb"},
                                        actor="parity")["account_id"])
        for s in ("eval1", "eval2")[:upto]:
            settle(conn, acct, -ORACLE[s]["pass_cost"])
            assert factory.advance(conn, {"outcome": "passed"},
                                   actor="parity")["ok"]
        settle(conn, acct, ORACLE[stage]["fail_gain"])
        r = factory.advance(conn, {"outcome": "blown"}, actor="parity")
        check(f"blown at {stage}", r["net_result"], 0.0)


def test_journey_matches_the_sheet():
    print("\nA FULL JOURNEY matches the sheet's own figure")
    conn = fresh()
    acct = int(factory.open_lineage(conn, {"firm_id": "wb"},
                                    actor="parity")["account_id"])
    for s in ("eval1", "eval2"):
        settle(conn, acct, -ORACLE[s]["pass_cost"])
        assert factory.advance(conn, {"outcome": "passed"}, actor="parity")["ok"]
    settle(conn, acct, -ORACLE["funded"]["pass_cost"])
    r = factory.graduate(conn, {}, actor="parity")
    check("journey net", r["net_result"], ORACLE_JOURNEY_NET)


def test_agent_sizes_the_same_way():
    print("\nTHE AGENT'S ONE FORMULA, against the same K")
    try:
        from prop_hedge.core.sizing import LotSpec, size_hedge
    except ImportError:
        print("  skip  prop_hedge not importable (agent repo not beside this one)")
        return

    gold = LotSpec(min_lot=0.01, max_lot=200.0, lot_step=0.01, point_value=1.0,
                   contract_size=100.0)
    start = 100_000.0
    for stage, o in ORACLE.items():
        # LOT-PROPORTIONAL, which is the agent's only formula now. The factor
        # is K scaled to the account, and the hedge follows the prop trade
        # lot for lot -- so the prop trade's OWN size is what sets the cover,
        # with no nominal risk assumed anywhere.
        factor = o["k"] * 100.0 / start
        prop_lots = (o["risk"] / 100.0 * start) / (100.0 * 3.15)
        s = size_hedge(k_per_percent=o["k"], stop_distance_points=315.0,
                       spec=gold, max_hedge_lots=6.0,
                       prop_lots=prop_lots, lots_per_prop_lot=factor,
                       prop_contract_size=100.0)
        check(f"{stage} lots mirror the prop trade", s.lots,
              prop_lots * factor, tol=gold.lot_step)
        # ...and running to the stop returns the workbook's per-trade figure.
        check(f"{stage} lots reproduce Hedge/Trade",
              s.lots * 315.0 * gold.point_value * gold.contract_size / 100.0,
              o["per_trade"], tol=315.0 * gold.lot_step)

    # **AND IT REFUSES RATHER THAN GUESSING.** The agent used to fall back to
    # `K x nominal risk / stop` when a mandate carried no `lots_per_prop_lot`.
    # That assumed every prop trade was exactly the nominal size; a trade at a
    # third of it was hedged three times over, and an over-hedged blow-up pays
    # out MORE than was sunk -- failing the challenge becomes profitable,
    # which is the one invariant this whole model rests on. There is no
    # nominal risk any more, so the branch has nothing to stand on.
    blind = size_hedge(k_per_percent=60.0, stop_distance_points=315.0,
                       spec=gold, max_hedge_lots=6.0,
                       prop_lots=0.10, lots_per_prop_lot=0.0)
    check("no lots_per_prop_lot -> refused, not guessed", blind.lots, 0.0)
    check("...and it says why", "nominal risk" in blind.refusal, True)


def main() -> int:
    print("HEDGE PARITY -- live ledger vs the MQL5 simulator")
    test_stage_by_stage()
    test_fail_nets_zero_at_every_stage()
    test_journey_matches_the_sheet()
    test_agent_sizes_the_same_way()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} DIVERGENCE(S) -- the simulator is right:")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("live ledger and agent agree with the oracle")
    return 0


if __name__ == "__main__":
    sys.exit(main())
