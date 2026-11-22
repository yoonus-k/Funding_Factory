"""Put back the two hedge trades that deleting attempt 24 destroyed.

    python restore_attempt24_pairs_2026-10-22.py <db> [--withdrew] [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT HAPPENED

Attempt 24 was erased from the dashboard. `hedge_position` is in
`ACCOUNT_TABLES`, so `control.account_delete` took every pair the lineage had
ever opened -- and those two pairs were REAL POSITIONS THAT REALLY TRADED on
the Exness float:

    2104954982 -> hedge 2617409987   0.35 XAUUSDr sell   +264.04, cost 2.45
    2106031631 -> hedge 2618595123   0.35 XAUUSDr sell   +194.78, cost 2.45

453.92 net. Deleting the record of a trade does not un-make the money it
earned, exactly as deleting the record of a purchase does not un-pay a prop
firm -- which this code already knew about fees and did not know about pairs.
`factory.delete_lineage` now detaches them instead; this repairs the one
lineage that was deleted before that landed.

AND A SECOND THING HAPPENED AT THE SAME TIME

At 18:38:37 the Exness balance went 3,453.92 -> 3,000.00. No `hedge_withdrawal`
was recorded against it, so 453.92 left the broker with nothing on the books
to say where it went.

The two are equal and opposite, which is why `reconcile` currently reports
drift 0.00: the books lost 453.92 because the pairs were destroyed, and the
broker lost 453.92 because money moved. **The check that exists to catch an
unrecorded withdrawal was silenced by the delete.** Putting the pairs back
without also recording the movement would therefore surface a 453.92 drift --
which is the honest state, and is why `--withdrew` exists:

    (no flag)     restore the pairs only. The books will then show a 453.92
                  drift against the broker, correctly pointing at money that
                  left Exness with no record.
    --withdrew    ...and record that 453.92 as a withdrawal to the bankroll,
                  which is what the amount and the timing say it was. The
                  books then agree with the broker again AND the money is
                  back in `available` instead of having vanished.

Only the operator knows which. The default cannot invent a cash movement.
"""
import os
import pathlib
import sqlite3
import sys

sys.path.insert(0, "/opt/tradesync")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
os.environ.setdefault("TRADESYNC_DB", "/opt/tradesync/tradesync.db")

if len(sys.argv) < 2:
    raise SystemExit(__doc__)

DB = sys.argv[1]
APPLY = "--apply" in sys.argv
WITHDREW = "--withdrew" in sys.argv
HEDGE_ACCOUNT = 1
MOVED_AT = "2026-10-22T18:38:37"

#: Copied from a snapshot taken at 17:53, before the delete. Every field as it
#: stood, including the latency the agent measured and the note the guard left
#: -- `stage` is kept as the name of the phase they were opened in, while
#: `stage_id` and `account_id` are NULL because those rows are gone.
PAIRS = [
    {"prop_ticket": 2104954982, "hedge_ticket": 2617409987,
     "symbol": "XAUUSDr", "prop_side": "buy", "hedge_side": "sell",
     "lots": 0.35, "k_at_open": 71.69967423193566,
     "prop_entry": 4050.701, "hedge_entry": 4050.541,
     "basis_points": 15.999999999985448,
     "prop_sl": 4042.756, "prop_tp": 4067.029, "hedge_exit": 4042.997,
     "exec_cost": 2.45, "realised_pnl": 264.04, "state": "closed",
     "note": "prop position closed | restored: attempt #24 was erased and "
             "took this trade's record with it",
     "opened_at": "2026-10-22T14:13:34.740393",
     "closed_at": "2026-10-22T16:41:26.803662",
     "detect_latency_ms": 40.687, "fill_latency_ms": 32.396,
     "stage": "eval1", "hedge_account_id": HEDGE_ACCOUNT},
    {"prop_ticket": 2106031631, "hedge_ticket": 2618595123,
     "symbol": "XAUUSDr", "prop_side": "buy", "hedge_side": "sell",
     "lots": 0.35, "k_at_open": 71.69967423193566,
     "prop_entry": 4041.9049999999997, "hedge_entry": 4041.737,
     "basis_points": 16.79999999996653,
     "prop_sl": 4031.915, "prop_tp": 4066.373, "hedge_exit": 4036.172,
     "exec_cost": 2.45, "realised_pnl": 194.78, "state": "closed",
     "note": "dead-man: no prop heartbeat for 1800s | restored: attempt #24 "
             "was erased and took this trade's record with it",
     "opened_at": "2026-10-22T16:41:46.845894",
     "closed_at": "2026-10-22T17:07:34.621005",
     "detect_latency_ms": 37.348, "fill_latency_ms": 29.977,
     "stage": "eval1", "hedge_account_id": HEDGE_ACCOUNT},
]
EARNED = round(sum(p["realised_pnl"] - p["exec_cost"] for p in PAIRS), 2)

