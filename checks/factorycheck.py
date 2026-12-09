"""Factory invariants. No pytest here, on purpose -- same as the rest of checks/.

    python checks/factorycheck.py

What it asserts, in the order the money moves:

  1. K is the workbook's own number: sunk / MLL%, with the hedge ratio applied.
  2. A FAIL returns the sunk cost exactly, so a blown lineage settles at $0.
  3. A full journey settles at the workbook's figure.
  4. The sequential rule holds -- two live lineages are refused.
  5. K is FROZEN inside a stage, whatever the hedge's realised P&L does.
  6. Friction is absorbed, not ignored: with costs on, K grosses up and a FAIL
     still returns the sunk cost NET.
  7. The ledger survives a payout without compounding.
  8. Not hedging a blown attempt costs its fee -- the term the break-even pass
     rate is solved from, and the one `kind='fee'` read as zero.
  9. A passed stage KEEPS its K, its hedge P&L and its trade count after the
     ledger has reset them, and a pair stays filed under the stage it was
     taken in however late its close arrives.
 10. The bankroll is the HEDGE ACCOUNT, reported by the agent on its own
     heartbeat -- not `cash_flow`, which is the ladder's money.
 11. A hedge nobody could measure is LOUD, not booked as zero, and the ledger
     is reconciled against the broker's own balance every time a pair settles.
 12. The LADDER cannot reach a factory lineage: not to route to it, seat it,
     bind a terminal to it, pass it, close it or delete it -- while the
     factory's own doors onto the same functions stay open.
"""

from __future__ import annotations

import json
import pathlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
# The package directory, found through the import. Counting levels from this
# file encodes the repo layout, which is exactly what broke when the packages
# moved under src/.
import tradesync as _ts
PKG = Path(_ts.__file__).resolve().parent

# THE INSTRUMENT STRING IS THE FEED'S, NOT A TIDIED VERSION OF IT.
# `news.hedge_window` filters `instrument IN (policy.news_instruments)`, and
# the shipped policy carries this exact string because that is what FTMO's
# calendar publishes -- 10 events in 8 weeks, every one high impact. Seeding a
# row as a bare "USD" writes an event no filter can match, so the window never
# opens and FOUR checks here failed on every run against correct product code.
FEED_INSTRUMENT = "USD + US Indices + XAUUSD + DXY"

from tradesync.live import schema
from tradesync.live.copier import control, fleet, router
from tradesync.live.guards import news, safety
from tradesync.live.hedge import factory, hedger
from tradesync.live.db import init_risk, now as now_iso

FAILURES: list[str] = []


def check(label: str, got, want, tol: float = 0.01) -> None:
    ok = (abs(float(got) - float(want)) <= tol
          if isinstance(want, (int, float)) and not isinstance(want, bool)
          else got == want)
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}: {got!r}"
          + ("" if ok else f"  (want {want!r})"))
    if not ok:
        FAILURES.append(f"{label}: got {got!r}, want {want!r}")


def fresh(**policy) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(tempfile.mkdtemp()) / "f.db")
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    schema.ensure(conn)
    # The workbook's firm: $100k, 8%/5% evaluation targets, 10% max loss, 5%
    # funded lock, 80% split, $600 fee.
    conn.execute("""INSERT INTO firm (firm_id, label, eval_fee,
                        eval_start_balance, eval_p1_target_pct,
                        eval_p2_target_pct, eval_fail_pct, funded_start_balance,
                        funded_lock_pct, funded_fail_pct,
                        funded_profit_split_pct, daily_loss_pct, updated_at)
                    VALUES ('wb','Workbook',600,100000,8,5,10,100000,5,10,80,5,?)""",
                 # A REAL STAMP, not 'x'. `_check_the_firms_clock` asks whether
                 # anybody has confirmed the daily-reset hour since the last
                 # daylight-saving changeover, and an unparseable stamp is
                 # indistinguishable from "never" -- so every test in this file
                 # carried that alert and the hedge-gate test read `degraded`.
                 (now_iso(),))
    base = {"hedge_ratio": 1.0, "cost_aware_sizing": False, "execute": False,
            "require_confirm": False,
            # Pinned: these checks are written for the one-lineage shape.
            "max_lineages": 1, "allocator_enforce": False,
            "mirror_bracket_buffer_pct": 0.02}
    base.update(policy)
    r = factory.set_policy(conn, base, actor="check")
    assert r["ok"], r
    return conn


def open_one(conn, **extra) -> int:
    """Buy a challenge. `**extra` goes straight into the body.

    **A PURCHASE THAT NAMES NO STAKE NOW CARRIES THE CHAIN'S SHORTFALL**
    (`factory._carry_default`), which is the whole of I9 -- so a check that
    wants a lineage opened on its fee ALONE has to say so, with
    `carried_in=0`. That is not a workaround: a test measuring the friction
    estimator must not also be measuring the carry, or neither figure is
    attributable when it moves.
    """
    body = {"firm_id": "wb"}
    body.update(extra)
    r = factory.open_lineage(conn, body, actor="check")
    assert r["ok"], r
    return int(r["account_id"])


_TICKET = [9000]


def hedge_settled(conn, acct: int, pnl: float, cost: float = 0.0) -> None:
    """One settled hedge round turn, the way production records it.

    HEDGE_CLOSED writes `realised_pnl` on the position AND feeds the ledger, so
    a check that only did the second half left `_lineage_net` short by every
    premium the passed stages had paid.
    """
    _TICKET[0] += 1
    # `closed_at` matters as much as the P&L: the bankroll walk selects settled
    # hedges by it, and a row without one is a trade that happened at no time.
    stamp = datetime.utcnow().isoformat()
    # ...and `hedge_account_id`, which `HEDGE_PLACED` stamps in production. A
    # pair without it is invisible to that account's book, so the broker's
    # balance and the books part company by exactly the trade -- which is the
    # drift this helper is used to test the absence of.
    home = factory.active_hedge_account(conn)
    conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id, state,
                        realised_pnl, exec_cost, opened_at, closed_at,
                        hedge_account_id)
                    VALUES (?,?,'closed',?,?,?,?,?)""",
                 (_TICKET[0], acct, pnl, cost, stamp, stamp,
                  None if home is None else int(home["hedge_account_id"])))
    hedger.observe_trade(conn, acct, hedge_pnl=pnl, exec_cost=cost)


# ---------------------------------------------------------------------------

def test_k_is_the_workbook_number():
    print("\n1. K = sunk / MLL%  (rows 9-12)")
    conn = fresh()
    acct = open_one(conn)
    led = hedger.read_ledger(conn, acct)
    # sunk 600, MLL 10 points -> K 60.
    check("sunk after fee", led["sunk_cost"], 600.0)
    check("K (Hedge/%)", led["k_per_percent"], 60.0)
    firm = conn.execute("SELECT * FROM firm").fetchone()
    p = hedger.stage_params(conn, firm, "eval1")

    # **K IS PER POINT, SO THE COVER FOLLOWS THE TRADE.** There used to be a
    # `risk%/trade` here -- MLL divided by a trades-to-fail number typed into
    # the policy form -- and an `RR` and a `Hedge/Trade` derived from it. The
    # trader sizes each trade on its own merits, anywhere from 1% to 4.5%, so
    # a per-trade figure quoted off that divisor was wrong by whatever the
    # real trade was; on the live fleet the card read 215.10 beside a 4%
    # trade worth 286.80 of cover.
    #
    # Nothing was lost with it. One number answers every trade size, and the
    # sum over a stage depends only on the TOTAL fall -- which is what makes
    # the recovery path-independent.
    k = led["k_per_percent"]
    for risk in (1.0, 2.5, 4.5):
        check(f"a {risk}% trade is covered by {risk} x K", k * risk, 60.0 * risk)
    check("...and three of them come to the same as one 8% trade",
          k * (1.0 + 2.5 + 4.5), k * 8.0)
    check("...so a full max loss returns exactly the sunk cost",
          k * p.mll_points, 600.0)

    # Phase 2: sunk carries the PASS premium, 600 + 60x8 = 1080 -> K 108.
    hedge_settled(conn, acct, -480.0)
    r = factory.advance(conn, {"outcome": "passed"}, actor="check")
    assert r["ok"], r
    check("sunk at Phase 2", r["sunk_cost"], 1080.0)
    check("K at Phase 2", r["k_per_percent"], 108.0)

    # Funded: 1080 + 108x5 = 1620 -> K 162.
    hedge_settled(conn, acct, -540.0)
    r = factory.advance(conn, {"outcome": "passed"}, actor="check")
    assert r["ok"], r
    check("sunk at Funded", r["sunk_cost"], 1620.0)
    check("K at Funded", r["k_per_percent"], 162.0)


def test_failing_costs_nothing():
    print("\n2. a FAIL returns the sunk cost exactly -> net $0")
    for stage_passes, label, sunk in ((0, "Phase 1", 600.0),
                                      (1, "Phase 2", 1080.0),
                                      (2, "Funded", 1620.0)):
        conn = fresh()
        acct = open_one(conn)
        for _ in range(stage_passes):
            led = hedger.read_ledger(conn, acct)
            firm = conn.execute("SELECT * FROM firm").fetchone()
            p = hedger.stage_params(conn, firm, led["stage"])
            hedge_settled(conn, acct,
                          -led["k_per_percent"] * p.target_points)
            assert factory.advance(conn, {"outcome": "passed"},
                                   actor="check")["ok"]
        led = hedger.read_ledger(conn, acct)
        check(f"{label}: sunk", led["sunk_cost"], sunk)
        # The hedge gains K x MLL% on a full max-loss breach.
        gain = led["k_per_percent"] * 10.0
        check(f"{label}: FAIL gain == sunk", gain, sunk)
        hedge_settled(conn, acct, gain)
        r = factory.advance(conn, {"outcome": "blown"}, actor="check")
        assert r["ok"], r
        check(f"{label}: lineage net", r["net_result"], 0.0)


def test_an_unrecovered_shortfall_walks_into_the_next_lineage():
    print("\n2b. what a frozen K did not return is carried, not dropped (I9)")
    conn = fresh()
    first = open_one(conn)
    led = hedger.read_ledger(conn, first)
    sunk = float(led["sunk_cost"])

    # **A FROZEN K DOES NOT RETURN THE WHOLE SUNK.** K is struck on the sunk
    # at the start of the stage and I5 forbids re-deriving it mid-stage, so a
    # challenge that climbed before it died bled the hedge on the way up and
    # the blow-up returns only the figure K was struck on. Live, account 1
    # came back 37.82 short of 600. Reproduced by settling the fail at less
    # than the sunk rather than at it, which is what friction does.
    short = 37.82
    hedge_settled(conn, first, sunk - short)
    r = factory.advance(conn, {"outcome": "blown"}, actor="check")
    assert r["ok"], r
    check("the blow-up is short", r["net_result"], -short)
    check("and it says so", r["unrecovered"], short)

    # Derived, so nothing had to remember to write it down.
    carry = hedger.outstanding_carry(conn)
    check("outstanding carry", carry["amount"], short)
    assert [s["account_id"] for s in carry["sources"]] == [first], carry

    # **THE WHOLE POINT: a purchase that names nothing now carries it.** This
    # is the line that was wrong live -- account 2 opened at `carried_in: 0.0`
    # ninety-four seconds after account 1 died owing 37.82.
    second = open_one(conn)
    led2 = hedger.read_ledger(conn, second)
    check("successor carried_in", led2["carried_in"], short)
    check("successor sunk", led2["sunk_cost"], 600.0 + short)

    # K is struck on the larger stake, which is the money part: under-sized
    # cover is safe for I3 and still leaves the chain short at the payout.
    allow = float(led2["friction_allowance"])
    k_fresh = 600.0 / (10.0 - allow)
    k_true = (600.0 + short) / (10.0 - allow)
    assert float(led2["k_per_percent"]) > k_fresh, led2["k_per_percent"]
    check("K on the true stake", led2["k_per_percent"], k_true, tol=0.01)

    # **AND I3 STILL HOLDS, WHICH IS THE ONE THING THAT COULD MAKE THIS
    # CHANGE DANGEROUS.** "Hedge gain at exactly MLL% equals sunk -- NEVER
    # more", because over-cover means failing the challenge pays better than
    # passing it, and `hedger.py` names that the one direction this system
    # must not drift in. The carry raises the gain, so the question is whether
    # it raises it past the stake: it does not, because it raised the stake by
    # the same amount. Gain and sunk move together or this check fails.
    gain = float(led2["k_per_percent"]) * 10.0
    check("a max loss returns the TRUE stake", gain, 600.0 + short, tol=0.01)
    assert gain <= float(led2["sunk_cost"]) + 0.01, (
        "the carry over-covered: failing would pay more than was sunk")

    # And the chain is square, so the figure is not offered twice.
    check("nothing left to carry",
          hedger.outstanding_carry(conn)["amount"], 0.0)


def test_a_shortfall_can_be_written_off_but_only_on_purpose():
    print("\n2c. an explicit zero writes the shortfall off; silence does not")
    conn = fresh()
    first = open_one(conn)
    sunk = float(hedger.read_ledger(conn, first)["sunk_cost"])
    hedge_settled(conn, first, sunk - 40.0)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    # **SILENCE AND ZERO MEAN OPPOSITE THINGS HERE**, which is the same rule
    # `keep_cash` and `reseat` were each fixed for -- asserted in both
    # directions, so the default cannot quietly become the destructive answer
    # again. Silence carrying the money is covered by the check above; this
    # one is the operator declining to chase it.
    r = factory.open_lineage(conn, {"firm_id": "wb", "carried_in": 0},
                             actor="check")
    assert r["ok"], r
    led = hedger.read_ledger(conn, int(r["account_id"]))
    check("explicit 0 is honoured", led["carried_in"], 0.0)
    check("so the stake is the fee alone", led["sunk_cost"], 600.0)

    # Written off, not forgotten: the chain still knows it is down 40, so the
    # figure is still offered to the NEXT purchase rather than vanishing. A
    # write-off is the operator declining to chase it on THIS lineage, not
    # the books agreeing it never happened.
    check("still outstanding", hedger.outstanding_carry(conn)["amount"], 40.0)


def test_a_refreeze_keeps_what_the_stage_has_already_measured():
    print("\n2d. correcting the stake does not erase the stage's own record")
    conn = fresh()
    acct = open_one(conn)

    # Three settled round turns on the OPEN stage, the way production
    # records them: the ledger accumulates `stage_hedge_pnl` gross and
    # `friction_accrued` separately.
    for pnl, cost in ((-120.0, 0.31), (-80.0, 0.33), (-44.76, 0.34)):
        hedge_settled(conn, acct, pnl, cost)
    led = hedger.read_ledger(conn, acct)
    check("the stage has measured its bleed", led["stage_hedge_pnl"], -244.76)
    check("...and what it cost to run", led["friction_accrued"], 0.98)
    check("...over three round turns", led["stage_trades"], 3)

    # **A CARRIED-IN CORRECTION IS BOOKKEEPING, NOT A STAGE BOUNDARY.** It
    # re-freezes K on a corrected stake, which I5 permits because the INPUT
    # was wrong and not because the hedge lost money. What it must not do is
    # throw away what the stage has already measured. It did: the upsert
    # zeroed all three, `recovered_banked` went to 0.00, and the Sunk & cover
    # card reported 125% covered -- F4's own signature -- on a lineage that
    # was correctly covered. Measured on account 2, 1 Dec 2026.
    r = factory.edit_lineage(conn, {"account_id": acct, "carried_in": 37.82},
                             actor="check")
    assert r["ok"], r
    led2 = hedger.read_ledger(conn, acct)
    check("the correction landed", led2["carried_in"], 37.82)
    check("...and K was re-struck on it", led2["sunk_cost"], 637.82)
    check("the bleed SURVIVES the correction",
          led2["stage_hedge_pnl"], -244.76)
    check("...so does its cost", led2["friction_accrued"], 0.98)
    check("...and so does the count", led2["stage_trades"], 3)

    # And a REAL boundary still clears them, or the next stage opens
    # carrying the last one's bill.
    hedger.start_stage(conn, acct, stage="funded")
    led3 = hedger.read_ledger(conn, acct)
    check("a real stage boundary still resets", led3["stage_hedge_pnl"], 0.0)
    check("...both counters", led3["friction_accrued"], 0.0)
    check("...and the trade count", led3["stage_trades"], 0)


def test_full_journey():
    print("\n3. a full journey settles at the workbook figure")
    conn = fresh()
    acct = open_one(conn)
    premiums = 0.0
    for _ in range(2):
        led = hedger.read_ledger(conn, acct)
        firm = conn.execute("SELECT * FROM firm").fetchone()
        p = hedger.stage_params(conn, firm, led["stage"])
        prem = led["k_per_percent"] * p.target_points
        premiums += prem
        hedge_settled(conn, acct, -prem)
        assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]

    led = hedger.read_ledger(conn, acct)
    funded_prem = led["k_per_percent"] * 5.0        # funded_lock_pct = 5
    premiums += funded_prem
    hedge_settled(conn, acct, -funded_prem)

    r = factory.graduate(conn, {}, actor="check")
    assert r["ok"], r
    # -600 fee - 480 - 540 - 810 premiums + 4000 payout
    check("payout net", r["net"], 4000.0)
    check("premiums paid", premiums, 1830.0)
    check("lineage net", r["net_result"], 4000.0 - 600.0 - 1830.0)
    check("awaiting ladder seating", r["awaiting_seating"], True)
    row = conn.execute("SELECT status, close_reason FROM prop_account "
                       "WHERE account_id=?", (acct,)).fetchone()
    # **FUNDED, NOT COMPLETED, AND STILL OPEN.** A graduated account is
    # handed to the LADDER -- that is the whole shape of the system -- so it
    # keeps its phase and waits for a seat. It used to be closed here, which
    # is what made `awaiting_seating` a state nothing could reach. See V39.
    check("account status", row["status"], "funded")
    check("...and the account is still OPEN, for the ladder to pick up",
          conn.execute("SELECT closed_at FROM prop_account WHERE account_id=?",
                       (acct,)).fetchone()["closed_at"], None)
    check("...while the FACTORY is finished with it",
          conn.execute("SELECT retired_at IS NOT NULL r FROM hedge_ledger "
                       "WHERE account_id=?", (acct,)).fetchone()["r"], 1)
    check("...so it is no longer the active lineage",
          factory.active_lineage(conn), None)
    check("...and the ladder can see it again",
          fleet.is_factory_account(conn, acct), False)
    check("close reason", row["close_reason"], "paid_out")


def test_sequential_only():
    print("\n4. one lineage at a time")
    conn = fresh()
    first = open_one(conn)
    r = factory.open_lineage(conn, {"firm_id": "wb"}, actor="check")
    check("second is refused", r["ok"], False)
    check("names the blocker", r.get("account_id"), first)

    hedge_settled(conn, first, 600.0)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]
    r = factory.open_lineage(conn, {"firm_id": "wb"}, actor="check")
    check("allowed once settled", r["ok"], True)


def test_k_is_frozen_inside_a_stage():
    print("\n5. K is FROZEN inside a stage  (the -$76,717 bug)")
    conn = fresh()
    acct = open_one(conn)
    before = hedger.read_ledger(conn, acct)["k_per_percent"]
    # Hammer the ledger with realised P&L, including big losses, which is exactly
    # what made K compound ~1.31x per cycle in the first build.
    for pnl in (-500.0, -1200.0, 300.0, -900.0):
        hedger.observe_trade(conn, acct, hedge_pnl=pnl, exec_cost=5.0)
    after = hedger.read_ledger(conn, acct)
    check("K unchanged", after["k_per_percent"], before)
    check("sunk unchanged", after["sunk_cost"], 600.0)
    check("P&L accumulated for reporting", after["stage_hedge_pnl"], -2300.0)
    check("trades counted", after["stage_trades"], 4)


def test_friction_is_absorbed():
    print("\n6. with costs on, K grosses up and a FAIL still returns sunk NET")
    conn = fresh(cost_aware_sizing=True, include_basis_in_lambda=False)
    acct = open_one(conn)
    led = hedger.read_ledger(conn, acct)
    k0 = led["k_per_percent"]                      # 600 / 10 = 60
    firm = conn.execute("SELECT * FROM firm").fetchone()
    p = hedger.stage_params(conn, firm, "eval1")

    # **ONE SAMPLE PER STAGE, AND NO TRADE COUNT ANYWHERE IN IT.** lambda is
    # now the stage's whole exec cost over what the stage promised to return,
    # `K x MLL` -- so teaching it 5% means spending 5% of 600, however many
    # trades that takes. Three here; it would read the same over nine.
    bill = 0.05 * k0 * p.mll_points                # 30.00
    for _ in range(3):
        hedge_settled(conn, acct, 200.0, cost=bill / 3.0)
    hedge_settled(conn, acct, 600.0)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    second = open_one(conn)
    led2 = hedger.read_ledger(conn, second)
    allowance = led2["friction_allowance"]
    check("friction allowance > 0", allowance > 0, True)

    fr = hedger.Friction.load(conn)
    check("lambda is the stage's bill over what it promised", fr.lam, 0.05,
          tol=0.001)
    # It used to be `T x lambda x risk%`, with T a learned trade count falling
    # back to the configured N and risk% being MLL/N. The product of those
    # last two IS the MLL -- that is what the divisor meant -- so the detour
    # computed a number it already had, through two quantities that no longer
    # exist.
    check("allowance = lambda x MLL", allowance, fr.lam * p.mll_points,
          tol=0.001)
    check("K grossed up", led2["k_per_percent"], 600.0 / (10.0 - allowance),
          tol=0.01)

    # The whole point of the cost-aware denominator: gross gain on a full max-loss
    # breach, LESS the friction it will pay getting there, still returns the sunk
    # cost exactly.
    k = led2["k_per_percent"]
    gross = k * 10.0
    friction = fr.lam * k * p.mll_points
    check("FAIL returns sunk NET of friction", gross - friction, 600.0, tol=0.01)


def test_payout_does_not_compound():
    print("\n7. a payout retires sunk cost instead of compounding it")
    conn = fresh()
    acct = open_one(conn)
    for _ in range(2):
        led = hedger.read_ledger(conn, acct)
        firm = conn.execute("SELECT * FROM firm").fetchone()
        p = hedger.stage_params(conn, firm, led["stage"])
        hedge_settled(conn, acct,
                      -led["k_per_percent"] * p.target_points)
        assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    check("sunk before payout", hedger.read_ledger(conn, acct)["sunk_cost"], 1620.0)
    hedger.credit_payout(conn, acct, 4000.0)
    # Floors at zero: payouts exceeded everything sunk, so there is nothing left
    # to recover and K must go to 0 -- the hedge stops trading by itself.
    check("sunk floors at zero", hedger.read_ledger(conn, acct)["sunk_cost"], 0.0)
    started = hedger.start_stage(conn, acct, "funded")
    check("K is zero, hedge off", started["k_per_percent"], 0.0)


def test_edit_corrects_the_price_and_resizes_the_hedge():
    print("\n8. editing the fee re-derives K, and only the price moves")
    conn = fresh()
    acct = open_one(conn)
    check("K from the list price", hedger.read_ledger(conn, acct)["k_per_percent"],
          60.0)                                   # 600 / 10%

    r = factory.edit_lineage(conn, {"fee": 450.0, "label": "promo price"},
                             actor="check")
    assert r["ok"], r
    led = hedger.read_ledger(conn, acct)
    check("sunk follows the corrected fee", led["sunk_cost"], 450.0)
    check("K re-derived, not left stale", led["k_per_percent"], 45.0)
    # The mandate version has to move or every agent keeps sizing off the old K
    # until the stage ends, which is the whole failure this guards against.
    check("mandate version bumped", led["mandate_version"] > 1, True)
    paid = conn.execute("SELECT COALESCE(SUM(ABS(amount)),0) p FROM cash_flow "
                        "WHERE account_id=? AND kind='eval_fee'", (acct,)).fetchone()["p"]
    check("the bankroll agrees with the card statement", paid, 450.0)

    # A pass books real friction into sunk. A later price correction must shift
    # sunk by the DELTA and leave that measurement alone.
    firm = conn.execute("SELECT * FROM firm").fetchone()
    p1 = hedger.stage_params(conn, firm, "eval1")
    hedge_settled(conn, acct, -led["k_per_percent"] * p1.target_points)
    assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    sunk_after_pass = hedger.read_ledger(conn, acct)["sunk_cost"]

    r = factory.edit_lineage(conn, {"fee": 550.0}, actor="check")
    assert r["ok"], r
    check("a later correction shifts sunk by the delta only",
          hedger.read_ledger(conn, acct)["sunk_cost"], sunk_after_pass + 100.0)

    check("an empty edit is refused",
          factory.edit_lineage(conn, {}, actor="check")["ok"], False)


def test_delete_is_not_a_blow_up():
    print("\n9. delete erases a lineage; blown records one")
    conn = fresh()
    acct = open_one(conn)
    hedge_settled(conn, acct, 120.0, cost=8.0)

    pv = factory.delete_lineage_preview(conn, acct)
    check("the preview counts the hedge rows", pv["hedge_pairs"], 1)
    tables = {row["table"] for row in pv["destroys"]}
    # These two were in the v20 schema and NOT in control.ACCOUNT_TABLES, so a
    # delete left them behind pointing at an account that no longer existed.
    check("the preview knows the ledger dies", "hedge_ledger" in tables, True)
    check("the preview knows the pairs die", "hedge_position" in tables, True)

    check("a wrong confirmation is refused",
          factory.delete_lineage(conn, {"account_id": acct, "confirm": "nope"},
                                 actor="check")["ok"], False)
    check("...and nothing was deleted",
          hedger.read_ledger(conn, acct) is not None, True)

    r = factory.delete_lineage(conn, {"account_id": acct, "confirm": str(acct)},
                               actor="check")
    assert r["ok"], r
    check("the account is gone",
          conn.execute("SELECT COUNT(*) c FROM prop_account WHERE account_id=?",
                       (acct,)).fetchone()["c"], 0)
    for table in ("hedge_ledger", "hedge_position", "cash_flow"):
        check(f"no orphans in {table}",
              conn.execute(f"SELECT COUNT(*) c FROM {table} WHERE account_id=?",
                           (acct,)).fetchone()["c"], 0)
    # And the slot is free again -- the sequential rule must not be left holding
    # a lineage that no longer exists.
    check("a new lineage can be opened", factory.open_lineage(
        conn, {"firm_id": "wb"}, actor="check")["ok"], True)


def test_delete_refuses_to_erase_money():
    print("\n10. a lineage that has been paid out is not deleted on a whim")
    conn = fresh()
    acct = open_one(conn)
    # The way production books it: `hedger.credit_payout` only retires sunk cost
    # in the ledger -- the MONEY is a cash_flow row, which is also what
    # `_lineage_net` reads, so that is what the guard has to look at.
    hedger.credit_payout(conn, acct, 1500.0)
    assert control.cash_add(conn, kind="payout", amount=1500.0, account_id=acct,
                            firm_id="wb", actor="check")["ok"]
    r = factory.delete_lineage(conn, {"account_id": acct, "confirm": str(acct)},
                               actor="check")
    check("refused while a payout stands", r["ok"], False)
    check("...and it says why", "payout" in (r.get("reason") or ""), True)
    forced = factory.delete_lineage(
        conn, {"account_id": acct, "confirm": str(acct), "force": True},
        actor="check")
    check("force is the deliberate way through", forced["ok"], True)


def test_the_mirror_needs_no_stop():
    print("\n11. lots_per_prop_lot: the mirror without a stop distance")
    conn = fresh()
    acct = open_one(conn)
    m = hedger.mandate(conn, acct)
    led = hedger.read_ledger(conn, acct)

    # K x 100 / starting_balance, and nothing else.
    check("factor is K x 100 / start", m["lots_per_prop_lot"],
          led["k_per_percent"] * 100.0 / 100_000.0, tol=1e-9)

    # The claim the whole model rests on -- a full max-loss returns the sunk
    # cost -- now for ANY mix of trade sizes rather than only uniform nominal
    # ones. Three unequal losers that together consume the firm's 10%.
    factor, contract, start = m["lots_per_prop_lot"], 100.0, 100_000.0
    trades = ((4.0, 12.5), (9.0, 2.7778), (2.0, 12.5))
    lost = sum(lots * contract * move for lots, move in trades)
    recovered = sum(lots * factor * contract * move for lots, move in trades)
    check("those three consume the full MLL", lost / start * 100.0, 10.0)
    check("and the hedge returns the sunk cost", recovered,
          float(led["sunk_cost"]))

    # WHAT THE OLD FORMULA COST, AND WHY THE PATH IS GONE. The agent had a
    # fallback that multiplied K by a NOMINAL risk per trade -- max-loss over
    # a trades-to-fail divisor, 10/3 here -- and divided by the stop. It
    # assumed every prop trade was sized to exactly that nominal figure, so a
    # trade risking a third of it got the same hedge as a full-sized one: a 3x
    # over-hedge, which makes a blow-up pay out MORE than was sunk and turns
    # failing the challenge into a profit.
    #
    # The trader sizes each trade on its own merits, so the nominal was never
    # a fact about anything. `prop_hedge.core.sizing.size_hedge` now REFUSES
    # without `lots_per_prop_lot` instead of guessing -- `hedgeparity` asserts
    # that directly. This keeps the arithmetic on the record: the literal
    # below is the divisor that used to be configured, not a number anything
    # still reads.
    nominal_risk_points = 10.0 / 3.0
    stop = 3.0
    nominal_lots = nominal_risk_points / 100.0 * start / (contract * stop)
    third_lots = nominal_lots / 3.0
    stop_based = float(led["k_per_percent"]) * nominal_risk_points / (stop * contract)
    check("stop-distance sizing ignored the real size",
          stop_based, third_lots * factor * 3.0, tol=0.01)
    check("lot-proportional does not", third_lots * factor,
          stop_based / 3.0, tol=0.01)


def test_each_phase_has_its_own_fail_line():
    # ---- EACH PHASE'S OWN FAIL LINE -------------------------------------
    # `eval_fail_pct` served both evaluation phases, because most firms
    # publish one drawdown for the whole evaluation. The ones that do not had
    # nowhere to say so, and K is sized against this number -- so a phase 2
    # held to the wrong line is a hedge that returns the wrong amount at the
    # moment the account dies.
    print("\n22c. each phase is sized against its own fail line")
    conn = fresh()
    conn.execute("UPDATE firm SET eval_fail_pct=9, eval2_fail_pct=7, "
                 "funded_fail_pct=10 WHERE firm_id='wb'")
    firm = conn.execute("SELECT * FROM firm WHERE firm_id='wb'").fetchone()
    got = {st: hedger.stage_params(conn, firm, st).mll_points
           for st in ("eval1", "eval2", "funded")}
    check("three phases, three lines", got,
          {"eval1": 9.0, "eval2": 7.0, "funded": 10.0})
    check("...and the fleet table reads the same ones",
          [fleet.fail_pct(firm, ph) for ph in ("eval1", "eval2", "funded")],
          [9.0, 7.0, 10.0])
    # K IS SIZED FROM IT, which is the whole reason the column exists.
    acct = open_one(conn)
    check("K on phase 1 is sunk / its own MLL",
          hedger.read_ledger(conn, acct)["k_per_percent"], 600.0 / 9.0)
    hedge_settled(conn, acct, -480.0)
    assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    led2 = hedger.read_ledger(conn, acct)
    check("...and on phase 2 it is sunk / the PHASE 2 line",
          led2["k_per_percent"], float(led2["sunk_cost"]) / 7.0)
    check("...so a phase 2 blow-up still returns exactly the sunk cost",
          led2["k_per_percent"] * 7.0, float(led2["sunk_cost"]))

    # A FIRM WRITTEN BEFORE THE COLUMN EXISTED behaves exactly as it did: one
    # evaluation drawdown, both phases held to it.
    conn.execute("UPDATE firm SET eval2_fail_pct=NULL WHERE firm_id='wb'")
    firm = conn.execute("SELECT * FROM firm WHERE firm_id='wb'").fetchone()
    check("no phase 2 line on file -> phase 1's stands",
          hedger.stage_params(conn, firm, "eval2").mll_points, 9.0)


def test_the_funnel_counts_what_the_list_shows():
    print("\n22h. how far every attempt got")
    conn = fresh()

    # Three attempts, three different endings: one blown in phase 1, one that
    # cleared phase 1 and blew phase 2, one that went all the way to a payout.
    first = open_one(conn)
    hedge_settled(conn, first, 600.0)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    second = open_one(conn)
    hedge_settled(conn, second, -480.0)
    assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    hedge_settled(conn, second, 1080.0)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    third = open_one(conn)
    hedge_settled(conn, third, -480.0)
    assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    hedge_settled(conn, third, -864.0)
    assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    r = factory.graduate(conn, {"net": 4000.0}, actor="check")
    assert r.get("ok"), r

    # ...and a fourth that is still on phase 1 and has not traded.
    fourth = open_one(conn)

    j = factory.journey(conn)
    f = j["funnel"]
    by = {row["stage"]: row for row in f["stages"]}

    check("every attempt bought is counted", f["bought"], 4)
    check("...and only the ones that TRADED are called traded", f["traded"], 3)
    check("...with the live one named as running", f["running"], 1)

    # THE FUNNEL NARROWS BY ITSELF. An attempt reaches phase 2 only by
    # clearing phase 1, so `reached` on one row is `cleared` on the one above.
    check("phase 1 was reached by all four", by["eval1"]["reached"], 4)
    check("...two cleared it", by["eval1"]["cleared"], 2)
    check("...one blew there", by["eval1"]["blown"], 1)
    check("...and one is still on it", by["eval1"]["running"], 1)
    check("phase 2 was reached by exactly the two that cleared phase 1",
          by["eval2"]["reached"], by["eval1"]["cleared"])
    check("...one cleared it, one blew there",
          [by["eval2"]["cleared"], by["eval2"]["blown"]], [1, 1])
    check("funded was reached by the one that cleared phase 2",
          by["funded"]["reached"], by["eval2"]["cleared"])
    check("...and it paid out", by["funded"]["cleared"], 1)

    # THE RATE IS OF SETTLED ATTEMPTS ONLY. The one still running has not
    # failed, and counting it as one would make the rate fall every time a
    # challenge is bought.
    check("phase 1 cleared 2 of the 3 that settled there",
          round(by["eval1"]["clear_rate"], 4), round(2 / 3, 4))
    check("...the running one is not counted against it",
          by["eval1"]["cleared"] + by["eval1"]["blown"], 3)

    # EVERY ATTEMPT ENDS EXACTLY ONCE, and the endings add back up to the
    # attempts. A summary that double-counts is worse than none.
    endings = {e["how"]: e for e in f["endings"]}
    check("each ending is named for where it happened",
          sorted(endings), ["blown in eval1", "blown in eval2", "paid out",
                            "running"])
    check("...and they account for every attempt",
          sum(e["n"] for e in f["endings"]), f["bought"])
    check("...each exactly once", [e["n"] for e in f["endings"]].count(1), 4)
    check("the net of the endings is the net of the journey",
          round(sum(e["net"] for e in f["endings"]), 2),
          round(j["totals"]["net"], 2))

    # AN ERASED ATTEMPT IS NOT A LOSS and must enter none of the rates.
    before = dict(by["eval1"])
    assert factory.delete_lineage(conn, {"account_id": fourth,
                                         "confirm": str(fourth)},
                                  actor="check")["ok"]
    f2 = factory.journey(conn)["funnel"]
    by2 = {row["stage"]: row for row in f2["stages"]}
    check("an erased attempt leaves the counts it was in",
          by2["eval1"]["reached"], before["reached"] - 1)
    check("...and is reported on its own", f2["erased"] >= 1, True)
    check("...without touching the clear rate, because it never settled",
          round(by2["eval1"]["clear_rate"], 4),
          round(before["clear_rate"], 4))


def test_erasing_a_lineage_keeps_the_money_it_made():
    print("\n22g. deleting a lineage must not delete money that is at a broker")
    conn = fresh(execute=True)
    # One heartbeat registers the float, and a funding row gives it a book to
    # compare against the broker. Nobody types a hedge account in.
    factory.heartbeat(conn, {"role": "hedge", "lineage_id": "1",
                             "session_alive": True, "execute": True,
                             "broker_login": 474741214, "currency": "USD",
                             "balance": 3000.0, "equity": 3000.0,
                             "margin_free": 3000.0}, node_id="hedge-pc-1")
    factory.hedge_movement(conn, {"hedge_account_id": 1, "kind": "funding",
                                  "amount": 3000.0}, actor="check")
    aid = open_one(conn)
    hedge_settled(conn, aid, 264.04, cost=2.45)
    hedge_settled(conn, aid, 194.78, cost=2.45)
    # ...and the broker's own balance moved by what those two pairs made, so
    # the books and the broker start the way a healthy float does.
    factory.heartbeat(conn, {"role": "hedge", "lineage_id": "1",
                             "session_alive": True, "execute": True,
                             "broker_login": 474741214, "currency": "USD",
                             "balance": 3000.0 + 264.04 + 194.78 - 4.90,
                             "equity": 3000.0 + 264.04 + 194.78 - 4.90,
                             "margin_free": 3000.0}, node_id="hedge-pc-1")

    before_book = factory.reconcile(conn, 1)
    before_bank = fleet.bankroll(conn)
    check("the float's books agree with the broker to start with",
          before_book["agrees"], True)

    pv_warn = factory.delete_lineage_preview(conn, aid).get("leaves_behind")
    r = factory.delete_lineage(conn, {"account_id": aid, "confirm": str(aid)},
                               actor="check")
    check("the lineage is erased", r.get("ok"), True)
    check("the account is gone", conn.execute(
        "SELECT COUNT(*) n FROM prop_account WHERE account_id=?",
        (aid,)).fetchone()["n"], 0)
    check("...with its ledger", conn.execute(
        "SELECT COUNT(*) n FROM hedge_ledger WHERE account_id=?",
        (aid,)).fetchone()["n"], 0)
    check("...and its stages", conn.execute(
        "SELECT COUNT(*) n FROM hedge_stage WHERE account_id=?",
        (aid,)).fetchone()["n"], 0)

    # **BUT THE PAIRS ARE REAL POSITIONS THAT REALLY TRADED.** They were in
    # `ACCOUNT_TABLES`, so the delete destroyed them -- and the money they
    # made does not leave the broker because a record did. On the live box
    # that was 453.92: the float's book fell to 3,000.00 against a broker
    # balance of 3,453.92, a drift and a critical, for money sitting exactly
    # where it had always been.
    after_book = factory.reconcile(conn, 1)
    after_bank = fleet.bankroll(conn)
    check("the pairs are detached, not destroyed", r["hedge_pairs_detached"], 2)
    # ...AND THE OPERATOR WAS TOLD SO BEFORE CLICKING. Deleting a record
    # cannot move a balance at a broker, and an operator who believes it can
    # will square the account by hand and not record it.
    check("...and the preview said what would be left at the broker",
          "AT THE BROKER" in (pv_warn or ""), True)
    # The figure itself, whatever it rounds to -- 264.04 + 194.78 less two
    # 2.45 commissions.
    check("...naming what those trades came to",
          f"{264.04 + 194.78 - 4.90:+,.2f}" in (pv_warn or ""), True)
    check("...so the float's book has not moved", after_book["book"],
          before_book["book"])
    check("...and still agrees with the broker", after_book["agrees"], True)
    check("...with no drift invented", after_book["drift"], 0.0)
    check("the money is still counted as being in the float",
          after_bank["in_hedge_accounts"], before_bank["in_hedge_accounts"])
    check("...and the strategy's result is unchanged",
          after_bank["net"], before_bank["net"])
    check("...as is the total", after_bank["total"], before_bank["total"])
    check("they still know which broker account holds them", conn.execute(
        "SELECT COUNT(*) n FROM hedge_position WHERE account_id IS NULL "
        "AND hedge_account_id=1").fetchone()["n"], 2)
    check("...and no longer point at a stage that is gone", conn.execute(
        "SELECT COUNT(*) n FROM hedge_position WHERE stage_id IS NOT NULL "
        "AND stage_id NOT IN (SELECT stage_id FROM hedge_stage)"
    ).fetchone()["n"], 0)
    # The fee is the settled case this follows: paying a prop firm is not
    # undone by deleting the record of the purchase.
    check("the fee survives as an expense", after_bank["fees_paid"],
          before_bank["fees_paid"])

    # A LIVE HEDGE IS NOT A RECORD, IT IS A POSITION. Nothing here can close
    # one, and erasing the lineage erases the prop leg it is paired with.
    second = open_one(conn)
    conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id,
                        hedge_ticket, hedge_account_id, state, opened_at)
                    VALUES (?,?,?,1,'open',?)""",
                 (8801, second, 9801, factory.now()))
    r = factory.delete_lineage(conn, {"account_id": second,
                                      "confirm": str(second)}, actor="check")
    check("a lineage with a LIVE hedge is refused", r.get("ok"), False)
    check("...naming the position that must be closed first",
          "9801" in str(r.get("why") or r.get("error") or r), True)
    check("...and nothing was erased", conn.execute(
        "SELECT COUNT(*) n FROM prop_account WHERE account_id=?",
        (second,)).fetchone()["n"], 1)


