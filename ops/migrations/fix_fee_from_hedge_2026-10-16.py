"""Move evaluation fees off the hedge float and onto the bankroll.

    python fix_fee_from_hedge_2026-10-16.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

`control.account_add` used to accept `fee_from_hedge_account_id`, which wrote
an `eval_fee` row with `hedge_account_id` set. `fleet.bankroll` then counted
that fee out of the FLOAT and never out of the bankroll.

The trouble is that nothing moved at the broker. A prop firm is paid by card,
out of your own money; the hedge float is money sitting at a broker so it can
carry a position. Tagging the fee to the float asserted a withdrawal that never
happened.

Measured on this database, 16 Oct 2026:

  * flow 25, `eval_fee -600.00`, account 16, tagged to hedge account 1
  * the books said that float held 2,400.00
  * the broker said 3,000.00
  * the reconciliation reported a 600.00 drift it could not explain

...and sixteen minutes earlier the operator had withdrawn 568.44 from that same
float to the bankroll by hand, which is the honest version of the same
intention. The purchase then debited the float a second time.

WHAT IT CHANGES

`cash_flow.hedge_account_id` -> NULL on every `eval_fee` row that has one. The
amount, the account, the date and the fee's standing as a cost against the
strategy are all untouched: it is the same fee, charged to the pot that
actually paid it.

It does NOT invent a withdrawal to match. Going forward `factory.open_lineage`
records one when the money really does come out of the float, but inventing one
here would assert a second broker movement that also never happened -- and the
broker's balance is the evidence: it is 3,000.00, which is the funded figure
with nothing taken out for a fee.

Expect `available` to FALL by the amount re-pointed, and the float's book to
RISE by it until it agrees with the broker again.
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

from tradesync.live.copier import fleet                           # noqa: E402
from tradesync.live.hedge import factory

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row

rows = conn.execute("""
    SELECT c.flow_id, c.account_id, c.hedge_account_id, c.amount, c.at_ts,
           a.label AS account_label, h.label AS hedge_label
      FROM cash_flow c
      LEFT JOIN prop_account a USING (account_id)
      LEFT JOIN hedge_account h ON h.hedge_account_id = c.hedge_account_id
     WHERE c.kind = 'eval_fee' AND c.hedge_account_id IS NOT NULL
     ORDER BY c.flow_id""").fetchall()

print("FEES CHARGED TO A HEDGE ACCOUNT")
for r in rows:
    print(f"  flow {r['flow_id']}  account {r['account_id']} "
          f"({r['account_label']})  {r['amount']:,.2f}  "
          f"-> {r['hedge_label']}  {r['at_ts'][:16]}")
if not rows:
    print("  none -- every fee is already a bankroll fee")
    print("\nnothing to do.")
    raise SystemExit(0)

touched = sorted({int(r["hedge_account_id"]) for r in rows})
moved = round(sum(float(r["amount"]) for r in rows), 2)       # negative

before_bank = fleet.bankroll(conn)
before_acc = {hid: next(a for a in factory.hedge(conn)["accounts"]
                        if a["hedge_account_id"] == hid) for hid in touched}

print("\nBEFORE")
print(f"  available        {before_bank['available']:>12,.2f}")
print(f"  in hedge accts   {before_bank['in_hedge_accounts']:>12,.2f}")
print(f"  fees (bankroll)  {before_bank['fees_from_bankroll']:>12,.2f}")
print(f"  fees (float)     {before_bank['fees_from_hedge']:>12,.2f}")
for hid, a in before_acc.items():
    print(f"  #{hid} {a['label']}: book {a['book']:,.2f} vs broker "
          f"{a['balance']:,.2f} -> drift {a['drift']:,.2f} "
          f"({'agrees' if a['agrees'] else 'OFF'})")

conn.execute("BEGIN")
changed = conn.execute(
    "UPDATE cash_flow SET hedge_account_id = NULL "
    "WHERE kind = 'eval_fee' AND hedge_account_id IS NOT NULL").rowcount

after_bank = fleet.bankroll(conn)
after_acc = {hid: next(a for a in factory.hedge(conn)["accounts"]
                       if a["hedge_account_id"] == hid) for hid in touched}

print("\nAFTER")
print(f"  available        {after_bank['available']:>12,.2f}")
print(f"  in hedge accts   {after_bank['in_hedge_accounts']:>12,.2f}")
print(f"  fees (bankroll)  {after_bank['fees_from_bankroll']:>12,.2f}")
print(f"  fees (float)     {after_bank['fees_from_hedge']:>12,.2f}")
for hid, a in after_acc.items():
    print(f"  #{hid} {a['label']}: book {a['book']:,.2f} vs broker "
          f"{a['balance']:,.2f} -> drift {a['drift']:,.2f} "
          f"({'agrees' if a['agrees'] else 'OFF'})")

# `moved` is negative (a fee), so the bankroll falls by it and the float rises.
checks = [
    ("every tagged fee was re-pointed", changed == len(rows)),
    ("none is left on the float side", after_bank["fees_from_hedge"] == 0.0),
    ("the bankroll now carries them",
     round(after_bank["fees_from_bankroll"] - before_bank["fees_from_bankroll"], 2)
     == round(-moved, 2)),
    ("available fell by exactly that",
     round(after_bank["available"] - before_bank["available"], 2) == round(moved, 2)),
    ("the float's book rose by exactly that",
     round(after_bank["in_hedge_accounts"] - before_bank["in_hedge_accounts"], 2)
     == round(-moved, 2)),
    # THE EVIDENCE. The broker never moved, so the book agreeing with it after
    # this is the whole proof that the fee had no business being there.
    ("every touched float now agrees with its broker",
     all(a["agrees"] for a in after_acc.values())),
    ("the TOTAL is unchanged -- money only changed pockets",
     round(after_bank["total"] - before_bank["total"], 2) == 0.0),
    ("...and so is the strategy's net",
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
    print(f"\napplied: {changed} fee(s) moved onto the bankroll.")
else:
    conn.execute("ROLLBACK")
    print(f"\nrehearsed: would move {changed}. Re-run with --apply.")
