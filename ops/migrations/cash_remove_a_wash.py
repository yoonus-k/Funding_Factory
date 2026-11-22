"""Remove cash rows that CANCEL EACH OTHER OUT, and nothing else.

    python cash_remove_a_wash.py <db> --flows 67,68 [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every assertion holds.

WHAT THIS IS FOR
----------------

An operator mis-click books a movement that never should have existed, and the
correcting click books its opposite. Both are now in `cash_flow`, both are
real rows, and together they describe a journey the money never took.

4 Nov 2026, after attempt 34 failed. The procedure is: take the hedge profit
back to the bankroll, THEN buy the next challenge. What was recorded instead:

    00:37  eval_fee           -600.00   challenge 35 bought
    00:38  hedge_funding      -571.14   "more capital"   <- never meant
    00:40  hedge_withdrawal   +571.14   "pull"           <- undoes it
    00:40  hedge_withdrawal   +571.14   "pull"           <- the real one

The books were never wrong. The three rows net to exactly the one withdrawal
that was intended -- +571.14 to the bankroll, -571.14 from the float -- which
is why `book` matched the broker to the cent and the drift read 0.00
throughout. What was wrong was the STORY: a reader cannot tell a mis-click
and its correction from a double-booking, and on 4 Nov neither the operator
nor this host could.

THE SAFETY PROPERTY
-------------------

**The rows named must sum to zero on BOTH sides -- the bankroll and the
float -- or this refuses.** That is checked before anything is touched and
asserted again afterwards against freshly recomputed books. A tool that can
delete money from a ledger is a tool that will eventually delete money from a
ledger; this one is arithmetically incapable of it. What it removes is a
round trip, and a round trip is worth nothing by definition.

So it cannot be used to write off a fee, forgive a loss, or make an account
look better. If the rows do not cancel, the answer is an `adjustment` row
with a note, which is a correction the ledger keeps rather than loses.

WHAT IT DOES *NOT* DO
---------------------

**It does not move timestamps.** The surviving withdrawal happened at 00:40,
two minutes AFTER the fee was booked at 00:37 -- out of the intended order.
That is a true fact about the evening and it stays in the ledger. Rewriting
when something happened, to make the record match the procedure it should
have followed, is how a ledger stops being evidence.

**It assumes the cancelled pair never moved at the broker.** If the money
genuinely went into Exness and came back out, all three rows are honest
history and only their labelling was poor -- in which case do not run this.
The balance reconciles either way, so the ledger cannot settle the question
and the operator has to.

Every removed row is written to `<db>.removed-flows-<stamp>.sql` as an INSERT
before it goes, so the operation is reversible by hand.
"""
import os
import pathlib
import sqlite3
import sys
from datetime import datetime, timezone

# **BEFORE IMPORTING `tradesync.live`.** `db` picks a default database at import and
# warns that a service running against a different file means this process is
# writing to the wrong database. This tool connects to the path given on the
# command line and never uses that default, so the warning is false here --
# and a false warning about the wrong database, on a tool that edits money, is
# exactly what makes a correct run look wrong.
if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    os.environ.setdefault("TRADESYNC_DB", os.path.abspath(sys.argv[1]))

sys.path.insert(0, "/opt/tradesync")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

from tradesync.live.copier import control, fleet            # noqa: E402
from tradesync.live.hedge import factory

#: A cent. Money is stored as REAL, so "sums to zero" has to mean "sums to
#: less than the smallest unit anybody can transfer".
EPSILON = 0.005


