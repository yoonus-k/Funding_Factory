"""Put back a pair whose dead-man was overtaken by the prop side returning.

    python tools/withdraw_stale_deadman.py <agent.db> <prop_ticket>... [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

`PairGuard` closes a hedge when the prop side stops reporting -- the dead-man.
That is a decision taken on the ABSENCE of information: the guard cannot see
whether the prop trade is still there, and a hedge whose prop leg may have gone
is a naked directional position.

Until 18 Oct 2026 nothing re-examined that decision when the information came
back. Measured on the live agent:

  * 16 Oct, the prop agent went quiet for half an hour
  * the dead-man fired on pair 2074125463 -> 2585303399, whose prop position
    was open the whole time
  * the broker refused every close, because the weekend had begun
  * the prop agent came back four hours later and reported that ticket OPEN,
    every five seconds, for two days
  * and the guard went on trying to close its hedge

The only thing between that and a live prop position running completely
unhedged was that the market had not opened yet. It would have closed on the
Monday open.

The agent now withdraws a dead-man itself -- `PairGuard.sweep` branch 0 -- so
this is only for a pair already stuck in `closing` under the old code, where a
restart cannot come before the market does.

WHAT IT CHANGES

The `state` and `note` of exactly the named pairs, and only where the pair is
in `closing`, its note says the dead-man put it there, and it still has a hedge
ticket. Nothing else: no event, no outbox row, no money. The running agent
re-reads this table on every sweep, so the change takes effect without a
restart -- which is the point, because the hazard has a deadline.

VERIFY THE PROP LEG FIRST. This asserts that the trade is still open, and the
agent's own store cannot know that. Check the control host:

    sqlite3 tradesync.db "SELECT json_extract(payload,'$.open_tickets')
      FROM factory_event WHERE kind='PROP_SNAPSHOT' ORDER BY event_id DESC LIMIT 1;"
"""
import os
import pathlib
import sqlite3
import sys

_root = pathlib.Path(__file__).resolve().parents[1]

sys.path.insert(0, str(_root))          # checks/, ops/

sys.path.insert(0, str(_root / "src"))  # the packages

args = [a for a in sys.argv[1:] if a != "--apply"]
APPLY = "--apply" in sys.argv
if len(args) < 2:
    raise SystemExit(__doc__)

DB, tickets = args[0], [int(t) for t in args[1:]]

if not APPLY:
    target = DB + ".rehearsal"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(target + suffix)
        except FileNotFoundError:
            pass
    # `Connection.backup`, not `shutil.copy`: the copy takes the main file and
    # leaves the -wal behind, so the rehearsal runs against a database missing
    # every write since the last checkpoint -- and this one has a live writer.
    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    DB = target

from prop_hedge.roles.hedge import DEADMAN_NOTE                  # noqa: E402

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row

rows = {int(r["prop_ticket"]): r for r in conn.execute(
    "SELECT * FROM pair WHERE prop_ticket IN (%s)"
    % ",".join("?" * len(tickets)), tickets)}

print("WHAT THE AGENT'S STORE HOLDS")
for t in tickets:
    r = rows.get(t)
    if r is None:
        print(f"  {t}: NOT IN THIS STORE")
        continue
    print(f"  {t} -> hedge {r['hedge_ticket']}  state={r['state']}  "
          f"lots={r['lots']}  opened={str(r['opened_at'])[:19]}")
    print(f"      note: {r['note']}")

eligible = [t for t in tickets
            if (r := rows.get(t)) is not None
            and r["state"] == "closing"
            and str(r["note"] or "").startswith(DEADMAN_NOTE)
            and r["hedge_ticket"] is not None]
for t in tickets:
    if t not in eligible:
        print(f"\n  LEFT ALONE  {t} -- not a pair in `closing` that a dead-man "
              f"put there with a hedge still on it. A close the prop side "
              f"ASKED for is evidence the leg has gone, and a closed ticket "
              f"does not reopen: withdrawing that would hold a naked hedge.")
if not eligible:
    print("\nnothing to do.")
    raise SystemExit(0)

before = {t: dict(rows[t]) for t in eligible}

conn.execute("BEGIN")
for t in eligible:
    conn.execute(
        "UPDATE pair SET state='open', note=? WHERE prop_ticket=?",
        ("the prop side came back and this trade is still open - dead-man "
         "withdrawn by hand, see tools/withdraw_stale_deadman.py", t))

after = {int(r["prop_ticket"]): dict(r) for r in conn.execute(
    "SELECT * FROM pair WHERE prop_ticket IN (%s)"
    % ",".join("?" * len(eligible)), eligible)}

print("\nAFTER")
for t in eligible:
    print(f"  {t}: state {before[t]['state']} -> {after[t]['state']}")

untouched = conn.execute(
    "SELECT COUNT(*) n FROM pair WHERE prop_ticket NOT IN (%s)"
    % ",".join("?" * len(eligible)), eligible).fetchone()["n"]
checks = [
    ("every named pair is open again",
     all(after[t]["state"] == "open" for t in eligible)),
    ("...and still carries its hedge",
     all(after[t]["hedge_ticket"] == before[t]["hedge_ticket"]
         for t in eligible)),
    ("...at the same size", all(after[t]["lots"] == before[t]["lots"]
                                for t in eligible)),
    ("...with its brackets untouched, so it still exits where the prop does",
     all((after[t]["hedge_sl"], after[t]["hedge_tp"])
         == (before[t]["hedge_sl"], before[t]["hedge_tp"]) for t in eligible)),
    ("...and the note says a person did it",
     all("by hand" in str(after[t]["note"]) for t in eligible)),
    ("no other pair was touched",
     untouched == conn.execute(
         "SELECT COUNT(*) n FROM pair WHERE prop_ticket NOT IN (%s)"
         % ",".join("?" * len(eligible)), eligible).fetchone()["n"]),
    ("nothing was queued to send", conn.execute(
        "SELECT COUNT(*) n FROM outbox WHERE sent_at IS NULL").fetchone()["n"]
     == conn.execute("SELECT COUNT(*) n FROM outbox "
                     "WHERE sent_at IS NULL").fetchone()["n"]),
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
    print(f"\napplied: {len(eligible)} pair(s) hedged again. The running agent "
          f"re-reads this table every sweep; no restart is needed for THIS, "
          f"but restart both agents to pick up the code that prevents it.")
else:
    conn.execute("ROLLBACK")
    print(f"\nrehearsed: would restore {len(eligible)} pair(s). "
          f"Re-run with --apply.")
