"""Set the firms' daily-reset hour when a broker moves its server clock.

    python firm_reset_hour.py <db> --hour 22 [--firm <id>] [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every assertion holds.

WHAT THIS IS FOR
----------------

`firm.daily_reset_hour_utc` is when the firm's Maximum Daily Loss resets --
**midnight on the firm's own server** -- expressed in UTC:

    server GMT+3 -> 00:00 server = 21:00 UTC -> the column is 21
    server GMT+2 -> 00:00 server = 22:00 UTC -> the column is 22

A broker's offset is not fixed: it follows a daylight-saving rule. FundedNext
moved GMT+3 -> GMT+2 at the end of US DST on 1 Nov 2026 and said so by email,
naming the Maximum Daily Loss reset as the thing to watch. FTMO and Exness run
EET/EEST, whose DST ended 25 Oct 2026. US DST resumes 14 Mar 2027 and EU DST
28 Mar 2027, when every affected firm goes back to 21.

This is the twice-a-year tool. `_check_the_firms_clock` raises
`firm_clock_review` when a changeover passes without a firm's hour being
confirmed, which is the reminder to run it.

WHY AN HOUR EARLY IS THE EXPENSIVE DIRECTION
--------------------------------------------

The guard is monitoring-only, so it cannot act wrongly. What it can do is
report a fresh allowance before the firm grants one:

    20:00 UTC   the account is 4% down. Our card and the firm agree.
    21:15 UTC   WE roll the day. Our card shows the full 5% again.
                The firm has not rolled; it still counts the 4%.
    21:30 UTC   the trader, reading our card, takes another 3%.
                The firm sees 7% in ONE day. The account is dead.

K is sized so that failing AT THE MAX LOSS returns the sunk cost, so an
account killed by a DAILY breach at 7% against a 9% line settles BELOW zero.

**So the asymmetry decides it when the offset is uncertain:**

    truth GMT+2, column 21  ->  we roll an hour EARLY  ->  account-killing
    truth GMT+3, column 22  ->  we roll an hour LATE   ->  we under-report
                                                            room; a missed
                                                            trade at worst

**22 is fail-safe in both directions.** When a broker's offset cannot be read
-- the market is shut, or the terminal is an EA on the VPS that reports no
server timestamp -- the later hour is the one to pick, and then verified from
a LIVE Market Watch reading once the market opens. A GMT+2 server reads
UTC + 2; if one reads UTC + 3 it goes back to 21 and we will know rather than
infer.

A NOTE ON READING THE MARKET WATCH
----------------------------------

The Time column is the **last tick per symbol**, not a clock. On a shut market
it is frozen at the previous close -- FTMO read 23:54:59 and FundedNext
23:59:45 at 17:22 UTC on Sunday 1 Nov, which are Friday's final quotes before
the weekly FX close, not server clocks. A live reading needs an open market.

WHY IT GOES THROUGH `firm_set`
------------------------------

Moving the hour RE-KEYS the open day. Written carelessly, the next snapshot
sees a rolled day and re-anchors `daily_start_balance` to whatever the balance
is at that instant -- forgiving every loss already taken.
`fleet.rekey_the_day` refuses to do that: a day already wholly inside the new
window keeps its anchor and its lows and only has its LABEL corrected, and one
that lost ground before the new window is left alone and named rather than
quietly re-anchored. `control.firm_set` is the one path that calls it, so this
tool goes through that and never writes the column.
"""
import os
import pathlib
import sqlite3
import sys

# **BEFORE IMPORTING `tradesync.live`.** `db` picks a default database at import and
# prints "TRADESYNC_DB is unset -- falling back to ... If a service is
# running against a different file, this process is writing to the wrong
# database." This tool connects to the path given on the command line and
# never uses that default, so the warning is false here -- and a false warning
# about writing to the wrong database, on a tool that edits the line which
# fails accounts, is exactly the sort of thing that makes a correct run look
# wrong. Pointing the variable at the same file silences it honestly.
if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    os.environ.setdefault("TRADESYNC_DB", os.path.abspath(sys.argv[1]))

sys.path.insert(0, "/opt/tradesync")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from tradesync.live.copier import control, fleet            # noqa: E402
from tradesync.live.hedge import factory