def test_a_refused_hedge_is_not_a_result():
    print("\n22f. a send the broker rejected did not make money")
    conn = fresh()
    aid = open_one(conn)
    before = fleet.bankroll(conn)

    # The live shape: a pair marked `refused` carrying a P&L figure. An order
    # the broker rejected cannot have produced one, and `bankroll` summed
    # every row in the table whatever state it was in -- so +5.28 from a
    # failed send was counted into `net` and into `total`, the page's answer
    # to "where is everything".
    conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id, state,
                        realised_pnl, exec_cost, opened_at, note)
                    VALUES (?,?,'refused',?,0,?,?)""",
                 (7777, aid, 5.28, factory.now(),
                  "send failed: AutoTrading disabled by client (retcode 10027)"))
    after = fleet.bankroll(conn)
    check("a refused send does not move the strategy's result",
          after["net"], before["net"])
    check("...nor the total", after["total"], before["total"])
    check("...nor what the floats hold",
          after["in_hedge_accounts"], before["in_hedge_accounts"])

    # ...while a SETTLED pair at an account nobody recorded still counts, and
    # is still reported on its own rather than added to a float it is not in.
    conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id, state,
                        realised_pnl, exec_cost, opened_at, closed_at)
                    VALUES (?,?,'closed',?,0,?,?)""",
                 (7778, aid, 9.00, factory.now(), factory.now()))
    third = fleet.bankroll(conn)
    check("a settled pair with no account still counts as earned",
          third["net"] - after["net"], 9.0)
    check("...reported on its own", third["hedge_pnl_unattributed"], 9.0)
    check("...and NOT added to the float it cannot be in",
          third["in_hedge_accounts"], after["in_hedge_accounts"])


def test_a_dragged_prop_order_moves_what_basis_is_measured_against():
    print("\n22i. a resting prop order that was dragged to a new price")
    conn = fresh()
    aid = open_one(conn)

    # A PENDING, MIRRORED AT ITS OWN PRICE. That is the whole reason a pending
    # is mirrored as a pending: both legs rest at the same number, so entry
    # basis is zero by construction rather than by luck.
    factory.ingest(conn, [{
        "key": "PROP_ORDER_PLACED:7101", "kind": "PROP_ORDER_PLACED",
        "prop_ticket": 7101, "lineage_id": str(aid), "symbol": "XAUUSD",
        "side": "buy", "order_type": "limit", "volume": 1.0,
        "price": 2600.0, "sl": 2596.0, "tp": 2610.0,
        "at": _ago(600)}], node_id="prop-1")
    factory.ingest(conn, [{
        "key": "HEDGE_PLACED:7101", "kind": "HEDGE_PLACED",
        "prop_ticket": 7101, "hedge_ticket": 9101, "lineage_id": str(aid),
        "symbol": "XAUUSDr", "side": "sell", "order_type": "limit",
        "volume": 0.07, "price": 2600.0, "sl": 2610.0, "tp": 2596.0,
        "at": _ago(600)}], node_id="hedge-1")
    row = lambda: conn.execute("SELECT * FROM hedge_position WHERE "
                               "prop_ticket=7101").fetchone()
    check("both legs rest at the same price", row()["prop_entry"], 2600.0)
    check("...so there is no entry basis", row()["basis_points"], 0.0)

    # **THE TRADER DRAGS IT.** The agent reports the new price with the
    # brackets, because for a resting order the price is the third mutable
    # field and the mirror has to follow it -- two legs resting at different
    # levels can be reached by the market one at a time, which is one leg.
    factory.ingest(conn, [{
        "key": "PROP_MODIFIED:7101:2590.0:2586.0:2600.0:1",
        "kind": "PROP_MODIFIED", "prop_ticket": 7101, "lineage_id": str(aid),
        "symbol": "XAUUSD", "order_type": "limit", "volume": 1.0,
        "price": 2590.0, "sl": 2586.0, "tp": 2600.0,
        "at": _ago(500)}], node_id="prop-1")
    check("the brackets moved", (row()["prop_sl"], row()["prop_tp"]),
          (2586.0, 2600.0))
    # This is the line that was missing. `prop_entry` stayed at the price the
    # order was FIRST seen at, and that is the number `_recompute_basis`
    # measures the hedge against -- so a pair that re-paired perfectly at the
    # new price read as a thousand points of basis, and a hedge that really
    # had drifted would have looked exactly the same.
    check("...and so did the price the two legs are paired at",
          row()["prop_entry"], 2590.0)

    factory.ingest(conn, [{
        "key": "HEDGE_PLACED:7101:moved", "kind": "HEDGE_PLACED",
        "prop_ticket": 7101, "hedge_ticket": 9101, "lineage_id": str(aid),
        "symbol": "XAUUSDr", "side": "sell", "order_type": "limit",
        "volume": 0.07, "price": 2590.0, "sl": 2600.0, "tp": 2586.0,
        "at": _ago(490)}], node_id="hedge-1")
    check("a mirror that followed reads as no basis at all",
          row()["basis_points"], 0.0)

    # ...while a POSITION's modification carries no price, and must not be
    # read as "the entry moved to nothing".
    factory.ingest(conn, [{
        "key": "PROP_MODIFIED:7101:None:2588.0:2600.0:2",
        "kind": "PROP_MODIFIED", "prop_ticket": 7101, "lineage_id": str(aid),
        "symbol": "XAUUSD", "sl": 2588.0, "tp": 2600.0,
        "at": _ago(400)}], node_id="prop-1")
    check("a trailing stop leaves the entry alone", row()["prop_entry"], 2590.0)
    check("...and still moves the stop", row()["prop_sl"], 2588.0)


def test_a_cancelled_prop_order_does_not_stay_a_live_pair():
    print("\n22j. a prop order that was cancelled before it ever filled")
    conn = fresh()
    aid = open_one(conn)

    # The hedge agent is faster than the prop agent's next poll, so HEDGE_PLACED
    # normally lands FIRST and creates the row. That ordering is what used to
    # lose the entry mode, so it is the ordering the test uses.
    factory.ingest(conn, [{
        "key": "HEDGE_PLACED:7201", "kind": "HEDGE_PLACED",
        "prop_ticket": 7201, "hedge_ticket": 9201, "lineage_id": str(aid),
        "symbol": "XAUUSDr", "side": "sell", "order_type": "limit",
        "volume": 0.07, "at": _ago(600)}], node_id="hedge-1")
    factory.ingest(conn, [{
        "key": "PROP_ORDER_PLACED:7201", "kind": "PROP_ORDER_PLACED",
        "prop_ticket": 7201, "lineage_id": str(aid), "symbol": "XAUUSD",
        "side": "buy", "order_type": "limit", "volume": 1.0,
        "price": 2600.0, "at": _ago(599)}], node_id="prop-1")

    row = lambda: conn.execute("SELECT * FROM hedge_position WHERE "
                               "prop_ticket=7201").fetchone()
    # A resting mirror is not an open position. The board said "open" for the
    # whole time both legs were waiting, and the only hint that nothing had
    # traded was an empty hedge_entry.
    check("two resting orders are a PENDING pair", row()["state"], "pending")
    # ...and the pair remembers which it is. The UPDATE arm dropped order_type,
    # so every pair on the board had an empty entry mode -- including this one.
    check("...and it remembers it was an order", row()["order_type"], "limit")

    # **THE TRADER CANCELS IT.** Nothing on this side handled the event: it was
    # received, stored, and fell through every branch untouched.
    factory.ingest(conn, [{
        "key": "PROP_ORDER_CANCELLED:7201", "kind": "PROP_ORDER_CANCELLED",
        "prop_ticket": 7201, "lineage_id": str(aid), "symbol": "XAUUSD",
        "reason": "pending gone from the book",
        "at": _ago(500)}], node_id="prop-1")
    check("the pair is closed", row()["state"], "closed")
    check("...and carries the time it closed", row()["closed_at"] is not None,
          True)
    # The practical consequence of the bug, not just the cosmetic one: a row in
    # a live state holds its lots against the mandate's capacity and reads as
    # COVERED to the naked check, for a trade that never happened.
    live = conn.execute("SELECT COUNT(*) c FROM hedge_position WHERE "
                        "state IN ('pending','open','closing')").fetchone()
    check("...so nothing of it is still live", live["c"], 0)

    # A LATE HEDGE_CLOSED STILL CARRIES THE MONEY. If the mirror had already
    # triggered, the agent closes it as a position and reports real P&L; that
    # branch has no state guard, so arriving second costs nothing.
    factory.ingest(conn, [{
        "key": "HEDGE_CLOSED:7201", "kind": "HEDGE_CLOSED",
        "prop_ticket": 7201, "hedge_ticket": 9201, "lineage_id": str(aid),
        "close_price": 2601.0, "profit": -12.5, "exec_cost": 2.0,
        "extra": {"pnl_source": "deal"},
        "at": _ago(499)}], node_id="hedge-1")
    check("a late close still books its P&L", row()["realised_pnl"], -12.5)

    # ...and the ordinary path still works: a pending pair that is REACHED
    # becomes an open one, which nothing on this side ever said either.
    factory.ingest(conn, [{
        "key": "HEDGE_PLACED:7202", "kind": "HEDGE_PLACED",
        "prop_ticket": 7202, "hedge_ticket": 9202, "lineage_id": str(aid),
        "symbol": "XAUUSDr", "side": "sell", "order_type": "limit",
        "volume": 0.07, "at": _ago(400)}], node_id="hedge-1")
    factory.ingest(conn, [{
        "key": "PROP_ORDER_PLACED:7202", "kind": "PROP_ORDER_PLACED",
        "prop_ticket": 7202, "lineage_id": str(aid), "symbol": "XAUUSD",
        "side": "buy", "order_type": "limit", "volume": 1.0,
        "price": 2600.0, "at": _ago(399)}], node_id="prop-1")
    two = lambda: conn.execute("SELECT * FROM hedge_position WHERE "
                               "prop_ticket=7202").fetchone()
    check("a resting pair starts pending", two()["state"], "pending")
    factory.ingest(conn, [{
        "key": "PROP_ORDER_FILLED:7202", "kind": "PROP_ORDER_FILLED",
        "prop_ticket": 7202, "lineage_id": str(aid), "symbol": "XAUUSD",
        "side": "buy", "order_type": "limit", "volume": 1.0,
        "price": 2600.0, "at": _ago(398)}], node_id="prop-1")
    check("...and the fill promotes it", two()["state"], "open")
    # A RETRIED HEDGE_PLACED MUST NOT DEMOTE IT. Delivery is at-least-once, and
    # the copy the agent re-sends still describes a mirror that was resting
    # when it was built.
    factory.ingest(conn, [{
        "key": "HEDGE_PLACED:7202:retry", "kind": "HEDGE_PLACED",
        "prop_ticket": 7202, "hedge_ticket": 9202, "lineage_id": str(aid),
        "symbol": "XAUUSDr", "side": "sell", "order_type": "limit",
        "volume": 0.07, "at": _ago(397)}], node_id="hedge-1")
    check("...and a retried placement does not undo that", two()["state"],
          "open")


def test_the_hedge_gate_says_whether_the_next_trade_will_be_hedged():
    print("\n23. the hedge gate: READY / BLOCKED, and why")
    conn = fresh()
    aid = open_one(conn)
    # A CLEAN BASELINE, so every failure below is the one being tested. Armed,
    # a calendar that has been looked at, and an agent whose K belongs to the
    # lineage that is actually live.
    conn.execute("UPDATE factory_policy SET execute=1, require_confirm=0")
    conn.execute("INSERT OR REPLACE INTO meta (key,value) VALUES "
                 "('news_last_refresh',?), ('news_last_refresh_status','ok')",
                 (_ago(60),))
    live_k = float(hedger.read_ledger(conn, aid)["k_per_percent"])

    def beat(**facts):
        """Both agents reporting, with the hedge one carrying whatever
        capacity facts this case is about."""
        for role, node in (("prop", "prop-1"), ("hedge", "hedge-1")):
            body = {"node_id": node, "role": role, "lineage_id": str(aid),
                    "session_alive": 1, "execute": 1, "at": _ago(1),
                    "trade_allowed": role == "hedge",
                    "balance": 1400.0, "equity": 1362.0, "margin_free": 1160.0,
                    "symbol_ok": True, "watch_symbol": "XAUUSD",
                    "symbol_map": {"XAUUSD": "XAUUSDr"},
                    "mandate_usable": True, "mandate_version": 1,
                    "mandate_lineage_id": str(aid), "mandate_ttl_s": 900,
                    "mandate_age_s": 5, "lots_per_prop_lot": 0.2,
                    "k_per_percent": live_k}
            if role == "hedge":
                body.update(facts)
            factory.heartbeat(conn, body, node_id=node)

    def gate():
        return factory.preflight(conn)["gate"]

    # **AFFORDABLE.** The broker prices one prop lot's cover at 203 and the
    # float has 1,160 free, half of which is usable: 2.8 prop lots of room.
    beat(leverage=2000, margin=203.0, margin_level=670.0, margin_priced=True,
         margin_per_prop_lot=203.0, prop_lots_affordable=2.85,
         effective_leverage=2000)
    g = gate()
    check("the gate is ready", g["state"], "ready")
    check("...and says so in words", g["words"], "HEDGING READY")
    check("...with a chip per group", len(g["groups"]) >= 6, True)
    caps = [x for x in g["groups"] if x["key"] == "capacity"][0]
    check("...and capacity is green", caps["state"], "ok")

    # **A NEWS WINDOW.** Exness caps new gold at 1:200, which on this float
    # means one prop lot's cover costs 2,028 against 1,160 free. The row that
    # used to pass unconditionally now blocks.
    beat(leverage=2000, margin=203.0, margin_level=670.0, margin_priced=True,
         margin_per_prop_lot=2028.0, prop_lots_affordable=0.29,
         effective_leverage=200)
    g = gate()
    check("a float that cannot cover one prop lot BLOCKS", g["state"], "blocked")
    check("...and the headline names it", "covers" in g["headline"], True)
    caps = [x for x in g["groups"] if x["key"] == "capacity"][0]
    check("...on the capacity chip", caps["state"], "bad")
    # The restriction is reported separately, because "the broker is pricing
    # at 1:200" is the CAUSE and "you cannot afford it" is the effect.
    lev = [x for x in g["groups"] if x["key"] == "leverage"][0]
    check("...with the restriction named as the cause", lev["state"], "warn")
    # THE CHIP SHOWS THE LEVERAGE IN FORCE, not the account tier. The tier
    # reports 1:2000 straight through a news window -- Exness restricts gold by
    # raising the margin on the symbol, not by touching the account -- so the
    # number worth a glance is the one recovered from what the broker just
    # quoted.
    check("...and the chip reads the leverage in force",
          "1:200" in lev["detail"], True)

    # A BROKER THAT COULD NOT PRICE IT IS NOT A BROKER SAYING YES.
    beat(leverage=2000, margin_level=670.0, margin_priced=False)
    caps = [x for x in gate()["groups"] if x["key"] == "capacity"][0]
    check("an unpriceable margin is a warning, not a pass", caps["state"], "warn")

    # THE ACCOUNT'S OWN TIER, which a news window does NOT move -- Exness
    # restricts by raising margin and leaves this reporting 2000 throughout.
    # It is here to catch a broker-side change to the account itself.
    beat(leverage=500, margin_level=670.0, margin_priced=True,
         margin_per_prop_lot=203.0, prop_lots_affordable=2.85)
    lev = [x for x in gate()["groups"] if x["key"] == "leverage"][0]
    check("a tier below 1:2000 is flagged", lev["state"], "warn")

    # MARGIN LEVEL: the number the broker liquidates on. A liquidation closes
    # EVERY hedge at once and leaves every prop trade naked together.
    beat(leverage=2000, margin=900.0, margin_level=140.0, margin_priced=True,
         margin_per_prop_lot=203.0, prop_lots_affordable=2.85)
    g = gate()
    check("a float near stop-out BLOCKS", g["state"], "blocked")

    # SHADOW IS ITS OWN COLOUR. Red teaches the operator to ignore red; green
    # beside "nothing reaches a broker" is how you come to believe you are
    # hedged when you are not.
    conn.execute("UPDATE factory_policy SET execute=0")
    beat(leverage=2000, margin=203.0, margin_level=670.0, margin_priced=True,
         margin_per_prop_lot=203.0, prop_lots_affordable=2.85)
    g = gate()
    check("shadow mode is neither ready nor blocked", g["state"], "shadow")
    conn.execute("UPDATE factory_policy SET execute=1")

    # EVERY ROW REACHES A CHIP. A check added later must not be able to make
    # the light quieter than the rows it is summarising.
    pf = factory.preflight(conn)
    seen = sum(len(x["rows"]) for x in pf["gate"]["groups"])
    check("no preflight row is dropped on the way to the strip",
          seen, len(pf["rows"]))

    # **THE CARD IS READ AT A GLANCE OR IT IS NOT READ AT ALL.** Every row
    # carries a figure as well as a sentence, and the card draws the figure --
    # `1:2000`, `80 pts`, `K 201.99` -- keeping the sentence for the rows that
    # are failing, where it comes with the fix. A row whose `value` is its
    # whole sentence is a row that was added without one, because `check()`
    # falls back to `detail`; twenty of those are the column of paragraphs
    # this layout replaced, growing back one check at a time.
    longest = max(pf["rows"], key=lambda r: len(r["value"]))
    check("every row carries a figure, not its sentence",
          f"{longest['label']}: {len(longest['value'])} chars",
          f"{longest['label']}: {min(len(longest['value']), 34)} chars")
    check("...and none of them is blank",
          [r["label"] for r in pf["rows"] if not r["value"]], [])


def test_the_margin_comes_from_the_broker_not_from_arithmetic():
    """**ASK THE SERVER. TWO WRONG ANSWERS CAME FROM NOT ASKING IT.**

    The first derived an "effective leverage in force" by inverting
    `order_calc_margin`. That is a LOCAL formula -- the terminal reads the
    symbol spec and the account leverage and divides for itself -- and on this
    broker `margin_initial` is 0.0, so it reduces to notional /
    account_leverage. It returns the account tier for ever. Measured 28 Oct
    2026, one minute before an FOMC release: a flat 1:2000 at every size from
    0.01 to 5 lots. The row could only ever echo the row above it, and it
    printed "matches the account tier" inside the window it was written to
    catch.

    The second took Exness's published 1:200 news cap and priced the float at
    it. Also wrong, and more dangerous: the hedge for a 5-lot prop trade
    opened at 18:27:39 UTC that day -- inside the window, two and a half
    minutes before the FOMC statement -- and the server took 70.63 on 141,268
    notional. 1:2000. A dashboard asserting 1:200 against a terminal showing
    1:2000 in every field teaches an operator to stop believing the dashboard.

    Both were the same mistake: reasoning about the broker instead of asking
    it. The agent prices the next hedge with `order_check` now -- the same
    call the terminal makes to decide whether to grey out the Buy button --
    which returns the margin AND the broker's verdict on that exact order.
    This pins what the gate does with both.
    """
    print("\n23c. the margin is the broker's answer, not ours")
    conn = fresh()
    aid = open_one(conn)
    conn.execute("UPDATE factory_policy SET execute=1, require_confirm=0")
    conn.execute("INSERT OR REPLACE INTO meta (key,value) VALUES "
                 "('news_last_refresh',?), ('news_last_refresh_status','ok')",
                 (_ago(60),))
    live_k = float(hedger.read_ledger(conn, aid)["k_per_percent"])

    def beat(**facts):
        for role, node in (("prop", "prop-1"), ("hedge", "hedge-1")):
            body = {"node_id": node, "role": role, "lineage_id": str(aid),
                    "session_alive": 1, "execute": 1, "at": _ago(1),
                    "trade_allowed": role == "hedge",
                    "balance": 1400.0, "equity": 1362.0, "margin_free": 1160.0,
                    "symbol_ok": True, "watch_symbol": "XAUUSD",
                    "symbol_map": {"XAUUSD": "XAUUSDr"},
                    "mandate_usable": True, "mandate_version": 1,
                    "mandate_lineage_id": str(aid), "mandate_ttl_s": 900,
                    "mandate_age_s": 5, "lots_per_prop_lot": 0.2,
                    "k_per_percent": live_k}
            if role == "hedge":
                # The live shape of 28 Oct: the server's own check, accepted,
                # and 70.63 held against 141,268 of open hedge.
                body.update(leverage=2000, margin_level=670.0,
                            margin_priced=True, margin_per_prop_lot=203.0,
                            prop_lots_affordable=2.85, effective_leverage=2000,
                            margin_source="server", margin_accepted=True,
                            margin_retcode=0, margin_comment="Done",
                            margin=70.63, open_notional=141268.26)
                body.update(facts)
            factory.heartbeat(conn, body, node_id=node)

    def rows():
        return {r["key"]: r for r in factory.preflight(conn)["rows"]}

    beat()
    r = rows()
    # **TWO LEVERAGE ROWS, AND ONLY TWO.** The account's own tier and the
    # one the next hedge would be opened at. A third and a fourth were here
    # for an afternoon -- the margin already held, and the broker's verdict --
    # and four leverages on one card is a puzzle, not a status light.
    lev_rows = [k for k in ("restriction", "leverage", "charged",
                            "margin_check") if k in r]
    check("the leverage tile carries two rows, not four",
          lev_rows, ["restriction", "leverage"])
    check("the leverage in force is the broker's own figure",
          r["restriction"]["value"], "1:2000")
    check("...and the account's tier is the other",
          r["leverage"]["value"], "1:2000")
    check("...neither of them a warning",
          (r["restriction"]["state"], r["leverage"]["state"]), ("ok", "ok"))
    check("...and the sentence does not repeat the broker on every poll",
          "order check" in r["restriction"]["detail"], False)

    # ---- A REFUSAL -------------------------------------------------------
    # order_check priced it and the server still said no. order_calc_margin
    # could never have reported this: it has no verdict to give.
    beat(margin_accepted=False, margin_retcode=10019, margin_comment="No money")
    r = rows()
    check("a refused order BLOCKS the gate", r["margin_check"]["state"], "bad")
    check("...and the value names the reason",
          r["margin_check"]["value"], "REFUSED - No money")
    check("...with the retcode in the sentence",
          "10019" in r["margin_check"]["detail"], True)
    # IT APPEARS ONLY WHEN THE ANSWER IS NO. A row reading "would accept" on
    # every poll is a line of text that is never once worth reading.
    beat(margin_accepted=True)
    check("...and it is absent whenever the broker agrees",
          "margin_check" in rows(), False)

    # ---- A RESTRICTION THAT DID REACH THE SERVER -------------------------
    # 203 -> 2,030 is 1:2000 -> 1:200. This is the shape the first version was
    # written for and could not see; through `order_check` it simply arrives.
    beat(margin_per_prop_lot=2030.0, prop_lots_affordable=0.28,
         effective_leverage=200)
    r = rows()
    check("a real restriction arrives as a measurement",
          r["restriction"]["value"], "1:200")
    check("...named against the account's tier",
          "RESTRICTED from the account's 1:2000" in r["restriction"]["detail"],
          True)
    check("...and the float can no longer cover a prop lot",
          r["capacity"]["state"], "bad")

    # ---- THE CHECK COULD NOT BE MADE -------------------------------------
    # Falling back to the local formula is better than reporting nothing, but
    # it is NOT the same answer and must not be drawn as one: it is the exact
    # number that was wrong for a fortnight.
    beat(margin_source="local", margin_per_prop_lot=203.0,
         prop_lots_affordable=2.85, effective_leverage=2000,
         margin_accepted=None)
    r = rows()
    # **PROVENANCE IS NOT A WARNING.** Where the figure came from goes in
    # the sentence; an amber is for a figure that is BAD. Lighting the header
    # up because our own order check fell back warns about our plumbing in
    # the place reserved for the broker and the account.
    check("a locally-computed margin is not an amber",
          r["capacity"]["state"], "ok")
    check("...and says the figure is the terminal's, not the broker's",
          "terminal's own arithmetic" in r["restriction"]["detail"], True)

    # ---- THE DESK'S CLOCK ------------------------------------------------
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conn.execute("""INSERT INTO news_event (source, at_utc, title, instrument,
                        impact, restriction, event_type, ignored,
                        first_seen, last_seen)
                    VALUES ('test',?,?,?,?,0,'release',0,?,?)""",
                 (now.isoformat(), "FOMC Statement", FEED_INSTRUMENT, "high",
                  _ago(60), _ago(60)))
    r = rows()
    check("the news row is in the desk's zone",
          "Riyadh" in r["news"]["detail"], True)
    check("...and nothing says UTC at the operator",
          "UTC" in r["news"]["detail"] or "z" in r["news"]["value"], False)


def test_the_hedge_news_window_is_not_the_prop_firms():
    print("\n23b. one calendar, two questions")
    conn = fresh()
    pol = hedger.policy(conn)

    # A high-impact release that the prop firm does NOT restrict. There are 54
    # of these on the live calendar, and every one of them cuts Exness's gold
    # leverage to 1:200 while being invisible to the fleet guard.
    # Naive UTC: that is what `db.now()` writes and what news._parse
    # normalises everything else to.
    at = datetime(2026, 10, 28, 12, 30)
    conn.execute("""INSERT INTO news_event (source, at_utc, title, instrument,
                        impact, restriction, event_type, ignored,
                        first_seen, last_seen)
                    VALUES ('test',?,?,?,?,0,'release',0,?,?)""",
                 (at.isoformat(), "Non-Farm Payrolls", FEED_INSTRUMENT, "high",
                  _ago(60), _ago(60)))
    conn.execute("INSERT OR REPLACE INTO meta (key,value) VALUES "
                 "('news_last_refresh',?), ('news_last_refresh_status','ok')",
                 (_ago(60),))

    inside = news.hedge_window(conn, pol, at=at)
    check("the hedge window blocks on an unrestricted release",
          inside["blocked"], True)

    # The prop firm's own guard is untouched: restriction=0 means it is not on
    # FundedNext's list, and nothing here changes that reading.
    fleet_guard = news.guard(conn, pol, at=at)
    check("...while the prop firm's guard still ignores it",
          fleet_guard.blocks(), False)

    # The window is WIDER than Exness publishes, on purpose: five unnecessary
    # minutes cost nothing, one unguarded minute is an uncovered prop trade.
    before = news.hedge_window(conn, pol, at=at - timedelta(minutes=18))
    check("it opens 20 minutes ahead, not 15", before["blocked"], True)
    after = news.hedge_window(conn, pol, at=at + timedelta(minutes=8))
    check("...and holds 10 minutes past, not 5", after["blocked"], True)
    clear = news.hedge_window(conn, pol, at=at + timedelta(minutes=30))
    check("...then clears", clear["blocked"], False)

    # A CALENDAR WE CANNOT SEE IS NOT A CLEAR CALENDAR.
    conn.execute("UPDATE meta SET value='fail' "
                 "WHERE key='news_last_refresh_status'")
    check("a failing feed is reported as such",
          news.hedge_window(conn, pol, at=at)["stale"], True)


def test_one_mark_for_every_line_that_can_fail_an_account():
    print("\n22e. the fleet table and the lineage card measure the same line")
    conn = fresh()
    aid = open_one(conn)
    # A CLOSED LOSS AND AN OPEN WINNER. Balance 3.973% down, equity 2.216%
    # down -- the live shape of account 24 on 22 Oct 2026. The fleet table
    # measured the fail line on BALANCE and the lineage card on EQUITY, so
    # the same account was 5.03% and 6.78% from the same -9% line.
    conn.execute("UPDATE prop_account SET balance=?, equity=? WHERE account_id=?",
                 (96_027.5, 97_784.0, aid))
    acct = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                        (aid,)).fetchone()
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (acct["firm_id"],)).fetchone()
    h = fleet.headroom(acct, firm)
    L = factory.state(conn)["lineage"]
    check("the fleet table and the card agree on the room left",
          round(h["fail_pct"], 2), round(L["to_max_loss_pct"], 2))
    # ...and they agree on the CONSERVATIVE reading. Realised losses do not
    # come back because an open trade happens to be in profit.
    check("...measured on the worse of balance and equity",
          round(L["drawdown_pct"], 3), 3.973)
    check("the mark itself is the worse of the two",
          fleet.the_mark(96_027.5, 97_784.0), 96_027.5)
    check("...and the other way round", fleet.the_mark(97_784.0, 96_027.5),
          96_027.5)
    # A MISSING READING IS NOT A WIPEOUT. A half-built payload sends equity 0.
    check("a non-positive equity falls back to the balance",
          fleet.the_mark(96_027.5, 0.0), 96_027.5)
    # And the figure the whole design is checked against follows the mark.
    fr = hedger.Friction.load(conn)
    check("the leg still to come is computed from that same room",
          L["recovered_to_come"],
          L["k_per_percent"] * L["to_max_loss_pct"] * (1 - max(0.0, fr.shortfall)))
    # Nothing has settled on this lineage, so the banked leg is zero and the
    # total is the modelled leg alone -- which is precisely the state in which
    # the missing term was invisible. See suite 35c.
    check("...and with nothing settled, that is the whole of it",
          L["recovered_if_it_fails_now"], L["recovered_to_come"])
    check("nothing banked yet", L["recovered_banked"], 0.0)


def test_a_prop_position_with_nothing_behind_it_is_raised():
    print("\n22d. a prop position whose hedge went away")
    conn = fresh(execute=True)
    aid = open_one(conn)

    # A fill, mirrored. The pairing invariant holds.
    factory.ingest(conn, [{
        "key": "PROP_ORDER_FILLED:7001", "kind": "PROP_ORDER_FILLED",
        "prop_ticket": 7001, "lineage_id": str(aid), "symbol": "XAUUSD",
        "side": "buy", "volume": 1.0, "price": 2650.0,
        "at": _ago(600)}], node_id="prop-1")
    factory.ingest(conn, [{
        "key": "HEDGE_PLACED:7001", "kind": "HEDGE_PLACED",
        "prop_ticket": 7001, "hedge_ticket": 9001, "lineage_id": str(aid),
        "symbol": "XAUUSDr", "side": "sell", "volume": 0.07, "price": 2650.0,
        "at": _ago(600)}], node_id="hedge-1")

    snap = lambda tickets: factory.ingest(conn, [{
        "key": f"PROP_SNAPSHOT:{factory.now()}:{_seq()}",
        "kind": "PROP_SNAPSHOT", "lineage_id": str(aid),
        "balance": 100_000.0, "equity": 100_000.0,
        "open_tickets": list(tickets), "pending_tickets": [],
        "at": factory.now()}], node_id="prop-1")

    snap([7001])
    check("a mirrored prop position raises nothing",
          _naked(conn), [])

    # **THE INCIDENT.** The hedge agent was restarted, its guard read "no
    # snapshot yet" as "the prop side is dead", and it closed the live hedge.
    # The prop position stayed open. The agent cannot see this -- it closed
    # the pair, so the pair is out of its live set -- and the host saw it in
    # every snapshot for fifty-five minutes without asking the question.
    factory.ingest(conn, [{
        "key": "HEDGE_CLOSED:7001", "kind": "HEDGE_CLOSED",
        "prop_ticket": 7001, "hedge_ticket": 9001, "lineage_id": str(aid),
        "profit": 194.78, "exec_cost": 2.45,
        "reason": "dead-man: no prop heartbeat for 1800s",
        "at": _ago(300)}], node_id="hedge-1")

    # The grace is a minute, so the close is aged rather than slept through.
    _age(conn, 7001, closed_at=_ago(300))
    snap([7001])
    naked = _naked(conn)
    check("a prop position whose hedge was closed is raised", len(naked), 1)
    if naked:
        d = json.loads(naked[0]["detail"])
        check("...as a critical", naked[0]["severity"], "critical")
        check("...naming the ticket", d["prop_ticket"], 7001)
        check("...and the hedge that went away", d["hedge_ticket"], 9001)
        check("...and what state the pair is in", d["pair_state"], "closed")
        check("...and why it was closed, in the agent's own words",
              "dead-man" in (d["note"] or ""), True)
        check("...and how long it has been naked", d["uncovered_seconds"] > 60,
              True)

    # ...and it goes away by itself when the prop leg does. An alert that can
    # only ever be raised is one nobody believes the second time.
    snap([])
    check("it clears when the prop position closes", _naked(conn), [])

    # A FILL THE HOST NEVER HEARD OF is naked too, but only after the grace:
    # a snapshot beating its own fill through the queue is ordinary.
    snap([7002])
    check("a brand-new unknown ticket is not cried wolf over", _naked(conn), [])
    factory.ingest(conn, [{
        "key": "PROP_ORDER_FILLED:7002", "kind": "PROP_ORDER_FILLED",
        "prop_ticket": 7002, "lineage_id": str(aid), "symbol": "XAUUSD",
        "side": "buy", "volume": 1.0, "price": 2650.0,
        "at": _ago(600)}], node_id="prop-1")
    _age(conn, 7002, opened_at=_ago(300))
    snap([7002])
    naked = _naked(conn)
    check("...but one that has been open a while with no mirror is",
          len(naked), 1)
    if naked:
        d = json.loads(naked[0]["detail"])
        check("...with no hedge ticket behind it at all",
              d["hedge_ticket"], None)
        # `pending` ON THIS SIDE IS NOT A RESTING MIRROR. A fill opens the row
        # in `pending` before any hedge exists, so "the row says pending" was
        # read as covered -- and a prop trade the agent never acted on sat
        # there looking fine. The hedge TICKET is the only column that knows
        # whether a position exists at the broker.
        check("...even though the row reads 'pending'", d["pair_state"],
              "pending")


