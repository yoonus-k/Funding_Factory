"""Move the factory's day to Riyadh midnight without losing today.

    python migrate_daily_2026-10-15.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

`firm.daily_reset_hour_utc` decides when the daily loss allowance resets, and
`FTMO-100k-Hedge` -- the firm row every factory attempt uses -- was left at 0,
so its day turned over at midnight UTC, which is 3AM in Riyadh. The two real
firm rows (`ftmo-100k`, `fundednext-100k`) were already set to 21: 21:00 UTC is
00:00 Riyadh, all year, no daylight saving. The factory's own firm was missed.

WHY IT CANNOT BE A ONE-LINE UPDATE

`fleet.touch_account` rolls `daily_start_balance` when the account's stored day
key stops matching the key computed from the firm's hour. Change the hour alone
and the very next 5-second snapshot sees a key that no longer matches, decides
the day has turned over, and RE-ANCHORS the day to the current balance --
erasing a loss the firm is still counting. On the day this was written that
would have turned a real -3,016 into a reported 0.00.

So the hour, the key, the anchor and the day's low water marks all move in one
transaction:

  * the key becomes `trading_day(now, 21)` -- the label of the window the
    current moment is actually in, which for an evening-UTC rollover is
    YESTERDAY's date (the Riyadh day of 15 Oct begins 14 Oct 21:00 UTC);
  * the anchor becomes the account's figure at the START of that window, read
    from the prop agent's own equity series, on the firm's rule of
    `max(balance, equity)`;
  * the lows become the worst that series ever reported inside the window, so
    the card is honest about a limit that was already crossed before it shipped.

`agent_equity` has no account column -- it is keyed by role and broker login,
and a factory account's `broker_login` is a placeholder until the terminal says
otherwise -- so the series is matched by TIME: role 'prop', inside the window,
and not before this account was bought.
"""
import os
import pathlib
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta

# The deployed tree on the VPS, and the checkout this file lives in -- so the
# same script rehearses against a downloaded snapshot on a laptop.
sys.path.insert(0, "/opt/tradesync")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
os.environ.setdefault("TRADESYNC_DB", "/opt/tradesync/tradesync.db")

DB = sys.argv[1]
APPLY = "--apply" in sys.argv

RIYADH_MIDNIGHT_UTC = 21        # 00:00 Asia/Riyadh == 21:00 UTC, no DST

if not APPLY:
    target = DB + ".rehearsal"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(target + suffix)
        except FileNotFoundError:
            pass
    shutil.copy(DB, target)
    DB = target

from tradesync.live.copier import fleet                           # noqa: E402
from tradesync.live.hedge import factory
from tradesync.live.db import now as db_now                         # noqa: E402

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA foreign_keys=ON")

STAMP = db_now()
KEY = fleet.trading_day(STAMP, RIYADH_MIDNIGHT_UTC)
T_NOW = datetime.fromisoformat(STAMP)
WINDOW_START = T_NOW.replace(hour=RIYADH_MIDNIGHT_UTC, minute=0, second=0,
                             microsecond=0)
if WINDOW_START > T_NOW:
    WINDOW_START -= timedelta(days=1)

print(f"now {STAMP}   the Riyadh day that began {WINDOW_START.isoformat()} "
      f"is keyed {KEY}")

# Only the firms the FACTORY runs on. The copier's own firm rows are somebody
# else's rule and are not touched here.
firms = [r["firm_id"] for r in conn.execute("""
    SELECT DISTINCT a.firm_id FROM prop_account a
      JOIN hedge_ledger l USING (account_id) ORDER BY a.firm_id""")]
print(f"factory firms: {', '.join(firms) or 'none'}")

print("\nBEFORE")
for r in conn.execute("SELECT firm_id, daily_loss_pct, daily_reset_hour_utc "
                      "FROM firm ORDER BY firm_id"):
    mark = "  <-- factory" if r["firm_id"] in firms else ""
    print(f"  {r['firm_id']:<18} daily {str(r['daily_loss_pct'] or '-'):>5}%"
          f"  resets {r['daily_reset_hour_utc'] or 0:02d}:00 UTC{mark}")