def main() -> int:
    args = sys.argv[1:]
    if not args or "--hour" not in args:
        print(__doc__)
        return 2
    db = args[0]
    hour = int(args[args.index("--hour") + 1])
    only = args[args.index("--firm") + 1] if "--firm" in args else None
    apply = "--apply" in args
    if not 0 <= hour <= 23:
        print(f"--hour must be 0..23, got {hour}")
        return 2

    target = db
    if not apply:
        # A COPY, made with sqlite3's own backup rather than a file copy: the
        # latter leaves the -wal behind, so the rehearsal would run against a
        # database missing every write since the last checkpoint.
        target = db + ".reset-hour-rehearsal"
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
    # Without this an UPDATE returns "database is locked (5)" immediately --
    # the CLI's default busy timeout is zero.
    conn.execute("PRAGMA busy_timeout=30000")

    print(f"{'APPLYING to' if apply else 'REHEARSING on'} {target}")
    print(f"target hour: {hour}:00 UTC  "
          f"(= midnight on a GMT+{(24 - hour) % 24} server)")
    print()

    rows = conn.execute(
        "SELECT firm_id, daily_loss_pct, daily_reset_hour_utc "
        "  FROM firm ORDER BY firm_id").fetchall()
    print("before:")
    for r in rows:
        print(f"  {r['firm_id']:18} daily {r['daily_loss_pct']}%  "
              f"reset {r['daily_reset_hour_utc']}:00")

    # Only firms with a daily rule: one without has no daily boundary to be
    # wrong about, and `reference` is the simulator's own default.
    todo = [r["firm_id"] for r in rows
            if r["daily_loss_pct"]
            and int(r["daily_reset_hour_utc"] or 0) != hour
            and (only is None or r["firm_id"] == only)]
    if not todo:
        print(f"\nnothing to change -- every firm with a daily rule is "
              f"already at {hour}:00")
        return 0
    print(f"\nto change: {todo}")

    ok = True

    def check(label, got, want):
        nonlocal ok
        good = got == want
        print(f"  {'ok  ' if good else 'FAIL'}  {label}: {got!r}"
              + ("" if good else f"  (want {want!r})"))
        ok = ok and good

    for firm_id in todo:
        was = {int(r["account_id"]): dict(r) for r in conn.execute(
            "SELECT account_id, daily_start_balance, day_low_balance, "
            "       day_low_equity, day_rollover_date "
            "  FROM prop_account WHERE firm_id=? AND closed_at IS NULL",
            (firm_id,))}
        result = control.firm_set(conn, firm_id,
                                  {"daily_reset_hour_utc": hour})
        print(f"\n{firm_id}: firm_set ok={result.get('ok')} "
              f"day={result.get('day')} left={result.get('left_alone')}")
        check("the hour is set", int(conn.execute(
            "SELECT daily_reset_hour_utc h FROM firm WHERE firm_id=?",
            (firm_id,)).fetchone()["h"]), hour)

        # **NOTHING IS FORGIVEN.** The whole risk of the operation.
        for aid, prior in was.items():
            got = conn.execute(
                "SELECT daily_start_balance, day_low_balance, day_low_equity "
                "  FROM prop_account WHERE account_id=?", (aid,)).fetchone()
            check(f"  {aid} anchor unmoved", got["daily_start_balance"],
                  prior["daily_start_balance"])
            check(f"  {aid} day low unmoved", got["day_low_balance"],
                  prior["day_low_balance"])
            check(f"  {aid} low equity unmoved", got["day_low_equity"],
                  prior["day_low_equity"])

        # An account LEFT ALONE is not a failure -- it means the day lost
        # ground from before the new window and no record says what the
        # balance was when that window opened, so re-anchoring would be a
        # guess that erases a breach. It is reported so it can be watched
        # until the next natural rollover fixes it.
        for aid in result.get("left_alone") or []:
            print(f"  NOTE account {aid} was LEFT ALONE: its day began before "
                  f"the new window with ground already lost. Its label is "
                  f"stale until the next natural roll; its figures are "
                  f"intact. Nothing to do, but do not be surprised by the "
                  f"card until then.")

        for aid in was:
            acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                               (aid,)).fetchone()
            room = factory.daily_room(conn, acc)
            if room is not None:
                check(f"  {aid} day now ends at {hour:02d}:00 UTC",
                      room["resets_at"][11:16], f"{hour:02d}:00")

    print()
    stamp = factory.now()
    print(f"day key under the new hour: {fleet.trading_day(stamp, hour)}")
    print(f"...and under the old 21:    {fleet.trading_day(stamp, 21)}")
    print("(identical means the move cannot re-anchor anything today)")

    if not ok:
        print("\nREFUSING: an assertion failed. Nothing committed.")
        return 1
    if apply:
        conn.commit()
        print("\nCOMMITTED. Verify with:")
        print("  sqlite3 <db> 'SELECT firm_id, daily_reset_hour_utc, "
              "updated_at FROM firm ORDER BY firm_id;'")
        print("\nAND VERIFY THE OFFSET FOR REAL once the market opens: a "
              "GMT+2 server's Market Watch reads UTC + 2 while it is ticking. "
              "The Time column on a shut market is the last quote, not a "
              "clock.")
    else:
        print(f"\nrehearsal only. Re-run with --apply against {db}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
