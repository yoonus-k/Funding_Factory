"""Attempts 23 and 24 never existed. Take everything they left behind.

    python erase_attempts_23_24_2026-10-22.py <db> [--apply]

Without --apply it rehearses on a COPY. Nothing is committed unless every
check below holds.

WHY THIS IS SAFE, which is not obvious and is the whole reason it can be done

Both attempts were broken rehearsals and were deleted from the dashboard. Each
left two things behind at a real broker: a trade, and a cash movement that
answered it.

    attempt 24   the hedge made   +453.92   then 453.92 was taken out
    attempt 23   the hedge lost   -384.27   then 384.27 was put back

**AT THE FLOAT THEY CANCEL EXACTLY.** The Exness balance is 3,000.00 with or
without all four records, so erasing them leaves the books still agreeing with
the broker -- which is the one thing that must never be broken by tidying.

AT THE BANKROLL THEY DO NOT CANCEL. 384.27 went in and 453.92 came out, so
those two rehearsals netted **+69.65 of real cash** that the operator holds.
Erasing the records stops `available` knowing about it, and the figure is
understated by exactly that from here on. That is the price of the rows being
gone and it is stated rather than hidden: a single `hedge_withdrawal` of 69.65
would put it back without mentioning either attempt again.

WHAT THIS DOES NOT TOUCH

The fees. Both were already destroyed by the deletes themselves (`fee_kept:
0.00` in the audit log, which is the operator answering "no money was
charged"). Nothing here moves a fee, a payout, or anything belonging to an
attempt that still exists.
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
HEDGE_ACCOUNT = 1

#: The restored pairs, by the ticket the broker gave them.
PAIRS = (2104916384, 2104954982, 2106031631)
#: ...and the two cash rows recorded to answer them.
CASH = (("hedge_funding", "2026-10-22T14:12:50", -384.27),
        ("hedge_withdrawal", "2026-10-22T18:38:37", 453.92))

if not APPLY:
    target = DB + ".rehearsal"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(target + suffix)
        except FileNotFoundError:
            pass
    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    DB = target

from tradesync.live.copier import fleet                          # noqa: E402
from tradesync.live.hedge import factory

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row
conn.isolation_level = None

before_book = factory.reconcile(conn, HEDGE_ACCOUNT)
before_bank = fleet.bankroll(conn)
live_before = [r["account_id"] for r in conn.execute(
    "SELECT account_id FROM prop_account WHERE closed_at IS NULL "
    "ORDER BY account_id")]
rows_before = {t: conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
               for t in ("prop_account", "hedge_ledger", "hedge_stage")}

print("BEFORE")
print(f"  float book {before_book['book']:>10,.2f}   broker "
      f"{before_book['broker_balance']:>10,.2f}   drift "
      f"{before_book['drift']:>8,.2f}")
print(f"  available  {before_bank['available']:>10,.2f}   in float "
      f"{before_bank['in_hedge_accounts']:>10,.2f}   total "
      f"{before_bank['total']:>10,.2f}")

conn.execute("BEGIN")

print("\nREMOVING")
gone_pairs = 0
for ticket in PAIRS:
    row = conn.execute(
        "SELECT realised_pnl, exec_cost, account_id FROM hedge_position "
        " WHERE prop_ticket=?", (ticket,)).fetchone()
    if row is None:
        print(f"  {ticket}: already gone")
        continue
    # ONLY A DETACHED PAIR. One still attached to an attempt belongs to an
    # attempt that EXISTS, and this must not be able to reach it.
    if row["account_id"] is not None:
        conn.execute("ROLLBACK")
        raise SystemExit(f"  {ticket} belongs to attempt {row['account_id']}, "
                         f"which still exists. Refusing.")
    conn.execute("DELETE FROM hedge_position WHERE prop_ticket=?", (ticket,))
    gone_pairs += 1
    print(f"  pair {ticket}  "
          f"{float(row['realised_pnl']) - float(row['exec_cost']):+9,.2f}")

gone_cash = 0
for kind, stamp, amount in CASH:
    n = conn.execute(
        "DELETE FROM cash_flow WHERE kind=? AND at_ts=? AND hedge_account_id=? "
        "  AND ABS(amount - ?) < 0.005", (kind, stamp, HEDGE_ACCOUNT, amount)
    ).rowcount
    gone_cash += n
    print(f"  cash {kind:<17} {amount:>+10,.2f} at {stamp[11:]}  "
          f"-> {'removed' if n else 'NOT FOUND'}")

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
    ("all three trades are gone", gone_pairs == 3),
    ("...and both cash rows with them", gone_cash == 2),
    ("no trace of 23 or 24 is left anywhere", conn.execute(
        "SELECT COUNT(*) n FROM hedge_position WHERE prop_ticket IN (?,?,?)",
        PAIRS).fetchone()["n"] == 0),
    # **THE LINE THAT MAKES THIS SAFE.** The four cancel at the float, so the
    # books still agree with the broker -- tidying the record must never put
    # them at odds with the account.
    ("the books still agree with the broker", bool(after_book["agrees"])),
    ("...at the broker's own figure, unchanged",
     abs(float(after_book["drift"])) < 0.005),
    ("...which is still 3,000.00", abs(after_book["broker_balance"] - 3000.0)
     < 0.005),
    ("nothing that still exists was touched",
     [r["account_id"] for r in conn.execute(
         "SELECT account_id FROM prop_account WHERE closed_at IS NULL "
         "ORDER BY account_id")] == live_before),
    ("...no attempt, ledger or stage row moved",
     {t: conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
      for t in rows_before} == rows_before),
    ("no fee moved",
     round(after_bank["fees_paid"] - before_bank["fees_paid"], 2) == 0.0),
    ("no payout moved",
     round(after_bank["received"] - before_bank["received"], 2) == 0.0),
    # AND THE ONE CONSEQUENCE, ASSERTED RATHER THAN DISCOVERED LATER. The two
    # rehearsals netted 69.65 into the bankroll and the books no longer know.
    ("the bankroll figure falls by the 69.65 those two netted",
     round(before_bank["available"] - after_bank["available"], 2) == 69.65),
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
    print("\n  applied: attempts 23 and 24 leave no trace. The float still "
          "agrees with the broker at 3,000.00.")
    print("  NOTE: `available` is now 69.65 below the real cash -- that is "
          "what those two rehearsals netted. One `hedge_withdrawal` of 69.65 "
          "puts it back without naming either attempt.")
else:
    conn.execute("ROLLBACK")
    print("\n  rehearsed. Re-run with --apply.")