if not APPLY:
    target = DB + ".rehearsal"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(target + suffix)
        except FileNotFoundError:
            pass
    # `Connection.backup`, not `shutil.copy`: the copy takes the main file and
    # leaves the -wal behind, so the rehearsal runs against a database missing
    # every write since the last checkpoint.
    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    DB = target

from tradesync.live.copier import control, fleet                  # noqa: E402
from tradesync.live.hedge import factory

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row
conn.isolation_level = None

before_book = factory.reconcile(conn, HEDGE_ACCOUNT)
before_bank = fleet.bankroll(conn)
pairs_before = conn.execute(
    "SELECT COUNT(*) n FROM hedge_position WHERE state='closed'").fetchone()["n"]
live_before = [r["account_id"] for r in conn.execute(
    "SELECT account_id FROM prop_account WHERE closed_at IS NULL "
    "ORDER BY account_id")]

print("BEFORE")
print(f"  float book {before_book['book']:>10,.2f}   broker "
      f"{before_book['broker_balance']:>10,.2f}   drift "
      f"{before_book['drift']:>8,.2f}   agrees {before_book['agrees']}")
print(f"  available  {before_bank['available']:>10,.2f}   in float "
      f"{before_bank['in_hedge_accounts']:>10,.2f}   total "
      f"{before_bank['total']:>10,.2f}")
print(f"  settled pairs on record: {pairs_before}")

conn.execute("BEGIN")

already = [p["prop_ticket"] for p in PAIRS if conn.execute(
    "SELECT 1 FROM hedge_position WHERE prop_ticket=?",
    (p["prop_ticket"],)).fetchone()]
if already:
    conn.execute("ROLLBACK")
    raise SystemExit(f"  already present: {already}. Nothing to do.")

print("\nRESTORING")
for p in PAIRS:
    cols = ", ".join(p)
    marks = ", ".join("?" * len(p))
    conn.execute(f"INSERT INTO hedge_position ({cols}) VALUES ({marks})",
                 tuple(p.values()))
    print(f"  prop {p['prop_ticket']} -> hedge {p['hedge_ticket']}  "
          f"{p['lots']} {p['symbol']} {p['hedge_side']}  "
          f"{p['realised_pnl']:+,.2f} less {p['exec_cost']:,.2f} cost")
print(f"  = {EARNED:,.2f} net, back on the books")

moved = 0.0
if WITHDREW:
    r = control.cash_add(conn, kind="hedge_withdrawal", amount=EARNED,
                         hedge_account_id=HEDGE_ACCOUNT, at_ts=MOVED_AT,
                         note="profit taken — recorded late: the Exness "
                              "balance moved 3,453.92 -> 3,000.00 at 18:38:37 "
                              "with nothing on the books to say so",
                         actor="repair")
    print(f"\n  recorded the {EARNED:,.2f} that left Exness at "
          f"{MOVED_AT[11:]} -> {r.get('ok')}")
    moved = EARNED

after_book = factory.reconcile(conn, HEDGE_ACCOUNT)
after_bank = fleet.bankroll(conn)

print("\nAFTER")
print(f"  float book {after_book['book']:>10,.2f}   broker "
      f"{after_book['broker_balance']:>10,.2f}   drift "
      f"{after_book['drift']:>8,.2f}   agrees {after_book['agrees']}")
print(f"  available  {after_bank['available']:>10,.2f}   in float "
      f"{after_bank['in_hedge_accounts']:>10,.2f}   total "
      f"{after_bank['total']:>10,.2f}")