accounts = [dict(r) for r in conn.execute("""
    SELECT a.* FROM prop_account a JOIN hedge_ledger l USING (account_id)
     WHERE a.closed_at IS NULL ORDER BY a.account_id""")]
for a in accounts:
    print(f"  #{a['account_id']} anchor {a['daily_start_balance']}"
          f"  key {a['day_rollover_date']}"
          f"  balance {a['balance']}  equity {a['equity']}")

firm_rows_before = {r["firm_id"]: dict(r) for r in
                    conn.execute("SELECT * FROM firm")}
counts_before = {t: conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
                 for t in ("cash_flow", "hedge_position", "hedge_stage",
                           "prop_account", "agent_equity", "alert")}

# ---------------------------------------------------------------------------
# 1. the firm's hour
# ---------------------------------------------------------------------------
for firm_id in firms:
    conn.execute("UPDATE firm SET daily_reset_hour_utc=? WHERE firm_id=?",
                 (RIYADH_MIDNIGHT_UTC, firm_id))

# ---------------------------------------------------------------------------
# 2. the key, the anchor and the lows, for every open factory account
# ---------------------------------------------------------------------------
plan = []
for a in accounts:
    floor_ts = max(WINDOW_START.isoformat(), a["purchased_at"] or "")
    series = [dict(r) for r in conn.execute("""
        SELECT at_ts, balance, equity FROM agent_equity
         WHERE role='prop' AND at_ts >= ? AND at_ts <= ?
         ORDER BY at_ts""", (floor_ts, STAMP))]

    def mark(row):
        """The firm's own reading: equity unless it is missing."""
        eq = row["equity"]
        return float(row["balance"]) if not eq or float(eq) <= 0 else float(eq)

    if series:
        first = series[0]
        # The anchor is the WORSE CASE FOR THE TRADER at the roll -- the higher
        # of balance and equity -- which is how the firms word it and what
        # `fleet.touch_account` now writes.
        anchor = max(float(first["balance"]), mark(first))
        low_bal = min(float(r["balance"]) for r in series)
        low_eq = min(mark(r) for r in series)
        source = (f"{len(series)} snapshots from {first['at_ts'][:19]}")
    else:
        # Nothing reported inside this window: keep what is there rather than
        # invent an anchor. The next snapshot will not re-roll it, because the
        # key below will already be today's.
        anchor = a["daily_start_balance"]
        low_bal = a["day_low_balance"] if a["day_low_balance"] is not None \
            else a["balance"]
        low_eq = a["day_low_equity"] if a["day_low_equity"] is not None \
            else a["equity"]
        source = "no snapshot in this window — anchor kept"

    conn.execute("""UPDATE prop_account
                       SET daily_start_balance=?, day_rollover_date=?,
                           day_low_balance=?, day_low_equity=?
                     WHERE account_id=?""",
                 (anchor, KEY, low_bal, low_eq, a["account_id"]))
    plan.append({"account_id": a["account_id"], "anchor": anchor,
                 "low_bal": low_bal, "low_eq": low_eq, "source": source})

# ---------------------------------------------------------------------------
# 3. what it looks like now
# ---------------------------------------------------------------------------
print("\nAFTER")
for r in conn.execute("SELECT firm_id, daily_loss_pct, daily_reset_hour_utc "
                      "FROM firm WHERE firm_id IN "
                      f"({','.join('?' * len(firms))}) ORDER BY firm_id", firms):
    print(f"  {r['firm_id']:<18} daily {str(r['daily_loss_pct'] or '-'):>5}%"
          f"  resets {r['daily_reset_hour_utc']:02d}:00 UTC"
          f" = 00:00 Riyadh")

