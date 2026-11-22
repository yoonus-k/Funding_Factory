"""Put the high-water marks of a freshly-passed stage back where it opened.

    python fix_stage_reanchor_2026-10-16.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

`factory.advance` used to write the next stage's starting balance over the
books and then set `day_rollover_date = NULL`, so that `fleet.touch_account`
would re-anchor the daily window on the next snapshot. The trouble is WHOSE
snapshot that is. The broker account has not been reset yet when the operator
records the pass, so the first tick after an advance carries the OLD stage's
closing balance -- and the fresh stage's day was anchored to it.

Measured on this database, 16 Oct 2026, account 16:

  * eval1 passed at 110,188.00 and was advanced at 13:43:24
  * the next tick anchored eval2's day at 110,188.00
  * the operator put the demo back to 100,000.00 for eval2
  * the guard read 10,188.00 gone -- 9.25% of a 5% allowance -- and raised a
    CRITICAL saying the firm counts the day as failed, on a stage that had not
    placed a trade. `/health` went to `degraded` on it.

`peak_balance` and `max_drawdown_pct` came through the same door and are worse,
because both are MAX accumulators: once the old balance has been seen they do
not settle, so eval1's 9.25% drawdown became a fact about eval2 for good.

`fleet.open_a_fresh_day` now states these figures at the advance instead of
nulling the date and hoping. This repairs the rows that predate it.

WHAT IT CHANGES, AND ON WHICH ROWS

A stage that has not traded since it began has no high-water mark but its own
opening. So: every OPEN account whose books were last stated more recently than
its latest trade -- no pair, no execution since the pass, or since the account
was bought if it has never been advanced -- has

    daily_start_balance, day_low_balance, day_low_equity, peak_balance,
    trough_balance  ->  balance
    max_drawdown_pct                                    ->  0

and `day_rollover_date` stamped to the current window from the firm's own hour.
Nothing else is touched: not the balance, not the phase, not the ledger, not a
cash flow. An account that HAS traded since its pass is left alone -- its marks
are real, and this script cannot tell a genuine peak from a carried-over one.

It also clears any `hedge_daily_breach` the bad anchor raised, which is sound
because `factory._check_daily` would clear it on the next snapshot anyway once
the anchor is right; doing it here means the channel gets the resolution line
rather than silence.

AND THE REFUSALS THAT OUTLIVED THEIR PROP TRADE

Same incident, second alarm. `hedge_refused` is critical because a prop trade
is running UNHEDGED, and nothing ever cleared it -- a refused pair never
receives a HEDGE_CLOSED, because there is no hedge to close. `_apply_event`
now clears it on the PROP_CLOSED for that ticket; the rows below are the ones
whose PROP_CLOSED had already gone by. That event is the evidence, and it is
REQUIRED to exist before anything here is cleared: without it the trade may
still be running unhedged, and quietening that alarm is the one thing this
script must never do.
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

from tradesync.live.copier import fleet                      # noqa: E402
from tradesync.live.guards import safety
from tradesync.live.hedge import factory
from tradesync.live.db import now                                      # noqa: E402

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row

# A stage that has not traded since it began. `COALESCE('')` rather than NULL so
# the comparison is a string comparison in every case: an account with no pair
# and no execution has never traded, which is still "not since the pass".
rows = conn.execute("""
    SELECT a.account_id, a.label, a.phase, a.balance, a.starting_balance,
           a.peak_balance, a.trough_balance, a.max_drawdown_pct,
           a.daily_start_balance, a.day_rollover_date,
           a.day_low_balance, a.day_low_equity,
           COALESCE(t.passed_at, a.created_at) AS passed_at,
           COALESCE((SELECT MAX(opened_at) FROM hedge_position h
                      WHERE h.account_id = a.account_id), '') AS last_pair,
           COALESCE((SELECT MAX(opened_at) FROM execution e
                      WHERE e.account_id = a.account_id), '') AS last_exec
      FROM prop_account a
      LEFT JOIN (SELECT account_id, MAX(at_ts) AS passed_at
                   FROM phase_transition GROUP BY account_id) t USING (account_id)
     WHERE a.closed_at IS NULL
     ORDER BY a.account_id""").fetchall()

candidates = []
for r in rows:
    traded_since = max(r["last_pair"], r["last_exec"]) > r["passed_at"]
    marks = {
        "daily_start_balance": r["daily_start_balance"],
        "day_low_balance": r["day_low_balance"],
        "day_low_equity": r["day_low_equity"],
        "peak_balance": r["peak_balance"],
        "trough_balance": r["trough_balance"],
    }
    off = {k: v for k, v in marks.items()
           if v is not None and round(float(v) - float(r["balance"]), 2) != 0.0}
    if float(r["max_drawdown_pct"] or 0) != 0.0:
        off["max_drawdown_pct"] = r["max_drawdown_pct"]
    print(f"  #{r['account_id']} {r['label']} {r['phase']}  balance "
          f"{r['balance']:,.2f}  passed {r['passed_at'][:19]}  "
          f"{'TRADED SINCE' if traded_since else 'no trade since'}")
    for k, v in off.items():
        print(f"        {k:22} {float(v):,.4f}")
    if not traded_since and off:
        candidates.append((r, off))

refusals_open = [a for a in safety.open_alerts(conn)
                 if a["kind"] == "hedge_refused"]
if not candidates and not refusals_open:
    print("\nnothing to do -- every untraded stage's marks sit at its "
          "opening, and no refusal is open.")
    raise SystemExit(0)

print(f"\nTO REPAIR: "
      f"{', '.join('#' + str(r['account_id']) for r, _ in candidates) or 'no marks'}")

before = {r["account_id"]: factory.daily_room(
    conn, conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (r["account_id"],)).fetchone())
    for r, _ in candidates}
print("\nBEFORE")
for aid, room in before.items():
    print(f"  #{aid} anchor {room['anchor'] or 0:,.2f} -> lost "
          f"{room['lost'] or 0:,.2f} ({room['lost_pct'] or 0:,.2f}%)  "
          f"worst {room['worst_lost'] or 0:,.2f}  status {room['status']}"
          f"{'  BREACHED' if room['breached'] else ''}")

conn.execute("BEGIN")
stamp = now()
for r, _ in candidates:
    aid = int(r["account_id"])
    balance = float(r["balance"])
    conn.execute("""UPDATE prop_account SET peak_balance=?, trough_balance=?,
                        max_drawdown_pct=0, updated_at=? WHERE account_id=?""",
                 (balance, balance, stamp, aid))
    fleet.open_a_fresh_day(conn, aid, balance, stamp=stamp)
    # The alert the bad anchor raised. `_check_daily` would clear it on the next
    # snapshot now that the anchor is right; calling it here does that through
    # the same door, so the channel gets a resolution line.
    factory._check_daily(conn, aid)

after = {r["account_id"]: factory.daily_room(
    conn, conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (r["account_id"],)).fetchone())
    for r, _ in candidates}
print("\nAFTER")
for aid, room in after.items():
    print(f"  #{aid} anchor {room['anchor'] or 0:,.2f} -> lost "
          f"{room['lost'] or 0:,.2f} ({room['lost_pct'] or 0:,.2f}%)  "
          f"worst {room['worst_lost'] or 0:,.2f}  left {room['left'] or 0:,.2f}"
          f"  status {room['status']}")

# ---- the refusals whose prop trade has already closed --------------------
stale_refusals = []
for live in safety.open_alerts(conn):
    if live["kind"] != "hedge_refused":
        continue
    ticket = live["dedupe_key"].rsplit(":", 1)[-1]
    closed = conn.execute(
        "SELECT at_ts FROM factory_event WHERE kind='PROP_CLOSED' "
        "AND prop_ticket=? ORDER BY at_ts LIMIT 1", (ticket,)).fetchone()
    if closed is None:
        print(f"\n  LEFT OPEN  {live['dedupe_key']} -- no PROP_CLOSED for "
              f"ticket {ticket}; that trade may still be unhedged.")
        continue
    stale_refusals.append((live["dedupe_key"], ticket, closed["at_ts"]))

for key, ticket, at in stale_refusals:
    print(f"\n  CLEARING   {key} -- prop ticket {ticket} closed {at[:19]}")
    safety.clear_alert(conn, key)

checks = [
    ("every cleared refusal had a PROP_CLOSED behind it",
     all(conn.execute("SELECT 1 FROM factory_event WHERE kind='PROP_CLOSED' "
                      "AND prop_ticket=?", (tk,)).fetchone() is not None
         for _, tk, _ in stale_refusals)),
    ("no refusal is left open whose prop trade has closed",
     not [a for a in safety.open_alerts(conn) if a["kind"] == "hedge_refused"
          and conn.execute("SELECT 1 FROM factory_event WHERE "
                           "kind='PROP_CLOSED' AND prop_ticket=?",
                           (a["dedupe_key"].rsplit(":", 1)[-1],)).fetchone()]),
    # THE PAIRS KEEP THEIR STATE. `hedge_stage.refused` counts these rows, and
    # rewriting one to quieten an alarm would destroy the evidence that the
    # alarm was right.
    ("the refused pairs are still on the books", all(
        conn.execute("SELECT state FROM hedge_position WHERE prop_ticket=?",
                     (tk,)).fetchone()["state"] == "refused"
        for _, tk, _ in stale_refusals)),
    ("the anchor is where the books stand", all(
        round(float(conn.execute(
            "SELECT daily_start_balance d FROM prop_account WHERE account_id=?",
            (r["account_id"],)).fetchone()["d"]) - float(r["balance"]), 2) == 0.0
        for r, _ in candidates)),
    ("the day has no worst point but its opening",
     all((room["worst_lost"] or 0.0) == 0.0 for room in after.values())),
    ("nothing is lost today", all((room["lost"] or 0.0) == 0.0
                                  for room in after.values())),
    ("no repaired day is breached",
     not any(room["breached"] for room in after.values())),
    ("the whole allowance is back", all(
        round((room["left"] or 0.0) - (room["allowance"] or 0.0), 2) == 0.0
        for room in after.values())),
    ("the drawdown accumulator is cleared", all(
        float(conn.execute("SELECT max_drawdown_pct m FROM prop_account "
                           "WHERE account_id=?", (r["account_id"],)
                           ).fetchone()["m"]) == 0.0 for r, _ in candidates)),
    # THE BALANCE IS EVIDENCE, NOT SOMETHING TO MEND. This script moves marks
    # ABOUT the balance; a balance that moved would mean it had rewritten the
    # account's money, which it must never do.
    ("no balance changed", all(
        float(conn.execute("SELECT balance b FROM prop_account WHERE account_id=?",
                           (r["account_id"],)).fetchone()["b"]) == float(r["balance"])
        for r, _ in candidates)),
    ("no breach alert is left open on a repaired account",
     not [a for a in safety.open_alerts(conn)
          if a["kind"] == "hedge_daily_breach"
          and a["account_id"] in {r["account_id"] for r, _ in candidates}]),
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
    print(f"\napplied: {len(candidates)} stage(s) re-anchored, "
          f"{len(stale_refusals)} spent refusal(s) cleared.")
else:
    conn.execute("ROLLBACK")
    print(f"\nrehearsed: would re-anchor {len(candidates)} and clear "
          f"{len(stale_refusals)} refusal(s). Re-run with --apply.")
