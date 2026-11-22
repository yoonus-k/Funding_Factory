"""Erase a hedge withdrawal that no money ever made.

    python fix_orphan_withdrawal_2026-10-16.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

`factory.open_lineage` briefly recorded a purchase as two movements: a
`hedge_withdrawal` of the fee from the float to the bankroll, and then the
`eval_fee` against the bankroll. Correct bookkeeping for money that really
moves -- and still wrong, because the operator pays a prop firm by card and
nothing at all happens at the hedge broker.

Measured on this database, 16 Oct 2026:

  * flow 27, `hedge_withdrawal 600.00`, hedge account 1, note "to the bankroll,
    to buy a FTMO-100k-Hedge challenge"
  * the attempt it paid for (account 17) was deleted minutes later, which took
    its `eval_fee` with it
  * so the bankroll kept the +600 and lost the -600: `available` read 1,113.96
  * and the float's book read 2,400.00 against a broker holding 3,000.00, with
    the reconciliation reporting a 600.00 drift

THE BROKER'S BALANCE IS THE EVIDENCE. Exness is holding the full 3,000.00 that
the float was funded with, which is only possible if nothing was ever withdrawn.

WHAT IT CHANGES

Deletes exactly those `hedge_withdrawal` rows whose note says they were taken
to buy a challenge AND whose attempt no longer has a fee on the books. A
withdrawal the operator made by hand -- "profit taken" and the like -- is not
touched, and neither is one whose purchase is still on record: that pairing is
two true rows and deleting half of it would re-create the drift the other way.

Expect `available` to FALL by the amount deleted and the float's book to RISE
by it, until book and broker agree again.
"""
import os
import pathlib
import sqlite3
import sys

# The deployed tree on the VPS, and the checkout this file lives in -- so the
# same script rehearses against a downloaded snapshot on a laptop.
sys.path.insert(0, "/opt/tradesync")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
os.environ.setdefault("TRADESYNC_DB", "/opt/tradesync/tradesync.db")

if len(sys.argv) < 2:
    raise SystemExit(__doc__)

DB = sys.argv[1]
APPLY = "--apply" in sys.argv

if not APPLY:
    target = DB + ".rehearsal"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(target + suffix)
        except FileNotFoundError:
            pass
    # `shutil.copy` takes the main file and leaves the -wal behind, so the
    # rehearsal ran against a database missing every write since the last
    # checkpoint -- including, once, the schema migration the fix depends on.
    # `Connection.backup` reads through the WAL, which is the whole point of it.
    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    DB = target

from tradesync.live.copier import fleet                              # noqa: E402
from tradesync.live.hedge import factory

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row

rows = conn.execute("""
    SELECT flow_id, hedge_account_id, amount, at_ts, note
      FROM cash_flow
     WHERE kind = 'hedge_withdrawal'
       AND note LIKE '%to buy a%challenge%'
     ORDER BY flow_id""").fetchall()

print("WITHDRAWALS RECORDED BY A PURCHASE")
for r in rows:
    print(f"  flow {r['flow_id']}  hedge #{r['hedge_account_id']}  "
          f"{r['amount']:,.2f}  {r['at_ts'][:19]}  {r['note']}")
if not rows:
    print("  none -- no purchase has moved money out of a float")
    print("\nnothing to do.")
    raise SystemExit(0)

# A WITHDRAWAL WHOSE PURCHASE IS STILL ON RECORD IS HALF OF A TRUE PAIR.
# Deleting it would make the bankroll short by a fee it really did pay out of
# money the float really did hand over. Only an orphan goes.
# The pairing is EXACT, not a same-day guess: `open_lineage` wrote the
# withdrawal and then called `control.account_add`, in one transaction, so the
# fee is the very next cash_flow row and carries the same amount. Matching on
# "a fee of 600 somewhere today" found attempt 16's fee from three hours
# earlier and left the orphan sitting there.
orphans, paired = [], []
for r in rows:
    nxt = conn.execute(
        "SELECT kind, amount FROM cash_flow WHERE flow_id > ? "
        "ORDER BY flow_id LIMIT 1", (int(r["flow_id"]),)).fetchone()
    pair = (nxt is not None and nxt["kind"] == "eval_fee"
            and round(abs(float(nxt["amount"])) - float(r["amount"]), 2) == 0.0)
    (paired if pair else orphans).append(r)

