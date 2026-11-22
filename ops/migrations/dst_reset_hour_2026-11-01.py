"""FundedNext's server moved GMT+3 -> GMT+2. The day boundary has to follow.

    python dst_reset_hour_2026-11-01.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT HAPPENED
-------------

FundedNext, by email, 1 Nov 2026:

    "in accordance with the end of the US Daylight Saving Time, the server
    time for CFD trading platforms will be adjusted from GMT+3 to GMT+2 ...
    adjusted over the weekend, after the market close on Friday, 30th
    October ... Traders should take this time shift into consideration,
    especially when planning for the reset time of the Maximum Daily Loss."

That last sentence is the whole problem. The firm's Maximum Daily Loss resets
at **midnight on its own server**, and this column is that moment expressed in
UTC:

    server GMT+3 -> 00:00 server = 21:00 UTC -> daily_reset_hour_utc = 21
    server GMT+2 -> 00:00 server = 22:00 UTC -> daily_reset_hour_utc = 22

Every firm row is 21. From Monday's open, **our day boundary is an hour early
against the firm's.**

WHY THAT COSTS MONEY, AND IN THE DANGEROUS DIRECTION
----------------------------------------------------

The guard is monitoring-only, so it cannot act wrongly. What it can do is
report a fresh allowance an hour before the firm grants one:

    20:00 UTC   the account is 4% down. Our card and the firm agree.
    21:15 UTC   WE roll the day. Our card says the full 5% is available again.
                FundedNext has not rolled; it still counts the 4%.
    21:30 UTC   the trader, reading our card, loses another 3%.
                FundedNext sees 7% in ONE day. The account is dead, and the
                dashboard said there was room.

K is sized so that failing AT THE MAX LOSS returns the sunk cost, so an
account killed by a DAILY breach at 7% has recovered `K x 7` against a 9%
line -- it settles below zero. This is the one line that fails an account in a
single session, which is why `daily_room` exists at all.

THE COINCIDENCE THAT HID IT
---------------------------

`ops/retire_n_2026-10-22.py` justified 21 as *"21:00 UTC is midnight in
Riyadh, which is where this fleet trades"*, and `factory.daily_room`'s
docstring repeats the parenthetical. Riyadh is UTC+3 all year -- Saudi Arabia
has no daylight saving -- so Riyadh midnight is 21:00 UTC always, and
FundedNext's GMT+3 server midnight was also 21:00 UTC. **The two numbers were
equal for the wrong reason, and they have now come apart.**

The column means the FIRM's reset, not the trader's local midnight. It lives
on the `firm` row beside `daily_loss_pct`, which is unambiguously the firm's
rule, and the entire job of `daily_room` is to predict when that firm resets
the allowance. Reading it as Riyadh midnight would hold it at 21 all winter
and produce exactly the scenario above. **Do not "fix" this back to 21 citing
Riyadh.**

WHAT THIS CHANGES, AND WHAT IT DELIBERATELY DOES NOT
----------------------------------------------------

Only `fundednext-100k`, because that is the firm the email is about and the
only one there is documentary evidence for. Accounts 3, 4 and 5 are live under
it, all of them down on the day's anchor.

`ftmo-100k`, `FTMO-100k-Hedge` and `demo` are left alone and REPORTED. FTMO
runs EET/EEST, whose DST ended a week earlier (25 Oct 2026), so 22 is very
probably right for those too -- but "very probably" is not a basis for moving
the line that fails an account. Read the server clock in that terminal's
Market Watch and set it deliberately. The alert added in the same change as
this tool will keep asking.

WHY THIS WEEKEND IS THE SAFE MOMENT
-----------------------------------

Moving the hour RE-KEYS the open day, and a re-key that is handled carelessly
re-anchors `daily_start_balance` to whatever the balance is at that instant --
forgiving every loss already taken. `fleet.rekey_the_day` refuses to do that,
and `control.firm_set` routes through it, which is why this tool goes through
that path rather than writing the column.

And right now the re-key is a no-op, which is the safest it will ever be:

    now = Sun 1 Nov 2026 ~17:00 UTC
    key(H=21) = (17:00 - 21h).date() = 2026-10-31
    key(H=22) = (17:00 - 22h).date() = 2026-10-31      <- identical

Both hours label this moment the same day, so `rekey_the_day` returns
"unchanged", nothing is re-anchored, and the new hour simply governs the next
roll. The market is also shut, so no trade can land mid-change.
"""
import os
import pathlib
import sqlite3
import sys

sys.path.insert(0, "/opt/tradesync")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

from tradesync.live.copier import control, fleet            # noqa: E402
from tradesync.live.hedge import factory

FIRM = "fundednext-100k"
OLD_HOUR = 21
NEW_HOUR = 22
#: Named rather than inferred, so the reason is auditable and the reverse is
#: obvious: US DST resumes on the second Sunday of March 2027, when every
#: firm that follows it goes back to 21.
REASON = ("FundedNext server GMT+3 -> GMT+2 at the end of US DST, "
          "effective Monday 2 Nov 2026. Reverts 14 Mar 2027.")