_SEQ = [0]


def _seq() -> int:
    _SEQ[0] += 1
    return _SEQ[0]


def _ago(seconds: float) -> str:
    return (datetime.utcnow() - timedelta(seconds=seconds)).isoformat()


def _age(conn, ticket: int, **cols) -> None:
    """Back-date a pair row. Time passing, without sleeping through it."""
    sets = ",".join(f"{k}=?" for k in cols)
    conn.execute(f"UPDATE hedge_position SET {sets} WHERE prop_ticket=?",
                 (*cols.values(), ticket))


def _naked(conn) -> list:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM alert WHERE kind='hedge_naked' AND cleared_at IS NULL "
        "ORDER BY dedupe_key")]


def _beat(conn, role, **facts):
    base = {"role": role, "lineage_id": "1", "session_alive": 1}
    base.update(facts)
    factory.heartbeat(conn, base, node_id=f"{role}-1")


def _row(r, key):
    for row in r["rows"]:
        if row["key"] == key:
            return row
    return None


def test_readiness_names_the_cause():
    print("\n12. readiness: every failure this week, caught before a trade")
    conn = fresh()
    open_one(conn)

    healthy = dict(
        broker_login=474724154, trade_allowed=True, equity=3000.0,
        currency="USD", execute=1, require_confirm=False, bus_mode="http",
        mandate_usable=True, mandate_age_s=5.0, k_per_percent=60.0,
        lots_per_prop_lot=0.06, symbol_map={"XAUUSD": "XAUUSDr"},
        symbols_unresolved=[])

    # -- nothing running at all -----------------------------------------
    r = factory.preflight(conn)
    check("a silent fleet is not ready", r["ready"], False)
    check("...and it says which agent", _row(r, "prop_agent")["detail"],
          "never reported")

    # -- healthy --------------------------------------------------------
    _beat(conn, "prop", broker_login=10013043347, trade_allowed=False,
          watch_symbol="XAUUSD", symbol_ok=True)
    _beat(conn, "hedge", **healthy)
    r = factory.preflight(conn)
    check("a healthy fleet is ready", r["ready"], True)
    check("...with no bad rows",
          [x["key"] for x in r["rows"] if x["state"] == "bad"], [])

    # -- the symbol map that read as a broker error ---------------------
    _beat(conn, "hedge", **{**healthy, "symbols_unresolved": ["XAUUSDr"]})
    r = factory.preflight(conn)
    row = _row(r, "symbol_map")
    check("an unresolved symbol is caught", row["state"], "bad")
    check("...and the fix names the setting", "symbol map" in row["fix"], True)

    # -- the settled lineage that read as "no usable mandate" -----------
    _beat(conn, "hedge", **{**healthy, "mandate_usable": False,
                            "mandate_why_not": "no active lineage"})
    r = factory.preflight(conn)
    check("a dead mandate is caught", _row(r, "mandate")["state"], "bad")
    check("...in the server's own words",
          _row(r, "mandate")["detail"], "no active lineage")

    # -- algo trading off ------------------------------------------------
    _beat(conn, "hedge", **{**healthy, "trade_allowed": False})
    r = factory.preflight(conn)
    check("a hedge terminal that cannot trade is caught",
          _row(r, "hedge_can_trade")["state"], "bad")

    # -- shadow mode is a WARNING, never a green tick --------------------
    _beat(conn, "hedge", **{**healthy, "execute": 0})
    r = factory.preflight(conn)
    check("shadow mode is flagged", _row(r, "mode")["state"], "warn")
    check("...but is not a failure", r["ready"], True)

    # -- a prop login that can trade is NOT flagged any more ------------
    #
    # The row was removed deliberately. `ReadOnly` raises on every write path
    # inside the prop agent's own process, whatever the credentials can do, so
    # a full-password login is not a route to a trade -- and a row that was
    # permanently amber for a condition that cannot cause one was spending
    # attention the rows that CAN need.
    _beat(conn, "prop", broker_login=1, trade_allowed=True,
          watch_symbol="XAUUSD", symbol_ok=True)
    _beat(conn, "hedge", **healthy)
    r = factory.preflight(conn)
    check("a tradeable prop login is no longer a finding",
          _row(r, "prop_readonly"), None)

    # -- a prop symbol the broker does not list -------------------------
    _beat(conn, "prop", broker_login=1, trade_allowed=False,
          watch_symbol="XAUUSDm", symbol_ok=False)
    r = factory.preflight(conn)
    check("a prop symbol that does not exist is caught",
          _row(r, "prop_symbol")["state"], "bad")


def test_an_agent_on_a_retired_lineage_is_caught():
    """2026-10-09. Mandate versions restart at 1 for each lineage; the agent
    compared them across lineages, so when 9 settled at v3 and 10 opened at v1
    it discarded the new mandate for ever and went on sizing from 9's K.

    A 5-lot prop sell was mirrored with 0.97 lots instead of 0.33 -- 2.9x
    over-hedged, which is the direction that makes a blow-up PROFITABLE and
    destroys the invariant the model rests on. Then the stale mandate expired
    and the prop account ran unhedged indefinitely. Neither state appeared on
    any screen: this panel read the lineage out of the agent's CONFIG, so it
    said "lineage 10" the whole time.
    """
    print("\n13. preflight: an agent sizing from a retired lineage")
    conn = fresh()
    open_one(conn)
    live = hedger.mandate(conn)
    k_live = float(live["k_per_percent"])
    held = str(live["lineage_id"])

    base = dict(broker_login=474724154, trade_allowed=True, equity=3000.0,
                currency="USD", execute=1, require_confirm=False,
                bus_mode="http", mandate_usable=True, mandate_age_s=5.0,
                symbol_map={"XAUUSD": "XAUUSDr"}, symbols_unresolved=[])
    _beat(conn, "prop", broker_login=1, trade_allowed=False,
          watch_symbol="XAUUSD", symbol_ok=True)

    # -- agreeing ---------------------------------------------------------
    _beat(conn, "hedge", **{**base, "mandate_lineage_id": held,
                            "k_per_percent": k_live,
                            "lots_per_prop_lot": k_live * 100.0 / 100000.0})
    r = factory.preflight(conn)
    check("agent and host on the same lineage is a pass",
          _row(r, "mandate lineage")["state"], "ok")

    # -- the real thing ---------------------------------------------------
    stale_k = k_live * 2.925
    _beat(conn, "hedge", **{**base, "mandate_lineage_id": "9",
                            "k_per_percent": stale_k,
                            "lots_per_prop_lot": stale_k * 100.0 / 100000.0})
    r = factory.preflight(conn)
    row = _row(r, "mandate lineage")
    check("a retired lineage's K is caught", row["state"], "bad")
    check("...and it is a hard fail, not a warning", r["ready"], False)
    check("...it names the lineage the agent is really on",
          "lineage 9" in row["detail"], True)
    check("...and says how wrong every hedge is",
          "2.9x the right size" in row["detail"], True)
    # THE AGENT HEALS ITSELF NOW, so the fix says what the operator should
    # actually conclude: it re-asks every refresh and drops a stale pin by
    # itself, so a mismatch that outlives one interval means it is not running.
    check("...and the fix says a lasting mismatch means it is not running",
          "restart it" in row["fix"], True)
    check("...while still naming the direction that breaks the model",
          "failing the challenge profitable" in row["fix"], True)

    # -- the mandate row stops lying about which lineage ------------------
    check("the mandate row reports the HELD lineage, not the configured one",
          "lineage 9" in _row(r, "mandate")["detail"], True)

    # -- under-hedged is caught too, and phrased the other way -------------
    _beat(conn, "hedge", **{**base, "mandate_lineage_id": "9",
                            "k_per_percent": k_live * 0.5,
                            "lots_per_prop_lot": 0.01})
    r = factory.preflight(conn)
    check("an under-sized stale K is caught as well",
          "0.50x the right size" in _row(r, "mandate lineage")["detail"], True)


def test_a_dead_agents_last_words_are_not_the_present_tense():
    """A heartbeat is a photograph, not a window.

    Every row below the agent rows is read out of a heartbeat. When the hedge
    agent stopped, this panel went on reporting its last words in the present
    tense -- "mandate: lineage 10 - K 66.67 - fresh 13s" off a heartbeat that
    was already seven minutes old. The mandate was not fresh. It was 13s old
    at the moment the picture was taken, and 417s old when the panel said so.

    Reporting a dead agent's state as current is the same failure the panel
    exists to prevent.
    """
    print("\n14. preflight: facts are aged by the heartbeat that carried them")
    conn = fresh()
    open_one(conn)
    live = hedger.mandate(conn)

    base = dict(broker_login=474724154, trade_allowed=True, equity=3000.0,
                currency="USD", execute=1, require_confirm=False,
                bus_mode="http", mandate_usable=True, mandate_age_s=13.0,
                mandate_ttl_s=900.0, mandate_lineage_id=str(live["lineage_id"]),
                k_per_percent=float(live["k_per_percent"]),
                lots_per_prop_lot=0.0667,
                symbol_map={"XAUUSD": "XAUUSDr"}, symbols_unresolved=[])
    _beat(conn, "prop", broker_login=1, trade_allowed=False,
          watch_symbol="XAUUSD", symbol_ok=True)
    _beat(conn, "hedge", **base)

    # -- alive: the reading stands as given -------------------------------
    r = factory.preflight(conn)
    row = _row(r, "mandate")
    check("a live agent's mandate is reported as it says", row["state"], "ok")
    check("...with no 'as of' caveat", "as of" in row["detail"], False)

    # -- dead: the same facts, backdated ----------------------------------
    conn.execute("UPDATE factory_heartbeat SET last_ping = ? WHERE role='hedge'",
                 ((datetime.fromisoformat(factory.now()) - timedelta(seconds=404))
                  .isoformat(),))
    r = factory.preflight(conn)
    row = _row(r, "mandate")
    check("a dead agent's mandate is aged by the heartbeat",
          "417s old" in row["detail"], True)
    check("...and it is no longer called fresh",
          "fresh" in row["detail"], False)
    check("...and it says the reading is a recording",
          "the hedge agent is not reporting" in row["detail"], True)
    check("...while the agent row still carries the real failure",
          _row(r, "hedge_agent")["state"], "bad")

    # -- dead long enough that the mandate has actually expired ------------
    conn.execute("UPDATE factory_heartbeat SET last_ping = ? WHERE role='hedge'",
                 ((datetime.fromisoformat(factory.now()) - timedelta(seconds=2000))
                  .isoformat(),))
    r = factory.preflight(conn)
    row = _row(r, "mandate")
    check("a mandate that expired while the agent was away is caught",
          row["state"], "bad")
    check("...and says so in TTL terms", "ttl 900s" in row["detail"], True)



def test_the_unhedged_counterfactual_is_minus_the_fee():
    print("\n15. effectiveness: not hedging a blown attempt costs the fee")
    conn = fresh()
    acct = open_one(conn)
    # A full max-loss breach: the hedge returns the sunk cost, so NET is $0.
    led = hedger.read_ledger(conn, acct)
    hedge_settled(conn, acct, led["k_per_percent"] * 10.0)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    eff = hedger.effectiveness(conn)
    # A settled attempt has to be COUNTED before anything else here can be
    # right. `account_close` writes status 'failed', so a filter looking for
    # 'blown' found nothing and this stayed 0 forever -- which also pinned
    # `state.readiness`, whose third condition is `settled >= 1`, permanently
    # false. Leaving shadow mode was gated on a number that could not move.
    check("a blown attempt counts as settled", eff["settled"], 1)
    check("...as a blow-up, not a pass", eff["blown"], 1)
    check("so readiness can be reached at all",
          factory.state(conn)["readiness"]["settled_lineages"], 1)
    # `cash_flow.kind` is 'eval_fee'. Read as 'fee' it matched nothing, so this
    # read 0.00 and the break-even pass rate was solved from the wrong term.
    check("unhedged, a blown attempt costs the fee",
          eff["mean_blown_unhedged"], -600.0)
    check("hedged, it costs nothing", eff["mean_blown_hedged"], 0.0)
    check("so the hedge is worth the fee it saved",
          eff["net_hedged"] - eff["net_unhedged"], 600.0)


def test_the_journey_survives_the_stage_that_made_it():
    print("\n16. the journey: a passed stage keeps its numbers")
    conn = fresh()
    acct = open_one(conn)

    # Phase 1 at K 60, which the hedge pays 8% x 60 = 480 to pass.
    hedge_settled(conn, acct, -480.0, cost=12.0)
    r = factory.advance(conn, {"outcome": "passed"}, actor="check")
    assert r["ok"], r

    j = factory.journey(conn)
    attempt = j["attempts"][0]
    check("the running attempt is in the journey", attempt["account_id"], acct)
    check("two stages recorded", len(attempt["stages"]), 2)

    one, two = attempt["stages"]
    # The ledger has zeroed all three of these by now -- that is the point.
    check("eval1 kept its K", one["k_per_percent"], 60.0)
    check("eval1 kept what the hedge paid", one["hedge_pnl"], -480.0)
    check("eval1 kept its trade count", one["pairs"], 1)
    check("eval1 kept its friction", one["exec_cost"], 12.0)
    check("eval1 is settled as passed", one["outcome"], "passed")
    check("eval1 booked its premium", one["booked_pass_cost"], 480.0)
    check("eval1 recorded the sunk cost it left behind", one["sunk_at_exit"],
          1080.0)
    check("eval2 opened at the new K", two["k_per_percent"], 108.0)
    check("eval2 starts from eval1's exit", two["sunk_at_entry"], 1080.0)
    check("eval2 is running", two["outcome"], "running")
    check("and its accumulators start clean", two["hedge_pnl"], 0.0)
    # Hedge lots per prop lot, the number the agent actually applies.
    check("eval2 records the lot ratio", two["lots_per_prop_lot"], 0.108, 1e-4)

    # And a graduation is not a fourth promotion.
    hedge_settled(conn, acct, -540.0)
    assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    assert factory.graduate(conn, {"net": 4000.0}, actor="check")["ok"]
    stages = factory.journey(conn)["attempts"][0]["stages"]
    check("three stages after graduating", len(stages), 3)
    check("the funded stage ended in a payout", stages[2]["outcome"], "paid_out")
    check("the attempt is retired as paid_out",
          factory.journey(conn)["attempts"][0]["outcome"], "paid_out")


def test_a_pair_is_filed_under_the_stage_it_was_taken_in():
    print("\n17. the journey: a pair cannot drift to the next stage")
    conn = fresh()
    acct = open_one(conn)
    ingest = lambda ev: factory.ingest(conn, [ev], node_id="prop-1")

    assert ingest({"key": "f1", "kind": "PROP_ORDER_FILLED", "prop_ticket": 1,
                   "lineage_id": str(acct), "symbol": "XAUUSD", "side": "buy",
                   "price": 4000.0, "sl": 3990.0})["ok"]
    first = conn.execute("SELECT stage, stage_id FROM hedge_position "
                         "WHERE prop_ticket=1").fetchone()
    check("the pair knows its stage", first["stage"], "eval1")

    hedge_settled(conn, acct, -480.0)
    assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]

    # The close for a PHASE 1 pair arriving after the promotion. The outbox
    # replays, so this is the normal case and not a contrived one.
    assert ingest({"key": "f2", "kind": "HEDGE_CLOSED", "prop_ticket": 1,
                   "lineage_id": str(acct), "profit": -20.0,
                   "close_price": 3999.0})["ok"]
    after = conn.execute("SELECT stage, stage_id FROM hedge_position "
                         "WHERE prop_ticket=1").fetchone()
    check("and keeps it after the stage ends", after["stage"], "eval1")
    check("...the same stage row", after["stage_id"], first["stage_id"])

    # A new pair belongs to the stage that is open NOW.
    assert ingest({"key": "f3", "kind": "PROP_ORDER_FILLED", "prop_ticket": 2,
                   "lineage_id": str(acct), "symbol": "XAUUSD", "side": "sell",
                   "price": 4100.0})["ok"]
    check("a pair opened after the advance is in eval2",
          conn.execute("SELECT stage FROM hedge_position WHERE prop_ticket=2")
              .fetchone()["stage"], "eval2")

    # A stale pin names a lineage that no longer exists. Losing the event would
    # be worse than filing it under the live attempt, so it is filed and said.
    assert ingest({"key": "f4", "kind": "HEDGE_REFUSED", "prop_ticket": 3,
                   "lineage_id": "999", "reason": "no mandate"})["ok"]
    check("an event claiming a dead lineage still lands",
          conn.execute("SELECT account_id FROM hedge_position "
                       "WHERE prop_ticket=3").fetchone()["account_id"], acct)
    check("and the refusal is counted against the open stage",
          factory.journey(conn)["attempts"][0]["stages"][1]["refusals"], 1)


def test_the_bankroll_is_the_hedge_account_and_nobody_types_it():
    print("\n18. the hedge account: discovered, not entered")
    conn = fresh()
    acct = open_one(conn)

    # The ladder's own money. It must NOT appear in the factory's bankroll: the
    # chart used to plot `cash_flow` and showed a 3,500 deposit this system
    # never spent, on an axis labelled "bankroll".
    control.cash_add(conn, kind="deposit", amount=3500.0, actor="check")

    def beat(balance, equity, login=474741214):
        factory.heartbeat(conn, {"role": "hedge", "lineage_id": str(acct),
                                 "session_alive": True, "execute": True,
                                 "broker_login": login, "currency": "USD",
                                 "balance": balance, "equity": equity,
                                 "margin_free": balance}, node_id="hedge-pc-1")

    # NOBODY TYPES AN ACCOUNT IN. One heartbeat is enough to register it.
    beat(3000.0, 3000.0)
    accounts = factory.hedge_accounts(conn)
    check("one heartbeat registers the account", len(accounts), 1)
    check("...as discovered and adopted", accounts[0]["status"], "active")
    check("...with the login it is actually on",
          accounts[0]["broker_login"], "474741214")
    check("...and the balance the agent read", accounts[0]["balance"], 3000.0)
    check("...while nothing claims it was funded",
          accounts[0]["funded"], 0.0)
    check("...so the opening figure is flagged as a guess",
          accounts[0]["funding_implied"], True)
    check("...and it is announced", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='hedge_account_new'"
    ).fetchone()["n"], 1)

    acc = factory.hedge_account(conn)
    check("the active account is the one reporting", acc["balance"], 3000.0)
    check("...and where it started", acc["started_at_balance"], 3000.0)

    # A heartbeat every five seconds, on an account that has not moved, must not
    # become 17,280 rows a day.
    for _ in range(20):
        beat(3000.0, 3000.0)
    n = conn.execute("SELECT COUNT(*) n FROM agent_equity").fetchone()["n"]
    check("a still account is not written 21 times", n, 1)
    check("...nor registered 21 times", len(factory.hedge_accounts(conn)), 1)

    beat(3000.0, 2985.5)              # an open hedge moves equity, not balance
    beat(2985.5, 2985.5)              # it closes
    h = factory.hedge(conn)
    curve = h["curve"]
    check("every move is a point", len(curve), 3)
    check("the curve is the hedge account", curve[-1]["equity"], 2985.5)
    check("the ladder deposit is NOT in it",
          max(q["equity"] for q in curve), 3000.0)
    # THE SPEC IS EVENTS, NOT READINGS. Three readings here, of which one
    # moved the balance -- so the chart is the opening and that one step. The
    # live account had 1,353 readings and 24 events, drawn against wall-clock
    # time with two overnight voids in it.
    drawn = h["curve_spec"]["data"]["values"]
    check("the spec draws the moments, not the readings", len(drawn), 2)
    check("...starting where the record starts", drawn[0]["kind"], "first")
    check("...and stepping on the one thing that happened",
          [d["kind"] for d in drawn[1:]], ["down"])
    check("...laid out one per step, so a quiet weekend is not a void",
          [d["i"] for d in drawn], [0, 1])
    check("the spec marks the capital standing in the account",
          {d["capital"] for d in drawn}, {3000.0})
    # IT IS A LINE, NOT A `rule` AT A SINGLE DATUM. A rule can only be drawn
    # at one level, which forced it to be `hedge_account.opening` -- every
    # funding row added together. On the live float that is 5,635.81, of
    # which 2,635.81 was a top-up replacing a loss, so the "what you put in"
    # line sat a third of the plot above a curve that had never been near it.
    #
    # A rule also inherits the top-level x FIELD unless `x` is explicitly
    # null, which turned one horizontal line into one VERTICAL line per row:
    # 1,353 dashed white verticals on the live account. A line encodes x
    # properly and cannot take that shape at all.
    layers = h["curve_spec"]["layer"]
    base = [L for L in layers
            if L.get("encoding", {}).get("y", {}).get("field") == "capital"]
    check("...off the row, not off a single datum", len(base), 1)
    check("...drawn as a stepped line, so it can move when money does",
          [base[0]["mark"]["type"], base[0]["mark"]["interpolate"]],
          ["line", "step-after"])
    check("...and the band is filled down to it",
          [L["encoding"]["y2"] for L in layers
           if L["mark"]["type"] == "area"], [{"field": "capital"}])
    # AND THE STYLED Y AXIS SURVIVES THE MERGE. Vega-Lite merges the y scale
    # across layers and keeps the FIRST axis definition it meets, so the
    # layer carrying the dark-panel styling has to be the first that
    # mentions y. With the capital line ahead of it the labels came back in
    # Vega's default black -- and `"axis": None` on that layer, to say "this
    # one has no axis of its own", suppressed the merged axis altogether and
    # the chart drew with no y labels at all.
    first_y = next(L for L in layers if "y" in L.get("encoding", {}))
    check("...and the axis styling belongs to the first layer that has a y",
          first_y["encoding"]["y"].get("axis", {}).get("labelColor"), "#8a93a3")
    check("...and the balance is stepped, never interpolated",
          {L["mark"].get("interpolate") for L in h["curve_spec"]["layer"]
           if L["mark"]["type"] in ("line", "area")}, {"step-after"})
    # DRAGGABLE. The param has to be on a unit spec: declared on the layer
    # root it is silently not applied and the chart renders static.
    line = [L for L in h["curve_spec"]["layer"]
            if L["mark"].get("type") == "line"
            and L["encoding"]["y"].get("field") == "balance"][0]
    check("the chart can be panned and zoomed",
          line["params"][0]["bind"], "scales")

    # The journey no longer carries any of it -- that was 80% of its payload.
    j = factory.journey(conn)
    # ...plus the funnel, which is DERIVED from `attempts` rather than
    # queried again, so the summary and the list cannot disagree.
    check("the journey is attempts, their shape, and the totals",
          sorted(j.keys()), ["attempts", "funnel", "totals"])

    # An agent that has stopped reporting must not have its last balance read as
    # the present tense.
    conn.execute("UPDATE factory_heartbeat SET last_ping=? WHERE role='hedge'",
                 ((datetime.utcnow() - timedelta(seconds=600)).isoformat(),))
    check("a dead agent's balance is marked stale",
          factory.hedge_account(conn)["stale"], True)

    # And the agents table carries the account, parsed on this side.
    role = [r for r in factory.state(conn)["roles"] if r["role"] == "hedge"][0]
    check("the roles table carries the login", role["broker_login"], 474741214)
    check("...and the equity", role["equity"], 2985.5)


def test_an_unmeasured_close_is_loud_and_the_ledger_is_checked_against_the_broker():
    print("\n19. lineage 13: a hedge nobody measured, and the check that finds it")
    conn = fresh()
    acct = open_one(conn)

    def beat(balance, equity=None):
        factory.heartbeat(conn, {"role": "hedge", "session_alive": True,
                                 "execute": True, "broker_login": 474741214,
                                 "balance": balance,
                                 "equity": balance if equity is None else equity,
                                 "margin_free": balance, "currency": "USD"},
                          node_id="hedge-pc-1")

    def pair(ticket, profit, cost, source, balance_after):
        factory.ingest(conn, [{"key": f"f{ticket}", "kind": "PROP_ORDER_FILLED",
                               "prop_ticket": ticket, "lineage_id": str(acct),
                               "symbol": "XAUUSD", "side": "buy",
                               "price": 4166.93, "sl": 4100.0}], node_id="prop")
        factory.ingest(conn, [{"key": f"h{ticket}", "kind": "HEDGE_PLACED",
                               "prop_ticket": ticket, "hedge_ticket": ticket + 1,
                               "lineage_id": str(acct), "symbol": "XAUUSD",
                               "side": "sell", "volume": 0.33,
                               "price": 4166.77}], node_id="hedge")
        ev = {"key": f"c{ticket}", "kind": "HEDGE_CLOSED", "prop_ticket": ticket,
              "hedge_ticket": ticket + 1, "lineage_id": str(acct),
              "profit": profit, "exec_cost": cost, "close_price": 4159.06,
              "reason": "prop position closed", "extra": {"pnl_source": source}}
        factory.ingest(conn, [ev], node_id="hedge")
        beat(balance_after)

    beat(3000.0)
    # SAY WHERE THE MONEY CAME FROM. Until this row exists the opening figure is
    # the first balance anyone happened to read, which is a guess -- and on the
    # real 474724154 that reading landed mid-trade and was 32.83 out.
    hid = factory.hedge_accounts(conn)[0]["hedge_account_id"]
    funded = factory.hedge_movement(
        conn, {"hedge_account_id": hid, "kind": "funding", "amount": 3000.0},
        actor="check")
    check("funding is recorded", funded["funded"], 3000.0)
    check("...and the books now agree with the broker", funded["drift"], 0.0)

    # The pair that worked: measured from the settled deal.
    pair(2553822379, 254.37, 2.31, "deal", 3000.0 - 2.31 + 254.37)
    r = factory.reconcile(conn)
    check("a measured pair reconciles", r["agrees"], True)
    check("...the book is funding plus what it earned", r["book"], 3252.06)
    check("...and the broker is the reference", r["broker_balance"], 3252.06)

    # The pair that did not: the read before the close found nothing, so the
    # agent reported 0.00 -- which used to be indistinguishable from breaking
    # even. The broker credited 378.14.
    before = len(conn.execute(
        "SELECT 1 FROM alert WHERE kind='hedge_unmeasured'").fetchall())
    pair(2561815318, 0.0, 2.31, "none", 3000.0 - 2.31 + 254.37 - 2.31 + 378.14)
    after = conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='hedge_unmeasured'").fetchone()["n"]
    check("an unmeasured close raises", after > before, True)
    check("...and the pair says so", "NOT MEASURED" in (conn.execute(
        "SELECT note FROM hedge_position WHERE prop_ticket=2561815318")
        .fetchone()["note"] or ""), True)

    r = factory.reconcile(conn)
    check("the broker moved", r["broker_balance"], 3627.89)
    check("the books did not follow", r["book"], 3249.75)
    check("so they do NOT agree", r["agrees"], False)
    check("and the drift is the missing pair", r["drift"], 378.14)
    check("a pair recorded at zero is counted", r["pairs_at_zero"], 1)
    check("and it raised the drift alert", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='hedge_ledger_drift'"
    ).fetchone()["n"] > 0, True)

    # A profit of exactly zero, honestly measured, is NOT a failure.
    pair(2561999999, 0.0, 0.0, "deal", 3627.89)
    check("a genuine break-even does not raise", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='hedge_unmeasured'"
    ).fetchone()["n"], after)

    # **AND NEITHER IS A GUESS, WHICH USED TO PASS IN SILENCE.** `position`
    # means the figure was read off `positions()` in the moments BEFORE the
    # close, so it is stale by whatever the market did in between. Only `deal`
    # is the broker's own number for the round turn.
    #
    # 27 Oct 2026: this float's books stood 7.00 above the broker and 28 of its
    # 82 closes carried no source at all. Seven dollars is nothing; seven
    # dollars nobody can attribute is a measurement system that cannot be
    # trusted at the scale where it matters -- and every figure the model is
    # calibrated on comes out of this ledger.
    was = conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='hedge_unmeasured'"
    ).fetchone()["n"]
    pair(2562000001, 42.0, 1.0, "position", 3669.89)
    now_n = conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='hedge_unmeasured'"
    ).fetchone()["n"]
    check("a P&L read before the close is flagged", now_n > was, True)
    # ...and it is still BOOKED. Flagging is not refusing: the broker's money
    # moved whatever we managed to measure, and dropping the figure would put
    # a zero in the ledger, which is the bug one row up.
    check("...but still booked", conn.execute(
        "SELECT realised_pnl FROM hedge_position WHERE prop_ticket=2562000001"
    ).fetchone()["realised_pnl"], 42.0)