class _nowhere:
    """A file-shaped sink, so the undo writer needs no second code path."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def write(self, _text):
        pass


def _books(conn):
    """The figures that MUST NOT MOVE, recomputed from the rows each time."""
    out = {"available": round(float(fleet.bankroll(conn)["available"]), 2)}
    for row in factory.hedge_accounts(conn):
        hid = int(row["hedge_account_id"])
        out[f"book:{hid}"] = round(float(row["book"] or 0.0), 2)
        out[f"balance:{hid}"] = (None if row["balance"] is None
                                 else round(float(row["balance"]), 2))
        out[f"drift:{hid}"] = (None if row["drift"] is None
                               else round(float(row["drift"]), 2))
    return out


def main() -> int:
    args = sys.argv[1:]
    if not args or "--flows" not in args:
        print(__doc__)
        return 2
    db = args[0]
    flows = [int(x) for x in args[args.index("--flows") + 1].split(",") if x]
    apply = "--apply" in args
    if len(flows) < 2:
        print("--flows needs at least two rows: one movement and its undo")
        return 2

    target = db
    if not apply:
        # A COPY, made with sqlite3's own backup rather than a file copy: the
        # latter leaves the -wal behind, so the rehearsal would run against a
        # database missing every write since the last checkpoint.
        target = db + ".cash-rehearsal"
        if os.path.exists(target):
            os.remove(target)
        src, dst = sqlite3.connect(db), sqlite3.connect(target)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()

    conn = sqlite3.connect(target, isolation_level=None)
    conn.row_factory = sqlite3.Row
    # The live file is held by the service, which writes every few seconds.
    # Without this an UPDATE returns "database is locked (5)" immediately.
    conn.execute("PRAGMA busy_timeout=30000")

    print(f"{'APPLYING to' if apply else 'REHEARSING on'} {target}")
    print()

    marks = ",".join("?" * len(flows))
    rows = conn.execute(
        f"SELECT * FROM cash_flow WHERE flow_id IN ({marks}) ORDER BY flow_id",
        flows).fetchall()
    missing = set(flows) - {int(r["flow_id"]) for r in rows}
    if missing:
        print(f"REFUSING: no such cash row(s): {sorted(missing)}")
        return 1

    print("rows named:")
    for r in rows:
        print(f"  #{r['flow_id']:<4} {r['at_ts'][:19]}  {r['kind']:18} "
              f"{r['amount']:>10,.2f}  hedge_account "
              f"{r['hedge_account_id'] or '-'}  {r['note'] or ''}")

    # ---- THE SAFETY PROPERTY, CHECKED BEFORE ANYTHING IS TOUCHED ----------
    #
    # Both sides, separately. A funding and a withdrawal of the same size
    # cancel on the bankroll AND on the float; a fee and a payout of the same
    # size cancel on the bankroll only, and removing them would move the
    # float's book -- so each side is asked on its own.
    print()
    bankroll_sum = sum(float(r["amount"]) for r in rows)
    print(f"  bankroll effect of these rows: {bankroll_sum:+,.2f}")
    ok = abs(bankroll_sum) < EPSILON
    print(f"  {'ok  ' if ok else 'FAIL'}  they cancel on the bankroll")

    # On the FLOAT side a funding is money IN and a withdrawal money OUT, so
    # the ledger's signs flip -- the same flip `_hedge_account_row` makes.
    by_float: dict[int, float] = {}
    for r in rows:
        hid = r["hedge_account_id"]
        if hid is None:
            continue
        amount = float(r["amount"])
        if r["kind"] == "hedge_funding":
            by_float[int(hid)] = by_float.get(int(hid), 0.0) - amount
        elif r["kind"] == "hedge_withdrawal":
            by_float[int(hid)] = by_float.get(int(hid), 0.0) - amount
        else:                       # a fee or chargeback paid out of the float
            by_float[int(hid)] = by_float.get(int(hid), 0.0) + amount
    for hid, total in sorted(by_float.items()):
        good = abs(total) < EPSILON
        ok = ok and good
        print(f"  {'ok  ' if good else 'FAIL'}  they cancel on float {hid}: "
              f"{total:+,.2f}")

    if not ok:
        print()
        print("REFUSING: these rows do not cancel, so removing them would")
        print("change a balance. That is a CORRECTION, not a wash -- book an")
        print("'adjustment' with a note instead, which the ledger keeps.")
        return 1

    before = _books(conn)
    print()
    print("books before:")
    for key, value in before.items():
        print(f"  {key:14} {'-' if value is None else f'{value:>12,.2f}'}")

    # ---- the undo file, written before the delete -------------------------
    #
    # ON A REAL RUN ONLY. A rehearsal changes nothing, and leaving an "undo
    # these removals" file behind for removals that never happened is litter
    # that reads like evidence -- on a tool that edits money, sitting beside
    # a database whose backups nobody should have to guess about.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    undo = f"{db}.removed-flows-{stamp}.sql"
    cols = [d[1] for d in conn.execute("PRAGMA table_info(cash_flow)")]
    with (open(undo, "w", encoding="utf-8") if apply else _nowhere()) as fh:
        fh.write(f"-- removed by cash_remove_a_wash.py at {stamp}\n")
        for r in rows:
            values = []
            for c in cols:
                v = r[c]
                values.append("NULL" if v is None else
                              (repr(str(v)).replace('"', "'")
                               if isinstance(v, str) else str(v)))
            fh.write(f"INSERT INTO cash_flow ({', '.join(cols)}) "
                     f"VALUES ({', '.join(values)});\n")
    print(f"\nundo written to {undo}" if apply else
          "\n(no undo file: a rehearsal removes nothing)")

    conn.execute(f"DELETE FROM cash_flow WHERE flow_id IN ({marks})", flows)
    # **THE CACHE HAS TO FOLLOW.** `hedge_account.funded` is derived from the
    # funding rows and read by every view; `cash_add` refreshes it on the way
    # in and nothing else does. A cache that disagrees with the rows it caches
    # is worse than no cache -- see `control._refresh_hedge_funded`.
    for hid in sorted(by_float):
        control._refresh_hedge_funded(conn, hid)

    after = _books(conn)
    print("\nbooks after:")
    for key, value in after.items():
        good = (before[key] is None and value is None) or (
            before[key] is not None and value is not None
            and abs(before[key] - value) < EPSILON)
        ok = ok and good
        print(f"  {'ok  ' if good else 'FAIL'}  {key:14} "
              f"{'-' if value is None else f'{value:>12,.2f}'}"
              + ("" if good else f"   (was {before[key]})"))

    left = conn.execute(
        f"SELECT COUNT(*) n FROM cash_flow WHERE flow_id IN ({marks})",
        flows).fetchone()["n"]
    good = left == 0
    ok = ok and good
    print(f"  {'ok  ' if good else 'FAIL'}  the rows are gone: {left} left")

    print()
    print("the ledger now reads:")
    for f in fleet.cash_ledger(conn, 5):
        who = f["account_label"] or f["hedge_label"] or "-"
        print(f"  {f['at_ts'][:16]}  {f['kind']:18} {f['amount']:>10,.2f}  "
              f"available {f['running']:>10,.2f}  {who}")

    if not ok:
        print("\nREFUSING: an assertion failed. Nothing committed.")
        return 1
    if apply:
        conn.commit()
        print("\nCOMMITTED. Every balance is unchanged; only the story is.")
        print(f"To put them back: sqlite3 <db> < {undo}")
    else:
        print(f"\nrehearsal only. Re-run with --apply against {db}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