UNVERIFIED = ("ftmo-100k", "FTMO-100k-Hedge", "demo")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    db = sys.argv[1]
    apply = "--apply" in sys.argv

    target = db
    if not apply:
        # A COPY, and made with sqlite3's own backup rather than shutil: the
        # latter takes the main file and leaves the -wal behind, so the
        # rehearsal runs against a database missing every write since the
        # last checkpoint.
        target = db + ".dst-rehearsal"
        if os.path.exists(target):
            os.remove(target)
        src = sqlite3.connect(db)
        dst = sqlite3.connect(target)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()

    conn = sqlite3.connect(target, isolation_level=None)
    conn.row_factory = sqlite3.Row
    # The live file is held by the service, which writes every few seconds.
    # Without this an UPDATE comes straight back "database is locked (5)".
    conn.execute("PRAGMA busy_timeout=30000")

    print(f"{'APPLYING to' if apply else 'REHEARSING on'} {target}")
    print()

    before = conn.execute(
        "SELECT firm_id, daily_loss_pct, daily_reset_hour_utc FROM firm "
        " ORDER BY firm_id").fetchall()
    print("firm rows before:")
    for row in before:
        print(f"  {row['firm_id']:18} daily {row['daily_loss_pct']}%  "
              f"reset {row['daily_reset_hour_utc']}:00 UTC")

    row = conn.execute("SELECT daily_reset_hour_utc h FROM firm WHERE firm_id=?",
                       (FIRM,)).fetchone()
    if row is None:
        print(f"\nFAIL: no firm {FIRM!r}")
        return 1
    if int(row["h"] or 0) == NEW_HOUR:
        print(f"\nalready {NEW_HOUR}:00 UTC -- nothing to do")
        return 0
    if int(row["h"] or 0) != OLD_HOUR:
        print(f"\nFAIL: expected {OLD_HOUR}, found {row['h']}. Someone has "
              f"already changed this; stop and look rather than overwrite.")
        return 1

    # What the accounts look like going in, so the assertions below have
    # something to compare against.
    live = conn.execute(
        "SELECT account_id, day_rollover_date, daily_start_balance, "
        "       day_low_balance, day_low_equity "
        "  FROM prop_account WHERE firm_id=? AND closed_at IS NULL "
        " ORDER BY account_id", (FIRM,)).fetchall()
    was = {int(r["account_id"]): dict(r) for r in live}
    print(f"\nlive accounts under {FIRM}: {sorted(was) or 'none'}")
    for aid, r in was.items():
        print(f"  {aid}: key {r['day_rollover_date']}  "
              f"anchor {r['daily_start_balance']}  low {r['day_low_balance']}")

    # The one path that moves the hour and re-keys in the same breath.
    result = control.firm_set(conn, FIRM, {"daily_reset_hour_utc": NEW_HOUR})
    print(f"\nfirm_set -> ok={result.get('ok')} day={result.get('day')} "
          f"left_alone={result.get('left_alone')}")

    ok = True

    def check(label, got, want):
        nonlocal ok
        good = got == want
        print(f"  {'ok  ' if good else 'FAIL'}  {label}: {got!r}"
              + ("" if good else f"  (want {want!r})"))
        ok = ok and good

    print("\nassertions:")
    check("the hour is set", int(conn.execute(
        "SELECT daily_reset_hour_utc h FROM firm WHERE firm_id=?",
        (FIRM,)).fetchone()["h"]), NEW_HOUR)

    # **NOTHING IS FORGIVEN.** This is the whole risk of the operation: a
    # careless re-key hands back every loss already taken today.
    for aid, prior in was.items():
        now_row = conn.execute(
            "SELECT daily_start_balance, day_low_balance, day_low_equity "
            "  FROM prop_account WHERE account_id=?", (aid,)).fetchone()
        check(f"account {aid} anchor unmoved",
              now_row["daily_start_balance"], prior["daily_start_balance"])
        check(f"account {aid} day low unmoved",
              now_row["day_low_balance"], prior["day_low_balance"])
        check(f"account {aid} low equity unmoved",
              now_row["day_low_equity"], prior["day_low_equity"])

    # And the boundary now agrees with the firm's server midnight.
    stamp = factory.now()
    check("the day key is unchanged by the move (today is the safe window)",
          fleet.trading_day(stamp, NEW_HOUR),
          fleet.trading_day(stamp, OLD_HOUR))
    for aid in was:
        acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                           (aid,)).fetchone()
        room = factory.daily_room(conn, acc)
        if room is None:
            continue
        check(f"account {aid} day now ends at 22:00 UTC",
              room["resets_at"][11:16], "22:00")

    print()
    print(f"reason recorded: {REASON}")
    print()
    print("LEFT ALONE, AND NOT GUESSED AT -- read the server clock in each")
    print("terminal's Market Watch and set these deliberately:")
    for firm_id in UNVERIFIED:
        r = conn.execute(
            "SELECT daily_reset_hour_utc h, daily_loss_pct p FROM firm "
            " WHERE firm_id=?", (firm_id,)).fetchone()
        if r is None:
            continue
        note = ("EET/EEST, DST ended 25 Oct 2026, so 22 is very probably right"
                if firm_id.lower().startswith("ftmo")
                else "the Exness rehearsal account; measurable from the "
                     "terminal once the market opens")
        print(f"  {firm_id:18} reset {r['h']}:00 UTC  daily {r['p']}%  "
              f"-- {note}")

    if not ok:
        print("\nREFUSING: an assertion failed. Nothing committed.")
        return 1
    if apply:
        conn.commit()
        print("\nCOMMITTED.")
    else:
        print(f"\nrehearsal only. Re-run with --apply against {db}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
