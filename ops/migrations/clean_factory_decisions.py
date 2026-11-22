"""Erase routing decisions the copier should never have recorded.

    python clean_factory_decisions.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

`prop_account` is shared between the ladder and the Funding Factory, and until
the clause added to `router.evaluate` the factory's hedged lineages were
enumerated as routing candidates like any other row. Nothing was ever SENT to
one -- the prop agent registers as role `prop`, `evaluate`'s LEFT JOIN wants
`slave`, so each lineage came back unbound and drew a `skip / node_unbound`
before a single sizing rule ran -- but the skip was written down.

Those rows are not history. A routing decision is the record of a question the
fleet asked about an account, and this question should never have been asked:
the account is read-only to the copier by design. Left in place they put the
factory's lineages in the trades-history account filter (`a13 - factory`, on a
master BUY LIMIT it had nothing to do with) and they are the rows the calendar's
ghost column was tallying as `3x no terminal bound` on a healthy fleet.

WHAT IT WILL NOT TOUCH

Only rows that are BOTH on a factory-owned account AND a skip. A `copy`
decision on a factory account would mean the copier had actually cleared a trade
onto a hedged prop account -- the thing this was all supposed to be impossible
-- and deleting that would destroy the evidence of the worst thing in this
codebase. If one exists this script refuses outright and says so.

`execution`, `execution_close` and `signal` are untouched: a decision that
reached a terminal left a trade, and a trade is always history.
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

from tradesync.live.copier import fleet                                    # noqa: E402

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row

owned = sorted(fleet.factory_account_ids(conn))
print(f"factory-owned accounts: {owned or 'none'}")
if not owned:
    print("\nnothing to do.")
    raise SystemExit(0)

marks = ",".join("?" * len(owned))

print("\nBEFORE")
rows = conn.execute(f"""
    SELECT d.decision_id, d.signal_id, d.account_id, d.decision, d.reason,
           d.decided_at, d.delivered_at, a.label, s.master_ticket, s.symbol
      FROM routing_decision d
      JOIN prop_account a USING (account_id)
      LEFT JOIN signal s ON s.signal_id = d.signal_id
     WHERE d.account_id IN ({marks})
     ORDER BY d.decision_id""", owned).fetchall()
for r in rows:
    print(f"  #{r['decision_id']:<5} signal {r['signal_id']} "
          f"({r['symbol']} {r['master_ticket']})  account {r['account_id']} "
          f"({r['label']})  {r['decision']}/{r['reason']}  {r['decided_at']}")
if not rows:
    print("  none -- the router has not decided on a factory account")
    print("\nnothing to do.")
    raise SystemExit(0)

# THE REFUSAL THAT MATTERS. A `copy` here would mean the copier cleared a trade
# onto a hedged prop account, which is the event this whole change exists to
# make impossible -- and the LAST thing to do with that evidence is delete it.
clears = [r for r in rows if r["decision"] != "skip"]
if clears:
    print(f"\nREFUSED: {len(clears)} decision(s) on a factory account are not "
          f"skips:")
    for r in clears:
        print(f"  #{r['decision_id']} signal {r['signal_id']} account "
              f"{r['account_id']} -> {r['decision']}"
              f"{' DELIVERED ' + r['delivered_at'] if r['delivered_at'] else ''}")
    print("  A trade was cleared onto an account the copier must never reach.\n"
          "  That is evidence, not noise. Nothing has been deleted. Investigate\n"
          "  the executions on these accounts before running this again.")
    raise SystemExit(2)

delivered = [r for r in rows if r["delivered_at"]]
if delivered:
    print(f"\nREFUSED: {len(delivered)} skip(s) carry a delivered_at stamp, "
          "which a skip cannot have. Nothing deleted.")
    raise SystemExit(2)

# Same reasoning one table over: a skip places no order, so there must be no
# execution on these accounts. If there is, the row is not what it claims.
execs = conn.execute(
    f"SELECT COUNT(*) n FROM execution WHERE account_id IN ({marks})",
    owned).fetchone()["n"]
if execs:
    print(f"\nREFUSED: {execs} execution row(s) exist on factory accounts. A "
          "skip opens nothing, so these decisions are not what they say. "
          "Nothing deleted.")
    raise SystemExit(2)

other_before = conn.execute(
    f"SELECT COUNT(*) n FROM routing_decision "
    f"WHERE account_id NOT IN ({marks})", owned).fetchone()["n"]

if not APPLY:
    print(f"\nrehearsing on {DB}")

conn.execute("BEGIN")
deleted = conn.execute(
    f"DELETE FROM routing_decision WHERE account_id IN ({marks}) "
    f"AND decision = 'skip'", owned).rowcount

# The ladder's own record must be untouched to the row. This is the whole
# safety property of the script, so it is asserted rather than assumed.
other_after = conn.execute(
    f"SELECT COUNT(*) n FROM routing_decision "
    f"WHERE account_id NOT IN ({marks})", owned).fetchone()["n"]
left = conn.execute(
    f"SELECT COUNT(*) n FROM routing_decision WHERE account_id IN ({marks})",
    owned).fetchone()["n"]

checks = [
    ("deleted exactly the rows listed above", deleted == len(rows)),
    ("no factory decision remains", left == 0),
    ("the ladder's decisions are untouched", other_after == other_before),
    ("the ladder still has a record", other_after > 0),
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
    print(f"\napplied: {deleted} phantom decision(s) deleted, "
          f"{other_after} ladder decision(s) kept.")
else:
    conn.execute("ROLLBACK")
    print(f"\nrehearsed: would delete {deleted}, would keep {other_after}. "
          "Re-run with --apply.")
