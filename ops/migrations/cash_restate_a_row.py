"""Restate WHEN or HOW a cash movement is described. Never how much.

    python cash_restate_a_row.py <db> --flow 69 \
        --at 2026-11-04T00:36:30 --note "profit taken" [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every assertion holds.

WHAT THIS IS FOR
----------------

A movement that was recorded with the wrong label, or out of order against
the step it belongs with. 4 Nov 2026: the hedge profit from attempt 34 was
pulled back to the bankroll AFTER challenge 35 had already been bought,
because an operator error had to be untangled first. The procedure is
withdraw-then-buy, every other pull in the ledger is noted "profit taken",
and this one read "pull" two minutes on the wrong side of the fee.

THE SAFETY PROPERTY
-------------------

**`amount`, `kind`, `account_id` and `hedge_account_id` cannot be touched,
and every balance is asserted unchanged afterwards.** This tool can only
change when a movement is said to have happened and what it is called. It
cannot move a dollar, which is the whole reason it is allowed to exist
alongside `cash_remove_a_wash.py` rather than being one general "edit the
ledger" command.

WHAT MOVING A TIMESTAMP COSTS, SAID OUT LOUD
--------------------------------------------

The running balance in `fleet.cash_ledger` is walked in time order, so moving
a row re-orders the `available after` column -- which is the point: the
ledger will read withdraw-then-buy, the way the procedure goes.

What is given up is that the ledger no longer says when the money actually
moved. **A ledger is evidence, and this is the one operation that makes it
less so.** So the original value goes into `audit_log` through
`safety.audit`, with the actor and the reason, and the row's `entered_by`
is left alone so the original source is still readable. If anybody later
asks why the broker statement and this ledger disagree by three minutes, the
answer is in the audit trail rather than lost.

Do not use this to tidy history that is merely untidy. Use it when the
recorded order misrepresents a PROCEDURE, and say so in `--why`.
"""
import os
import pathlib
import sqlite3
import sys
from datetime import datetime

# **BEFORE IMPORTING `tradesync.live`.** See `firm_reset_hour.py`: `db` picks a
# default at import and warns about writing to the wrong database. This tool
# connects to the path given on the command line, so that warning is false
# here -- and a false warning about the wrong database, on a tool that edits
# a money row, is exactly what makes a correct run look wrong.
if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    os.environ.setdefault("TRADESYNC_DB", os.path.abspath(sys.argv[1]))

sys.path.insert(0, "/opt/tradesync")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

from tradesync.live.copier import fleet            # noqa: E402
from tradesync.live.guards import safety
from tradesync.live.hedge import factory

EPSILON = 0.005

#: The columns this tool may write. Everything else about a cash row is the
#: movement itself, and a tool that could edit those would be a tool that
#: could rewrite the money.
WRITABLE = ("at_ts", "note", "reference")


def _arg(args, name):
    return args[args.index(name) + 1] if name in args else None


def _books(conn):
    """The figures that MUST NOT MOVE, recomputed from the rows each time."""
    out = {"available": round(float(fleet.bankroll(conn)["available"]), 2)}
    for row in factory.hedge_accounts(conn):
        hid = int(row["hedge_account_id"])
        out[f"book:{hid}"] = round(float(row["book"] or 0.0), 2)
        out[f"drift:{hid}"] = (None if row["drift"] is None
                               else round(float(row["drift"]), 2))
    return out