def test_an_open_positions_commission_is_not_drift():
    print("19b. commission is charged at the OPEN and booked at the CLOSE")
    conn = fresh()
    aid = open_one(conn)

    def beat(balance, charged=None):
        f = {"node_id": "hedge-1", "role": "hedge", "lineage_id": str(aid),
             "session_alive": 1, "execute": 1, "at": _ago(1),
             "trade_allowed": True, "balance": balance, "equity": balance,
             "margin_free": balance, "broker_login": 999}
        if charged is not None:
            f["open_cost_charged"] = charged
        factory.heartbeat(conn, f, node_id="hedge-1")

    beat(3000.0)
    factory.hedge_movement(conn, {"hedge_account_id": 1, "kind": "funding",
                                  "amount": 3000.0, "note": "the float"},
                           actor="test")

    # **A HEDGE OPENS.** The broker takes its 7.00 immediately; the books will
    # not record a cost until the pair closes, so for the whole life of the
    # trade the balance sits below the ledger by exactly that.
    #
    # 27 Oct 2026: this produced a three-hour `hedge_ledger_drift` over money
    # that had never gone anywhere, and the "correction" booked for it would
    # have become an error of the same size the moment the pair closed. The
    # reconciliation had been doing it on every open position all along -- a
    # 0.33-lot hedge hides inside the tolerance and a 1.00-lot one does not.
    beat(2993.0)
    r = factory.reconcile(conn)
    check("an un-reported charge still reads as drift", r["agrees"], False)

    beat(2993.0, charged=7.0)
    r = factory.reconcile(conn)
    check("...but the agent saying so squares it", r["agrees"], True)
    check("...with the book adjusted, not the balance", r["book"], 2993.0)
    check("...and the adjustment is visible", r["open_cost_charged"], 7.0)

    # AND IT IS NOT DOUBLE-COUNTED once the pair settles: the cost moves from
    # `open_cost_charged` into the closed pair's `exec_cost`, and the two must
    # never both apply.
    conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id,
                        hedge_ticket, symbol, prop_side, hedge_side, lots,
                        realised_pnl, exec_cost, state, hedge_account_id,
                        opened_at, closed_at)
                    VALUES (9901,?,9902,'XAUUSDr','buy','sell',1.0,
                            100.0,7.0,'closed',1,?,?)""",
                 (aid, _ago(600), _ago(10)))
    beat(3093.0, charged=0.0)
    r = factory.reconcile(conn)
    check("a settled pair books its own cost once", r["book"], 3093.0)
    check("...and the books still agree", r["agrees"], True)


def test_one_bad_event_does_not_wedge_the_pipeline():
    print("\n20. a loose basis alerts, and a poisoned event is survivable")
    conn = fresh(basis_alert_points=30.0)
    acct = open_one(conn)

    # A fill whose two legs are 200 points apart. The alert this raises used to
    # carry severity 'warning', which `alert` has a CHECK against -- so it threw
    # IntegrityError out of the POST and every event behind it was refused.
    r = factory.ingest(conn, [
        {"key": "a1", "kind": "PROP_ORDER_FILLED", "prop_ticket": 7001,
         "lineage_id": str(acct), "symbol": "XAUUSD", "side": "buy",
         "price": 4000.0, "sl": 3990.0},
        {"key": "a2", "kind": "HEDGE_PLACED", "prop_ticket": 7001,
         "hedge_ticket": 7002, "lineage_id": str(acct), "symbol": "XAUUSD",
         "side": "sell", "volume": 0.33, "price": 3998.0,
         "basis_points": 200.0,
         "detect_latency_ms": 42.213, "fill_latency_ms": 30.283},
    ], node_id="prop")
    check("a loose pair is still applied", r["applied"], 2)
    check("...nothing failed", r.get("failed", 0), 0)
    # HOW LONG THE MIRROR TOOK, which the agent measured on every pair and
    # put on no event. The control host's two columns for it were NULL on all
    # 21 live pairs, so the Economics tab's four latency cards read 0 ms for a
    # fleet that had been trading for a week -- the one number that says
    # whether the hedge is keeping up, and nothing could see it.
    lat = conn.execute("SELECT detect_latency_ms d, fill_latency_ms f "
                       "FROM hedge_position WHERE prop_ticket=7001").fetchone()
    check("the latency the agent measured is stored", lat["d"], 42.213)
    check("...both halves of it", lat["f"], 30.283)
    check("...and it reaches the cards",
          factory.state(conn)["latency"]["p50_detect_ms"], 42.213)
    # A RETRIED POST MUST NOT BLANK IT. The agent drains its queue and
    # resends; the second copy carries the same numbers or nothing at all.
    factory.ingest(conn, [
        {"key": "a2b", "kind": "HEDGE_PLACED", "prop_ticket": 7001,
         "hedge_ticket": 7002, "lineage_id": str(acct), "symbol": "XAUUSD",
         "side": "sell", "volume": 0.33, "price": 3998.0}], node_id="prop")
    again = conn.execute("SELECT detect_latency_ms d FROM hedge_position "
                         "WHERE prop_ticket=7001").fetchone()
    check("...which a resend without it cannot erase", again["d"], 42.213)
    check("...and the basis alert was raised", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='hedge_basis'"
    ).fetchone()["n"], 1)

    # And if an event DOES throw, the batch must keep going and say so.
    broken = {"key": "a3", "kind": "HEDGE_CLOSED", "prop_ticket": 7001,
              "lineage_id": str(acct), "profit": "not-a-number"}
    good = {"key": "a4", "kind": "PROP_ORDER_FILLED", "prop_ticket": 7009,
            "lineage_id": str(acct), "symbol": "XAUUSD", "side": "buy",
            "price": 4000.0}
    r = factory.ingest(conn, [broken, good], node_id="prop")
    check("the bad event is counted, not raised", r["failed"], 1)
    check("...the good one behind it still landed", r["applied"], 1)
    check("...the pipeline reports ok", r["ok"], True)
    check("...and it is loud about it", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='factory_event_failed'"
    ).fetchone()["n"], 1)
    check("...with the payload kept for a replay", conn.execute(
        "SELECT COUNT(*) n FROM factory_event WHERE key='a3'"
    ).fetchone()["n"], 1)


def test_a_close_only_moves_the_books_of_the_lineage_that_owns_it():
    print("\n21. lineage 14: a hedge from a deleted attempt, closed today")
    conn = fresh()
    first = open_one(conn)

    def beat(login, balance):
        factory.heartbeat(conn, {"role": "hedge", "session_alive": True,
                                 "execute": True, "broker_login": login,
                                 "balance": balance, "equity": balance,
                                 "margin_free": balance, "currency": "USD"},
                          node_id="hedge-pc-1")

    def opened(ticket, lineage):
        factory.ingest(conn, [{"key": f"f{ticket}", "kind": "PROP_ORDER_FILLED",
                               "prop_ticket": ticket, "lineage_id": str(lineage),
                               "symbol": "XAUUSD", "side": "buy",
                               "price": 4088.08, "sl": 4000.0}], node_id="prop")
        factory.ingest(conn, [{"key": f"h{ticket}", "kind": "HEDGE_PLACED",
                               "prop_ticket": ticket, "hedge_ticket": ticket + 1,
                               "lineage_id": str(lineage), "symbol": "XAUUSD",
                               "side": "sell", "volume": 0.34,
                               "price": 4088.09}], node_id="hedge")

    def closed(ticket, lineage, profit, cost=2.38, key=None):
        factory.ingest(conn, [{"key": key or f"c{ticket}", "kind": "HEDGE_CLOSED",
                               "prop_ticket": ticket, "hedge_ticket": ticket + 1,
                               "lineage_id": str(lineage), "profit": profit,
                               "exec_cost": cost, "close_price": 4093.24,
                               "reason": "prop position closed",
                               "extra": {"pnl_source": "deal"}}], node_id="hedge")

    beat(474741214, 3000.0)
    opened(5001, first)                       # a pair on the FIRST attempt...
    factory.advance(conn, {"outcome": "blown"}, actor="check")   # it blows

    second = open_one(conn)
    beat(474724154, 3000.0)                   # a brand-new personal account
    opened(6001, second)
    closed(6001, second, 583.50)
    beat(474724154, 3000.0 + 583.50 - 2.38)

    base = conn.execute("SELECT hedge_pnl, exec_cost, pairs FROM hedge_stage "
                        "WHERE account_id=? AND outcome='running'",
                        (second,)).fetchone()
    check("the attempt's own pair is booked", base["hedge_pnl"], 583.50)

    # THE 14 OCT EVENT. A hedge abandoned on the first attempt is found by the
    # dead-man and closed TODAY, for real money, on an account the current
    # attempt has never traded. The agent says which attempt it belonged to.
    # The server used to file it under whatever was open: +244.20 landed on the
    # second attempt, which then read +827.70 against a true +583.50 and would
    # have settled +227.70 instead of -26.02.
    closed(5001, first, 244.20, cost=2.31, key="orphan")
    after = conn.execute("SELECT hedge_pnl, exec_cost, pairs FROM hedge_stage "
                         "WHERE account_id=? AND outcome='running'",
                         (second,)).fetchone()
    check("a foreign close does not move this attempt's P&L",
          after["hedge_pnl"], base["hedge_pnl"])
    check("...nor its costs", after["exec_cost"], base["exec_cost"])
    check("...nor its pair count", after["pairs"], base["pairs"])
    # **IT LANDS ON THE ATTEMPT THAT OWNED IT** (since 3 Dec, "a lineage
    # that ends brings its cover home"): blowing the first attempt asked for
    # 5001 to be closed, and the close names the first attempt, which owns
    # the pair -- so it is that attempt's money, not a foreign close. It is
    # booked to its settled stage and its result, and the "cover settling"
    # condition raised at the blow-up ends with it.
    check("...and it is not filed as foreign: it belongs to the first attempt",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       " WHERE kind='hedge_foreign_close'").fetchone()["n"], 0)
    check("...it lands on the first attempt's own settled stage",
          round(conn.execute(
              "SELECT hedge_pnl FROM hedge_stage WHERE account_id=? "
              " ORDER BY seq DESC, stage_id DESC LIMIT 1", (first,)
          ).fetchone()["hedge_pnl"], 2) >= 244.20 - 0.01, True)
    check("...and the first attempt's cover is no longer 'settling'",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE dedupe_key=? "
                       "   AND cleared_at IS NULL",
                       (f"lineage_cover_settling:{first}",)).fetchone()["n"], 0)
    check("...while the pair itself really is closed", conn.execute(
        "SELECT state FROM hedge_position WHERE prop_ticket=5001"
    ).fetchone()["state"], "closed")

    # An orphan with NO pair on record and a claim that names something else is
    # the same refusal; one whose claim MATCHES is the legitimate out-of-order
    # case -- a HEDGE_CLOSED can arrive before the HEDGE_PLACED that created
    # the pair, and one arrived nine minutes early.
    closed(7001, 999, 100.0, key="unknown-foreign")
    check("an orphan claiming another attempt is not booked", conn.execute(
        "SELECT hedge_pnl FROM hedge_stage WHERE account_id=? AND "
        "outcome='running'", (second,)).fetchone()["hedge_pnl"], 583.50)
    closed(7002, second, 100.0, key="out-of-order")
    check("...but an early close for THIS attempt is", conn.execute(
        "SELECT hedge_pnl FROM hedge_stage WHERE account_id=? AND "
        "outcome='running'", (second,)).fetchone()["hedge_pnl"], 683.50)


def test_reconciliation_compares_one_account_with_itself():
    print("\n22. the personal account changed between attempts")
    conn = fresh()
    first = open_one(conn)

    def beat(login, balance):
        factory.heartbeat(conn, {"role": "hedge", "session_alive": True,
                                 "execute": True, "broker_login": login,
                                 "balance": balance, "equity": balance,
                                 "margin_free": balance, "currency": "USD"},
                          node_id="hedge-pc-1")

    beat(474741214, 3000.0)
    old_id = factory.hedge_accounts(conn)[0]["hedge_account_id"]
    factory.hedge_movement(conn, {"hedge_account_id": old_id,
                                  "kind": "funding", "amount": 3000.0},
                           actor="check")
    beat(474741214, 3627.89)                  # the first attempt's result
    factory.advance(conn, {"outcome": "blown"}, actor="check")

    second = open_one(conn)
    # A DIFFERENT PERSONAL ACCOUNT. This is the moment nothing used to notice:
    # the chart's start line, the reconciliation baseline and the equity series
    # all silently moved, and the drift came out at -627.89 -- the PREVIOUS
    # attempt's profit, arriving as a warning about the attempt after it.
    beat(474724154, 3000.0)
    accounts = factory.hedge_accounts(conn)
    check("the new account is registered on its own", len(accounts), 2)
    check("...and announced", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE kind='hedge_account_new'"
    ).fetchone()["n"], 2)
    # NOT adopted automatically while another is active -- that is exactly the
    # switch that went unnoticed, so it is reported and left to the operator.
    fresh_acct = [a for a in accounts if a["broker_login"] == "474724154"][0]
    check("...but it does not take over by itself",
          fresh_acct["status"], "discovered")
    check("...and the old one is still the active record",
          [a for a in accounts if a["status"] == "active"][0]["broker_login"],
          "474741214")

    new_id = fresh_acct["hedge_account_id"]
    moved = factory.hedge_account_save(
        conn, {"hedge_account_id": fresh_acct["hedge_account_id"],
               "status": "active", "label": "Exness raw 3k"}, actor="check")
    check("the operator hands it the active flag", moved["ok"], True)
    check("...and only one account is active", conn.execute(
        "SELECT COUNT(*) n FROM hedge_account WHERE status='active'"
    ).fetchone()["n"], 1)

    factory.hedge_movement(conn, {"hedge_account_id": new_id,
                                  "kind": "funding", "amount": 3000.0},
                           actor="check")
    factory.ingest(conn, [{"key": "f1", "kind": "PROP_ORDER_FILLED",
                           "prop_ticket": 6001, "lineage_id": str(second),
                           "symbol": "XAUUSD", "side": "buy",
                           "price": 4088.08, "sl": 4000.0}], node_id="prop")
    factory.ingest(conn, [{"key": "h1", "kind": "HEDGE_PLACED",
                           "prop_ticket": 6001, "hedge_ticket": 6002,
                           "lineage_id": str(second), "symbol": "XAUUSD",
                           "side": "sell", "volume": 0.34,
                           "price": 4088.09}], node_id="hedge")
    check("the pair knows which account carried it", conn.execute(
        "SELECT hedge_account_id FROM hedge_position WHERE prop_ticket=6001"
    ).fetchone()["hedge_account_id"], new_id)
    factory.ingest(conn, [{"key": "c1", "kind": "HEDGE_CLOSED",
                           "prop_ticket": 6001, "hedge_ticket": 6002,
                           "lineage_id": str(second), "profit": 573.98,
                           "exec_cost": 0.0, "close_price": 4093.24,
                           "reason": "prop position closed",
                           "extra": {"pnl_source": "deal"}}], node_id="hedge")
    beat(474724154, 3573.98)

    r = factory.reconcile(conn)
    check("the baseline is this account's own funding", r["opening"], 3000.0)
    check("...named, so a change is visible", r["broker_login"], "474724154")
    check("...and it is a record, not a first sighting",
          r["funding_implied"], False)
    check("so the books and the broker agree", r["agrees"], True)
    check("...on the same number", r["book"], 3573.98)
    check("a clean trade raises no drift at all", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE dedupe_key=? "
        "AND cleared_at IS NULL", (f"hedge_ledger_drift:{new_id}",)
    ).fetchone()["n"], 0)
    # ...while the OTHER account's standing drift is untouched, because an
    # alert per account is the whole point: 3,627.89 sitting on an account
    # funded with 3,000 and credited with nothing is a real question.
    check("...and each account carries its own", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE dedupe_key=? "
        "AND cleared_at IS NULL", (f"hedge_ledger_drift:{old_id}",)
    ).fetchone()["n"], 1)

    # The chart: the cliff between two accounts is not a settled trade.
    h = factory.hedge(conn)
    check("the chart's start line is this account's",
          h["selected"]["opening"], 3000.0)
    check("...the series holds only this account",
          min(p["balance"] for p in h["curve"]), 3000.0)
    check("...so no phantom trade is drawn", sum(
        1 for p in factory._chart_points(h["curve"]) if p["trade"]), 1)
    check("...and the old account keeps its own history",
          factory.hedge(conn, old_id)["selected"]["closing_balance"]
          or factory.hedge(conn, old_id)["selected"]["balance"], 3627.89)

    # TAKING THE PROFIT. The account goes back to 3,000 and the bankroll gains
    # 573.98 -- and because it is recorded, the reconciliation does not accuse
    # the books of something the operator did on purpose.
    took = factory.hedge_movement(
        conn, {"hedge_account_id": new_id, "kind": "withdrawal",
               "amount": 573.98, "note": "profit taken"}, actor="check")
    check("the withdrawal is booked", took["amount"], 573.98)
    # ...and `funded` still says what was PUT IN. Netting the withdrawal out of
    # it would read as an account funded with 2,426.02, which nobody ever did,
    # and would move the chart's opening line every time profit was taken.
    check("...without rewriting what the account was funded with",
          took["funded"], 3000.0)
    beat(474724154, 3000.0)
    r = factory.reconcile(conn)
    check("a RECORDED withdrawal is not drift", r["agrees"], True)

    # ...AND IT IS NOT A TRADE ON THE CHART EITHER. Taking money out moves the
    # balance exactly as a settled hedge does, and the withdrawal is the
    # biggest step on the chart -- drawn as a trade it is the worst-looking
    # loss on it, and it is not a loss at all.
    h = factory.hedge(conn)
    drawn = factory._chart_points(h["curve"], movements=h["movements"])
    steps = [q for q in drawn if q["moved"]]
    check("the withdrawal is drawn as a transfer", sum(
        1 for q in steps if q["transfer"] and q["delta"] == -573.98), 1)
    check("...and not as a trade",
          [q["delta"] for q in steps if q["trade"]], [573.98])
    check("...with the money it was, named", next(
        q["note"] for q in steps if q["transfer"]), "withdrawal")
    # And every other step says only what the readings support. A settled
    # hedge and the commission on the next one are the same event to a broker
    # -- six pairs made eleven steps on the live account -- so the label does
    # not claim to tell them apart. The AMOUNT on each is exact.
    # AND THE CHART SAYS SO IN COLOUR, not merely in a marker beside the
    # drop. A withdrawal is the largest move this account ever makes -- 573.98
    # against trades of a few hundred -- so drawn like a trade it is the
    # worst-looking loss on the chart, and it is not a loss at all.
    spec = h["curve_spec"]
    ev = {e["kind"]: e for e in spec["data"]["values"]}
    check("the withdrawal is its own kind of event", "withdrawal" in ev, True)
    check("...in amber, not in the red a losing trade gets",
          ev["withdrawal"]["colour"], "#e0b341")
    check("...carrying the balance it stepped down FROM, so the step itself "
          "can be drawn in that colour",
          round(ev["withdrawal"]["before"] - ev["withdrawal"]["balance"], 2),
          573.98)
    check("...while a settled trade that gained is green",
          ev["up"]["colour"], "#5fd6a4")
    check("...and one that lost is red", factory._chart_events(
        [{"at": "2026-10-16T10:00:00", "balance": 100.0, "equity": 100.0},
         {"at": "2026-10-16T10:01:00", "balance": 90.0, "equity": 90.0}],
        None)[1]["colour"], "#e5556e")
    # EVERY COLOUR IS A LITERAL. Vega-Lite merges scales across layers, so two
    # layers each declaring their own two-value colour domain were unioned
    # into one four-value domain against a two-value range -- and every dot on
    # the chart came out the wrong colour.

    check("...with no colour SCALE anywhere for Vega to merge",
          {str(L["encoding"]["color"].get("scale")) for L in spec["layer"]
           if "color" in L.get("encoding", {})}, {"None"})

    # ---- THE REFERENCE LINE A TOP-UP MUST NOT MOVE ----------------------
    # The reference line was `hedge_account.opening`, which is every funding
    # row added together. On 21 Oct a 2,635.81 top-up put a float that had
    # been traded down to 364.19 back to 3,000 -- and the line jumped to
    # 5,635.81, a third of the plot above a curve that had never been within
    # 2,000 of it. The same figure drove the "Funded with" card and the
    # Withdraw form's prefill, which is the number that decides how much
    # money is actually moved.
    #
    # The line now answers one question -- how much of what is in here is
    # mine to lose -- and a transfer settles against the profit first.
    print("\n22b. the reference line a top-up must not move")
    run = factory._chart_events([
        {"at": "2026-10-12T19:00:00", "balance": 3000.0, "equity": 3000.0},
        # traded down, then topped back up to the float
        {"at": "2026-10-21T18:58:00", "balance": 364.19, "equity": 364.19},
        {"at": "2026-10-21T19:36:00", "balance": 3000.0, "equity": 3000.0},
        # a winner, then the profit swept to the bankroll
        {"at": "2026-10-22T12:37:00", "balance": 3575.33, "equity": 3575.33},
        {"at": "2026-10-22T12:40:00", "balance": 3000.0, "equity": 3000.0},
        # and money genuinely added on top of the float
        {"at": "2026-10-22T13:00:00", "balance": 4000.0, "equity": 4000.0},
    ], [{"kind": "hedge_funding", "amount": -3000.0, "at_ts": "2026-10-12T19:00:00"},
        {"kind": "hedge_funding", "amount": -2635.81, "at_ts": "2026-10-21T19:36:00"},
        {"kind": "hedge_withdrawal", "amount": 575.33, "at_ts": "2026-10-22T12:40:00"},
        {"kind": "hedge_funding", "amount": -1000.0, "at_ts": "2026-10-22T13:00:00"}])
    by = {e["at"][:16]: e for e in run}
    check("a losing run does not move it",
          by["2026-10-21T18:58"]["capital"], 3000.0)
    check("...and nor does the top-up that undoes the loss",
          by["2026-10-21T19:36"]["capital"], 3000.0)
    check("a winning trade does not move it either",
          by["2026-10-22T12:37"]["capital"], 3000.0)
    check("...and sweeping that profit out leaves it where it was",
          by["2026-10-22T12:40"]["capital"], 3000.0)
    # The one transfer that MUST move it: money added above the float is
    # capital, and the band has to be measured from the higher line.
    check("money added on top of the float does raise it",
          by["2026-10-22T13:00"]["capital"], 4000.0)
    # And a withdrawal that digs into the capital takes it down with it --
    # otherwise an account emptied to the bankroll would still be drawn as
    # though 3,000 were committed to it.
    dug = factory._chart_events([
        {"at": "2026-10-12T19:00:00", "balance": 3000.0, "equity": 3000.0},
        {"at": "2026-10-13T10:00:00", "balance": 1800.0, "equity": 1800.0},
    ], [{"kind": "hedge_funding", "amount": -3000.0, "at_ts": "2026-10-12T19:00:00"},
        {"kind": "hedge_withdrawal", "amount": 1200.0, "at_ts": "2026-10-13T10:00:00"}])
    check("a withdrawal that digs into the capital takes it down",
          dug[-1]["capital"], 1800.0)

    # THE CHART AND THE MONEY TABLE ARE ABOUT THE SAME MONEY. They are
    # different records of it -- the chart from what the agent reported, the
    # table from `cash_flow` -- and the chart used to take only the newest
    # 4,000 readings. The live account had 8,026, so the oldest 4,026 went,
    # and with them the funding and two withdrawals: the table listed five
    # and the chart drew three.
    recorded = [m for m in h["movements"]
                if m["kind"] in ("hedge_funding", "hedge_withdrawal")]
    on_chart = [e for e in spec["data"]["values"]
                if e["kind"] in ("funding", "withdrawal")]
    check("every recorded movement is on the chart",
          len(on_chart), len(recorded))
    check("...and the page is told when one is not",
          h["curve_unplaced"], [])
    # The FUNDING has no step to be drawn as -- nothing preceded it -- so it
    # is the first point, and calling that "first reading" lost the one
    # movement a person most expects to find.
    check("the opening deposit is the first point, named",
          spec["data"]["values"][0]["kind"], "funding")

    check("...and the rest claim no more than a balance change",
          sorted({q["note"] for q in steps if not q["transfer"]}),
          ["balance change"])
    check("...and the book followed it down", r["book"], 3000.0)
    check("...while what it earned is still on the record",
          r["hedge_pnl"], 573.98)

    # An UNRECORDED one still is. The check must not be weakened into always
    # agreeing -- that is the whole point of having it.
    beat(474724154, 2500.0)
    r = factory.reconcile(conn)
    check("an unrecorded movement still raises", r["agrees"], False)
    check("...by what actually went missing", r["drift"], -500.0)
    check("...loudly", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE dedupe_key=? "
        "AND cleared_at IS NULL", (f"hedge_ledger_drift:{new_id}",)
    ).fetchone()["n"], 1)
    # ...and the clear is also a message.
    beat(474724154, 3000.0)
    check("...and it clears itself when they agree again", conn.execute(
        "SELECT COUNT(*) n FROM alert WHERE dedupe_key=? "
        "AND cleared_at IS NULL", (f"hedge_ledger_drift:{new_id}",)
    ).fetchone()["n"], 0)


def test_the_breach_line_is_the_line_k_is_sized_from():
    print("\n23. one max-loss number, issued with the mandate")
    conn = fresh()
    # The operator's own firm: the evaluation limit is 9%, set DELIBERATELY
    # below the broker's 10% because a 4% trade and a 5% trade use it up and the
    # last 1% is not worth taking. Funded really is 10%. Two stages, two
    # numbers -- which is why a single static setting on the agent cannot be
    # right at both.
    conn.execute("""INSERT INTO firm (firm_id, label, eval_fee,
                        eval_start_balance, eval_p1_target_pct,
                        eval_p2_target_pct, eval_fail_pct, funded_start_balance,
                        funded_lock_pct, funded_fail_pct,
                        funded_profit_split_pct, daily_loss_pct, updated_at)
                    VALUES ('op','Operator',600,100000,10,5,9,100000,5,10,80,5,'x')""")
    r = factory.open_lineage(conn, {"firm_id": "op"}, actor="check")
    assert r["ok"], r
    acct = int(r["account_id"])

    for stage, expect in (("eval1", 9.0), ("eval2", 9.0), ("funded", 10.0)):
        m = hedger.mandate(conn, acct)
        led = hedger.read_ledger(conn, acct)
        check(f"{stage}: the mandate carries the firm's own limit",
              m["max_loss_points"], expect)
        # THE TIE. K = sunk / (MLL% - friction), so a loss of exactly MLL%
        # returns the sunk cost and the attempt settles at zero. The agent used
        # to hold its own copy of this percentage in YAML: on 14 Oct it said 10%
        # while the firm said 9%, so attempt 14 failed at -9.162% and the agent
        # never announced it. Past the line the hedge returns MORE than was
        # sunk, which makes failing the challenge profitable.
        check("...and a loss of exactly it returns the sunk cost",
              float(led["k_per_percent"]) * m["max_loss_points"],
              float(led["sunk_cost"]), tol=0.02)
        if stage != "funded":
            assert factory.advance(conn, {"outcome": "passed"},
                                   actor="check")["ok"]

    # WHOLE POINTS, like every other percentage on the firm row and in this
    # module. The agent divides by 100; issuing 0.09 here would declare the
    # account dead at 0.09% of drawdown, on its first trade, for ever.
    check("it is whole points, not a fraction",
          hedger.mandate(conn, acct)["max_loss_points"], 10.0)


def test_the_money_adds_up_whichever_pot_pays():
    print("\n24. three pots, and the fee only ever comes out of one")
    conn = fresh()

    def beat(balance, login=474724154):
        factory.heartbeat(conn, {"role": "hedge", "session_alive": True,
                                 "execute": True, "broker_login": login,
                                 "balance": balance, "equity": balance,
                                 "margin_free": balance, "currency": "USD"},
                          node_id="hedge-pc-1")

    # The operator's capital arrives, and 3,000 of it goes to the broker.
    control.cash_add(conn, kind="deposit", amount=5000.0, actor="check")
    beat(3000.0)
    hid = factory.hedge_accounts(conn)[0]["hedge_account_id"]
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 3000.0}, actor="check")

    b = fleet.bankroll(conn)
    check("funding is not spending", b["available"], 2000.0)
    check("...it is float at a broker", b["in_hedge_accounts"], 3000.0)
    check("...and the two are the whole of it", b["total"], 5000.0)
    check("...while the strategy has earned nothing yet", b["net"], 0.0)

    # ---- the default: the fee comes from the bankroll ---------------------
    first = open_one(conn)
    r = conn.execute("SELECT hedge_account_id FROM cash_flow WHERE account_id=? "
                     "AND kind='eval_fee'", (first,)).fetchone()
    check("by default the fee is not charged to the float",
          r["hedge_account_id"], None)
    b = fleet.bankroll(conn)
    check("it leaves the spendable money", b["available"], 1400.0)
    check("...and the float is untouched", b["in_hedge_accounts"], 3000.0)

    # It blows, and the hedge returns the sunk cost.
    hedge_settled(conn, first, 600.0)
    beat(3600.0)
    factory.advance(conn, {"outcome": "blown"}, actor="check")
    b = fleet.bankroll(conn)
    check("a blown attempt nets about zero", b["net"], 0.0)
    check("...the earnings are in the float", b["in_hedge_accounts"], 3600.0)
    check("...and nothing was lost overall", b["total"], 5000.0)

    # ---- taking the profit, which is what pays for the next one -----------
    factory.hedge_movement(conn, {"hedge_account_id": hid,
                                  "kind": "withdrawal", "amount": 600.0,
                                  "note": "profit taken"}, actor="check")
    beat(3000.0)
    b = fleet.bankroll(conn)
    check("the profit comes back to the bankroll", b["available"], 2000.0)
    check("...leaving the float at what it was funded with",
          b["in_hedge_accounts"], 3000.0)
    check("...and the account's book agrees with the broker",
          factory.reconcile(conn)["agrees"], True)

    # ---- THE FLOAT IS NEVER ASKED TO PAY FOR A CHALLENGE -----------------
    # A fee is always a bankroll expense -- a prop firm is paid by card, out of
    # your own money -- and moving the float to the bankroll is a REAL act at
    # the broker. So it is recorded when the operator says they did it, from
    # the Hedge tab, and never as a side effect of a purchase.
    #
    # Both of the other designs failed on the same day. Booking the fee against
    # the float left the books 600 short of a broker that had plainly not moved
    # (16 Oct 2026: book 2,400.00 against 3,000.00). Recording a withdrawal
    # FIRST was correct bookkeeping and still wrong, because nothing moved at
    # the broker either -- attempt 17 was bought that way and deleted minutes
    # later, and the bankroll came out 600 richer with the float 600 short.
    withdrawals = lambda: conn.execute(                            # noqa: E731
        "SELECT COUNT(*) n FROM cash_flow WHERE kind='hedge_withdrawal'"
        ).fetchone()["n"]
    before_w = withdrawals()
    refused = factory.open_lineage(conn, {"firm_id": "wb", "paid_from": "hedge"},
                                   actor="check")
    check("a purchase cannot be charged to the float", refused["ok"], False)
    check("...and it names the door that is right",
          "Hedge tab" in str(refused.get("reason", "")), True)
    check("...having written nothing down",
          conn.execute("SELECT COUNT(*) n FROM cash_flow WHERE kind='eval_fee'"
                       ).fetchone()["n"], 1)

    opened = factory.open_lineage(conn, {"firm_id": "wb"}, actor="check")
    check("the bankroll buys it", opened["ok"], True)
    check("...and that is the only answer it gives",
          opened["paid_from"], "bankroll")
    second = int(opened["account_id"])

    r = conn.execute("SELECT hedge_account_id FROM cash_flow WHERE account_id=? "
                     "AND kind='eval_fee'", (second,)).fetchone()
    check("the fee is NOT tagged to a hedge account", r["hedge_account_id"], None)
    check("...and no withdrawal was invented alongside it",
          withdrawals(), before_w)

    b = fleet.bankroll(conn)
    check("the bankroll paid for it", b["available"], 1400.0)
    check("...the float is untouched", b["in_hedge_accounts"], 3000.0)
    check("...it is a fee against the strategy", b["net"], -600.0)
    check("...and the total fell by exactly one fee", b["total"], 4400.0)
    # No fee is a "hedge fee" any more. The split survives for rows written
    # before this changed; nothing new lands on that side.
    check("every fee is a bankroll fee",
          (b["fees_from_bankroll"], b["fees_from_hedge"]), (1200.0, 0.0))
    # AND THE BROKER IS STILL WHERE IT WAS, which is the whole proof: the
    # purchase did not assert a movement that nobody made.
    check("the float's book still agrees with the broker",
          factory.reconcile(conn)["agrees"], True)
    check("...at the figure it was funded with",
          factory.reconcile(conn)["book"], 3000.0)

    # ---- A SHORT BANKROLL IS NOT A REFUSAL -------------------------------
    # The operator's instruction, in their words: "should take only from the
    # bankroll even if the fee > bankroll, it will be minus in the bankroll in
    # the end". A fee larger than the cash on hand is a true thing to record,
    # and a ledger that cannot describe what already happened is worse than a
    # negative number.
    hedge_settled(conn, second, 540.0)
    beat(3540.0)
    factory.advance(conn, {"outcome": "blown"}, actor="check")
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 1200.0,
                                  "note": "all but 200 into the float"},
                           actor="check")
    beat(4740.0)
    check("the bankroll is down to its last 200",
          fleet.bankroll(conn)["available"], 200.0)
    poor = factory.open_lineage(conn, {"firm_id": "wb"}, actor="check")
    check("a 600 fee on a 200 bankroll still goes through", poor["ok"], True)
    b = fleet.bankroll(conn)
    check("...and the bankroll goes negative, which is the truth",
          b["available"], -400.0)
    check("...the float was NOT raided to avoid that",
          b["in_hedge_accounts"], 4740.0)
    check("...and the broker still agrees",
          factory.reconcile(conn)["agrees"], True)

    # ---- AND ERASING AN ATTEMPT REFUNDS NOTHING BY DEFAULT ---------------
    # `control.account_delete` destroys the account's cash_flow rows, the fee
    # among them, so `available` RISES by it. 16 Oct 2026: attempt 17 was
    # bought and deleted minutes later and the bankroll gained 600 for money
    # that had genuinely left. Deleting the RECORD of a purchase does not
    # un-pay a prop firm.
    third = int(poor["account_id"])
    pv = factory.delete_lineage_preview(conn, third)
    check("the preview says what the delete would hand back", pv["fee"], 600.0)
    gone = factory.delete_lineage(conn, {"account_id": third,
                                         "confirm": str(third)}, actor="check")
    check("the attempt is erased", gone["ok"], True)
    check("...and the fee stayed spent", gone["fee_kept"], 600.0)
    b = fleet.bankroll(conn)
    check("...so the bankroll did not get it back", b["available"], -400.0)
    kept = conn.execute("SELECT account_id, note FROM cash_flow "
                        "WHERE kind='eval_fee' ORDER BY flow_id DESC LIMIT 1"
                        ).fetchone()
    check("the fee is detached rather than destroyed", kept["account_id"], None)
    check("...and says which attempt it was for",
          f"#{third}" in (kept["note"] or ""), True)
    check("...and it still counts as a fee", b["fee_count"], 3)

    # The other answer is real: a lineage opened against the wrong firm, or as
    # a rehearsal, never cost anything. Only the operator knows, so the default
    # is the one that cannot invent money and `keep_fee=False` is the override.
    mistake = factory.open_lineage(conn, {"firm_id": "wb"}, actor="check")
    assert mistake["ok"], mistake
    mid = int(mistake["account_id"])
    check("a fresh fee is charged", fleet.bankroll(conn)["available"], -1000.0)
    undone = factory.delete_lineage(conn, {"account_id": mid, "confirm": str(mid),
                                           "keep_fee": False}, actor="check")
    check("a purchase that never cost anything can be undone",
          undone["ok"], True)
    check("...taking its fee with it", undone["fee_kept"], 0.0)
    check("...and the bankroll is back where it was",
          fleet.bankroll(conn)["available"], -400.0)


def test_a_settled_attempt_moves_the_bankroll_by_its_own_result():
    print("\n25. the two ledgers agree by construction")
    conn = fresh()

    def beat(balance):
        factory.heartbeat(conn, {"role": "hedge", "session_alive": True,
                                 "execute": True, "broker_login": 474724154,
                                 "balance": balance, "equity": balance,
                                 "margin_free": balance, "currency": "USD"},
                          node_id="hedge-pc-1")

    control.cash_add(conn, kind="deposit", amount=5000.0, actor="check")
    beat(3000.0)
    hid = factory.hedge_accounts(conn)[0]["hedge_account_id"]
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 3000.0}, actor="check")

    # THE INVARIANT. Across a settled attempt the operator's total money moves
    # by that attempt's own net result -- fee out, hedge earnings in -- whether
    # or not the profit was withdrawn in between. If these two ever disagree,
    # one of the two ledgers is wrong. Run twice, because the second attempt
    # starts from a float that the first one's earnings are sitting in.
    for label, hedge_gain in (("first", 600.0), ("second", 540.0)):
        before = fleet.bankroll(conn)["total"]
        r = factory.open_lineage(conn, {"firm_id": "wb"}, actor="check")
        assert r["ok"], r
        acct = int(r["account_id"])
        hedge_settled(conn, acct, hedge_gain)
        beat(fleet.bankroll(conn)["in_hedge_accounts"])
        factory.advance(conn, {"outcome": "blown"}, actor="check")

        j = [a for a in factory.journey(conn)["attempts"]
             if a["account_id"] == acct][0]
        after = fleet.bankroll(conn)["total"]
        check(f"{label}: the total moved by the attempt's net result",
              round(after - before, 2), round(j["net_result"], 2))

    # And the headline is no longer the nonsense it was. Before v25 the factory
    # had no capital and no earnings in this table, so two attempts that netted
    # +1.87 between them reported -536.24 available on a -100% ROI.
    b = fleet.bankroll(conn)
    check("every fee is accounted for", b["fee_count"], 2)
    check("...the earnings are too", b["hedge_pnl"], 1140.0)
    check("...so the ROI is a real number", b["roi_pct"] is not None, True)

    # A FEE IS PAID BEFORE ITS HEDGE EARNS IT BACK, so an attempt that is
    # running makes `net` read as a loss for the whole of it. With two settled
    # at +1.87 between them and a third just bought, the live box said -598.13
    # and -33% -- true, and describing nothing anybody did.
    settled_net = b["net_settled"]
    r = factory.open_lineage(conn, {"firm_id": "wb"}, actor="check")
    assert r["ok"], r
    b = fleet.bankroll(conn)
    check("buying a challenge does not change the settled result",
          b["net_settled"], settled_net)
    check("...it is reported as committed instead", b["committed"], 600.0)
    check("...on one running attempt", b["attempts_running"], 1)
    check("...while the raw net does carry it",
          round(b["net"] - settled_net, 2), -600.0)
    check("...and the ROI is measured on what settled",
          b["roi_pct"], round(settled_net / (b["fees_paid"] - 600.0) * 100, 2))
    check("...and nothing has gone missing",
          round(b["available"] + b["in_hedge_accounts"]
                + b["hedge_pnl_unattributed"] - b["total"], 2), 0.0)
    # A pair that does not know which account carried it cannot be counted as
    # money AT that account -- the live box has one, +5.28 from a lineage
    # deleted before the registry existed. It stays in `net`, and it is
    # reported on its own rather than inflating a float it cannot be in.
    check("...with unattributable P&L kept separate",
          b["hedge_pnl_unattributed"], 0.0)


def test_a_settled_attempt_authorises_nothing():
    print("\n26. the pinned agent that would have hedged nothing")
    conn = fresh()

    def beat(balance=3000.0):
        factory.heartbeat(conn, {"role": "hedge", "session_alive": True,
                                 "execute": True, "broker_login": 474724154,
                                 "balance": balance, "equity": balance,
                                 "margin_free": balance, "currency": "USD"},
                          node_id="hedge-pc-1")

    beat()
    first = open_one(conn)
    m = hedger.mandate(conn, first)
    check("an open attempt has a mandate", m["k_per_percent"] > 0, True)
    check("...and it is not revoked", m["revoked"], False)

    hedge_settled(conn, first, 600.0)
    factory.advance(conn, {"outcome": "blown"}, actor="check")
    second = open_one(conn)

    # THE WHOLE POINT. The ledger row of a settled attempt survives -- it is
    # the record of what happened -- and the host used to answer with it. An
    # agent pinned to `lineage_id: 14` therefore asked for 14, got a mandate
    # marked revoked with K 0.00, and kept it: the fallback that follows the
    # active lineage is written for a request that comes back EMPTY, and this
    # was not empty.
    #
    # Live on 14 Oct, with attempt 15 running: the hedge agent held attempt
    # 14's dead mandate, Preflight was red on two rows, and a prop trade placed
    # in that window would not have been hedged at all.
    check("a SETTLED attempt answers with nothing",
          hedger.mandate(conn, first), None)
    check("...while the live one answers normally",
          hedger.mandate(conn, second)["lineage_id"], str(second))
    check("...and the unqualified ask is the live one",
          hedger.mandate(conn)["lineage_id"], str(second))

    # The ledger row itself is untouched: it is still the record of what that
    # attempt cost and what its K was.
    led = hedger.read_ledger(conn, first)
    check("the settled attempt keeps its ledger", led is not None, True)
    check("...and the journey still reads it",
          [a["account_id"] for a in factory.journey(conn)["attempts"]
           if a["account_id"] == first], [first])

    # AND PREFLIGHT SAYS SO IN WORDS, because once the host stops answering
    # for a dead lineage the agent recovers by itself -- but only at its next
    # refresh, and until then the panel has to name the condition. An agent
    # still sizing from the settled attempt is the shape to catch.
    beat()
    factory.heartbeat(conn, {
        "role": "hedge", "session_alive": True, "execute": True,
        "broker_login": 474724154, "balance": 3000.0, "equity": 3000.0,
        "mandate_lineage_id": str(first), "mandate_version": 1,
        "mandate_usable": False, "k_per_percent": 0.0,
        "mandate_why_not": "mandate revoked (lineage graduated or locked)",
        "mandate_age_s": 1.0, "mandate_ttl_s": 900.0,
    }, node_id="hedge-pc-1")
    pf = factory.preflight(conn)
    rows = {r["label"]: r for r in pf["rows"]}
    check("preflight is red while the agent is on a dead lineage",
          pf["state"], "bad")
    check("...and names the lineage it is wrongly sizing from",
          str(first) in rows["mandate lineage"]["detail"], True)
    # It used to say "check the agent's lineage_id (use 'auto')". `auto` is
    # the default now and a stale pin is dropped the first time it fails, so
    # the remaining cause is simply that nothing is open.
    check("...and the fix is to open a lineage",
          "open a lineage" in (rows["mandate"]["fix"] or ""), True)


def _touch(conn, aid, balance, equity, stamp):
    fleet.touch_account(conn, aid, balance, equity, stamp)
    return conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                        (aid,)).fetchone()


class _frozen:
    """Hold `now()` still for the duration of a block.

    **A CHECK THAT ONLY PASSES BEFORE 21:00 UTC IS A CHECK THAT TELLS YOU
    NOTHING AFTER IT.** `test_moving_the_rollover_hour_forgives_nothing` moved
    the firm's hour from 0 to 21 and asserted the day was re-keyed. Whether it
    IS re-keyed depends on the wall clock: `fleet.trading_day` labels a stamp
    `(t - H hours).date()`, so hour 0 and hour 21 give the SAME label once the
    clock passes 21:00 -- and "unchanged" is then the correct answer, not a
    regression. The suite failed for an hour a day and blamed the code.

    Found 31 Oct 2026 at 21:22 UTC, after the run three hours earlier had been
    green. It is the same fault `doctrine.py` sat in for two months, and the
    reference doc's own rule applies: a suite failing for a known reason is
    not a reason to leave it failing, it is a reason to make it ask a question
    that is still worth answering.

    `fleet.now` is what `rekey_the_day` reads and `factory.now` is what
    `_as_today` and `daily_room` read, so both are held.
    """

    def __init__(self, stamp: str):
        self.stamp = stamp
        self._saved = {}

    def __enter__(self):
        for mod in (fleet, factory):
            self._saved[mod] = mod.now
            mod.now = lambda _s=self.stamp: _s
        return self

    def __exit__(self, *_exc):
        for mod, original in self._saved.items():
            mod.now = original
        return False


def _as_today(conn, aid, **cols):
    """Put the account on the CURRENT window, then set whatever is asked.

    `daily_room` reads the clock, and the rest of this group is about arithmetic
    rather than about time, so the day key is made to match and the figures are
    written directly. The roll itself is tested above, on explicit stamps.
    """
    hour = conn.execute(
        "SELECT f.daily_reset_hour_utc h FROM prop_account a "
        "JOIN firm f USING (firm_id) WHERE a.account_id=?", (aid,)).fetchone()["h"]
    cols["day_rollover_date"] = fleet.trading_day(factory.now(), hour or 0)
    sets = ",".join(f"{k}=?" for k in cols)
    conn.execute(f"UPDATE prop_account SET {sets} WHERE account_id=?",
                 (*cols.values(), aid))
    return conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                        (aid,)).fetchone()


def _traded(conn, aid, ticket=8000):
    """One fill, so this account's telemetry is believable.

    `fleet.touch_account` ignores a snapshot that contradicts freshly-stated
    books until the account trades -- a balance cannot move without a trade,
    and before one the reading is the terminal's previous account. Every test
    below that moves a balance has to say that a trade happened first, because
    in the world it describes one did.
    """
    factory.ingest(conn, [{"key": f"fill{ticket}", "kind": "PROP_ORDER_FILLED",
                           "prop_ticket": ticket, "lineage_id": str(aid),
                           "symbol": "XAUUSD", "side": "buy",
                           "price": 4000.0, "sl": 3950.0}], node_id="prop")


def test_the_day_is_the_firms_day():
    print("\n27a. the day turns over at the firm's hour, carrying its low")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")
    aid = open_one(conn)
    _traded(conn, aid)

    # 20:59 UTC on the 15th is still the day that BEGAN at 21:00 on the 14th,
    # which `trading_day` labels by its starting date.
    row = _touch(conn, aid, 100_000.0, 100_000.0, "2026-10-15T20:59:00")
    check("the day is labelled by the hour it started",
          row["day_rollover_date"], "2026-10-14")
    check("...and anchored where it opened", row["daily_start_balance"], 100_000.0)

    # Down 3,000 and back up. The anchor must not follow, and the low must not
    # be forgotten -- the firm judges the worst point, not the last one.
    row = _touch(conn, aid, 97_000.0, 96_500.0, "2026-10-15T20:59:30")
    row = _touch(conn, aid, 97_000.0, 99_500.0, "2026-10-15T20:59:40")
    check("the anchor does not move inside the day",
          row["daily_start_balance"], 100_000.0)
    check("the day remembers its worst equity", row["day_low_equity"], 96_500.0)
    check("...and its worst balance", row["day_low_balance"], 97_000.0)

    # 21:00 is a new day: new key, new anchor, and the low starts again.
    row = _touch(conn, aid, 97_000.0, 99_500.0, "2026-10-15T21:00:01")
    check("the next hour is the next day", row["day_rollover_date"], "2026-10-15")
    # THE ANCHOR IS THE WORSE CASE FOR THE TRADER: 99,500 of floating profit on
    # a 97,000 balance anchors at 99,500, so the day's allowance is measured
    # from the higher figure. Anchoring on balance alone would have handed back
    # the 2,500 of floating profit as extra room the firm never granted.
    check("a new day anchors on the HIGHER of balance and equity",
          row["daily_start_balance"], 99_500.0)
    check("a new day has no low but its own first tick",
          row["day_low_equity"], 99_500.0)

    # A zero equity is a missing reading, not a wipeout.
    row = _touch(conn, aid, 97_000.0, 0.0, "2026-10-15T21:00:05")
    check("a zero equity does not become the day's low",
          row["day_low_equity"], 97_000.0)


def test_todays_room_comes_from_the_firm():
    print("\n27b. how much is gone, how much is left, and who decides")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")
    aid = open_one(conn)
    acc = _as_today(conn, aid, daily_start_balance=100_000.0,
                    balance=97_000.0, equity=97_000.0,
                    day_low_balance=97_000.0, day_low_equity=97_000.0)

    room = factory.daily_room(conn, acc)
    check("the rule is the firm's, not ours", room["rule_pct"], 5.0)
    check("the allowance is that percent of the day's opening",
          room["allowance"], 5_000.0)
    # **THE MARK IS EQUITY, which is the figure the firm fails the day on.**
    # It used to be the worse of balance and equity -- right for the FAIL
    # line, which is a high-water-mark rule, and wrong for this one, which is
    # a distance between two points on ONE day. `touch_account` anchors that
    # day at the HIGHER of the two, so measuring with the lower is two ends of
    # one subtraction on different bases: on 4 Nov at 22:00:02 it reported
    # four accounts carrying open WINNERS as down by exactly their floating
    # profit, and locked all four.
    check("the mark is equity, the figure the firm judges", room["mark"], 97_000.0)
    check("lost today is measured from the day's opening", room["lost"], 3_000.0)
    check("...as a percent of it", room["lost_pct"], 3.0)
    check("left is what the allowance has not spent", room["left"], 2_000.0)
    check("...and that as a percent", room["left_pct"], 2.0)
    check("60% of the day is gone", room["used_share"], 0.60)
    check("which is amber, not red", room["status"], "warn")

    # Floating LOSS spends it immediately, which is the direction that matters.
    acc = _as_today(conn, aid, balance=100_000.0, equity=96_000.0,
                    day_low_balance=100_000.0, day_low_equity=96_000.0)
    check("a floating loss spends the allowance before it settles",
          factory.daily_room(conn, acc)["lost"], 4_000.0)

    # ...and floating PROFIT is distance, not spending. 101,000 of equity on a
    # 97,000 balance is 6,000 clear of a 95,000 floor, and none of it banked:
    # the balance is 3,000 DOWN, so a close would take the room with it.
    acc = _as_today(conn, aid, balance=97_000.0, equity=101_000.0,
                    day_low_balance=97_000.0, day_low_equity=97_000.0)
    room = factory.daily_room(conn, acc)
    check("floating profit is distance from the floor", room["left"], 6_000.0)
    check("...and spends nothing", room["lost"], 0.0)
    check("...and banks nothing, because the balance is DOWN 3,000",
          room["banked_closed"], 0.0)
    # The DAY is up 1,000 (equity 101,000 against a 100,000 open), all of it
    # floating. The 4,000 is the position's own P&L, which is a different
    # quantity and not what this card measures.
    check("...the 1,000 the day is up being entirely floating",
          room["banked_floating"], 1_000.0)

    # THE LINES MOVE WITH THE FIRM'S RULE. Same 3,000 lost, a 4% firm: now
    # 75% of the allowance is gone and the card is red rather than amber. This
    # is the whole reason the thresholds are shares and not percentages.
    conn.execute("UPDATE firm SET daily_loss_pct=4 WHERE firm_id='wb'")
    acc = _as_today(conn, aid, balance=97_000.0, equity=97_000.0,
                    day_low_balance=97_000.0, day_low_equity=97_000.0)
    room = factory.daily_room(conn, acc)
    check("a tighter firm rule tightens the allowance", room["allowance"], 4_000.0)
    check("...and the same loss is now red", room["status"], "danger")
    check("...without anyone editing a threshold", room["danger_share"], 0.70)

    # A firm that publishes no daily rule has no daily room, and None is not
    # zero: drawing 0 of 0 here reads as "no allowance left".
    conn.execute("UPDATE firm SET daily_loss_pct=NULL WHERE firm_id='wb'")
    room = factory.daily_room(conn, acc)
    check("no rule means no room reported", room["rule_pct"], None)
    check("...and nothing to draw", room["lost"], None)
    check("...said in words", room["status"], "none")


def test_the_allowance_is_a_share_of_what_the_account_started_with():
    print(chr(10) + "27h. the daily allowance is a percent of the INITIAL balance")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")
    aid = open_one(conn)

    # A DAY THAT DOES NOT OPEN WHERE THE ACCOUNT STARTED is the only case that
    # can tell the two readings apart, and the live fleet has never had one --
    # which is exactly why this was wrong for weeks without showing. A funded
    # account 10% up opens its day at 110,000 on a 100,000 start:
    #
    #   a percent of the DAY's opening:  110,000 x 5% = 5,500
    #   a percent of the INITIAL:        100,000 x 5% = 5,000   <- the firm's
    #
    # The difference is 500 of room the firm does not grant, on the one line
    # that can kill an account inside a single session.
    acc = _as_today(conn, aid, daily_start_balance=110_000.0,
                    balance=110_000.0, equity=110_000.0,
                    day_low_balance=110_000.0, day_low_equity=110_000.0)
    room = factory.daily_room(conn, acc)
    check("the allowance is 5% of the 100,000 it started with",
          room["allowance"], 5_000.0)
    check("...not 5% of the 110,000 the day opened at", room["allowance"] == 5_500.0,
          False)
    check("the floor is the day's opening less that allowance",
          room["floor"], 105_000.0)
    check("...so the room is the allowance, the day having gained nothing yet",
          room["left"], 5_000.0)

    # And the fleet table's `to daily` is the same number, computed by the
    # same helper, because it was the third place this arithmetic lived.
    firm = conn.execute("SELECT * FROM firm WHERE firm_id='wb'").fetchone()
    check("the fleet table agrees", fleet.headroom(acc, firm)["daily"], 5_000.0)
    check("and there is ONE definition of it",
          fleet.daily_allowance(100_000.0, 5.0), 5_000.0)
    check("...which answers nothing when the firm declares no rule",
          fleet.daily_allowance(100_000.0, None), None)

    # Banking a gain still earns room, on top of the firm's fixed grant: the
    # floor does not move once the day has opened.
    acc = _as_today(conn, aid, daily_start_balance=110_000.0,
                    balance=112_000.0, equity=112_000.0,
                    day_low_balance=110_000.0, day_low_equity=110_000.0)
    room = factory.daily_room(conn, acc)
    check("a banked gain is still room on top", room["left"], 7_000.0)
    check("...and the allowance is untouched by it", room["allowance"], 5_000.0)

    # AND EVERY PERCENT IS A SHARE OF THE STARTING BALANCE, which is the unit
    # the firm publishes its rule in and now the unit the allowance is
    # computed in. Against the day's opening instead, a 5,000 allowance on a
    # day that opened at 110,000 reads 4.55%, and the card's own sentence --
    # "the firm's 5% plus what was banked" -- stops adding up.
    check("the limit is the rule plus what was banked, in the firm's unit",
          room["limit_pct"], 7.0)
    check("...which is exactly the rule plus the banked share",
          round(5.0 + room["banked_pct"], 4), room["limit_pct"])
    check("...and the room left is that, less what today has lost",
          round(room["limit_pct"] - room["lost_pct"], 4), room["left_pct"])

    # AND EVERY PERCENT IS A SHARE OF THE STARTING BALANCE, which is the unit
    # the firm publishes its rule in. Against the day's opening instead, a
    # 5,000 allowance on a day that opened at 110,000 reads 4.55%, and the
    # card's own sentence -- "the firm's 5% plus what was banked" -- stops
    # adding up.
    check("the limit is the rule plus what was banked, in the firm's unit",
          room["limit_pct"], 7.0)
    check("...which is exactly the rule plus the banked share",
          round(5.0 + room["banked_pct"], 4), room["limit_pct"])
    check("...and the room left is that, less what today has lost",
          round(room["limit_pct"] - room["lost_pct"], 4), room["left_pct"])


def test_a_banked_gain_is_room_the_day_earned():
    print("\n27b-ii. 4% banked on a 5% rule is 9% of room")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")
    aid = open_one(conn)

    # The operator's own case: a day that opened at 100,000 and closed a trade
    # for +4%. The firm's floor is 95,000 and it was set at the open -- so the
    # account can lose the 5% granted PLUS the 4% it banked before the day
    # fails. The card used to say 5,000 here.
    acc = _as_today(conn, aid, daily_start_balance=100_000.0,
                    balance=104_000.0, equity=104_000.0,
                    day_low_balance=100_000.0, day_low_equity=100_000.0)
    room = factory.daily_room(conn, acc)
    check("the firm's allowance is still its 5%", room["allowance"], 5_000.0)
    check("the floor is where the day opened, less that", room["floor"], 95_000.0)
    check("the gain is banked", room["banked"], 4_000.0)
    check("...and it is room", room["left"], 9_000.0)
    check("...which is 9% of the day's opening", room["left_pct"], 9.0)
    check("today's limit is the rule plus the gain", room["limit"], 9_000.0)
    check("...as a percent", room["limit_pct"], 9.0)
    check("nothing has been lost", room["lost"], 0.0)
    check("...so none of the firm's allowance is spent", room["used_share"], 0.0)
    check("and the day is fine", room["status"], "ok")
    check("...said in money, with the floor named",
          "95,000.00 fails the day" in room["why"], True)

    # THE TWO HALVES OF THE PAGE MUST AGREE. `fleet.headroom` feeds the fleet
    # table's `to daily` and has measured from the floor all along; this is the
    # assertion that the card now does too.
    firm = conn.execute("SELECT * FROM firm WHERE firm_id='wb'").fetchone()
    check("the fleet table and the card report the same room",
          fleet.headroom(acc, firm)["daily"], room["left"])
    check("...and the same share of the opening",
          fleet.headroom(acc, firm)["daily_pct"], room["left_pct"])

    # **A FLOATING GAIN IS DISTANCE, AND IT IS NOT BANKED. Both halves, and
    # they used to be the same answer.**
    #
    # This asserted 5,000 of room on 104,000 of equity -- the worse of the two
    # -- and that rule is right for the FAIL line and wrong for this one. The
    # floor is a FIXED PRICE and the firm fails the day when EQUITY falls
    # through it, so an account at 104,000 against a 95,000 floor is 9,000
    # from failing. Measuring with the min while `touch_account` anchors with
    # the max is what locked four healthy accounts on 4 Nov.
    #
    # What the old assertion was really protecting is still protected, and now
    # by its own name: `banked_closed`. A balance only moves when a position
    # CLOSES, so that is the realised half by definition, and it is 0 here.
    # The card prints the gap so nobody reads floating profit as earned room.
    acc = _as_today(conn, aid, balance=100_000.0, equity=104_000.0,
                    day_low_balance=100_000.0, day_low_equity=100_000.0)
    room = factory.daily_room(conn, acc)
    check("a floating gain banks nothing", room["banked_closed"], 0.0)
    check("...and is reported as floating, to the cent",
          room["banked_floating"], 4_000.0)
    check("...while the room is the real distance to the floor",
          room["left"], 9_000.0)
    check("...which is what the fleet table says too, or the two halves of "
          "the page disagree about the line that kills an account",
          fleet.headroom(acc, firm)["daily"], room["left"])

    # Give it back and the floor has not moved: 104,000 down to 96,000 is
    # 4,000 of the allowance gone, not a day still 9,000 clear.
    acc = _as_today(conn, aid, balance=96_000.0, equity=96_000.0,
                    day_low_balance=96_000.0, day_low_equity=96_000.0)
    room = factory.daily_room(conn, acc)
    check("giving a banked gain back spends the allowance", room["lost"], 4_000.0)
    check("...the floor has not moved", room["floor"], 95_000.0)
    check("...and the room left is to it", room["left"], 1_000.0)
    check("...which is 80% of the firm's allowance gone",
          room["used_share"], 0.80)
    check("...and red", room["status"], "danger")

    # And through it: a day that banked 4% and then lost 6% from the OPENING
    # is failed, however good the morning was.
    acc = _as_today(conn, aid, balance=94_000.0, equity=94_000.0,
                    day_low_balance=94_000.0, day_low_equity=94_000.0)
    room = factory.daily_room(conn, acc)
    check("a banked gain does not save a day that falls through the floor",
          room["breached"], True)
    check("...and the room left is negative, not clamped",
          room["left"], -1_000.0)


def test_the_worst_point_is_what_failed_it():
    print("\n27c. a day that was breached at noon is breached at six")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")
    aid = open_one(conn)

    # Attempt 15's own day, to the cent: opened at 100,000, equity reached
    # 91,741 at midday, back to 96,984 by the evening. Nothing on the page said
    # a word, and the firm had already failed it.
    acc = _as_today(conn, aid, daily_start_balance=100_000.0,
                    balance=96_984.0, equity=100_077.0,
                    day_low_balance=96_080.5, day_low_equity=91_741.0)
    room = factory.daily_room(conn, acc)
    # Equity is 100,077 -- the realised 3,016 loss is more than covered by an
    # open position 3,093 up, so RIGHT NOW the day is 77 ahead and has spent
    # nothing. That is the whole reason `worst_lost` exists: the firm judges
    # the worst tick, and the current figure not merely understates the
    # danger here, it denies it outright.
    check("the current figure says the day has spent nothing",
          room["lost"], 0.0)
    check("...and is up, on equity", room["banked"], 77.0)
    check("...none of which is closed; the balance is 3,016 DOWN",
          room["banked_closed"], 0.0)
    check("the day's worst point does not", room["worst_lost"], 8_259.0)
    check("...which is 8.26% of the day's opening", room["worst_pct"], 8.259)
    check("so the day is breached", room["breached"], True)
    check("...and the card is red whatever the current figure says",
          room["status"], "breached")

    # The alert is raised on the snapshot, and it does NOT act.
    factory._check_daily(conn, aid)
    row = conn.execute(
        "SELECT * FROM alert WHERE kind='hedge_daily_breach' "
        "AND cleared_at IS NULL").fetchone()
    check("a breach raises an alert", row is not None, True)
    check("...keyed to the day, so each breached day is its own record",
          row["dedupe_key"].endswith(room["day"]), True)
    factory._check_daily(conn, aid)
    factory._check_daily(conn, aid)
    check("...once, however often the snapshot repeats it",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='hedge_daily_breach'").fetchone()["n"], 1)
    # MONITORING ONLY. `safety.check_limits` would lock the account here; the
    # prop side of this system is read-only by construction and a daily breach
    # is the firm's verdict, not ours.
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (aid,)).fetchone()
    check("nothing is locked", acc["routing_locked"], 0)
    check("nothing is closed", acc["closed_at"], None)
    check("the lineage is still the live one",
          factory.active_lineage(conn)["account_id"], aid)

    # And what it costs: K x the drawdown so far, less what is sunk. The whole
    # point of the card -- a kill at the daily line returns less than a kill at
    # the max loss, because K was sized for the max loss.
    led = hedger.read_ledger(conn, aid)
    acc = _as_today(conn, aid, daily_start_balance=100_000.0,
                    balance=95_000.0, equity=95_000.0,
                    day_low_balance=95_000.0, day_low_equity=95_000.0)
    room = factory.daily_room(conn, acc, led=led)
    check("net if the daily line kills it now",
          room["net_if_daily_kills_now"],
          round(float(led["k_per_percent"]) * 5.0 - float(led["sunk_cost"]), 2))
    check("...which is a loss, where a max-loss failure is not",
          room["net_if_daily_kills_now"] < 0, True)

    # ---- and when the window rolls, yesterday's breach is OVER -------------
    # Leaving it open was the first version. An open critical makes `/health`
    # read `degraded` for ever, and `notify`'s escalation re-pushes an
    # uncleared critical on a schedule -- so a day that ended hours ago goes on
    # buzzing the channel. The row is still the record; it just has an end.
    breach_key = conn.execute(
        "SELECT dedupe_key FROM alert WHERE kind='hedge_daily_breach'"
        ).fetchone()["dedupe_key"]
    # A fresh window: today's key, anchored at the current balance, nothing lost.
    _as_today(conn, aid, daily_start_balance=95_000.0, balance=95_000.0,
              equity=95_000.0, day_low_balance=95_000.0, day_low_equity=95_000.0)
    conn.execute("UPDATE alert SET dedupe_key=? WHERE dedupe_key=?",
                 (f"hedge_daily_breach:{aid}:1999-01-01", breach_key))
    factory._check_daily(conn, aid)
    closed = conn.execute(
        "SELECT cleared_at, seen_count, raised_at FROM alert "
        "WHERE dedupe_key=?", (f"hedge_daily_breach:{aid}:1999-01-01",)).fetchone()
    check("a breach from a day that has rolled is cleared",
          closed["cleared_at"] is not None, True)
    check("...and the row survives as the record of it",
          closed["raised_at"] is not None and closed["seen_count"] >= 1, True)
    check("...leaving no open critical behind",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "kind='hedge_daily_breach' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)

    # A breach TODAY is still raised while yesterday's is being cleared -- the
    # loop must not take the live one with it.
    _as_today(conn, aid, daily_start_balance=100_000.0, balance=94_000.0,
              equity=94_000.0, day_low_balance=94_000.0, day_low_equity=94_000.0)
    factory._check_daily(conn, aid)
    check("...while a breach on the CURRENT day stays open",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "kind='hedge_daily_breach' AND cleared_at IS NULL"
                       ).fetchone()["n"], 1)


def test_an_anchor_from_yesterday_is_not_an_answer():
    print("\n27d. the agent was down over midnight")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")
    aid = open_one(conn)
    # Yesterday's key, yesterday's anchor. Subtracting from it would invent a
    # loss of 4,000 on a day that has not reported a single tick.
    conn.execute("""UPDATE prop_account SET daily_start_balance=101000.0,
                        day_rollover_date='1999-01-01', balance=97000.0,
                        equity=97000.0 WHERE account_id=?""", (aid,))
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (aid,)).fetchone()
    room = factory.daily_room(conn, acc)
    check("an anchor from another day is not today's", room["status"], "stale")
    check("...and invents no loss", room["lost"], None)
    check("...and says why", "no snapshot has arrived" in room["why"], True)
    factory._check_daily(conn, aid)
    check("a stale anchor raises nothing",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='hedge_daily_breach'").fetchone()["n"], 0)


def test_the_clock_is_printed_in_riyadh():
    print("\n27e. 21:00 UTC is midnight in Riyadh")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")
    aid = open_one(conn)
    acc = _as_today(conn, aid, daily_start_balance=100_000.0,
                    balance=100_000.0, equity=100_000.0)
    room = factory.daily_room(conn, acc)
    check("the reset is labelled in the operator's own clock",
          room["reset_label"], "00:00 Riyadh")
    # THE KEY IS NOT THE CALENDAR DATE. A day that begins at 21:00 UTC is
    # labelled by its starting date, so the window the operator calls the 15th
    # is keyed the 14th -- printing the key would read a day behind their phone.
    check("...and the day is the Riyadh calendar date, not the window key",
          room["day"] != room["day_key"], True)
    check("the window is 24 hours long",
          round((datetime.fromisoformat(room["resets_at"])
                 - datetime.fromisoformat(room["window_start"]))
                .total_seconds() / 3600.0), 24)

    # A firm left on the default hour is reported honestly rather than silently
    # relabelled: its day really does roll at 3AM Riyadh.
    conn.execute("UPDATE firm SET daily_reset_hour_utc=0 WHERE firm_id='wb'")
    acc = _as_today(conn, aid, daily_start_balance=100_000.0)
    check("a firm still on UTC midnight says so",
          factory.daily_room(conn, acc)["reset_label"], "03:00 Riyadh")


def test_moving_the_rollover_hour_forgives_nothing():
    print("\n27f. the day is re-keyed when the hour moves, not reset")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=0 WHERE firm_id='wb'")
    aid = open_one(conn)
    _traded(conn, aid)

    # **NOON, FROZEN.** See `_frozen`: the outcome of moving the hour depends
    # on where the clock is relative to it, so a live clock makes this test
    # mean different things at different times of day -- and it was failing
    # after 21:00 UTC on a correct codebase. Noon with hours 0 -> 15 -> 3
    # keeps every label unambiguous:
    #
    #   key(0)  at 12:00 -> today        key(15) at 12:00 -> yesterday
    #   key(3)  at 12:00 -> today
    noon = datetime.now(timezone.utc).strftime("%Y-%m-%dT12:00:00")
    frozen = _frozen(noon)
    frozen.__enter__()
    try:
        _rollover_body(conn, aid)
    finally:
        frozen.__exit__()


def _rollover_body(conn, aid):

    # A day that has lost 1,900 and whose books were opened INSIDE the window
    # the new hour creates. Nothing happened before that window began, so the
    # anchor and the lows describe exactly the right stretch of time -- only
    # the label is wrong.
    acc = _as_today(conn, aid, daily_start_balance=100_000.0,
                    balance=100_000.0, equity=98_100.5,
                    day_low_balance=100_000.0, day_low_equity=98_100.5,
                    books_opened_at=factory.now())
    before = factory.daily_room(conn, acc)
    old_key = acc["day_rollover_date"]

    r = control.firm_set(conn, "wb", {"daily_reset_hour_utc": 15})
    check("the hour is set", r.get("ok"), True)
    check("...and the live account is RE-KEYED, not re-anchored",
          r["day"].get(aid), "rekeyed")
    check("...so nothing is left carrying the dead key", r["left_alone"], [])

    row = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (aid,)).fetchone()
    after = factory.daily_room(conn, row)
    check("the key moved", row["day_rollover_date"] != old_key, True)
    # **THE WHOLE POINT.** `open_a_fresh_day` anchors at the balance NOW and
    # clears the day's lows, which on an account 1,900 down hands that 1,900
    # straight back -- on the one line that fails an account in a session.
    check("...and the anchor did not", row["daily_start_balance"], 100_000.0)
    check("...nor the day's low equity", row["day_low_equity"], 98_100.5)
    check("...so the floor is where it was", after["floor"], before["floor"])
    check("...and the day still counts what it lost",
          after["worst_lost"], before["worst_lost"])
    check("the day now ends at the firm's hour",
          after["resets_at"][11:16], "15:00")

    # AND THE CASE IT MUST REFUSE. Books opened BEFORE the new window, with
    # ground already lost: no record here says what the balance was when that
    # window opened, so re-anchoring would be a guess that erases a breach.
    conn.execute("UPDATE firm SET daily_reset_hour_utc=15 WHERE firm_id='wb'")
    _as_today(conn, aid, daily_start_balance=100_000.0,
              balance=94_000.0, equity=94_000.0,
              day_low_balance=94_000.0, day_low_equity=94_000.0,
              books_opened_at="2020-01-01T00:00:00")
    r = control.firm_set(conn, "wb", {"daily_reset_hour_utc": 3})
    check("a day that began before the new window is LEFT ALONE",
          r["day"].get(aid), "left")
    check("...and the caller is told which account", r["left_alone"], [aid])
    row = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (aid,)).fetchone()
    check("...with its loss still on the record",
          row["day_low_balance"], 94_000.0)


def test_a_balance_cannot_move_without_a_trade():
    print(chr(10) + "27g. the terminal is still showing the last account")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")

    # The operator's own sequence, 16 Oct 2026. A lineage is bought while the
    # terminal still holds the previous attempt's 91,058 -- the demo has not
    # been reset yet, and the agent reports every five seconds regardless.
    aid = open_one(conn)
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (aid,)).fetchone()
    start = float(acc["starting_balance"])
    check("a bought lineage starts at its starting balance", acc["balance"], start)
    check("...with the day anchored there", acc["daily_start_balance"], start)
    check("...and the moment the books were stated written down",
          acc["books_opened_at"] is not None, True)
    check("...which is what makes the next snapshot answerable",
          fleet.books_are_unproven(conn, aid, acc["books_opened_at"]), True)

    row = _touch(conn, aid, 91_058.0, 91_058.0, now_iso())
    check("the previous account's balance is not this account's",
          row["balance"], start)
    check("...it did not move the day's anchor",
          row["daily_start_balance"], start)
    check("...it did not become the day's low",
          row["day_low_balance"], start)
    check("...and it did not become the peak either", row["peak_balance"], start)
    room = factory.daily_room(conn, row)
    check("nothing has been lost", room["lost"], 0.0)
    check("...and nothing banked", room["banked"], 0.0)
    check("the card says the terminal is showing something else",
          room["awaiting_broker"], True)
    check("...and names the figure, which is the one actionable fact",
          room["unproven_reading"], 91_058.0)

    # The demo comes back to 100,000. That AGREES with the books, so it is an
    # ordinary tick and everything proceeds -- no freeze, no special case.
    row = _touch(conn, aid, start, start, now_iso())
    check("a tick that agrees with the books is folded in", row["balance"], start)
    check("...and nothing is being ignored any more",
          row["unproven_reading"], None)
    check("...so the card stops shouting",
          factory.daily_room(conn, row)["awaiting_broker"], False)
    check("...and the day is still anchored where it opened",
          row["daily_start_balance"], start)

    # ---- and the freeze lifts the moment the account trades -------------
    # A trade is the only thing that can move a balance, so a trade is what
    # makes a reported balance believable.
    factory.ingest(conn, [{"key": "f8801", "kind": "PROP_ORDER_FILLED",
                           "prop_ticket": 8801, "lineage_id": str(aid),
                           "symbol": "XAUUSD", "side": "buy",
                           "price": 4000.0, "sl": 3950.0}], node_id="prop")
    check("a fill proves the terminal is on this account",
          fleet.books_are_unproven(conn, aid, acc["books_opened_at"]), False)
    row = _touch(conn, aid, 97_000.0, 96_000.0, now_iso())
    check("so a real loss lands", row["balance"], 97_000.0)
    check("...and spends the day's allowance",
          factory.daily_room(conn, row)["lost"], 4_000.0)
    check("...and the card stops waiting",
          factory.daily_room(conn, row)["awaiting_broker"], False)

    # ---- the same guard after a PASS, where the stale figure is a GAIN --
    # The pass case anchored at 110,188 and then read a 9.25% loss once the
    # demo came back, which raised a critical against a stage that had never
    # placed a trade. Here the stale tick is simply ignored.
    _touch(conn, aid, 110_188.0, 110_188.0, now_iso())
    hedge_settled(conn, aid, 1000.0)
    assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    stale = _touch(conn, aid, 110_188.0, 110_188.0, now_iso())
    check("after a pass the old stage's balance is ignored too",
          stale["balance"], start)
    check("...so the new stage has its whole allowance",
          factory.daily_room(conn, stale)["left"], round(start * 0.05, 2))
    factory._check_daily(conn, aid)
    check("...and no breach is raised on a stage that has not traded",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "kind='hedge_daily_breach'").fetchone()["n"], 0)
    # The previous stage's pairs do NOT count as proof: `books_are_unproven`
    # asks whether anything has happened SINCE the books were reopened.
    fresh_books = conn.execute(
        "SELECT books_opened_at FROM prop_account WHERE account_id=?",
        (aid,)).fetchone()["books_opened_at"]
    check("a pair from the stage before is not proof of this one",
          fleet.books_are_unproven(conn, aid, fresh_books), True)


def test_a_phase_reset_is_not_a_loss():
    print(chr(10) + "27f. passing a stage does not fail the day")
    conn = fresh()
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21 WHERE firm_id='wb'")
    aid = open_one(conn)

    # eval1 passes at 110,188, which is where the real account 16 was.
    _as_today(conn, aid, daily_start_balance=100_000.0, balance=110_188.0,
              equity=110_188.0, day_low_balance=97_475.0,
              day_low_equity=97_475.0)
    conn.execute("UPDATE prop_account SET peak_balance=110188.0, "
                 "max_drawdown_pct=0.0924 WHERE account_id=?", (aid,))
    hedge_settled(conn, aid, 1000.0)
    r = factory.advance(conn, {"outcome": "passed"}, actor="check")
    check("the stage is advanced", r.get("ok"), True)

    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (aid,)).fetchone()
    start = float(acc["starting_balance"])
    check("the books start again at the stage's opening balance",
          acc["balance"], start)
    check("...equity with them", acc["equity"], start)
    check("...the peak too", acc["peak_balance"], start)
    check("...and the drawdown eval1 ran up is not a fact about eval2",
          acc["max_drawdown_pct"], 0.0)

    # THE ANCHOR. It used to be nulled so the next snapshot would set it -- and
    # the next snapshot is the OLD account's, because the broker has not been
    # reset yet. 16 Oct 2026: it anchored eval2's day at eval1's closing
    # 110,188, the operator put the demo back to 100,000, and the guard called
    # a brand-new stage's day failed by 9.25%.
    check("the day is anchored where the stage opens",
          acc["daily_start_balance"], start)
    check("...and stamped, so a tick cannot re-anchor it",
          acc["day_rollover_date"], fleet.trading_day(now_iso(), 21))
    check("...and the day's worst point is not the last stage's",
          (acc["day_low_balance"], acc["day_low_equity"]), (start, start))

    room = factory.daily_room(conn, acc)
    check("so nothing has been lost today", room["lost"], 0.0)
    check("...nothing is the worst point either", room["worst_lost"], 0.0)
    check("...the day is not breached", room["breached"], False)
    check("...and the whole allowance is there", room["left"],
          round(start * 5.0 / 100.0, 2))
    factory._check_daily(conn, aid)
    check("...so a pass raises no breach",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "kind='hedge_daily_breach'").fetchone()["n"], 0)

    # The stale tick that follows: the broker still reports eval1's balance for
    # a few seconds. It must not read as a loss -- the anchor is BELOW it.
    _touch(conn, aid, 110_188.0, 110_188.0, now_iso())
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (aid,)).fetchone()
    check("a tick from the old account does not move the anchor",
          acc["daily_start_balance"], start)
    factory._check_daily(conn, aid)
    check("...and raises no breach either",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "kind='hedge_daily_breach'").fetchone()["n"], 0)

    # -- and the ladder's reset does the same -----------------------------
    lad = control.account_add(conn, firm_id="wb", login="L-9", server="s",
                              label="ladder", phase="eval1", actor="check")
    assert lad.get("ok", True), lad
    lid = int(lad["account_id"])
    _as_today(conn, lid, daily_start_balance=100_000.0, balance=96_000.0,
              equity=96_000.0, day_low_balance=93_000.0, day_low_equity=93_000.0)
    control.reset_fleet(conn)
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (lid,)).fetchone()
    check("a fleet reset does not carry the morning's worst point over",
          (acc["day_low_balance"], acc["day_low_equity"]),
          (acc["balance"], acc["balance"]))
    check("...and anchors the day where the books now start",
          acc["daily_start_balance"], acc["balance"])
    check("...so the day's worst loss is nothing",
          factory.daily_room(conn, acc)["worst_lost"], 0.0)


def _blow_a_stage(conn, acct, *, lost_pct: float, recovered: float,
                  cost: float = 0.0, refusals: int = 0):
    """One whole stage: the prop loses `lost_pct`, the hedge returns what it
    returns, and the stage settles. Everything `observe_stage_result` reads."""
    start = float(conn.execute(
        "SELECT starting_balance FROM prop_account WHERE account_id=?",
        (acct,)).fetchone()[0])
    hedge_settled(conn, acct, recovered, cost=cost)
    if refusals:
        conn.execute("UPDATE hedge_stage SET refusals=? WHERE account_id=? "
                     "AND closed_at IS NULL", (refusals, acct))
    conn.execute("UPDATE prop_account SET balance=?, equity=? WHERE account_id=?",
                 (start * (1 - lost_pct / 100.0),
                  start * (1 - lost_pct / 100.0), acct))
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]


def test_economics_reports_measurements_and_not_placeholders():
    print(chr(10) + "37. a mean of no observations is not zero")
    conn = fresh(cost_aware_sizing=True)

    # ---- the break-even pass rate needs BOTH branches ------------------
    # `mean([])` returns 0.0, and with nothing graduated that put "a pass is
    # worth nothing" straight into the solve:
    #     p* = (b0 - b) / ((0 - b) - (0 - b0)) = 1.0, exactly, always.
    # The card read "break-even 100.0% -- the hedge wins BELOW this" on a
    # fleet with six blown lineages: the most pessimistic answer there is,
    # manufactured out of missing data.
    for _ in range(3):
        acct = open_one(conn)
        led = hedger.read_ledger(conn, acct)
        hedge_settled(conn, acct, float(led["k_per_percent"]) * 10.0)
        assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    eff = hedger.effectiveness(conn)
    check("three blown lineages are counted", eff["blown"], 3)
    check("...and none has graduated", eff["graduated"], 0)
    check("so the break-even pass rate is not reported at all",
          eff["break_even_pass_rate"], None)
    check("...and neither is a mean over no passes",
          (eff["mean_grad_hedged"], eff["mean_grad_unhedged"]), (None, None))
    check("the blown means ARE reported, because they were observed",
          eff["mean_blown_unhedged"], -600.0)

    # ---- and the recovery quoted on the card is NET --------------------
    # K is grossed up by the friction allowance precisely so that
    # `K x MLL x (1 - phi)` comes to the sunk cost. Quoting `K x remaining`
    # gross overstates it by exactly that allowance -- on a card whose own
    # hint says it should read ~0.
    fr = hedger.Friction.load(conn)
    fr.shortfall, fr.shortfall_samples = 0.06, 4
    fr.save(conn)
    acct = open_one(conn)
    header = factory.state(conn)["lineage"]
    check("K carries the friction allowance", header["friction_allowance"],
          0.6, tol=0.001)
    check("...so a full max-loss recovers the sunk cost, net",
          header["recovered_if_it_fails_now"], 600.0, tol=0.5)
    check("...and the number the design is about reads zero",
          header["net_if_it_fails_now"], 0.0, tol=0.5)


def test_the_recovery_card_counts_what_the_hedge_already_made():
    """**35c. THE CARD WAS QUOTING THE LAST POINT AND DROPPING THE FIRST EIGHT.**

    `recovered_if_it_fails_now` was `K x room-left`, which prices only the
    fall that has NOT happened yet. Every point already given up was paid for
    by a hedge that settled, and that money sits in `stage_hedge_pnl`.

    Account 35 on 4 Nov 2026, 8.99% down against a 9% line with 1,146.76
    banked against 1,167.88 sunk -- the design working -- was drawn as:

        RECOVERED IF IT FAILS NOW    32.44
        NET IF IT FAILS NOW      -1,135.44   "should read ~0"

    **The closer a lineage came to failing, the worse it lied**, and it read
    ~0 only on an untouched account. Both prior checks of this figure opened
    a lineage and read the card, so neither could see it. This one walks the
    account down and settles the hedges that paid for the walk.
    """
    print(chr(10) + "35c. the recovery card counts the money already made")
    conn = fresh()
    aid = open_one(conn)
    led = hedger.read_ledger(conn, aid)
    k = float(led["k_per_percent"])
    sunk = float(led["sunk_cost"])
    fr = hedger.Friction.load(conn)
    phi = max(0.0, fr.shortfall)

    acct = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                        (aid,)).fetchone()
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (acct["firm_id"],)).fetchone()
    mll = hedger.stage_params(conn, firm, acct["phase"]).mll_points
    start = float(acct["starting_balance"])

    # Fall ALMOST the whole way -- the state the card exists for -- and settle
    # the hedges that covered the fall, at what K promised net of friction.
    fallen = mll - 0.25
    down = start * (1 - fallen / 100.0)
    conn.execute("UPDATE prop_account SET balance=?, equity=? WHERE account_id=?",
                 (down, down, aid))
    hedge_settled(conn, aid, k * fallen * (1 - phi))

    L = factory.state(conn)["lineage"]
    check("the account is at the edge of the line",
          round(L["to_max_loss_pct"], 2), 0.25)
    check("the money already made is counted",
          round(L["recovered_banked"], 2), round(k * fallen * (1 - phi), 2))
    check("...and the last quarter point is still priced",
          round(L["recovered_to_come"], 2), round(k * 0.25 * (1 - phi), 2))
    # THE WHOLE POINT. Before the fix this read `K x 0.25 x (1 - phi)`.
    check("so the recovery is the whole fall, not the remainder of it",
          round(L["recovered_if_it_fails_now"], 2), round(sunk, 2), tol=0.5)
    check("...and the number the design is about reads zero AT THE EDGE",
          L["net_if_it_fails_now"], 0.0, tol=0.5)

    # ...and it still reads zero on an untouched lineage, which is the only
    # state the old formula was ever right in.
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]
    open_one(conn)
    fresh_card = factory.state(conn)["lineage"]
    check("an untouched lineage still reads zero",
          fresh_card["net_if_it_fails_now"], 0.0, tol=0.5)
    check("...with nothing banked", fresh_card["recovered_banked"], 0.0)


def test_the_same_transfer_twice_is_questioned():
    """**35d. A CORRECT LEDGER OF A MISTAKE IS STILL A MISTAKE.**

    4 Nov 2026, 00:40: two `hedge_withdrawal` rows of 571.14 on the float,
    fifteen seconds apart, both noted "pull". Both went through -- each on
    its own was legitimate, the float held the money, and the books
    reconciled to the cent afterwards because the money really had moved
    twice. The reconciliation cannot catch this BY DESIGN: it compares the
    book with the broker, and both agreed.

    Nothing is blocked. What is refused is the SILENT repeat.
    """
    print(chr(10) + "35d. the same transfer twice is questioned, not blocked")
    conn = fresh()
    open_one(conn)
    conn.execute("""INSERT INTO hedge_account (hedge_account_id, broker_login,
                        currency, status, first_seen, first_balance)
                    VALUES (1,'474724154','USD','active',?,3000.0)""",
                 (factory.now(),))

    def move(kind, amount, **extra):
        return factory.hedge_movement(
            conn, {"hedge_account_id": 1, "kind": kind, "amount": amount,
                   **extra}, actor="check")

    check("the first funding is recorded", move("funding", 571.14)["ok"], True)
    second = move("funding", 571.14)
    check("...and an identical one seconds later is questioned",
          second["ok"], False)
    check("...naming the row it matches",
          bool(second.get("duplicate", {}).get("flow_id")), True)
    check("...and nothing was written",
          conn.execute("SELECT COUNT(*) n FROM cash_flow "
                       "WHERE kind='hedge_funding'").fetchone()["n"], 1)

    # ANSWERABLE, NOT BLOCKING. The operator says yes and it goes through.
    check("the operator can say it was meant twice",
          move("funding", 571.14, duplicate_ok=True)["ok"], True)
    check("...and then it IS written",
          conn.execute("SELECT COUNT(*) n FROM cash_flow "
                       "WHERE kind='hedge_funding'").fetchone()["n"], 2)

    # A DIFFERENT AMOUNT IS A DIFFERENT DECISION, and so is the other
    # direction: the guard must not argue with ordinary work.
    check("a different amount is not a duplicate",
          move("funding", 400.0)["ok"], True)
    check("...nor is the opposite direction at the same size",
          move("withdrawal", 571.14)["ok"], True)

    # ...and an old one of the same size is just history.
    conn.execute("UPDATE cash_flow SET at_ts=? WHERE kind='hedge_withdrawal'",
                 ((datetime.utcnow() - timedelta(hours=2)).isoformat(),))
    check("an identical transfer hours ago is not questioned",
          move("withdrawal", 571.14)["ok"], True)


def test_a_drift_clears_when_the_books_catch_up():
    print(chr(10) + "36. agreeing is a state, not an event")
    conn = fresh()
    acct = open_one(conn)

    def beat(balance):
        factory.heartbeat(conn, {"role": "hedge", "lineage_id": str(acct),
                                 "session_alive": True, "execute": True,
                                 "broker_login": 474741214, "currency": "USD",
                                 "balance": balance, "equity": balance,
                                 "margin_free": balance}, node_id="hedge-pc-1")

    def drifting():
        return conn.execute(
            "SELECT COUNT(*) n FROM alert WHERE kind='hedge_ledger_drift' "
            "AND cleared_at IS NULL").fetchone()["n"]

    # One heartbeat registers the float; the funding row is what turns its
    # opening figure from a guess into a record.
    beat(3000.0)
    hid = int(factory.hedge_accounts(conn)[0]["hedge_account_id"])
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 3000.0}, actor="check")
    beat(3000.0)
    check("a freshly funded float agrees with its book", drifting(), 0)

    # The broker reports money the books cannot account for. This is the one
    # thing the alert is for, and it needs the balance to have MOVED -- the
    # ledger/balance race makes any other trigger fire on every settled trade.
    beat(3500.0)
    check("money the books cannot explain is raised", drifting(), 1)

    # Now the books catch up: the pair that explains it is ingested. The
    # BALANCE does not move again -- there is nothing left to settle -- so
    # under the old trigger this alert could never be retired, and alert 173
    # on the live box sat open for two days saying so.
    hedge_settled(conn, acct, 500.0)
    beat(3500.0)
    check("...and retired the moment the books explain it", drifting(), 0)

    # A heartbeat with nothing open must not go looking.
    beat(3500.0)
    check("a quiet fleet stays quiet", drifting(), 0)


def test_the_drift_is_offered_as_a_movement_to_record():
    """**36b. THE BOOKS CAN SEE THE TRANSFER NOBODY WROTE DOWN.**

    Recording a transfer is two actions in two systems -- move the money at
    the broker, then describe it here -- and nothing binds the pair. So the
    record can exist without the movement (4 Nov: a funding of 571.14 that
    was never meant, the right amount through the wrong button) or the
    movement without the record (82 `hedge_ledger_drift` alerts).

    `reconcile` has been computing the answer all along and phrasing it as an
    accusation. This asks it as a question instead: the amount is MEASURED
    from the balance rather than typed, and the direction comes from which
    way the balance moved rather than from which button was pressed.

    It OFFERS and never books -- a swap, a correction or an unmeasured pair
    move a balance too.
    """
    print(chr(10) + "36b. the drift, asked as a question")
    conn = fresh()
    acct = open_one(conn)

    def beat(balance):
        factory.heartbeat(conn, {"role": "hedge", "lineage_id": str(acct),
                                 "session_alive": True, "execute": True,
                                 "broker_login": 474741214, "currency": "USD",
                                 "balance": balance, "equity": balance,
                                 "margin_free": balance}, node_id="hedge-pc-1")

    def age_the_drift():
        """The drift has to STAND before it is trusted -- the ledger and the
        balance move seconds apart and a young difference is usually a race
        resolving itself. Backdated here rather than slept through."""
        conn.execute(
            "UPDATE alert SET raised_at=? WHERE kind='hedge_ledger_drift' "
            "  AND cleared_at IS NULL",
            ((datetime.utcnow() - timedelta(minutes=5)).isoformat(),))

    beat(3000.0)
    hid = int(factory.hedge_accounts(conn)[0]["hedge_account_id"])
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 3000.0}, actor="check")
    beat(3000.0)
    check("books that agree offer nothing",
          factory.transfer_offer(conn, hid), None)

    # ---- money LEFT the float and nobody said so -------------------------
    beat(2437.64)                       # 562.36 pulled at the broker
    check("a drift this young is not trusted yet",
          factory.transfer_offer(conn, hid), None)
    age_the_drift()
    o = factory.transfer_offer(conn, hid)
    check("...but one that has stood is offered", bool(o), True)
    check("...as money OUT, because the balance fell",
          o["kind"], "hedge_withdrawal")
    check("...for the amount the broker's own balance says",
          o["amount"], 562.36)
    check("...and recording it would bring the books to the balance",
          o["book_after"], 2437.64)

    # **THE SENTENCE THAT MAKES A WRONG SUGGESTION OBVIOUS.** The float is
    # kept at 3,000 and this pull does not land there, so it must not claim
    # it does.
    check("the float's house level is carried", o["float_target"], 3000.0)
    check("...and this one does NOT land on it", o["lands_on_target"], False)

    # ---- and it is still the operator who writes it ----------------------
    r = factory.hedge_movement(conn, {"hedge_account_id": hid,
                                      "kind": "withdrawal",
                                      "amount": o["amount"]}, actor="check")
    check("the offer is recorded through the ordinary path", r["ok"], True)
    beat(2437.64)
    check("...and the books agree afterwards", r["drift"], 0.0)
    check("...so nothing is offered any more",
          factory.transfer_offer(conn, hid), None)

    # ---- the other direction ---------------------------------------------
    # Money ARRIVING is the same question with the sign reversed, and the
    # 4 Nov error was a direction error, so it is worth its own assertion.
    beat(3000.0)
    age_the_drift()
    o2 = factory.transfer_offer(conn, hid)
    check("money arriving is offered as capital IN",
          o2["kind"], "hedge_funding")
    check("...for what the balance gained", o2["amount"], 562.36)
    check("...and this one DOES land on the float you keep",
          o2["lands_on_target"], True)


def test_the_next_step_is_named_on_every_path():
    """**36c. THE TURNAROUND, WRITTEN DOWN INSTEAD OF REMEMBERED.**

    Settle the attempt, pull the hedge profit back, reset the account at the
    broker, buy the next challenge. Four steps across three systems, twenty
    times in three weeks, and the dashboard owned three of them behind four
    buttons that looked identical whether it was their turn or not.

    `next_step` is the one place that answers it; the header badge and every
    button glow read that list, so a path added later is one entry rather
    than a condition copied into three renderers that drift apart.

    **EVERY BRANCH IS WALKED HERE**, because each one only runs when
    something needs doing -- so the first time an untested branch is read is
    the first time it matters. Three of them held a `%,.2f`, which is not
    valid %-formatting and raises ValueError, and nothing would have touched
    them until the day an account hit its target.
    """
    print(chr(10) + "36c. the next step is named on every path")
    conn = fresh()
    pol = hedger.policy(conn)

    def steps():
        return factory.state(conn)["next_step"]

    def ids():
        return [x["id"] for x in steps()]

    def one(sid):
        return next((x for x in steps() if x["id"] == sid), None)

    # ---- nothing on the line, and no float either ------------------------
    check("with nothing running, the step is to buy one",
          ids(), ["buy_challenge"])
    check("...and it names the button to press",
          one("buy_challenge")["button"], "btn-factory-open")

    # ---- THE TRANSFER FOLLOWS THE ENDING, NOT THE FLOAT'S LEVEL ---------
    #
    # The first version of this asked "is the book above or below
    # `hedge_float_target`" and offered a pull or a top-up either way. That
    # is not this system: it would nag to drain the float mid-cycle over
    # three dollars and ask for capital nobody has earned.
    #
    # The ledger states the real rule, eight closings for eight: a challenge
    # FAILS, so the hedge has been paid for the fall and that profit buys the
    # next challenge; a funded account PAYS OUT, so there is new money and
    # some goes back into the float. Each move follows its ending by under a
    # minute, and nothing moves at any other time.
    def beat(balance):
        factory.heartbeat(conn, {"role": "hedge", "session_alive": True,
                                 "execute": True, "broker_login": 474741214,
                                 "currency": "USD", "balance": balance,
                                 "equity": balance, "margin_free": balance},
                          node_id="hedge-pc-1")

    beat(3000.0)
    hid = int(factory.hedge_accounts(conn)[0]["hedge_account_id"])
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 3000.0,
                                  "duplicate_ok": True}, actor="check")
    beat(3000.0)
    check("a float on its level asks for nothing", ids(), ["buy_challenge"])

    # **A FAT FLOAT IS NOT A REASON TO MOVE MONEY.** Nothing has ended, so
    # there is nothing to pull -- this is the assertion the old shape failed.
    beat(3600.0)
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 600.0,
                                  "duplicate_ok": True}, actor="check")
    beat(3600.0)
    check("a float above its level, with nothing ended, is left alone",
          ids(), ["buy_challenge"])

    # ...and a thin one is not a reason either. The float is topped up out of
    # a payout, not out of nothing between attempts.
    factory.hedge_movement(conn, {"hedge_account_id": hid,
                                  "kind": "withdrawal", "amount": 1100.0,
                                   "duplicate_ok": True},
                           actor="check")
    beat(2500.0)
    check("a thin float, with nothing ended, is still left alone",
          ids(), ["buy_challenge"])

    # ---- a challenge FAILS: the hedge profit comes back ------------------
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 500.0,
                                  "duplicate_ok": True}, actor="check")
    beat(3000.0)
    aid_b = open_one(conn)
    hedge_settled(conn, aid_b, 562.36)
    beat(3562.36)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]
    check("a failed challenge calls for the hedge profit",
          ids(), ["pull_profit", "buy_challenge"])
    check("...naming the withdraw button",
          one("pull_profit")["button"], "btn-hedge-withdraw")
    check("...and buying drops behind it",
          one("buy_challenge")["urgency"], "soon")
    check("...with the profit, not the gap to a round number",
          "562.36" in one("pull_profit")["what"], True)
    check("...and it says which attempt it came from",
          ("Attempt " + str(aid_b)) in one("pull_profit")["what"], True)

    # **RECORDING IT CLEARS IT.** The question is "has the move this ending
    # calls for been made", which stops asking the moment it has -- rather
    # than "is the book on a round number", which never does.
    factory.hedge_movement(conn, {"hedge_account_id": hid,
                                  "kind": "withdrawal", "amount": 562.36,
                                   "duplicate_ok": True},
                           actor="check")
    beat(3000.0)
    check("recording the pull retires the step", ids(), ["buy_challenge"])

    # ---- and a PAYOUT is the only thing that funds the float -------------
    aid_p = open_one(conn)
    conn.execute("UPDATE prop_account SET phase='funded', status='funded' "
                 "WHERE account_id=?", (aid_p,))
    hedger.start_stage(conn, aid_p, stage="funded")
    assert factory.graduate(conn, {}, actor="check")["ok"]
    # The float is below its level and an account has just paid out, which is
    # the one time capital goes back in.
    factory.hedge_movement(conn, {"hedge_account_id": hid,
                                  "kind": "withdrawal", "amount": 500.0,
                                   "duplicate_ok": True},
                           actor="check")
    beat(2500.0)
    check("a payout is what funds the float",
          ids(), ["top_up_float", "buy_challenge"])
    check("...naming the fund button",
          one("top_up_float")["button"], "btn-hedge-fund")
    check("...and saying the payout is where the capital came from",
          "paid out" in one("top_up_float")["what"], True)
    factory.hedge_movement(conn, {"hedge_account_id": hid, "kind": "funding",
                                  "amount": 500.0,
                                  "duplicate_ok": True}, actor="check")
    beat(3000.0)
    check("recording the top-up retires that one too",
          ids(), ["buy_challenge"])

    # ---- an attempt at its target ---------------------------------------
    aid = open_one(conn)
    acct = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                        (aid,)).fetchone()
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (acct["firm_id"],)).fetchone()
    p = hedger.stage_params(conn, firm, acct["phase"])
    start = float(acct["starting_balance"])
    check("a fresh attempt asks for nothing", ids(), [])

    up = start * (1 + p.target_points / 100.0)
    _as_today(conn, aid, balance=up, equity=up,
              day_low_balance=up, day_low_equity=up,
              daily_start_balance=start)
    check("at target, the stage is booked", ids(), ["book_stage"])
    check("...with the UP button named",
          one("book_stage")["button"], "btn-factory-passed")

    # ---- and one at its fail line ---------------------------------------
    # FAILURE WINS A TIE, so this must replace the target step rather than
    # join it -- an account can be past both lines at once.
    margin = float(pol["lineage_dead_margin_pct"])
    down = start * (1 - (p.mll_points - margin / 2.0) / 100.0)
    _as_today(conn, aid, balance=down, equity=down,
              day_low_balance=down, day_low_equity=down,
              daily_start_balance=start)
    # ...and the day is gone too, because this drop is 8.875% against a 5%
    # daily allowance. Both are true, and they are DIFFERENT KINDS of true:
    # the fail line is this host's own books and is permanent, the daily line
    # is rebuilt from terminal ticks and is the firm's to judge. So the
    # advisory rides along BELOW the settle step rather than replacing it or
    # being hidden by it.
    check("inside the dead margin, the attempt is settled",
          ids(), ["settle_blown", "day_breached"])
    check("...settling comes FIRST", ids()[0], "settle_blown")
    check("...with the DOWN button named",
          one("settle_blown")["button"], "btn-factory-blown")
    check("...and the day's advisory names NO button, because nothing on "
          "this page settles a day", one("day_breached")["button"], None)

    # ---- a FUNDED account pays out; it does not advance ------------------
    conn.execute("UPDATE prop_account SET phase='funded', status='funded' "
                 "WHERE account_id=?", (aid,))
    hedger.start_stage(conn, aid, stage="funded")
    pf = hedger.stage_params(conn, firm, "funded")
    up2 = start * (1 + pf.target_points / 100.0)
    _as_today(conn, aid, balance=up2, equity=up2,
              day_low_balance=up2, day_low_equity=up2,
              daily_start_balance=start)
    check("a funded account at its target takes the payout",
          ids(), ["take_payout"])
    check("...with the money bag named, not the UP button",
          one("take_payout")["button"], "btn-factory-graduate")

    # ---- the broker has not been reset yet -------------------------------
    # Ranked above everything: until it clears, no figure on the card is a
    # reading. See `fleet.roll_the_day`.
    conn.execute("UPDATE prop_account SET unproven_reading=? "
                 "WHERE account_id=?", (up2 + 5000.0, aid))
    first = steps()[0]
    check("an unreset broker outranks even a payout",
          first["id"], "broker_reset")
    check("...and names no button, because the fix is at the broker",
          first["button"], None)
    check("...the payout is still listed behind it",
          "take_payout" in ids(), True)


def test_k_learns_what_the_hedge_actually_paid():
    print(chr(10) + "35. the parts list is not the bill")
    # 12-16 Oct 2026. Six settled stages returned 2,902.54 against the
    # 3,135.24 K promised -- 94% of an arithmetic that promises 100%, and
    # -478.88 of real money. `lam` prices commission; `lam_basis` prices the
    # gap between the two ENTRY fills. Neither priced the exit, which crosses
    # the spread again, nor either leg filling away from its quote.
    conn = fresh(cost_aware_sizing=True)
    fr = hedger.Friction.load(conn)
    check("a fleet with no history allows nothing, exactly as before",
          fr.per_unit_k(hedger.stage_params(
              conn, conn.execute("SELECT * FROM firm").fetchone(), "eval1"),
              cost_aware=True, include_basis=True, max_share=0.5), 0.0)

    # A stage that lost its whole 10% and returned 94% of the promise.
    acct = open_one(conn)
    led = hedger.read_ledger(conn, acct)
    k0 = float(led["k_per_percent"])
    check("the first K knows nothing of friction", k0, 60.0)
    _blow_a_stage(conn, acct, lost_pct=10.0, recovered=k0 * 10.0 * 0.94)

    fr = hedger.Friction.load(conn)
    check("the outcome was measured", fr.shortfall_samples, 1)
    check("...at what it actually cost", fr.shortfall, 0.06, tol=0.001)

    # And the next attempt is sized to cover it. a = phi x MLL = 0.6 points,
    # so K = 600/(10 - 0.6) = 63.83 -- and 63.83 x 10 x 0.94 = 600.00, which
    # is the whole point: a full max-loss returns the sunk cost exactly.
    # `carried_in=0` isolates the estimator: this lineage opens on its fee
    # alone, so `k1` prices the measured friction RATE and nothing else. With
    # the carry left to default it would also be covering account `acct`'s
    # 36.00 of unrecovered sunk and 63.83 would read 67.66 -- a true figure
    # answering a different question.
    second = open_one(conn, carried_in=0)
    led2 = hedger.read_ledger(conn, second)
    k1 = float(led2["k_per_percent"])
    check("the next K covers it", k1, 600.0 / (10.0 - 0.6), tol=0.01)
    check("...so a full max-loss now returns the fee, not 94% of it",
          k1 * 10.0 * 0.94, 600.0, tol=0.5)
    check("and the allowance is the measured one, not the parts one",
          float(led2["friction_allowance"]), 0.6, tol=0.01)

    # -- a refusal makes the stage unreadable, not merely noisy -------------
    # Live stage 5: one prop trade went unhedged, so the prop balance moved
    # with nothing opposite it. The ratio that falls out is about the refusal.
    before = hedger.Friction.load(conn).shortfall
    _blow_a_stage(conn, second, lost_pct=10.0, recovered=k1 * 10.0 * 0.5,
                  refusals=1)
    check("a stage with a refusal teaches nothing",
          hedger.Friction.load(conn).shortfall, before, tol=1e-9)

    # -- and a stage that barely moved is not a measurement ----------------
    third = open_one(conn, carried_in=0)
    k2 = float(hedger.read_ledger(conn, third)["k_per_percent"])
    before = hedger.Friction.load(conn).shortfall
    _blow_a_stage(conn, third, lost_pct=0.2, recovered=k2 * 0.2 * 0.5)
    check("a stage that hardly moved is too small a denominator to divide by",
          hedger.Friction.load(conn).shortfall, before, tol=1e-9)

    # -- the cap still holds -----------------------------------------------
    fr = hedger.Friction.load(conn)
    fr.shortfall, fr.shortfall_samples = 0.95, 9
    p = hedger.stage_params(conn, conn.execute("SELECT * FROM firm").fetchone(),
                            "eval1")
    check("an absurd estimate is still capped at half the max-loss line",
          fr.per_unit_k(p, cost_aware=True, include_basis=True, max_share=0.5),
          5.0)
    # Favourable slippage must be allowed to pull it DOWN, or every reading
    # biases upward -- but it can never make the allowance negative.
    fr.shortfall, fr.shortfall_samples = -0.05, 9
    check("...and a lucky fleet is allowed nothing rather than less than nothing",
          fr.per_unit_k(p, cost_aware=True, include_basis=True, max_share=0.5),
          0.0)


def test_an_alert_does_not_outlive_its_condition():
    print(chr(10) + "34. A refusal ends, and a closed account raises nothing")
    conn = fresh()
    aid = open_one(conn)

    def open_keys():
        return {r["dedupe_key"] for r in conn.execute(
            "SELECT dedupe_key FROM alert WHERE cleared_at IS NULL").fetchall()}

    # -- the refusal that ends because the prop trade ends ----------------
    # 16 Oct 2026: the hedge terminal dropped its IPC link mid-send, the prop
    # position was closed three minutes later, and the critical was still
    # ringing four hours after that -- because a refused pair never receives a
    # HEDGE_CLOSED. There is no hedge to close.
    factory.ingest(conn, [{"kind": "HEDGE_REFUSED", "prop_ticket": 777,
                          "lineage_id": str(aid), "source_role": "hedge",
                          "reason": "send failed: IPC recv failed",
                          "key": "HEDGE_REFUSED:777"}], node_id="hedge-1")
    check("a refusal is critical, because the prop trade is unhedged",
          "hedge_refused:777" in open_keys(), True)

    factory.ingest(conn, [{"kind": "PROP_CLOSED", "prop_ticket": 777,
                          "lineage_id": str(aid), "source_role": "prop",
                          "key": "PROP_CLOSED:777"}], node_id="prop-1")
    check("the prop trade closing ends the exposure",
          "hedge_refused:777" in open_keys(), False)
    row = conn.execute("SELECT * FROM alert WHERE dedupe_key='hedge_refused:777'"
                       ).fetchone()
    check("...and the row survives as the record of it",
          row["cleared_at"] is not None and row["raised_at"] is not None, True)
    # THE PAIR KEEPS ITS STATE. `hedge_stage.refused` counts these rows, so
    # rewriting the state to quieten an alarm would destroy the evidence that
    # the alarm was right.
    check("the pair is still on the books as refused",
          conn.execute("SELECT state FROM hedge_position WHERE prop_ticket=777"
                       ).fetchone()["state"], "refused")

    # -- or because the retry lands ---------------------------------------
    # The agent drains its queue: a `send failed` followed by a HEDGE_PLACED on
    # the same ticket is an ordinary sequence, not a contradiction.
    factory.ingest(conn, [{"kind": "HEDGE_REFUSED", "prop_ticket": 778,
                          "lineage_id": str(aid), "source_role": "hedge",
                          "reason": "send failed", "key": "HEDGE_REFUSED:778"}],
                   node_id="hedge-1")
    check("a second refusal is raised on its own ticket",
          "hedge_refused:778" in open_keys(), True)
    factory.ingest(conn, [{"kind": "HEDGE_PLACED", "prop_ticket": 778,
                          "lineage_id": str(aid), "source_role": "hedge",
                          "hedge_ticket": 9001, "symbol": "XAUUSD",
                          "side": "buy", "volume": 0.1, "price": 4000.0,
                          "key": "HEDGE_PLACED:778"}], node_id="hedge-1")
    check("a hedge that lands late ends the refusal",
          "hedge_refused:778" in open_keys(), False)
    check("...and the pair is open", conn.execute(
        "SELECT state FROM hedge_position WHERE prop_ticket=778"
        ).fetchone()["state"], "open")

    # -- and a closed account raises nothing at all -----------------------
    # `factory_breach` is keyed per account and was cleared by nothing, so a
    # lineage settled and replaced days ago went on holding `/health` at
    # `degraded` and feeding the channel's escalation.
    factory.ingest(conn, [{"kind": "PROP_ACCOUNT_DISABLED", "lineage_id": str(aid),
                          "source_role": "prop", "reason": "max loss",
                          "key": "DISABLED:1"}], node_id="prop-1")
    factory.ingest(conn, [{"kind": "HEDGE_REFUSED", "prop_ticket": 779,
                          "lineage_id": str(aid), "source_role": "hedge",
                          "reason": "send failed", "key": "HEDGE_REFUSED:779"}],
                   node_id="hedge-1")
    check("a breach and a live refusal are both open",
          {f"factory_breach:{aid}", "hedge_refused:779"} <= open_keys(), True)

    settled = factory.advance(conn, {"outcome": "blown"}, actor="check")
    check("the lineage settles", settled.get("ok"), True)
    # `lineage_shortfall` is the ONE condition that deliberately outlives the
    # account, so it is excluded here and asserted on its own below. Settling
    # clears what belonged to the lineage -- a breach or a refusal on a corpse
    # is nothing to act on -- but what the hedge failed to return is money the
    # NEXT lineage has to walk in owing, and clearing it with the account is
    # exactly how $37.82 went missing on this box on 17 Nov.
    # Pair 778 was still open when it blew, so the one condition that MAY
    # remain is that its cover is settling -- and that one ends when the
    # mirror reports closed, which is the whole of what it waits for.
    check("...and the closed account has no open condition but its cover",
          [k for k in open_keys()
           if (k.endswith(f":{aid}") and not k.startswith("lineage_shortfall:")
               and not k.startswith("lineage_cover_settling:"))
           or k == "hedge_refused:779"], [])
    check("...the cover it left in the market is said to be settling",
          f"lineage_cover_settling:{aid}" in open_keys(), True)
    factory.ingest(conn, [{"kind": "HEDGE_CLOSED", "prop_ticket": 778,
                          "lineage_id": str(aid), "source_role": "hedge",
                          "hedge_ticket": 9001, "profit": 0.0,
                          "exec_cost": 0.0, "close_price": 4000.0,
                          "reason": "lineage ended",
                          "extra": {"pnl_source": "deal"},
                          "key": "HEDGE_CLOSED:778"}], node_id="hedge-1")
    check("...and that ends when the mirror reports closed",
          f"lineage_cover_settling:{aid}" in open_keys(), False)
    shortfall = [a for a in safety.open_alerts(conn)
                 if a["kind"] == "lineage_shortfall"]
    net = float(settled.get("net_result") or 0.0)
    check("a lineage that settled short says so, and survives the settlement",
          bool(shortfall), net < -0.005)
    if shortfall:
        check("...naming what the next lineage must carry in",
              round(json.loads(shortfall[0]["detail"])["unrecovered"], 2),
              round(-net, 2))
    check("...so health is not permanently degraded",
          [a for a in safety.open_alerts(conn, "critical")
           if a["account_id"] == aid], [])


def test_the_ladder_cannot_reach_the_factorys_account():
    print(chr(10) + "32. The ladder's controls do not operate the factory's account")
    conn = fresh()

    # A LADDER account and a FACTORY account, in the same table, under the same
    # firm -- which is the whole situation. The ladder's is added the way the
    # fleet page adds one; the factory's is bought through `open_lineage`, so
    # the only thing that distinguishes them is the hedge ledger.
    ladder = control.account_add(conn, firm_id="wb", login="L-1", server="s",
                                 label="ladder", phase="eval1", actor="check")
    assert ladder.get("ok", True), ladder
    lad = int(ladder["account_id"])
    fac = open_one(conn)

    check("the factory's account is recognised as its own",
          fleet.is_factory_account(conn, fac), True)
    check("...and the ladder's is not",
          fleet.is_factory_account(conn, lad), False)

    # -- routing ----------------------------------------------------------
    # A policy, because `evaluate` needs one. One seat per level keeps the
    # arithmetic trivial: whoever is seated is the whole fleet.
    pol = control.policy_set(conn, {
        "eval1_seats": 1, "eval1_stagger_trades": 1,
        "eval1_rotation_on_trades": 1, "eval1_rotation_off_trades": 0,
        "eval2_seats": 1, "eval2_stagger_trades": 1,
        "eval2_rotation_on_trades": 1, "eval2_rotation_off_trades": 0,
        "funded_seats": 1, "funded_stagger_trades": 1,
        "funded_rotation_on_trades": 1, "funded_rotation_off_trades": 0,
        "eval_p1_risk_pct": 1.0, "eval_p2_risk_pct": 1.0, "funded_risk_pct": 1.0,
        "loss_risk_multiplier": 1.0, "max_risk_pct": 2.0,
    }, actor="check")
    assert pol.get("ok", True), pol

    # **THE FACTORY'S ACCOUNT IS A CANDIDATE NOW, AND IT USED TO BE
    # EXCLUDED FROM THE QUERY.**
    #
    # The exclusion was right while the hedge agent could not see slave-EA
    # fills. With the prop agent on that terminal it can, so the rule is a
    # CONDITION -- and the condition is what this asserts, in both
    # directions. Nothing is watching it yet, so it is offered the signal and
    # refused by name.
    init_risk(conn)

    def verdict_for(acct):
        for v in router.evaluate(conn, 0, router.current_policy(conn),
                                 False, None):
            if v["account_id"] == acct:
                return v
        return None

    check("the ladder's account is a routing candidate",
          verdict_for(lad) is not None, True)
    fv = verdict_for(fac)
    check("and so is the factory's, where it used to be excluded outright",
          fv is not None, True)
    check("...though with no terminal bound it still receives nothing",
          fv["reason"], router.SKIP_NODE_UNBOUND)

    # ---- wire it up the way the runbook says ----------------------------
    # credentials, then the agents, then the slave. In that order, because
    # `node_bind` refuses while nothing is watching -- which is the whole
    # point of the condition.
    control.account_credentials(conn, fac, login="777111", server="s",
                                actor="check")
    for role, node in (("prop", "prop-pc-1"), ("hedge", "hedge-pc-1")):
        factory.heartbeat(conn, {"role": role, "session_alive": True,
                                 "execute": True, "broker_login": 777111,
                                 "currency": "USD", "balance": 100000.0,
                                 "equity": 100000.0, "margin_free": 100000.0},
                          node_id=node)
    fleet.register_node(conn, "slave-f", "slave", "test", now_iso())
    bound = control.node_bind(conn, "slave-f", fac, actor="check")
    check("a slave can be bound once the prop agent is on it",
          bound.get("ok", True), True)
    # Nothing is routed to anything until it has reported since the process
    # started -- a restart must not re-issue an hour of stale signals. Both
    # accounts need one, and the factory's is no exception.
    safety.mark_boot(conn)
    for acct in (lad, fac):
        conn.execute("""INSERT INTO reconciliation (account_id, at_ts,
                            our_balance, broker_balance, balance_delta,
                            our_open_count, broker_open_count, orphan_count,
                            verdict, detail)
                        VALUES (?,?,100000,100000,0,0,0,0,'match','check')""",
                     (acct, now_iso()))

    fv = verdict_for(fac)
    check("and then the factory's account copies", fv["decision"], "copy")
    check("...with NO seat, because it never needed one",
          fv["seat_index"], None)
    check("...and no rotation slot either", fv["rotation_offset"], None)
    check("...sized off its own risk percent",
          fv["computed_risk_pct"] is not None, True)

    # ---- and the moment the agent wanders off, it stops ------------------
    factory.heartbeat(conn, {"role": "prop", "session_alive": True,
                             "execute": True, "broker_login": 999999,
                             "currency": "USD", "balance": 100000.0,
                             "equity": 100000.0, "margin_free": 100000.0},
                      node_id="prop-pc-1")
    fv = verdict_for(fac)
    check("a prop agent on the WRONG login stops the copying",
          fv["reason"], router.SKIP_FACTORY_UNWATCHED)
    check("...and says which login it is actually on",
          "999999" in str(fv.get("detail", "")), True)
    # Put it back, so the rest of this test runs against a watched account.
    factory.heartbeat(conn, {"role": "prop", "session_alive": True,
                             "execute": True, "broker_login": 777111,
                             "currency": "USD", "balance": 100000.0,
                             "equity": 100000.0, "margin_free": 100000.0},
                      node_id="prop-pc-1")

    # The ghost column is the same function, so the calendar's fault tally
    # cannot disagree with what was just asserted.
    check("...and the forecast the calendar draws agrees",
          fac in {v["account_id"]
                  for v in router.forecast(conn)["verdicts"]},
          True)

    # -- the five verbs ---------------------------------------------------
    # Each refusal names the door that IS correct. The assertion is on the
    # refusal, not on its wording, but the wording is why this is usable.
    seated = control.seat(conn, fac, "eval1", actor="check")
    check("seat it -> refused", seated.get("ok"), False)
    check("...and the refusal names the Factory tab",
          "Factory tab" in str(seated.get("error", "")), True)

    # Binding is no longer one of the refusals -- it is the switch that turns
    # copying on, and it was exercised above. Two refusals survive around it.
    fleet.register_node(conn, "slave-x", "slave", "test", now_iso())
    second = control.node_bind(conn, "slave-x", fac, actor="check")
    check("a SECOND terminal on it -> refused, as on any account",
          second.get("ok"), False)
    check("...because two terminals double every trade",
          "double every trade" in str(second.get("error", "")), True)

    # ...and the one this plan added: binding to an account NOTHING is
    # watching would recreate the original fault exactly -- the copier
    # trading a hedged account whose fills nobody mirrors.
    conn.execute("UPDATE node SET account_id=NULL WHERE node_id='slave-f'")
    conn.execute("UPDATE factory_heartbeat SET session_alive=0 "
                 "WHERE role='prop'")
    bound = control.node_bind(conn, "slave-x", fac, actor="check")
    check("binding a slave while the prop terminal is down -> refused",
          bound.get("ok"), False)
    check("...and the refusal says to point the agent at it first",
          "prop agent" in str(bound.get("error", "")), True)
    conn.execute("UPDATE factory_heartbeat SET session_alive=1 "
                 "WHERE role='prop'")
    # ...and put its terminal back, because the fleet has to be HEALTHY for
    # the forecast assertion at the end of this test: an account left unbound
    # here would show up there as the very fault that assertion exists to
    # prove has gone.
    back = control.node_bind(conn, 'slave-f', fac, actor='check')
    check('...and it binds again once the terminal is up', back.get('ok'), True)

    moved = control.promote(conn, fac, "eval2", actor="check")
    check("record a pass on it -> refused", moved.get("ok"), False)
    check("...and it points at the call that re-freezes K",
          "freezes a new K" in str(moved.get("error", "")), True)
    check("...so its phase did not move",
          conn.execute("SELECT phase FROM prop_account WHERE account_id=?",
                       (fac,)).fetchone()["phase"], "eval1")

    shut = control.account_close(conn, fac, "blown", actor="check")
    check("close the evaluation -> refused", shut.get("ok"), False)
    gone = control.account_delete(conn, fac, confirm=str(fac), actor="check")
    check("delete it permanently -> refused", gone.get("ok"), False)
    check("...and the hedge ledger is still there",
          conn.execute("SELECT COUNT(*) n FROM hedge_ledger WHERE account_id=?",
                       (fac,)).fetchone()["n"], 1)

    # -- and the ladder still works, which is the other half of the rule ---
    ok_seat = control.seat(conn, lad, "eval1", actor="check")
    check("the ladder's account still seats", ok_seat.get("ok"), True)
    ok_bind = control.node_bind(conn, "slave-x", lad, actor="check")
    check("...and still binds a terminal", ok_bind.get("ok"), True)

    # AND NOW THE NUMBER THE OPERATOR ACTUALLY SEES. With the ladder bound,
    # every seated account has a terminal, so a healthy fleet must forecast
    # ZERO `no terminal bound` faults. On the live fleet this read a permanent
    # amber `3x no terminal bound` -- accounts 13, 14 and 15, none of which the
    # copier was ever going to reach. A warning that is always on is a warning
    # nobody reads.
    faults = {f["reason"] for f in router.forecast(conn)["verdicts"]
              if f["decision"] == "skip"}
    check("a healthy fleet forecasts no `node_unbound` at all",
          router.SKIP_NODE_UNBOUND in faults, False)

    # -- the factory's OWN doors are not locked ---------------------------
    # `advance` settles the lineage and then closes it through the very
    # function that just refused. If `allow_factory` were missing anywhere,
    # this is where it would show up.
    hedge_settled(conn, fac, 0.0)
    blown = factory.advance(conn, {"outcome": "blown"}, actor="check")
    check("the factory can still settle its own lineage", blown.get("ok"), True)
    check("...and the account is closed",
          conn.execute("SELECT closed_at IS NOT NULL c FROM prop_account "
                       "WHERE account_id=?", (fac,)).fetchone()["c"], 1)

    # A SETTLED lineage is still the factory's. Its hedge ledger is the record
    # of what the hedge paid, and the account is retired -- not a free seat.
    check("a settled lineage is still not seatable",
          control.seat(conn, fac, "eval1", actor="check").get("ok"), False)


def test_a_hand_written_hedge_account_cannot_be_hedged_on():
    print(chr(10) + "33. a hedge account written down before its agent exists")
    conn = fresh()
    acct = open_one(conn)

    r = factory.hedge_account_create(
        conn, {"broker_login": "9001", "label": "Second float",
               "broker": "Exness", "currency": "usd"}, actor="check")
    check("it can be written down", r["ok"], True)
    hid = int(r["hedge_account_id"])

    row = conn.execute("SELECT * FROM hedge_account WHERE hedge_account_id=?",
                       (hid,)).fetchone()
    check("...as DISCOVERED, never active", row["status"], "discovered")
    check("...with no terminal behind it", row["node_id"], None)
    check("...and no heartbeat behind it", row["last_seen"], None)
    check("...currency is normalised", row["currency"], "USD")

    view = next(a for a in factory.hedge(conn)["accounts"]
                if a["hedge_account_id"] == hid)
    check("the page is told it is unclaimed", view["unclaimed"], True)

    # THE GUARD THAT MATTERS. Active is where hedges are SENT, so pointing it
    # at a login no agent holds would leave every prop position after it
    # unmirrored while the page showed a healthy active account.
    made = factory.hedge_account_save(
        conn, {"hedge_account_id": hid, "status": "active"}, actor="check")
    check("it cannot be made the ACTIVE account", made.get("ok"), False)
    check("...and the refusal says what to do",
          "hedge agent" in str(made.get("reason", "")), True)
    check("...so it is still discovered",
          conn.execute("SELECT status FROM hedge_account WHERE hedge_account_id=?",
                       (hid,)).fetchone()["status"], "discovered")

    # Labelling it is fine -- that is the half a human knows.
    named = factory.hedge_account_save(
        conn, {"hedge_account_id": hid, "label": "Float B"}, actor="check")
    check("but it can still be labelled", named.get("ok"), True)

    # One login, one row. The whole point of matching on the login is that an
    # agent starting later ADOPTS this row rather than making a second.
    again = factory.hedge_account_create(
        conn, {"broker_login": "9001"}, actor="check")
    check("the same login is refused a second row", again.get("ok"), False)

    factory.heartbeat(conn, {"role": "hedge", "lineage_id": str(acct),
                             "session_alive": True, "execute": True,
                             "broker_login": "9001", "currency": "USD",
                             "balance": 2500.0, "equity": 2500.0,
                             "margin_free": 2500.0}, node_id="hedge-pc-2")
    check("one hedge account, not two",
          conn.execute("SELECT COUNT(*) n FROM hedge_account "
                       "WHERE broker_login='9001'").fetchone()["n"], 1)
    claimed = conn.execute("SELECT * FROM hedge_account WHERE hedge_account_id=?",
                           (hid,)).fetchone()
    check("...the agent ADOPTED the row that was written by hand",
          claimed["node_id"], "hedge-pc-2")
    check("...carrying the balance it read off the terminal",
          claimed["balance"], 2500.0)
    check("...and the label a person gave it survives", claimed["label"], "Float B")
    view = next(a for a in factory.hedge(conn)["accounts"]
                if a["hedge_account_id"] == hid)
    check("...so it is no longer unclaimed", view["unclaimed"], False)

    # ...and NOW it may be the one hedges are sent to.
    check("a claimed account can be made active",
          factory.hedge_account_save(
              conn, {"hedge_account_id": hid, "status": "active"},
              actor="check").get("ok"), True)

    check("a create with no login is refused",
          factory.hedge_account_create(conn, {}, actor="check").get("ok"), False)


def test_the_float_is_measured_against_what_it_carries():
    """**F1, THE WORST OF THE FOURTEEN: THE HEDGE FLOAT COULD NOT CARRY THE
    HEDGES IT WAS BEING TOLD TO PLACE, AND NOTHING WAS LOOKING.**

    27 Oct 2026: hedge equity $1,362.48, one open lot of XAUUSDr,
    `max_hedge_lots` 6.0. One lot of gold is 100 oz -- $100 of P&L per $1.00
    of gold -- so that is **$13.62 of adverse movement to zero**, in a session
    whose own prop entries spanned 4002.49 -> 4057.03, $54.54. At the policy
    ceiling it is $2.27.

    `size_hedge` capped on `min(spec.max_lot, max_hedge_lots)`: a broker limit
    and a typed-in number. `equity` and `margin_free` were reported on every
    heartbeat, stored in this table, and read by NOTHING -- and the preflight
    row literally called "can the hedge account carry it" printed the equity
    and the factor side by side with `check(..., True, ...)`, passing
    unconditionally.

    Why it is the worst one: the hedge loses money exactly when the prop
    account WINS, so the float is drained by a prop winning streak -- the
    scenario nobody is watching for trouble in. And a liquidation closes every
    hedge at once, so `PairGuard` branch 2 fires for every pair together and
    the sunk-cost recovery goes with the money.
    """
    print("\n23d. the float is measured against what it carries")
    conn = fresh(hedge_capacity_excursion=15.0,
                 hedge_capacity_equity_share=0.80)
    aid = open_one(conn)
    conn.execute("UPDATE factory_policy SET execute=1, require_confirm=0")

    def beat(**facts):
        body = {"node_id": "hedge-1", "role": "hedge", "lineage_id": str(aid),
                "session_alive": 1, "execute": 1, "at": _ago(1),
                "trade_allowed": True, "balance": 1400.0, "equity": 1362.48,
                "margin_free": 1159.64, "leverage": 2000,
                "margin_level": 670.0, "margin_priced": True,
                "margin_per_prop_lot": 203.0, "prop_lots_affordable": 2.85,
                "effective_leverage": 2000, "margin_source": "server",
                "margin_accepted": True, "lots_per_prop_lot": 0.2020,
                "symbol_map": {"XAUUSD": "XAUUSDr"},
                # One lot of gold open: 100 units of P&L per $1.00 of price.
                "open_hedge_lots": 1.0, "open_value_per_dollar": 100.0,
                "dollars_to_zero": 13.62}
        body.update(facts)
        factory.heartbeat(conn, body, node_id="hedge-1")

    beat()
    cap = hedger.capacity_lots(conn)

    # 1362.48 x 0.80 / (15 x 100) = 0.7266 -> 0.72, rounded DOWN: a ceiling
    # that rounds up is not a ceiling.
    check("the ceiling is derived from the float's own equity",
          cap["lots"], 0.72)
    check("...and it is far under the number somebody typed",
          cap["lots"] < 6.0, True)
    check("...the $/point of the open book comes from the agent",
          cap["value_per_dollar"], 100.0)
    check("...and the action is advisory by default",
          cap["action"], "warn")

    # **AN AGENT THAT HAS NOT BEEN RESTARTED STILL GETS AN ANSWER.** It sends
    # no `open_hedge_lots`, and reading only the heartbeat would make the whole
    # check silent in exactly the state it most wants to answer. This host's
    # own `hedge_position` is the fallback.
    beat(open_hedge_lots=None, open_value_per_dollar=None)
    conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id, state,
                        hedge_ticket, lots, opened_at)
                    VALUES (7799, ?, 'open', 8899, 1.0, ?)""",
                 (aid, now_iso()))
    old = hedger.capacity_lots(conn)
    check("an older agent's open book is read off this host's ledger",
          old["open_lots"], 1.0)
    conn.execute("DELETE FROM hedge_position WHERE prop_ticket=7799")
    beat()

    # IT RIDES ON THE MANDATE, which is the only way the agent can apply it.
    m = hedger.mandate(conn, aid)
    check("the mandate carries the capacity ceiling", m["capacity_lots"], 0.72)
    check("...and what to do about it", m["capacity_action"], "warn")
    check("...alongside the policy ceiling, unchanged",
          m["max_hedge_lots"],
          float(hedger.POLICY_DEFAULTS["max_hedge_lots"]))

    # THE ROW. Only when the book is past it -- a fourth permanent line in
    # the margin tile is a line nobody reads, and `covers` already carries
    # the healthy answer.
    rows = {r["key"]: r for r in factory.preflight(conn)["rows"]}
    check("one open lot against a 0.72 ceiling is drawn", "float" in rows, True)
    check("...as a failure, not a note", rows["float"]["state"], "bad")
    check("...naming both numbers", rows["float"]["value"],
          "1.00 of 0.72 lots")
    check("...and the dollars that end it",
          "$13.62" in rows["float"]["detail"], True)

    # AND THE ALERT, which answers while nobody has the page open.
    factory._check_float(conn, aid)
    a = conn.execute("SELECT * FROM alert WHERE kind='hedge_float_thin' "
                     " AND cleared_at IS NULL").fetchone()
    check("a float thinner than its book raises an alert", a is not None, True)
    if a is not None:
        check("...as a warning: it is a condition, not an emergency",
              a["severity"], "warn")

    # A BOOK INSIDE THE CEILING SAYS NOTHING AT ALL.
    # ONE MORE PROP LOT WOULD TAKE IT OVER: amber, which is the state you can
    # still do something about. 0.60 open + 0.2020 is 0.80 against 0.72.
    beat(open_hedge_lots=0.60, open_value_per_dollar=60.0,
         dollars_to_zero=22.71)
    rows = {r["key"]: r for r in factory.preflight(conn)["rows"]}
    check("one more prop lot crossing the ceiling is an amber",
          rows.get("float", {}).get("state"), "warn")
    check("...saying what the next trade would make it",
          "would make it 0.80" in rows["float"]["detail"], True)

    beat(open_hedge_lots=0.35, open_value_per_dollar=35.0,
         dollars_to_zero=38.93)
    factory._check_float(conn, aid)
    rows = {r["key"]: r for r in factory.preflight(conn)["rows"]}
    check("a book comfortably inside the ceiling draws no row",
          "float" in rows, False)
    check("...and takes the alert down",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='hedge_float_thin' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)

    # MARGIN LEVEL: the number the broker liquidates on. There has been a ROW
    # for it, which answers while the page is open; this is the alert.
    beat(margin_level=120.0)
    factory._check_float(conn, aid)
    a = conn.execute("SELECT * FROM alert WHERE kind='hedge_margin_level' "
                     " AND cleared_at IS NULL").fetchone()
    check("a margin level under the floor is a critical",
          None if a is None else a["severity"], "critical")
    beat(margin_level=670.0)
    factory._check_float(conn, aid)
    check("...and it clears when the float recovers",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='hedge_margin_level' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)

    # A DEAD AGENT'S LAST WORDS ARE NOT THE PRESENT TENSE. The agent rows on
    # the gate already say it is gone, which is the louder fact.
    beat(margin_level=120.0, open_hedge_lots=6.0)
    factory._check_float(conn, aid)
    conn.execute("UPDATE factory_heartbeat SET last_ping=? WHERE role='hedge'",
                 (_ago(600),))
    factory._check_float(conn, aid)
    check("a stale heartbeat stops raising alarms about a float nobody trades",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE kind IN "
                       "('hedge_margin_level','hedge_float_thin') "
                       "AND cleared_at IS NULL").fetchone()["n"], 0)