checks = [
    # THE TRADES ARE BACK, and they belong to no attempt -- the attempt really
    # was erased and this does not invent it again.
    ("both trades are on the record again", conn.execute(
        "SELECT COUNT(*) n FROM hedge_position WHERE prop_ticket IN (?,?)",
        tuple(p["prop_ticket"] for p in PAIRS)).fetchone()["n"] == 2),
    ("...attached to the float that holds the money", conn.execute(
        "SELECT COUNT(*) n FROM hedge_position WHERE prop_ticket IN (?,?) "
        "AND hedge_account_id=?",
        (*[p["prop_ticket"] for p in PAIRS], HEDGE_ACCOUNT)).fetchone()["n"] == 2),
    ("...and to no attempt, because the attempt is gone", conn.execute(
        "SELECT COUNT(*) n FROM hedge_position WHERE prop_ticket IN (?,?) "
        "AND account_id IS NULL",
        tuple(p["prop_ticket"] for p in PAIRS)).fetchone()["n"] == 2),
    ("...pointing at no stage that does not exist", conn.execute(
        "SELECT COUNT(*) n FROM hedge_position WHERE stage_id IS NOT NULL "
        "AND stage_id NOT IN (SELECT stage_id FROM hedge_stage)"
    ).fetchone()["n"] == 0),
    ("what the hedge has earned rises by exactly what they made",
     round(after_bank["hedge_pnl"] - before_bank["hedge_pnl"], 2) == EARNED),
    ("...and so does the strategy's result",
     round(after_bank["net"] - before_bank["net"], 2) == EARNED),
    ("no attempt is resurrected", conn.execute(
        "SELECT COUNT(*) n FROM prop_account WHERE account_id=24"
    ).fetchone()["n"] == 0),
    ("...no ledger either", conn.execute(
        "SELECT COUNT(*) n FROM hedge_ledger WHERE account_id=24"
    ).fetchone()["n"] == 0),
    ("the live lineage is untouched", [
        r["account_id"] for r in conn.execute(
            "SELECT account_id FROM prop_account WHERE closed_at IS NULL "
            "ORDER BY account_id")] == live_before),
    ("no fee moved",
     round(after_bank["fees_paid"] - before_bank["fees_paid"], 2) == 0.0),
]

if WITHDREW:
    checks += [
        # THE MONEY IS SOMEWHERE AGAIN. It left the broker; saying so puts it
        # in `available` instead of leaving it missing from both sides.
        ("the withdrawal is on the books",
         round(after_bank["hedge_withdrawn"] - before_bank["hedge_withdrawn"],
               2) == EARNED),
        ("...so it is spendable money, not money that vanished",
         round(after_bank["available"] - before_bank["available"], 2) == EARNED),
        ("the books agree with the broker again", bool(after_book["agrees"])),
        ("...at the broker's own figure",
         abs(float(after_book["drift"])) < 0.005),
        # AND THE TOTAL IS WHAT IT WAS BEFORE THE DELETE: 4,071.22.
        ("the total is back where it was before any of this",
         round(after_bank["total"], 2) == round(
             before_bank["total"] + EARNED, 2)),
    ]
else:
    checks += [
        # WITHOUT THE CASH MOVEMENT the drift is real and should be loud: the
        # money left Exness and nothing says where it went.
        ("the drift now points at the money that left the broker",
         abs(float(after_book["drift"]) + EARNED) < 0.005),
        ("...which is the honest state until the movement is recorded",
         not after_book["agrees"]),
    ]

print("\nCHECKS")
for label, held in checks:
    print(f"  {'ok  ' if held else 'FAIL'}  {label}")

if not all(held for _, held in checks):
    conn.execute("ROLLBACK")
    print("\n  ROLLED BACK -- nothing changed.")
    raise SystemExit(1)

if APPLY:
    conn.execute("COMMIT")
    print(f"\n  applied: {EARNED:,.2f} of hedge profit restored"
          + (f", and the {EARNED:,.2f} that left Exness recorded."
             if WITHDREW else ", with the drift left to be explained."))
else:
    conn.execute("ROLLBACK")
    print("\n  rehearsed. Re-run with --apply.")