def main() -> int:
    args = sys.argv[1:]
    if not args or "--flow" not in args:
        print(__doc__)
        return 2
    db = args[0]
    flow_id = int(_arg(args, "--flow"))
    apply = "--apply" in args
    changes = {k: v for k, v in (("at_ts", _arg(args, "--at")),
                                 ("note", _arg(args, "--note")),
                                 ("reference", _arg(args, "--reference")))
               if v is not None}
    why = _arg(args, "--why") or "restated to match the recorded procedure"
    if not changes:
        print("nothing to change: pass --at, --note or --reference")
        return 2
    for key in changes:
        assert key in WRITABLE                 # belt and braces; see WRITABLE

    if "at_ts" in changes:
        try:
            datetime.fromisoformat(changes["at_ts"])
        except ValueError:
            print(f"--at {changes['at_ts']!r} is not an ISO timestamp")
            return 2

    target = db
    if not apply:
        # A COPY, made with sqlite3's own backup rather than a file copy: the
        # latter leaves the -wal behind, so the rehearsal would run against a
        # database missing every write since the last checkpoint.
        target = db + ".restate-rehearsal"
        if os.path.exists(target):
            os.remove(target)
        src, dst = sqlite3.connect(db), sqlite3.connect(target)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()

    conn = sqlite3.connect(target, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")

    print(f"{'APPLYING to' if apply else 'REHEARSING on'} {target}")
    print()

    row = conn.execute("SELECT * FROM cash_flow WHERE flow_id=?",
                       (flow_id,)).fetchone()
    if row is None:
        print(f"REFUSING: no cash row #{flow_id}")
        return 1
    before_row = dict(row)
    print(f"row #{flow_id}:")
    for key in ("kind", "amount", "at_ts", "note", "reference",
                "account_id", "hedge_account_id", "entered_by"):
        print(f"  {key:18} {before_row[key]!r}")
    print()
    print("changing:")
    for key, value in changes.items():
        print(f"  {key:18} {before_row[key]!r}  ->  {value!r}")

    books_before = _books(conn)
    sets = ", ".join(f"{k}=?" for k in changes)
    conn.execute(f"UPDATE cash_flow SET {sets} WHERE flow_id=?",
                 (*changes.values(), flow_id))

    ok = True

    def check(label, got, want):
        nonlocal ok
        good = got == want
        print(f"  {'ok  ' if good else 'FAIL'}  {label}: {got!r}"
              + ("" if good else f"  (want {want!r})"))
        ok = ok and good

    after_row = dict(conn.execute("SELECT * FROM cash_flow WHERE flow_id=?",
                                  (flow_id,)).fetchone())
    print()
    print("assertions:")
    # **THE MOVEMENT ITSELF IS UNTOUCHED.** The whole licence for this tool.
    for key in ("kind", "amount", "account_id", "hedge_account_id",
                "currency", "entered_by"):
        check(f"{key} unchanged", after_row[key], before_row[key])
    for key, value in changes.items():
        check(f"{key} is set", after_row[key], value)

    books_after = _books(conn)
    for key, value in books_before.items():
        got = books_after.get(key)
        good = (value is None and got is None) or (
            value is not None and got is not None
            and abs(value - got) < EPSILON)
        ok = ok and good
        print(f"  {'ok  ' if good else 'FAIL'}  {key} unmoved: "
              f"{'-' if got is None else f'{got:,.2f}'}"
              + ("" if good else f"   (was {value})"))

    # **THE ORIGINAL GOES SOMEWHERE IT CAN BE FOUND.** A restated timestamp
    # is the one edit that makes a ledger less like evidence, so the value it
    # replaced is written to the audit trail with the reason.
    safety.audit(conn, "operator", "cash.restate", "cash_flow", str(flow_id),
                 before={k: before_row[k] for k in WRITABLE},
                 after={**{k: after_row[k] for k in WRITABLE}, "why": why},
                 source="tool")

    print()
    print("the ledger now reads:")
    for f in fleet.cash_ledger(conn, 5):
        who = f["account_label"] or f["hedge_label"] or "-"
        print(f"  {f['at_ts'][:16]}  {f['kind']:18} {f['amount']:>10,.2f}  "
              f"available {f['running']:>10,.2f}  {who}"
              + (f"  [{f['note']}]" if f["note"] else ""))

    if not ok:
        print("\nREFUSING: an assertion failed. Nothing committed.")
        return 1
    if apply:
        conn.commit()
        print(f"\nCOMMITTED. Balances unchanged; the original {list(changes)} "
              f"is in audit_log as 'cash.restate'.")
    else:
        print(f"\nrehearsal only. Re-run with --apply against {db}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