def test_the_basis_the_agent_measured_is_the_basis_that_is_stored():
    """**THE CORRECT NUMBER WAS COMPUTED, SENT, RECEIVED AND DISCARDED.**

    `_recompute_basis` prefers the agent's own figure, measured in the hedge
    broker's published points, and its docstring is emphatic about why: the
    first live fill was 316 points to the agent and 31.6 here. Three calls
    reach it:

      PROP_ORDER_FILLED  passes `reported` -- and returns early, because on a
                         market entry the prop fill arrives first and
                         `hedge_entry` is still NULL
      PROP_MODIFIED      passes nothing
      HEDGE_PLACED       the ONLY call that ever has both prices, and it
                         passed nothing either

    So every market entry fell through to a hardcoded x100, which is right
    for a two-decimal quote and wrong for the three-decimal symbol being
    traded. Measured on the live box, prop 2129870098: the payload said
    159.99999999985 and the row said 15.99999999998. Exactly 10x, on the
    column that feeds `lambda_basis`, the friction estimate, the cost-aware
    denominator that sizes K, and the Phase 0 readiness gate.
    """
    print("\n23e. the basis is the agent's own measurement")
    conn = fresh()
    aid = open_one(conn)
    conn.execute("UPDATE factory_policy SET execute=1, require_confirm=0")

    # A market entry, exactly as production delivers it: the prop fill first,
    # carrying the measured basis against a pair that has no hedge price yet.
    factory.ingest(conn, [
        {"kind": "PROP_ORDER_FILLED", "key": "pf:1", "at": now_iso(),
         "source_role": "prop", "prop_ticket": 7701, "lineage_id": str(aid),
         "symbol": "XAUUSD", "side": "buy", "order_type": "market",
         "volume": 5.0, "price": 4057.03},
    ], node_id="prop-1")
    row = conn.execute("SELECT basis_points FROM hedge_position "
                       "WHERE prop_ticket=7701").fetchone()
    check("nothing is computed before both legs have a price",
          row["basis_points"], None)

    # ...and then the hedge, which carries the agent's figure: 0.16 of gold on
    # a 0.001 point is 160 points.
    factory.ingest(conn, [
        {"kind": "HEDGE_PLACED", "key": "hp:1", "at": now_iso(),
         "source_role": "hedge", "prop_ticket": 7701, "hedge_ticket": 8801,
         "lineage_id": str(aid), "symbol": "XAUUSDr", "side": "sell",
         "order_type": "market", "volume": 1.0, "price": 4056.87,
         "basis_points": 159.99999999985448},
    ], node_id="hedge-1")
    row = conn.execute("SELECT basis_points FROM hedge_position "
                       "WHERE prop_ticket=7701").fetchone()
    check("the stored basis is the broker's own points",
          round(float(row["basis_points"])), 160)
    check("...and NOT the x100 guess, which is where the 10x came from",
          round(float(row["basis_points"])) == 16, False)

    # AND THE ALARM CAN NOW REACH IT. 400 was ten times higher than the only
    # figure that could ever be stored, so it has never fired once.
    pol = hedger.policy(conn)
    # Not "< 400" -- that was about one live value at one moment. The property
    # is that the alarm sits ABOVE the basis this account actually gets, so it
    # describes an outlier instead of describing every fill.
    check("the alarm is above the measured basis, so it means something",
          float(pol["basis_alert_points"]) > 160.0, True)

    # **AN AGENT THAT SENDS NO MEASUREMENT GETS NO NUMBER INVENTED FOR IT.**
    #
    # The old fallback multiplied the price difference by a hardcoded 100 --
    # right for a 2-decimal quote, wrong for the 3-decimal symbol being
    # hedged, and that is the whole 10x. There is no constant that fixes it:
    # the divisor is the HEDGE broker's point and this host has no connection
    # to that broker. The prop side today is an Exness standard account; live
    # it will be a prop firm quoting two or three decimals depending on the
    # firm. Any constant here is a bet on a pairing nobody has chosen yet.
    factory.ingest(conn, [
        {"kind": "PROP_ORDER_FILLED", "key": "pf:9", "at": now_iso(),
         "source_role": "prop", "prop_ticket": 7791, "lineage_id": str(aid),
         "symbol": "XAUUSD", "side": "buy", "order_type": "market",
         "volume": 5.0, "price": 4057.03},
        # No `basis_points` -- an agent older than the measurement.
        {"kind": "HEDGE_PLACED", "key": "hp:9", "at": now_iso(),
         "source_role": "hedge", "prop_ticket": 7791, "hedge_ticket": 8891,
         "lineage_id": str(aid), "symbol": "XAUUSDr", "side": "sell",
         "order_type": "market", "volume": 1.0, "price": 4056.87},
    ], node_id="hedge-1")
    row = conn.execute("SELECT basis_points FROM hedge_position "
                       "WHERE prop_ticket=7791").fetchone()
    # **DERIVED FROM THE AGENT'S OWN EARLIER FIGURE, NOT GUESSED.** This
    # asserted NULL, on the rule that a number in an unknown unit is worse
    # than no number -- which is right, and the unit here is not unknown:
    # the pair above was reported at 160 points on the same symbol and the
    # same hedge account, which fixes the broker's point at 0.001. See
    # `factory._learned_point_divisor`. What must NOT change is the alert,
    # and the four checks below are what hold that: the agent is still not
    # reporting, and only the agent's own figure takes the alert down.
    check("an unmeasured basis is derived from the agent's own divisor",
          row["basis_points"], 160.0)
    # **ONE ALERT, ABOUT THE AGENT -- NOT ONE PER TICKET.** Keyed per ticket
    # it could never clear: the pair closes, no further event ever reaches
    # `_recompute_basis`, and the row stands for ever against a measurement
    # that is now impossible rather than merely missing. Six were open on the
    # live box on 4 Nov, every one about a closed pair, all saying the same
    # thing -- restart the agent.
    # `summary` is notified, not stored -- `detail` is the row's payload.
    a = conn.execute("SELECT severity, detail FROM alert "
                     "WHERE dedupe_key='basis_unmeasured' "
                     "  AND cleared_at IS NULL").fetchone()
    check("...and the cause is named rather than silent",
          None if a is None else a["severity"], "warn")
    check("...counting the pairs it covers, not one row each",
          json.loads(a["detail"])["unmeasured_pairs"], 1)
    check("...and naming the latest, so there is something to look at",
          json.loads(a["detail"])["latest_ticket"], 7791)
    check("...and exactly one of them, however many pairs it happens to",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE kind="
                       "'basis_unmeasured' AND cleared_at IS NULL"
                       ).fetchone()["n"], 1)

    # **AND THE NEXT MEASURED FILL TAKES IT DOWN**, which is exactly the
    # event that means the restart worked. Self-clearing by construction,
    # so this cannot become another permanently-ringing warning.
    factory.ingest(conn, [
        {"kind": "PROP_ORDER_FILLED", "key": "pf:10", "at": now_iso(),
         "source_role": "prop", "prop_ticket": 7792, "lineage_id": str(aid),
         "symbol": "XAUUSD", "side": "buy", "order_type": "market",
         "volume": 1.0, "price": 4057.03},
        {"kind": "HEDGE_PLACED", "key": "hp:10", "at": now_iso(),
         "source_role": "hedge", "prop_ticket": 7792, "hedge_ticket": 8892,
         "lineage_id": str(aid), "symbol": "XAUUSDr", "side": "sell",
         "order_type": "market", "volume": 1.0, "price": 4056.87,
         "basis_points": 160.0},
    ], node_id="hedge-1")
    check("a measured fill clears the standing alert",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE dedupe_key="
                       "'basis_unmeasured' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)

    # **AND A PAIR THAT WAS MEASURED IS NEVER ASKED AGAIN, which is the
    # ordinary case and raised a false alert on the live box within minutes of
    # shipping.** Three call sites reach `_recompute_basis` and only
    # HEDGE_PLACED carries a measurement -- `PROP_MODIFIED` has none to carry,
    # by nature. So a pair measured perfectly at placement got the alert the
    # moment its stop moved: prop 2153560067, basis 693.0 already stored and
    # correct. The question is "we have both prices and NEVER got a
    # measurement", not "this call had nothing to add".
    factory.ingest(conn, [
        {"kind": "PROP_MODIFIED", "key": "pm:1b", "at": now_iso(),
         "source_role": "prop", "prop_ticket": 7701, "lineage_id": str(aid),
         "symbol": "XAUUSD", "sl": 4050.0, "tp": 4070.0, "seq": 1},
    ], node_id="prop-1")
    row = conn.execute("SELECT basis_points FROM hedge_position "
                       "WHERE prop_ticket=7701").fetchone()
    check("a bracket change does not disturb the measurement",
          round(float(row["basis_points"])), 160)
    check("...and does not raise against a pair that HAS one",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "dedupe_key='basis_unmeasured:7701' "
                       "  AND cleared_at IS NULL").fetchone()["n"], 0)

    # **AND TAKES DOWN ONE ALREADY RAISED.** Not raising again is not the same
    # as clearing: the live pair 2153560067 had the alert from before the
    # guard existed, and it is CLOSED -- no further event will ever reach
    # `_recompute_basis` to clear it, so it would sit open for ever against a
    # figure that was right all along.
    safety.raise_alert(conn, "basis_unmeasured", "warn", "stale", 
                       "basis_unmeasured:7701")
    factory.ingest(conn, [
        {"kind": "PROP_MODIFIED", "key": "pm:1c", "at": now_iso(),
         "source_role": "prop", "prop_ticket": 7701, "lineage_id": str(aid),
         "symbol": "XAUUSD", "sl": 4051.0, "tp": 4071.0, "seq": 2},
    ], node_id="prop-1")
    check("...and clears one that was already raised",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "dedupe_key='basis_unmeasured:7701' "
                       "  AND cleared_at IS NULL").fetchone()["n"], 0)

    # **AND THE PHASE 0 GATE HAS ITS OWN THRESHOLD, BECAUSE ONE NUMBER CANNOT
    # ANSWER BOTH QUESTIONS.**
    #
    # `readiness` read `basis_alert_points` -- the level a loose fill gets
    # shouted about, 400 on the live box -- for "basis tight enough for the
    # model's numbers to be achievable". So the exit gate was satisfied by
    # anything at all, which is the second half of F4: you would exit Phase 0
    # on evidence that does not mean what it says.
    #
    # They cannot be reconciled. The measured basis is ~160-180 points, so an
    # ALARM at 30 fires on every fill and a GATE at 300 passes a basis six
    # times looser than the model's returns were computed against.
    # **THE PLAN'S BOUND IS ECONOMIC, AND 30 WAS THAT BOUND IN THE BROKEN
    # UNIT.** "10% of a median $3.15 stop" is $0.315, which on a 3-decimal
    # symbol is 315 points. The literal "30 pts" is $0.03 -- the same unit
    # error as the hardcoded x100, and the first version of this check
    # asserted it. Measured median: 160 pts = $0.16 = 5.1% of the stop.
    check("the gate's threshold is the plan's bound in the RIGHT unit",
          float(pol["basis_ready_points"]), 300.0)
    # And the alarm sits off the body of the distribution: 88 pairs, median
    # 160, p90 325, max 693. At 300 it fires on one fill in seven, which is
    # background noise on an account whose hedge is earning its keep.
    check("...and the alarm fires on the tail, not on one fill in seven",
          float(pol["basis_alert_points"]), 500.0)
    # The claim is not that two defaults differ -- it is that the gate follows
    # its OWN column. Move them apart and see which one it obeys.
    factory.set_policy(conn, {"basis_ready_points": 500.0,
                              "basis_alert_points": 10.0}, actor="check")
    moved = factory.state(conn)["readiness"]
    check("the gate obeys basis_ready_points, not basis_alert_points",
          moved["basis_threshold"], 500.0)
    factory.set_policy(conn, {"basis_ready_points": 300.0,
                              "basis_alert_points": 500.0}, actor="check")

    # **THE GATE AGREES WITH THE MEASUREMENT NOW, WHICH IS THE POINT.**
    # Twenty pairs at the basis this account actually gets is 5.1% of a median
    # stop against a 10% bound, and `effectiveness` says the hedge is earning
    # its keep over 17 settled lineages. A gate reading NOT READY beside that
    # is an incoherent system.
    for t in range(7710, 7730):
        conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id,
                            state, symbol, basis_points, opened_at)
                        VALUES (?,?,'closed','XAUUSDr',160.0,?)""",
                     (t, aid, now_iso()))
    rd = factory.state(conn)["readiness"]
    check("the real basis is inside the plan's economic bound",
          rd["median_basis"] <= rd["basis_threshold"], True)
    # ...and a basis that is genuinely too loose still shuts it.
    conn.execute("UPDATE hedge_position SET basis_points=900.0 "
                 " WHERE prop_ticket BETWEEN 7710 AND 7730")
    rd = factory.state(conn)["readiness"]
    check("a basis three times the bound does NOT open the gate",
          rd["ready"], False)
    check("...and the reason names the gate's own threshold",
          "/300 pts" in rd["why_not"], True)
    conn.execute("UPDATE hedge_position SET basis_points=160.0 "
                 " WHERE prop_ticket BETWEEN 7710 AND 7730")


def test_a_hedge_with_no_mirrored_exit_is_visible():
    """**`hedge_sl` WAS NULL ON 57 OF 57 PAIRS EVER RECORDED.**

        SELECT COUNT(*), SUM(hedge_sl IS NOT NULL), SUM(prop_sl IS NOT NULL)
          FROM hedge_position;   ->  57 | 0 | 54

    `HEDGE_PLACED` writes what the event carried, and on this account that is
    nothing: the prop trade opens at market with no stop, so
    `mirrored_brackets(None, None)` is `(None, None)`. The stop appears ten
    seconds later and the agent mirrors it -- but the `PROP_MODIFIED` branch
    wrote `prop_sl`/`prop_tp` and never the mirrored pair. So this host could
    not answer "is this hedge bracketed?" for ANY pair, ever.

    It is the question that decides whether the hedge survives the agent
    dying -- and it is the premise `PairGuard` branch 4 cites when it closes a
    hedge on a stale prop side: "mirrored brackets mean the hedge will still
    exit where the prop trade would have". With the brackets absent that
    sentence is false.
    """
    print("\n23f. a hedge with no mirrored exit")
    conn = fresh()
    aid = open_one(conn)
    conn.execute("UPDATE factory_policy SET execute=1, require_confirm=0")

    # The real sequence: a market fill with no stop, then the mirror.
    factory.ingest(conn, [
        {"kind": "PROP_ORDER_FILLED", "key": "pf:2", "at": now_iso(),
         "source_role": "prop", "prop_ticket": 7702, "lineage_id": str(aid),
         "symbol": "XAUUSD", "side": "buy", "order_type": "market",
         "volume": 5.0, "price": 4057.03},
        {"kind": "HEDGE_PLACED", "key": "hp:2", "at": now_iso(),
         "source_role": "hedge", "prop_ticket": 7702, "hedge_ticket": 8802,
         "lineage_id": str(aid), "symbol": "XAUUSDr", "side": "sell",
         "order_type": "market", "volume": 1.0, "price": 4056.87},
    ], node_id="prop-1")

    row = conn.execute("SELECT hedge_sl, hedge_tp, state FROM hedge_position "
                       "WHERE prop_ticket=7702").fetchone()
    check("a prop trade with no stop leaves the mirror unbracketed",
          (row["hedge_sl"], row["hedge_tp"]), (None, None))

    factory._check_unbracketed(conn, aid)
    a = conn.execute("SELECT * FROM alert WHERE kind='hedge_unbracketed' "
                     " AND cleared_at IS NULL").fetchone()
    check("which is raised rather than left invisible", a is not None, True)
    if a is not None:
        check("...as a warning: the hedge IS in place, the EXIT is missing",
              a["severity"], "warn")
    rows = {r["key"]: r for r in factory.preflight(conn)["rows"]}
    check("...and drawn on the gate", rows.get("brackets", {}).get("state"),
          "warn")

    # THE TRADER SETS THE STOP. The mirror follows, and this host records it
    # -- which is the half that was missing.
    factory.ingest(conn, [
        {"kind": "PROP_MODIFIED", "key": "pm:2", "at": now_iso(),
         "source_role": "prop", "prop_ticket": 7702, "lineage_id": str(aid),
         "symbol": "XAUUSD", "sl": 4050.00, "tp": 4070.00, "seq": 1},
    ], node_id="prop-1")
    row = conn.execute("SELECT prop_sl, prop_tp, hedge_sl, hedge_tp "
                       "FROM hedge_position WHERE prop_ticket=7702").fetchone()
    check("the prop brackets are recorded",
          (row["prop_sl"], row["prop_tp"]), (4050.00, 4070.00))
    check("...and the MIRROR's are, swapped: hedge_tp is where the prop stops",
          (row["hedge_sl"], row["hedge_tp"]), (4070.00, 4050.00))

    factory._check_unbracketed(conn, aid)
    check("and the alert clears itself",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='hedge_unbracketed' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)
    rows = {r["key"]: r for r in factory.preflight(conn)["rows"]}
    check("...and the row goes with it", "brackets" in rows, False)

    # **THE FALSE POSITIVE THIS FIRED ON THE LIVE BOX.** The first version
    # asked `hedge_tp IS NULL` -- measure the mirror -- and raised against
    # prop 2152920550 four minutes after the deploy, on a pair whose
    # `prop_sl` was 3897.551 and `prop_tp` 3921.623. That hedge IS bracketed:
    # `PairGuard._reconcile_mirror` compares the leg the broker holds against
    # `mirrored_brackets(prop_sl, prop_tp)` every sweep and re-sends any
    # disagreement. What was NULL was this host's COLUMN, which is only
    # written from PROP_MODIFIED and had had no modification to write from.
    #
    # Which is F9's fault in a new place: a warning that fires on a healthy
    # pair is one an operator learns to dismiss, and the real one goes with
    # it. So the question asked is the one this host can answer from its own
    # data -- is there anything to mirror?
    conn.execute("""UPDATE hedge_position
                       SET prop_sl=3897.551, prop_tp=3921.623,
                           hedge_sl=NULL, hedge_tp=NULL
                     WHERE prop_ticket=7702""")
    factory._check_unbracketed(conn, aid)
    check("a pair whose PROP leg has a stop is not called unbracketed",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='hedge_unbracketed' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)
    rows = {r["key"]: r for r in factory.preflight(conn)["rows"]}
    check("...and draws no row either, however blank our own column is",
          "brackets" in rows, False)

    # A PAIR WITH NO MIRROR AT ALL IS NOT "UNBRACKETED". It is naked, which
    # `_check_naked` says far more loudly, and the two must stay distinct.
    factory.ingest(conn, [
        {"kind": "PROP_ORDER_FILLED", "key": "pf:3", "at": now_iso(),
         "source_role": "prop", "prop_ticket": 7703, "lineage_id": str(aid),
         "symbol": "XAUUSD", "side": "buy", "order_type": "market",
         "volume": 5.0, "price": 4057.03},
    ], node_id="prop-1")
    factory._check_unbracketed(conn, aid)
    check("a pair with no hedge is not reported as an unbracketed one",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='hedge_unbracketed' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)


def test_a_dropped_critical_is_not_silent():
    """**`enqueue` WRITES `state='dropped'` AND NOBODY WAS COUNTING.**

    `_would_send` returns false when `configured()` is false -- which is what
    happens when the Telegram environment is not loaded -- and the row is
    written `dropped`. One critical (`mt5_heal_failing:M`, 25 Oct) is already
    in the table that way. A restart that loses the environment turns every
    alert into a silent row, and `health` returned early on exactly that
    condition: the one endpoint that could have said "a critical went to
    nobody" was the one place guaranteed not to.

    The distinction that makes this reportable without crying wolf: an
    install that has NEVER delivered is unconfigured on purpose, and the
    dropped row is the documented way to read what would have gone out. One
    that HAS delivered and is now dropping has lost its environment.
    """
    print("\n23g. a dropped critical is not silent")
    from tradesync.live.guards import notify

    conn = fresh()
    token, chat = notify.BOT_TOKEN, notify.CHAT_ID
    try:
        notify.BOT_TOKEN, notify.CHAT_ID = "", ""
        notify.enqueue(conn, "alert", "chk:drop1", notify.TOPIC_ALERTS,
                       "critical", "<b>naked</b>")
        h = notify.health(conn)
        check("an install that never configured the channel is not a fault",
              h["status"], "unconfigured")
        check("...but the dropped critical is COUNTED either way",
              h["dropped_critical"], 1)

        # Now it has delivered. That is the fact that changes the reading.
        notify.BOT_TOKEN, notify.CHAT_ID = "test:token", "-100999"
        conn.execute("INSERT INTO notification (kind, dedupe_key, topic, "
                     "severity, body, state, message_id, attempts, "
                     "created_at, queued_at) VALUES ('alert','chk:worked',"
                     "'alerts','info','x','sent',4242,1,?,?)",
                     (now_iso(), now_iso()))
        notify.BOT_TOKEN, notify.CHAT_ID = "", ""
        h = notify.health(conn)
        check("a channel that HAS delivered and is now dropping is degraded",
              h["status"], "degraded")
        check("...and says which half of the environment is missing",
              "no longer in this process's environment" in h.get("error", ""),
              True)
    finally:
        notify.BOT_TOKEN, notify.CHAT_ID = token, chat


def test_the_two_hosts_clocks_are_compared():
    """**`_snapshot_covers` WEIGHS ONE HOST'S TIMESTAMP AGAINST THE OTHER'S.**

    It asks "was the prop account looked at AFTER this pair existed" by
    comparing `prop_seen_at` -- stamped by the PROP host -- with
    `pair.opened_at`, stamped by the HEDGE host. Both roles are on one PC
    today, so the comparison is exact and this is inert. It stops being inert
    the moment either role moves, and the failure is the guard closing a live
    pair early or never closing a dead one. Neither would look like a clock
    problem from any other row on the page.

    Measured, not assumed, and reported rather than corrected: a clock is not
    something a control plane should be adjusting.
    """
    print("\n23h. the two hosts' clocks")
    conn = fresh()
    aid = open_one(conn)

    def beat(role, node, at):
        factory.heartbeat(conn, {"node_id": node, "role": role,
                                 "lineage_id": str(aid), "session_alive": 1,
                                 "execute": 1, "at": at,
                                 "trade_allowed": role == "hedge",
                                 "broker_login": 123}, node_id=node)

    beat("prop", "prop-1", _ago(1))
    beat("hedge", "hedge-1", _ago(1))
    rows = {r["key"]: r for r in factory.preflight(conn)["rows"]}
    check("two hosts in step say nothing", "clock" in rows, False)

    # The prop host is five seconds behind -- one whole snapshot interval.
    beat("prop", "prop-1", _ago(6))
    rows = {r["key"]: r for r in factory.preflight(conn)["rows"]}
    check("a skew of a snapshot interval is drawn", "clock" in rows, True)
    if "clock" in rows:
        check("...as a warning, not a block", rows["clock"]["state"], "warn")
        check("...naming the milliseconds",
              "ms apart" in rows["clock"]["value"], True)


def test_a_brokers_clock_moving_under_the_daily_line_is_noticed():
    """**THE DAILY RESET HOUR IS A FIXED INTEGER AND A BROKER'S OFFSET IS NOT.**

    FundedNext, 1 Nov 2026: *"in accordance with the end of the US Daylight
    Saving Time, the server time ... will be adjusted from GMT+3 to GMT+2 ...
    Traders should take this time shift into consideration, especially when
    planning for the reset time of the Maximum Daily Loss."*

        server GMT+3 -> 00:00 server = 21:00 UTC -> the column is 21
        server GMT+2 -> 00:00 server = 22:00 UTC -> the column is 22

    Every firm row was 21, so from Monday's open the boundary is an hour early
    against the firm's -- and an hour-early boundary REPORTS A FRESH ALLOWANCE
    BEFORE THE FIRM GRANTS ONE. 4% down at 20:00, we roll at 21:15 and show
    the full 5% again, the trader takes another 3%, the firm sees 7% in one
    day. The guard never acts, so all it can do is tell the truth.

    A coincidence hid it: Riyadh is UTC+3 all year, so Riyadh midnight is
    21:00 UTC always, and the GMT+3 server midnight was also 21:00 UTC. Two
    numbers equal for unrelated reasons.

    This asks a question rather than re-deriving the line -- see
    `_check_the_firms_clock` for why guessing a broker's rule is how a breach
    gets erased.
    """
    print(chr(10) + "27h. the broker's clock moved under the daily line")
    conn = fresh()
    aid = open_one(conn)
    _traded(conn, aid)

    # The dates, computed rather than tabulated so they do not expire.
    ts = dict((w, d) for d, w in factory.dst_transitions(2026))
    check("US DST ends on the first Sunday in November",
          ts["US DST ends"].isoformat(), "2026-11-01")
    check("...and EU DST a week earlier, which is the window they disagree in",
          ts["EU DST ends"].isoformat(), "2026-10-25")
    check("US DST resumes on the second Sunday in March",
          dict((w, d) for d, w in factory.dst_transitions(2027))
          ["US DST begins"].isoformat(), "2027-03-14")

    # A firm row last touched BEFORE the changeover is unconfirmed.
    conn.execute("UPDATE firm SET daily_reset_hour_utc=21, "
                 "  updated_at='2026-10-01T00:00:00' WHERE firm_id='wb'")
    factory._check_the_firms_clock(conn)
    a = conn.execute("SELECT * FROM alert WHERE kind='firm_clock_review' "
                     " AND cleared_at IS NULL").fetchone()
    check("an unconfirmed changeover is raised", a is not None, True)
    if a is not None:
        check("...as a warning: it is a question, not a breach", a["severity"],
              "warn")
    # **AN ALERT, AND DELIBERATELY NOT A PREFLIGHT ROW.** It was both for an
    # afternoon and the hedge gate went `degraded` over it. That gate answers
    # one question -- will the next prop trade be hedged -- and an unconfirmed
    # reset hour does not bear on it: the hedge goes on at the right size and
    # side either way. What is at stake is the DAILY CARD's accuracy.
    check("...and NOT on the hedge gate, which answers a different question",
          "firm_clock" in {r["key"] for r in factory.preflight(conn)["rows"]},
          False)
    check("...naming the server offset the hour implies",
          "GMT+3" in (a["detail"] or ""), True)

    # **CONFIRMING IT CLEARS IT, EVEN IF THE NUMBER DOES NOT MOVE.** The
    # question is "has somebody looked", so the answer is a touched row --
    # and `firm_set` stamps `updated_at`, so the one path that re-keys the day
    # safely is also the one that clears this.
    r = control.firm_set(conn, "wb", {"daily_reset_hour_utc": 22})
    check("the hour is set through the path that re-keys safely",
          r.get("ok"), True)
    factory._check_the_firms_clock(conn)
    check("confirming clears it",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='firm_clock_review' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)

    # **EVERY FIRM WITH AN OPEN ACCOUNT, not just the one that reported.**
    # The first version took an account_id and asked about THAT account's
    # firm, which is whichever one is posting PROP_SNAPSHOT -- the factory's
    # own lineage. The ladder accounts are what this matters most for: 3, 4
    # and 5 are live FundedNext accounts and none of them posts a factory
    # snapshot, so the firm whose clock actually moved was the one firm that
    # could never have been asked.
    conn.execute("""INSERT INTO firm (firm_id, label, eval_fee,
                        eval_start_balance, eval_p1_target_pct,
                        eval_p2_target_pct, eval_fail_pct,
                        funded_start_balance, funded_lock_pct, funded_fail_pct,
                        funded_profit_split_pct, daily_loss_pct, updated_at)
                    VALUES ('other','Other Firm',600,100000,8,5,10,100000,5,10,
                            80,5,'2026-09-01T00:00:00')""")
    conn.execute("UPDATE prop_account SET firm_id='other' WHERE account_id=?",
                 (aid,))
    factory._check_the_firms_clock(conn)
    check("a firm nobody is reporting for is still asked",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "dedupe_key='firm_clock_review:other' "
                       "  AND cleared_at IS NULL").fetchone()["n"], 1)
    # ...and when that firm's last account goes, so does the question.
    conn.execute("UPDATE prop_account SET firm_id='wb' WHERE account_id=?",
                 (aid,))
    factory._check_the_firms_clock(conn)
    check("...and the alert goes when its last account does",
          conn.execute("SELECT COUNT(*) n FROM alert WHERE "
                       "dedupe_key='firm_clock_review:other' "
                       "  AND cleared_at IS NULL").fetchone()["n"], 0)

    # A firm with no daily rule has no boundary to be wrong about.
    conn.execute("UPDATE firm SET daily_loss_pct=NULL, "
                 "  updated_at='2026-01-01T00:00:00' WHERE firm_id='wb'")
    factory._check_the_firms_clock(conn)
    check("a firm with no daily rule is never asked",
          conn.execute("SELECT COUNT(*) n FROM alert "
                       "WHERE kind='firm_clock_review' AND cleared_at IS NULL"
                       ).fetchone()["n"], 0)


def test_k_is_sized_on_the_fall_that_is_left():
    """**38a. A stage opened above its starting balance has further to fall.**

    K is `sunk / (the fall still available - friction)`, and until v38 "the
    fall still available" was read off the firm as its max-loss percentage.
    That is right for every lineage bought fresh -- `advance` resets the books
    to the stage's starting balance and `open_lineage` creates the account at
    it, so the stage always opens exactly where the firm measures from.

    It stops being right the moment a lineage opens part-way up, and it fails
    in the one direction `hedger.mandate` names as forbidden: the hedge pays
    out MORE than was sunk, and failing the challenge becomes profitable.

    The first half of this is the no-op proof, and it has to be EXACT rather
    than within a tolerance -- `100000 * (1 - 0.10)` is not reliably 90000.0 in
    binary floating point, which is why `_spans_for` returns the firm's own
    figures untouched when nothing has moved.
    """
    conn = fresh()
    firm = conn.execute("SELECT * FROM firm WHERE firm_id='wb'").fetchone()
    p = hedger.stage_params(conn, firm, "eval1")

    aid = open_one(conn)
    base = hedger.start_stage(conn, aid, "eval1", sunk_cost=600.0)
    # Stating the starting balance explicitly must change NOTHING.
    same = hedger.start_stage(conn, aid, "eval1", sunk_cost=600.0,
                              entry_balance=100000.0)
    check("stating the starting balance changes no K at all",
          same["k_per_percent"] == base["k_per_percent"], True)
    check("...and the spans ARE the firm's own two numbers",
          (base["cover_points"], base["climb_points"]),
          (p.mll_points, p.target_points))
    check("...exactly, not to a tolerance",
          base["cover_points"] == p.mll_points
          and base["climb_points"] == p.target_points, True)

    # ---- and now one that opens 1.5 points up ---------------------------
    up = hedger.start_stage(conn, aid, "eval1", sunk_cost=600.0,
                            entry_balance=101500.0)
    check("the fall available is measured to the fail line",
          up["cover_points"], 11.5)
    check("...and the climb only to what is left of the target",
          up["climb_points"], 6.5)
    check("K is smaller, because there is further to fall",
          up["k_per_percent"] < base["k_per_percent"], True)

    # **THE WHOLE POINT.** A blow-up returns what was sunk, grossed up for the
    # friction K was grossed up for -- not 15% more.
    ratio = float(hedger.policy(conn)["hedge_ratio"])
    check("a blow-up from there returns the sunk cost, not more",
          up["expected_fail_gain"], ratio * 600.0 * up["cover_points"]
          / (up["cover_points"] - up["friction_allowance"]))
    check("...where the OLD span would have overpaid by the ratio of the two",
          base["k_per_percent"] * up["cover_points"]
          > up["expected_fail_gain"] * 1.1, True)

    # ---- the stage row records where it actually started ----------------
    row = hedger.open_stage(conn, aid)
    check("the stage row keeps the entry balance", row["entry_balance"], 101500.0)
    check("...and `prop_balance_in` is that too, so the friction estimator "
          "measures only the move the hedge was present for",
          row["prop_balance_in"], 101500.0)
    check("...and both spans are frozen with it",
          (row["cover_points"], row["climb_points"]), (11.5, 6.5))

    # ---- the pass premium is charged over the climb, not the target -----
    conn.execute("UPDATE prop_account SET balance=? WHERE account_id=?",
                 (108000.0, aid))
    settled = hedger.close_stage(conn, aid, outcome="passed")
    check("a pass is charged over the climb it actually made",
          settled["booked_pass_cost"],
          up["k_per_percent"] * 6.5, tol=0.02)


def test_a_pass_is_a_new_set_of_books():
    """**38b. `promote` left the ladder reading the old stage's balance.**

    The firm does not hand back the same account at a higher level, it issues
    a fresh one starting at the stage's own balance. `control.promote` changed
    the phase, re-seated the account and left `balance`, `equity` and the
    daily window where the PREVIOUS stage ended -- so an account promoted
    after passing at 108,000 read 108,000 at eval2 against a starting balance
    of 100,000.

    `factory.advance` has always done this correctly. This is the same three
    lines on the ladder's path, so both now agree on what a pass IS.
    """
    conn = fresh()
    # `fresh()` imports the FACTORY policy; seating and promotion need the
    # FLEET one, which is a different table and a different question.
    imported = control.policy_import(
        conn, PKG / "config"
        / "defaults.yaml", actor="check")
    check("the fleet policy is loaded", imported.get("ok", True), True)
    r = control.account_add(conn, firm_id="wb", login="L1", server="S",
                            phase="eval1", actor="check")
    aid = int(r["account_id"])
    seated = control.seat(conn, aid, "eval1", actor="check")
    check("...and the account takes a seat", seated.get("ok", True), True)
    # It passed at 108,000, and the ladder's books still say so.
    conn.execute("""UPDATE prop_account SET balance=108000, equity=108000,
                        peak_balance=108000, max_drawdown_pct=4.0
                    WHERE account_id=?""", (aid,))

    out = control.promote(conn, aid, "eval2", actor="check")
    check("the promotion is recorded", out["ok"], True)

    a = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                     (aid,)).fetchone()
    check("the books are restated to the new stage's own balance",
          a["balance"], 100000.0)
    check("...and the equity with them, or the fail line reads the old "
          "stage's floating P&L", a["equity"], 100000.0)
    check("...and the peak, or a trailing rule measures from a balance that "
          "no longer exists", a["peak_balance"], 100000.0)
    check("...and the drawdown accumulator is the new stage's, not the "
          "old one's", a["max_drawdown_pct"], 0.0)
    check("the daily window opens there too", a["daily_start_balance"], 100000.0)
    check("...with no low carried over from the stage before",
          (a["day_low_balance"], a["day_low_equity"]), (100000.0, 100000.0))
    # The one that makes the next snapshot answerable rather than believed.
    check("...and the books are stated, so a stale terminal reading is "
          "frozen rather than trusted", a["books_opened_at"] is not None, True)
    check("the phase moved", a["phase"], "eval2")

    # AND THE REASON THIS MATTERS HERE: a lineage opened on those books now
    # freezes K against the fall that really exists.
    hedger.start_stage(conn, aid, "eval2", sunk_cost=600.0)
    led = hedger.read_ledger(conn, aid)
    firm = conn.execute("SELECT * FROM firm WHERE firm_id='wb'").fetchone()
    p2 = hedger.stage_params(conn, firm, "eval2")
    check("so a lineage opened on them sizes K on the firm's own span, "
          "not on 18 points of fall that do not exist",
          led["cover_points"], p2.mll_points)


def test_a_lineage_can_begin_at_any_phase():
    """**38c. `open_lineage` was eval1, the firm's balance, and the fee.**

    All three are still the defaults, so an ordinary purchase is unchanged --
    that is the first thing asserted. What they stopped being is the only
    answer: an evaluation that reached Phase 2 before anyone hedged it still
    has a fee to win back and a fall to be insured against.
    """
    conn = fresh()
    firm = conn.execute("SELECT * FROM firm WHERE firm_id='wb'").fetchone()

    # ---- the default is exactly what it always was ----------------------
    plain = factory.open_lineage(conn, {"firm_id": "wb"}, actor="check")
    check("a plain purchase still opens at eval1", plain["stage"], "eval1")
    p1 = hedger.stage_params(conn, firm, "eval1")
    check("...on the firm's own span", plain["cover_points"], p1.mll_points)
    check("...with the fee as the sunk cost", plain["sunk_cost"], 600.0)
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (plain["account_id"],)).fetchone()
    check("...and the books at the firm's start balance",
          acc["balance"], 100_000.0)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    # ---- a Phase 2 account, opened at its own starting balance ----------
    two = factory.open_lineage(conn, {"firm_id": "wb", "phase": "eval2",
                                      "fee": 600.0}, actor="check")
    check("a lineage can begin at eval2", two["stage"], "eval2")
    p2 = hedger.stage_params(conn, firm, "eval2")
    check("...reading eval2's own target", two["climb_points"], p2.target_points)
    check("...and eval2's own fail line", two["cover_points"], p2.mll_points)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    # ---- and one that is already in profit ------------------------------
    up = factory.open_lineage(conn, {"firm_id": "wb", "phase": "eval2",
                                     "fee": 600.0,
                                     "opening_balance": 101_500.0},
                              actor="check")
    check("opening above the start lengthens the fall", up["cover_points"], 11.5)
    check("...and shortens the climb", up["climb_points"], 3.5)
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (up["account_id"],)).fetchone()
    check("the books open where it was bought", acc["balance"], 101_500.0)
    check("...and the day with them", acc["daily_start_balance"], 101_500.0)
    check("...while the STARTING balance stays the firm's, because that is "
          "what every line is measured from", acc["starting_balance"], 100_000.0)
    assert factory.advance(conn, {"outcome": "blown"}, actor="check")["ok"]

    # ---- the two refusals ----------------------------------------------
    low = factory.open_lineage(conn, {"firm_id": "wb", "phase": "eval1",
                                      "opening_balance": 98_000.0},
                               actor="check")
    check("below the starting balance is refused", low["ok"], False)
    check("...naming how far below", "2,000.00 below" in low["reason"], True)

    done = factory.open_lineage(conn, {"firm_id": "wb", "phase": "eval1",
                                       "opening_balance": 109_000.0},
                                actor="check")
    check("at or past the target is refused too", done["ok"], False)
    bad = factory.open_lineage(conn, {"firm_id": "wb", "phase": "p3"},
                               actor="check")
    check("and a phase the firm has no terms for", bad["ok"], False)


def test_the_fee_and_the_sunk_cost_are_two_numbers():
    """**38d. A funded account that cost 600 and 1,800 of hedge premium.**

    The case this was built for, end to end: an account bought for 600, hedged
    off the factory's books through both evaluations at a cost of 600 and
    1,200, now funded and going in.

      fee        600    what left the CARD   -> a bankroll row
      sunk     2,400    what the hedge must win back -> the ledger only

    The 1,800 left the FLOAT weeks ago and is already in the float's balance.
    Writing it as a cash flow now would count it twice.
    """
    conn = fresh()
    bank_before = fleet.bankroll(conn)["available"]

    r = factory.open_lineage(conn, {"firm_id": "wb", "phase": "funded",
                                    "fee": 600.0, "sunk_cost": 2_400.0},
                             actor="check")
    check("it opens funded", r["stage"], "funded")
    check("the hedge is sized on everything spent", r["sunk_cost"], 2_400.0)

    # **ONLY THE FEE IS MONEY MOVING TODAY.**
    aid = int(r["account_id"])
    fees = conn.execute("SELECT COALESCE(SUM(ABS(amount)),0) f FROM cash_flow "
                        " WHERE account_id=? AND kind='eval_fee'",
                        (aid,)).fetchone()["f"]
    check("the bankroll is charged the FEE, not the sunk cost", fees, 600.0)
    check("...so it moves by exactly the fee",
          round(bank_before - fleet.bankroll(conn)["available"], 2), 600.0)
    rows = conn.execute("SELECT COUNT(*) n FROM cash_flow WHERE account_id=?",
                        (aid,)).fetchone()["n"]
    check("...and nothing else is written", rows, 1)

    # ...and the hedge is four times the size it would have been on the fee.
    thin = hedger.start_stage(conn, aid, "funded", sunk_cost=600.0)
    check("on the fee alone K would be a quarter of it",
          round(r["k_per_percent"] / thin["k_per_percent"], 4), 4.0)
    # Put it back and settle: a blow-up returns what was really spent.
    again = hedger.start_stage(conn, aid, "funded", sunk_cost=2_400.0)
    check("and a blow-up returns the 2,400, not the 600",
          again["expected_fail_gain"], 2_400.0)


def test_a_stage_pass_lifts_the_target_lock():
    """**A PASS IS EXACTLY WHAT THE TARGET LOCK WAS WAITING FOR.**

    `safety.check_limits` locks an account the moment it makes its stage target,
    so the pass cannot be traded away, and `control.promote` lifts that lock
    when the firm's verdict is recorded. `factory.advance` is the factory's own
    promotion path and it listed everything else a promotion does -- new phase,
    books reset, a transition row, fresh credentials -- while omitting that one
    line.

    Measured on the live box: account 2 locked at its eval2 target on 18 Nov,
    advanced eval2 -> funded on 29 Nov 11:50, and the next order placed -- a
    XAUUSD buy limit at 23:24 -- came back `skip / account_locked`. It would
    have skipped every order after it for good, because nothing can heal it:
    `check_limits` exempts funded accounts from this lock so it is never
    re-examined, and `router.evaluate` measures the lock against the NEW
    stage's headroom, which is a distance still TO a target, so the clearance
    it compares against is negative and no trade of any size can pass.
    """
    print()
    print("A stage pass lifts the eval target lock")
    conn = fresh()
    acct = open_one(conn)
    safety.lock_account(conn, acct, safety.TARGET_LOCK_REASON, "safety")
    locked = lambda: conn.execute(
        "SELECT routing_locked, routing_lock_reason FROM prop_account "
        " WHERE account_id=?", (acct,)).fetchone()
    check("locked when the target is made", locked()["routing_lock_reason"],
          safety.TARGET_LOCK_REASON)
    r = factory.advance(conn, {"outcome": "passed"}, actor="check")
    assert r["ok"], r
    check("advance says it lifted the lock", r["unlocked"], True)
    check("routing_locked cleared", locked()["routing_locked"], 0)
    check("reason cleared", locked()["routing_lock_reason"], None)

    # ...and ANY OTHER lock survives, exactly as in `control.promote`: a
    # breached fail line is about something else, and clearing it here would be
    # `advance` answering a question it was not asked.
    safety.lock_account(conn, acct, "fail line breached", "safety")
    r = factory.advance(conn, {"outcome": "passed"}, actor="check")
    assert r["ok"], r
    check("a fail-line lock is left alone", locked()["routing_lock_reason"],
          "fail line breached")
    check("and advance says so", r["unlocked"], False)


def test_a_funded_account_cannot_keep_an_eval_target_lock():
    """The net under the fix above, for the next path that forgets.

    `check_limits` already decides that funded accounts are exempt from this
    lock -- `at_target` is gated on `phase != "funded"` -- so enforcing that
    decision on the way out cannot misfire, and it turns an open-ended silence
    into one five-second tick.
    """
    print()
    print("A funded account cannot keep an eval target lock")
    conn = fresh()
    acct = open_one(conn)
    for _ in range(2):                      # eval1 -> eval2 -> funded
        assert factory.advance(conn, {"outcome": "passed"}, actor="check")["ok"]
    row = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (acct,)).fetchone()
    check("it is funded", row["phase"], "funded")
    # whatever put it there, it is carrying the lock now
    safety.lock_account(conn, acct, safety.TARGET_LOCK_REASON, "safety")
    # The router passes ONE joined row as both account and firm, because
    # `headroom` reads firm columns (`drawdown_is_trailing`) off whatever it is
    # handed -- an account row alone raises IndexError. Called the way
    # production calls it.
    joined = conn.execute("SELECT a.*, f.* FROM prop_account a "
                          " JOIN firm f USING (firm_id) WHERE a.account_id=?",
                          (acct,)).fetchone()
    safety.check_limits(conn, acct, joined, joined,
                        fleet.headroom(joined, joined))
    after = conn.execute("SELECT routing_locked, routing_lock_reason "
                         "FROM prop_account WHERE account_id=?",
                         (acct,)).fetchone()
    check("the stale lock is lifted", after["routing_locked"], 0)
    check("and it is announced", conn.execute(
        "SELECT count(*) c FROM alert WHERE kind='stale_target_lock' "
        " AND cleared_at IS NULL").fetchone()["c"], 1)


def test_a_pair_is_keyed_by_its_lineage_as_well_as_its_ticket() -> None:
    """**multi-hedge Phase 0, plan 3.1.** The system is correct today only
    because of a rule nobody wrote down: exactly one prop account is hedged
    at a time. `hedge_position.prop_ticket` was the primary key on its own,
    and a prop firm's broker numbers its tickets from its own counter -- so
    the day a second lineage is hedged at a second firm, the two counters
    can meet.

    What that does is the quiet kind of damage. The second pair lands on
    the first one's row and overwrites the hedge ticket, the lots and the
    entry of a position still open at the broker. One real hedge then has
    no row, one row describes a hedge that is not there, and `_check_naked`
    reads the row -- so a funded account running naked reports as covered
    on every screen there is.

    Two halves, and the second is the one that re-enters by copy-paste:
    the key is composite, and NO CODE PATH looks a pair up by ticket alone.
    """
    print("\n  -- a pair is keyed by its lineage as well as its ticket --")
    conn = fresh()

    stamp = datetime.utcnow().isoformat()
    cols = {r[1]: r for r in conn.execute("PRAGMA table_info(hedge_position)")}
    key = sorted(name for name, r in cols.items() if r[5])
    check("the primary key is (account_id, prop_ticket)",
          key, ["account_id", "prop_ticket"])
    # The owner stays NULLABLE: `delete_lineage` blanks it to keep a pair
    # whose attempt was erased, and `effectiveness` counts that money.
    # So the guarantee is about LIVE pairs, which always have an owner.
    check("the owner stays nullable, because a detached pair is still money",
          bool(cols["account_id"][3]), False)

    # Two lineages, one ticket number: the collision itself, which the old
    # key could not express and the new one must hold as two rows. Both are
    # bought through the ordinary door, so this is the shape the system
    # will actually be in on the day it happens.
    # The SECOND lineage is inserted directly, and that is the whole
    # point: `open_lineage` refuses it -- "the factory runs one challenge
    # at a time" -- so the collision this key prevents cannot be reached
    # through the door TODAY. It becomes reachable the day that rule is
    # lifted, which is what multi-hedge is, and the key has to be right
    # before then rather than after.
    first = open_one(conn, carried_in=0)
    second = first + 1
    conn.execute(
        "INSERT INTO prop_account (account_id, firm_id, label, broker_login, "
        "  broker_server, phase, starting_balance, balance, status, "
        "  created_at, updated_at) "
        "VALUES (?,'wb','collide','L-collide','srv','eval1',100000,100000,"
        "        'active',?,?)", (second, stamp, stamp))
    for acct in (first, second):
        conn.execute(
            "INSERT INTO hedge_position (prop_ticket, account_id, symbol, "
            "  state, opened_at) VALUES (?,?, 'XAUUSD', 'open', ?)",
            (555001, acct, stamp))
    check("one ticket, two lineages, two rows",
          conn.execute("SELECT COUNT(*) FROM hedge_position "
                       " WHERE prop_ticket=555001").fetchone()[0], 2)

    # And the one resolver refuses to guess which, rather than taking the
    # newest -- picking one would be the silent overwrite moved a layer up.
    check("an ambiguous ticket resolves to nothing",
          factory._pair_account(conn, 555001), None)
    check("and says so, loudly",
          conn.execute("SELECT severity FROM alert "
                       " WHERE kind='pair_ticket_collision' "
                       "   AND cleared_at IS NULL").fetchone()[0], "critical")
    check("an unambiguous one still resolves",
          factory._pair_account(conn, 999999), None)
    conn.close()


def test_no_path_looks_a_pair_up_by_ticket_alone() -> None:
    """The grep half of 3.1, and it is mechanical on purpose.

    A `WHERE prop_ticket=?` with no `account_id` near it is a lookup that
    was correct under the old key and is a collision under the new one.
    The plan asks for exactly this check because the mistake re-enters by
    copy-paste, not by reasoning -- someone copies a working query and the
    scoping is the part that looks like noise.

    `_pair_account` is the one exemption, and it is exempt BY NAME rather
    than by a comment marker: it is the function whose whole job is turning
    a bare ticket into a lineage, and a marker any author can type is a
    rule any author can opt out of.
    """
    print("\n  -- no path looks a pair up by ticket alone --")
    src = pathlib.Path(__file__).resolve().parents[1] / "src" / "tradesync"
    offenders = []
    for path in sorted(src.rglob("*.py")):
        lines = path.read_text(encoding="utf-8").splitlines()
        inside_resolver = False
        for i, line in enumerate(lines):
            if line.startswith("def "):
                inside_resolver = line.startswith("def _pair_account")
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith("--"):
                continue
            if "prop_ticket" not in line:
                continue
            if not re.search(r"prop_ticket\s*=\s*\?", line):
                continue
            # `factory_event` carries no account: it is the raw bus log,
            # and scoping it would mean inventing a column the agent does
            # not send.
            window = " ".join(lines[max(0, i - 4):i + 5])
            if "factory_event" in window:
                continue
            if inside_resolver:
                continue
            if "account_id" in window:
                continue
            offenders.append(f"{path.name}:{i + 1}: {stripped[:70]}")
    for o in offenders:
        print(f"    {o}")
    check("every pair lookup carries its lineage", offenders, [])


def test_the_ledger_is_recomputable_from_the_pair_rows() -> None:
    """**I6 AND I8, AND THE DAILY JOB THAT ASKS THEM** (Phase 0 item 4).

    I1, I5 and I6 each stop one fault at the moment it happens. I8 is the
    late catch -- its own job description is "catches everything above
    late but catches it" -- and until now nothing had ever subtracted the
    ledger's accumulators from the pair rows they were accumulated from.

    The subtlety that makes this worth a test rather than a one-liner:
    `hedge_position.realised_pnl` is the POSITION's total while
    `hedge_stage.hedge_pnl` books only the MIRROR, so a hedge left on its
    own brackets past the prop leg differs by exactly `runon_pnl`. Measured
    on the live box: account 2's funded stage reads -244.76 against pairs
    totalling -247.22, and the -2.46 is the run-on. Comparing the two
    without netting it off reports a drift that is not one.
    """
    print("\n  -- the ledger is recomputable from the pair rows --")
    conn = fresh()
    acct = open_one(conn, carried_in=0)
    stage = conn.execute("SELECT stage_id FROM hedge_stage WHERE account_id=? "
                         "AND outcome='running'", (acct,)).fetchone()["stage_id"]

    def pair(ticket, pnl, cost, runon=0.0):
        conn.execute(
            "INSERT INTO hedge_position (prop_ticket, account_id, hedge_ticket,"
            "  symbol, state, realised_pnl, exec_cost, runon_pnl, stage_id,"
            "  k_at_open, opened_at) "
            "VALUES (?,?,?, 'XAUUSD', 'closed', ?,?,?,?, 50.0, ?)",
            (ticket, acct, ticket + 1, pnl, cost, runon, stage,
             datetime.utcnow().isoformat()))

    pair(9001, -100.0, 1.0)
    pair(9002, -50.0, 0.5, runon=-7.5)      # the mirror lost 42.50
    conn.execute("UPDATE hedge_stage SET hedge_pnl=?, exec_cost=? "
                 " WHERE stage_id=?", (-142.50, 1.5, stage))

    r = factory.ledger_reconciliation(conn)
    by = {x["check"]: x for x in r["detail"]}
    check("the run-on is netted off, so the stage reconciles",
          by["a stage's totals are its pairs' totals"]["ok"], True)
    check("...and the whole run is clean", r["verdict"], "clean")

    # I8: move the ledger a dollar and it must be caught.
    conn.execute("UPDATE hedge_stage SET hedge_pnl=-141.50 WHERE stage_id=?",
                 (stage,))
    r = factory.ledger_reconciliation(conn)
    by = {x["check"]: x for x in r["detail"]}
    check("a dollar of invented P&L is caught", r["verdict"], "drift")
    check("...and named as I8",
          by["a stage's totals are its pairs' totals"]["invariant"], "I8")
    conn.execute("UPDATE hedge_stage SET hedge_pnl=-142.50 WHERE stage_id=?",
                 (stage,))

    # I6: a pair filed under a stage that belongs to somebody else. The
    # other lineage is inserted directly -- `open_lineage` refuses a second
    # one while this is running, which is the rule multi-hedge lifts.
    other = acct + 99
    conn.execute(
        "INSERT INTO prop_account (account_id, firm_id, label, broker_login, "
        "  broker_server, phase, starting_balance, balance, status, "
        "  created_at, updated_at) "
        "VALUES (?,'wb','other','L-other','srv','eval1',100000,100000,"
        "        'active',?,?)",
        (other, datetime.utcnow().isoformat(), datetime.utcnow().isoformat()))
    conn.execute("UPDATE hedge_position SET account_id=? WHERE prop_ticket=?",
                 (other, 9001))
    r = factory.ledger_reconciliation(conn)
    by = {x["check"]: x for x in r["detail"]}
    check("a pair under the wrong lineage is caught",
          by["a pair belongs to its stage's lineage"]["ok"], False)
    check("...and named as I6",
          by["a pair belongs to its stage's lineage"]["invariant"], "I6")
    conn.execute("UPDATE hedge_position SET account_id=? WHERE prop_ticket=?",
                 (acct, 9001))

    # I5: two Ks inside one stage is a mid-stage re-freeze, which is the
    # -$76,717 bug seen from the pair rows.
    conn.execute("UPDATE hedge_position SET k_at_open=80.0 WHERE prop_ticket=?",
                 (9002,))
    r = factory.ledger_reconciliation(conn)
    by = {x["check"]: x for x in r["detail"]}
    check("two Ks inside one stage is caught",
          by["K is one number inside a stage"]["ok"], False)
    conn.execute("UPDATE hedge_position SET k_at_open=50.0 WHERE prop_ticket=?",
                 (9002,))

    # The day's verdict is stored, ONCE, however often the timer fires --
    # the gate is a count of days and a double firing must not make a
    # fortnight arrive sooner.
    factory.record_reconciliation(conn, actor="check")
    factory.record_reconciliation(conn, actor="check")
    check("one row per day, however many runs",
          conn.execute("SELECT COUNT(*) n FROM factory_recon").fetchone()["n"], 1)
    check("and the streak is one clean day",
          factory.clean_streak(conn), 1)

    # A drifting day breaks it, and the row stays as the record of why.
    conn.execute("UPDATE factory_recon SET verdict='drift'")
    check("a drifting day breaks the streak", factory.clean_streak(conn), 0)
    conn.close()


def test_no_module_defines_the_same_name_twice() -> None:
    """**THE LATER `def` WINS, SILENTLY, AND TAKES THE EARLIER ONE'S
    CALLERS WITH IT.**

    Written 1 Dec 2026, an hour after it cost the live box its whole
    heartbeat. `factory.py` gained a one-argument `_age_seconds(stamp)`
    for the allocator while a two-argument `_age_seconds(stamp, against)`
    already existed further down the same file. Python bound the later
    one, every allocator call passed a single argument, and `_apply_event`
    raised `missing 1 required positional argument` on EVERY
    PROP_SNAPSHOT -- one every five seconds, each a critical alert into
    the channel, for ninety seconds. The daily check, the naked check,
    the hedge gate, the payout-target refresh and the float check all
    ride on that one branch and all of them stopped.

    A second one was found by the same scan in `hedger.py`: a `_col` that
    shadowed an existing `_col` and quietly dropped `TypeError` from its
    except clause, so a None row would have raised where it used to
    return the default. That one had not bitten yet.

    Neither is a typo a reviewer would catch -- both names were chosen
    because they described the job, which is exactly why the name was
    already taken. Python does not warn, no linter here was running, and
    the only symptom is at the call site of whichever definition lost.

    Module level only. A method on a class, or a closure inside a
    function, is scoped and a duplicate there is a different question.
    """
    print("\n  -- no module defines the same name twice --")
    import ast as _ast
    root = pathlib.Path(__file__).resolve().parents[1] / "src" / "tradesync"
    clashes = []
    for path in sorted(root.rglob("*.py")):
        try:
            tree = _ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue                      # a parse error is another check's job
        seen: dict[str, int] = {}
        for node in tree.body:
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef,
                                 _ast.ClassDef)):
                if node.name in seen:
                    clashes.append(f"{path.name}: {node.name} defined at line "
                                   f"{seen[node.name]} and again at "
                                   f"{node.lineno}")
                seen[node.name] = node.lineno
    for c in clashes:
        print(f"    {c}")
    check("every module-level name is defined once", clashes, [])


def main() -> int:
    print("FUNDING FACTORY INVARIANTS")
    test_k_is_the_workbook_number()
    test_failing_costs_nothing()
    test_an_unrecovered_shortfall_walks_into_the_next_lineage()
    test_a_shortfall_can_be_written_off_but_only_on_purpose()
    test_a_refreeze_keeps_what_the_stage_has_already_measured()
    test_full_journey()
    test_sequential_only()
    test_k_is_frozen_inside_a_stage()
    test_friction_is_absorbed()
    test_payout_does_not_compound()
    test_edit_corrects_the_price_and_resizes_the_hedge()
    test_delete_is_not_a_blow_up()
    test_delete_refuses_to_erase_money()
    test_the_mirror_needs_no_stop()
    test_each_phase_has_its_own_fail_line()
    test_a_stage_pass_lifts_the_target_lock()
    test_a_funded_account_cannot_keep_an_eval_target_lock()
    test_moving_the_rollover_hour_forgives_nothing()
    test_the_funnel_counts_what_the_list_shows()
    test_erasing_a_lineage_keeps_the_money_it_made()
    test_a_refused_hedge_is_not_a_result()
    test_a_dragged_prop_order_moves_what_basis_is_measured_against()
    test_a_cancelled_prop_order_does_not_stay_a_live_pair()
    test_the_hedge_gate_says_whether_the_next_trade_will_be_hedged()
    test_the_margin_comes_from_the_broker_not_from_arithmetic()
    test_the_hedge_news_window_is_not_the_prop_firms()
    test_one_mark_for_every_line_that_can_fail_an_account()
    test_a_prop_position_with_nothing_behind_it_is_raised()
    test_readiness_names_the_cause()
    test_an_agent_on_a_retired_lineage_is_caught()
    test_a_dead_agents_last_words_are_not_the_present_tense()
    test_the_unhedged_counterfactual_is_minus_the_fee()
    test_the_journey_survives_the_stage_that_made_it()
    test_a_pair_is_filed_under_the_stage_it_was_taken_in()
    test_a_pair_is_keyed_by_its_lineage_as_well_as_its_ticket()
    test_no_path_looks_a_pair_up_by_ticket_alone()
    test_the_ledger_is_recomputable_from_the_pair_rows()
    test_no_module_defines_the_same_name_twice()
    test_the_bankroll_is_the_hedge_account_and_nobody_types_it()
    test_an_unmeasured_close_is_loud_and_the_ledger_is_checked_against_the_broker()
    test_an_open_positions_commission_is_not_drift()
    test_one_bad_event_does_not_wedge_the_pipeline()
    test_a_close_only_moves_the_books_of_the_lineage_that_owns_it()
    test_reconciliation_compares_one_account_with_itself()
    test_the_breach_line_is_the_line_k_is_sized_from()
    test_the_money_adds_up_whichever_pot_pays()
    test_a_settled_attempt_moves_the_bankroll_by_its_own_result()
    test_a_settled_attempt_authorises_nothing()
    test_the_day_is_the_firms_day()
    test_todays_room_comes_from_the_firm()
    test_the_allowance_is_a_share_of_what_the_account_started_with()
    test_a_banked_gain_is_room_the_day_earned()
    test_the_worst_point_is_what_failed_it()
    test_an_anchor_from_yesterday_is_not_an_answer()
    test_the_clock_is_printed_in_riyadh()
    test_a_balance_cannot_move_without_a_trade()
    test_a_phase_reset_is_not_a_loss()
    test_k_learns_what_the_hedge_actually_paid()
    test_economics_reports_measurements_and_not_placeholders()
    test_the_recovery_card_counts_what_the_hedge_already_made()
    test_the_same_transfer_twice_is_questioned()
    test_a_drift_clears_when_the_books_catch_up()
    test_the_drift_is_offered_as_a_movement_to_record()
    test_the_next_step_is_named_on_every_path()
    test_an_alert_does_not_outlive_its_condition()
    test_the_ladder_cannot_reach_the_factorys_account()
    test_a_hand_written_hedge_account_cannot_be_hedged_on()
    test_the_float_is_measured_against_what_it_carries()
    test_the_basis_the_agent_measured_is_the_basis_that_is_stored()
    test_a_hedge_with_no_mirrored_exit_is_visible()
    test_a_dropped_critical_is_not_silent()
    test_the_two_hosts_clocks_are_compared()
    test_a_brokers_clock_moving_under_the_daily_line_is_noticed()
    test_k_is_sized_on_the_fall_that_is_left()
    test_a_pass_is_a_new_set_of_books()
    test_a_lineage_can_begin_at_any_phase()
    test_the_fee_and_the_sunk_cost_are_two_numbers()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURE(S):")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("all factory invariants hold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