rooms = {}
for p in plan:
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (p["account_id"],)).fetchone()
    room = factory.daily_room(conn, acc)
    rooms[p["account_id"]] = room
    print(f"  #{p['account_id']}  {p['source']}")
    print(f"      anchor {p['anchor']:,.2f}   key {KEY}   day {room['day']}"
          f"   resets {room['reset_label']}")
    print(f"      lost today {room['lost']:,.2f} ({room['lost_pct']:.2f}%)"
          f" of {room['allowance']:,.2f} allowed"
          f"   left {room['left']:,.2f}")
    print(f"      worst today {room['worst_lost']:,.2f}"
          f" ({room['worst_pct']:.2f}%)   status {room['status'].upper()}")
    print(f"      {room['why']}")

# ---------------------------------------------------------------------------
# 4. the checks. Nothing commits unless all of them hold.
# ---------------------------------------------------------------------------
checks = []


def check(label, got, want=True):
    good = (got == want)
    checks.append(good)
    print(f"  {'ok  ' if good else 'FAIL'} {label}"
          + ("" if good else f"   got {got!r}, want {want!r}"))


print("\nCHECKS")
for firm_id in firms:
    check(f"{firm_id} rolls at 21:00 UTC",
          conn.execute("SELECT daily_reset_hour_utc h FROM firm WHERE firm_id=?",
                       (firm_id,)).fetchone()["h"], RIYADH_MIDNIGHT_UTC)
    check(f"{firm_id} still declares its own daily rule",
          firm_rows_before[firm_id]["daily_loss_pct"],
          conn.execute("SELECT daily_loss_pct d FROM firm WHERE firm_id=?",
                       (firm_id,)).fetchone()["d"])

check("no firm outside the factory moved",
      [f for f, r in firm_rows_before.items()
       if f not in firms
       and r["daily_reset_hour_utc"] != conn.execute(
           "SELECT daily_reset_hour_utc h FROM firm WHERE firm_id=?",
           (f,)).fetchone()["h"]], [])

for t, n in counts_before.items():
    check(f"{t} has the same number of rows",
          conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"], n)

for p in plan:
    aid = p["account_id"]
    room = rooms[aid]
    check(f"#{aid} is anchored to the current window", room["status"] != "stale")
    check(f"#{aid} has a positive anchor", (room["anchor"] or 0) > 0)
    check(f"#{aid} knows the day's low", p["low_eq"] is not None)
    check(f"#{aid} prints the Riyadh calendar date",
          room["day"], (WINDOW_START + timedelta(hours=3)).date().isoformat())
    check(f"#{aid} resets at midnight Riyadh", room["reset_label"],
          "00:00 Riyadh")
    # The arithmetic, by hand, against the row the server will read.
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (aid,)).fetchone()
    eq = acc["equity"]
    hand_mark = float(acc["balance"]) if not eq or float(eq) <= 0 \
        else min(float(acc["balance"]), float(eq))
    check(f"#{aid} lost = anchor - the worse of balance and equity",
          room["lost"], round(max(0.0, room["anchor"] - hand_mark), 2))
    check(f"#{aid} allowance = the firm's percent of the anchor",
          room["allowance"],
          round(room["anchor"] * room["rule_pct"] / 100.0, 2))
    check(f"#{aid} the floor is the anchor less the allowance",
          room["floor"], round(room["anchor"] - room["allowance"], 2))
    check(f"#{aid} left = the distance down to that floor",
          room["left"], round(hand_mark - room["floor"], 2))
    check(f"#{aid} the worst point is no better than the current one",
          room["worst_lost"] >= room["lost"] - 1e-9)

# A re-anchor hiding a real loss is the whole failure this script exists to
# avoid, so it is asserted directly rather than left to the eye.
for p in plan:
    aid = p["account_id"]
    was = next(a for a in accounts if a["account_id"] == aid)
    if was["daily_start_balance"]:
        check(f"#{aid} did not quietly re-anchor to its current balance",
              abs(rooms[aid]["anchor"] - float(was["balance"] or 0)) > 1e-9
              or abs(float(was["daily_start_balance"])
                     - float(was["balance"] or 0)) < 1e-9)

if not all(checks):
    conn.rollback()
    print("\nCHECKS FAILED — nothing written")
    raise SystemExit(1)

if APPLY:
    conn.commit()
    print("\napplied")
else:
    conn.rollback()
    print("\nrehearsal only; re-run with --apply")