for r in paired:
    print(f"\n  LEFT ALONE  flow {r['flow_id']} -- the fee it paid for is "
          f"still the next row on the books -- this pairing is two true rows, "
          f"and deleting half of it would re-create the drift the other way.")
if not orphans:
    print("\nnothing to do -- every purchase withdrawal still has its fee.")
    raise SystemExit(0)

hids = sorted({int(r["hedge_account_id"]) for r in orphans})
moved = round(sum(float(r["amount"]) for r in orphans), 2)        # positive

before_bank = fleet.bankroll(conn)
before_acc = {h: next(a for a in factory.hedge(conn)["accounts"]
                      if a["hedge_account_id"] == h) for h in hids}

print("\nBEFORE")
print(f"  available        {before_bank['available']:>12,.2f}")
print(f"  in hedge accts   {before_bank['in_hedge_accounts']:>12,.2f}")
print(f"  hedge withdrawn  {before_bank['hedge_withdrawn']:>12,.2f}")
for h, a in before_acc.items():
    print(f"  #{h} {a['label']}: book {a['book']:,.2f} vs broker "
          f"{a['balance']:,.2f} -> drift {a['drift']:,.2f} "
          f"({'agrees' if a['agrees'] else 'OFF'})")

# Counted BEFORE the delete, or the check below compares a number to itself.
hand_before = conn.execute(
    "SELECT COUNT(*) n FROM cash_flow WHERE kind='hedge_withdrawal' AND note NOT LIKE '%to buy a%'").fetchone()["n"]

conn.execute("BEGIN")
marks = ",".join("?" * len(orphans))
deleted = conn.execute(
    f"DELETE FROM cash_flow WHERE flow_id IN ({marks})",
    [int(r["flow_id"]) for r in orphans]).rowcount

after_bank = fleet.bankroll(conn)
after_acc = {h: next(a for a in factory.hedge(conn)["accounts"]
                     if a["hedge_account_id"] == h) for h in hids}

print("\nAFTER")
print(f"  available        {after_bank['available']:>12,.2f}")
print(f"  in hedge accts   {after_bank['in_hedge_accounts']:>12,.2f}")
print(f"  hedge withdrawn  {after_bank['hedge_withdrawn']:>12,.2f}")
for h, a in after_acc.items():
    print(f"  #{h} {a['label']}: book {a['book']:,.2f} vs broker "
          f"{a['balance']:,.2f} -> drift {a['drift']:,.2f} "
          f"({'agrees' if a['agrees'] else 'OFF'})")

checks = [
    ("exactly the orphans were deleted", deleted == len(orphans)),
    ("the bankroll gave back what it never received",
     round(before_bank["available"] - after_bank["available"], 2) == moved),
    ("the float's book rose by exactly that",
     round(after_bank["in_hedge_accounts"]
           - before_bank["in_hedge_accounts"], 2) == moved),
    # THE EVIDENCE. The broker never moved, so the book agreeing with it after
    # this is the whole proof the withdrawal had no business being there.
    ("every touched float now agrees with its broker",
     all(a["agrees"] for a in after_acc.values())),
    ("no hand-made withdrawal was touched",
     conn.execute("SELECT COUNT(*) n FROM cash_flow WHERE kind='hedge_withdrawal' AND note NOT LIKE '%to buy a%'").fetchone()["n"] == hand_before),
    ("no fee was touched", after_bank["fee_count"] == before_bank["fee_count"]),
    ("...and the fees still stand at the same figure",
     round(after_bank["fees_paid"] - before_bank["fees_paid"], 2) == 0.0),
    # The total falls, because money the books thought the operator had in hand
    # was never there. `net` is fees against hedge earnings and does not move.
    ("the strategy's net is unchanged",
     round(after_bank["net"] - before_bank["net"], 2) == 0.0),
]
print("\nCHECKS")
for label, held in checks:
    print(f"  {'ok  ' if held else 'FAIL'}  {label}")

if not all(held for _, held in checks):
    conn.execute("ROLLBACK")
    print("\nROLLED BACK -- nothing changed.")
    raise SystemExit(1)

if APPLY:
    conn.execute("COMMIT")
    print(f"\napplied: {deleted} withdrawal(s) erased, {moved:,.2f} that never "
          f"left the broker.")
else:
    conn.execute("ROLLBACK")
    print(f"\nrehearsed: would erase {deleted} ({moved:,.2f}). "
          f"Re-run with --apply.")
