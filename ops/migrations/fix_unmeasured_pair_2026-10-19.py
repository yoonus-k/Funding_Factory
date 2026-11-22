"""Book what the broker credited for a hedge nobody managed to measure.

    python fix_unmeasured_pair_2026-10-19.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

`Mt5Session.closed_pnl` read a position's deals straight after closing it. MT5
files the closing deal within milliseconds, but not synchronously with the
order result, so the read can come back holding only the ENTRY deal -- whose
profit is always zero. The guard was `if not deals`, which only catches an
EMPTY list, so a one-deal list was summed and booked, and the event even said
where the figure came from: `pnl_source: "deal"`.

19 Oct 2026, hedge 2585303399 on prop ticket 2074125463: a 0.34-lot gold
position carried over the weekend and closed at the Monday open, recorded as

    realised_pnl 0.00   exec_cost 2.38   pnl_source "deal"

The agent no longer does this -- see `_round_turn`, which requires a deal that
SETTLES the position and waits a moment for it. This repairs the one row that
was written before the fix.

THE BROKER'S BALANCE IS THE EVIDENCE, and it is the only thing here that knows.
`factory.reconcile` builds the book from records -- funding, withdrawals, fees,
realised P&L -- and compares it with what the account actually holds. A pair
recorded at exactly 0.00 is the shape this bug takes, and `reconcile` already
counts them as `pairs_at_zero`. When there is EXACTLY ONE such pair and the
drift is positive, the drift IS that pair's profit: everything else on both
sides of the comparison is a record that agrees.

WHAT IT CHANGES

That one `hedge_position.realised_pnl`, and the `hedge_stage.hedge_pnl` of the
stage it was filed under, which is a stored total of its pairs. Nothing else:
no cash flow, no fee, no ledger belonging to a lineage that is still running.

It REFUSES when more than one pair is at zero -- the drift cannot then be
attributed -- and when the drift is negative or inside tolerance, because
there would be nothing to explain.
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

from tradesync.live.copier import fleet                              # noqa: E402
from tradesync.live.hedge import factory

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row

for account in factory.hedge_accounts(conn):
    hid = int(account["hedge_account_id"])
    before = factory.reconcile(conn, hid)
    if not before.get("checked"):
        print(f"#{hid} {account['label']}: {before.get('why')}")
        continue

    print(f"#{hid} {account['label']}")
    print(f"  book     {before['book']:>12,.2f}")
    print(f"  broker   {before['broker_balance']:>12,.2f}")
    print(f"  drift    {before['drift']:>12,.2f}   "
          f"(tolerance {before['tolerance']:,.2f})")
    print(f"  pairs at exactly 0.00: {before['pairs_at_zero']}")

    zeros = conn.execute("""
        SELECT prop_ticket, hedge_ticket, lots, exec_cost, stage_id,
               opened_at, closed_at
          FROM hedge_position
         WHERE hedge_account_id = ? AND state = 'closed'
           AND realised_pnl = 0.0""", (hid,)).fetchall()
    drift = round(float(before["drift"]), 2)

    if before.get("agrees"):
        print("  nothing to explain -- the books and the broker agree.\n")
        continue
    if len(zeros) != 1:
        print(f"  LEFT ALONE -- {len(zeros)} pair(s) are at zero, so a single "
              f"drift cannot be attributed to one of them. The broker's own "
              f"deal history is the only thing that can split it.\n")
        continue
    if drift <= 0:
        print("  LEFT ALONE -- the drift is not a MISSING credit. A book that "
              "claims more than the broker holds is a different fault and this "
              "tool must not paper over it.\n")
        continue

    pair = zeros[0]
    print(f"\n  the one pair at zero: prop {pair['prop_ticket']} -> hedge "
          f"{pair['hedge_ticket']}, {pair['lots']} lots")
    print(f"    opened {str(pair['opened_at'])[:19]}  "
          f"closed {str(pair['closed_at'])[:19]}")
    print(f"    realised_pnl 0.00 -> {drift:,.2f}  (the drift, exactly)")

    stage_id = pair["stage_id"]
    stage_before = conn.execute(
        "SELECT hedge_pnl FROM hedge_stage WHERE stage_id=?",
        (stage_id,)).fetchone() if stage_id else None

    rows_before = {t: conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
                   for t in ("cash_flow", "hedge_position", "hedge_stage",
                             "prop_account", "hedge_ledger")}
    bank_before = fleet.bankroll(conn)

    conn.execute("BEGIN")
    conn.execute("UPDATE hedge_position SET realised_pnl = ?, "
                 "note = COALESCE(NULLIF(note,''),'') || "
                 "' | measured from the broker balance, 2026-10-19: the close "
                 "read only the entry deal' WHERE prop_ticket = ?",
                 (drift, pair["prop_ticket"]))
    if stage_id:
        # The stage's total is a STORED sum of its pairs, so it has to be
        # re-derived rather than nudged -- `close_stage` wrote it once and the
        # pair it was missing has only now been measured.
        conn.execute("""
            UPDATE hedge_stage SET hedge_pnl = (
                SELECT COALESCE(SUM(realised_pnl), 0) FROM hedge_position
                 WHERE stage_id = ? AND state = 'closed')
             WHERE stage_id = ?""", (stage_id, stage_id))

    after = factory.reconcile(conn, hid)
    bank_after = fleet.bankroll(conn)
    stage_after = conn.execute(
        "SELECT hedge_pnl FROM hedge_stage WHERE stage_id=?",
        (stage_id,)).fetchone() if stage_id else None

    print("\n  AFTER")
    print(f"    book   {after['book']:>12,.2f}   broker "
          f"{after['broker_balance']:>12,.2f}   drift {after['drift']:>8,.2f}")
    if stage_before is not None:
        print(f"    stage {stage_id} hedge_pnl "
              f"{stage_before['hedge_pnl']:,.2f} -> "
              f"{stage_after['hedge_pnl']:,.2f}")

    checks = [
        # THE WHOLE PROOF. The broker never moved; the books now agree with it.
        ("the books agree with the broker", bool(after.get("agrees"))),
        ("...with nothing left over", abs(float(after["drift"])) < 0.005),
        ("no pair is left recorded at exactly zero",
         after["pairs_at_zero"] == 0),
        ("the hedge P&L rose by exactly the drift",
         round(float(after["hedge_pnl"]) - float(before["hedge_pnl"]), 2) == drift),
        ("...and so did the stage it was filed under",
         stage_id is None or round(float(stage_after["hedge_pnl"])
                                   - float(stage_before["hedge_pnl"]), 2) == drift),
        ("the exec cost was not touched",
         round(float(after["exec_cost"]) - float(before["exec_cost"]), 2) == 0.0),
        ("no row was added to or removed from any book",
         {t: conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
          for t in rows_before} == rows_before),
        ("no fee moved", bank_after["fees_paid"] == bank_before["fees_paid"]),
        ("...and no cash flow did either",
         bank_after["deposited"] == bank_before["deposited"]
         and bank_after["hedge_withdrawn"] == bank_before["hedge_withdrawn"]),
        # The float is worth more than the books said, which is the point.
        ("the float is credited with it",
         round(bank_after["in_hedge_accounts"]
               - bank_before["in_hedge_accounts"], 2) == drift),
    ]
    print("\n  CHECKS")
    for label, held in checks:
        print(f"    {'ok  ' if held else 'FAIL'}  {label}")

    if not all(held for _, held in checks):
        conn.execute("ROLLBACK")
        print("\n  ROLLED BACK -- nothing changed.")
        raise SystemExit(1)

    if APPLY:
        conn.execute("COMMIT")
        print(f"\n  applied: {drift:,.2f} booked to prop {pair['prop_ticket']}.")
    else:
        conn.execute("ROLLBACK")
        print(f"\n  rehearsed: would book {drift:,.2f}. Re-run with --apply.")
