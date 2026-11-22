"""The other trade a delete destroyed, and the top-up that hid it.

    python restore_attempt23_pair_2026-10-22.py <db> [--funded] [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT HAPPENED, FROM THE EVENTS THEMSELVES

`factory_event` is deliberately NOT in `ACCOUNT_TABLES`, so deleting attempt
23 destroyed its pair but not the record of what that pair did:

    14:09:35  PROP_ORDER_FILLED  prop 2104916384  5.0 lots  lineage "22"
    14:09:35  HEDGE_PLACED       hedge 2617362430 0.72 lots lineage "22"
    14:09:55  PROP_MODIFIED                                 lineage "23"
    14:11:54  PROP_CLOSED        prop +2,499.50             lineage "23"
    14:11:54  HEDGE_CLOSED       hedge -379.23, cost 5.04   lineage "22"

**THE HEDGE WAS SIZED FROM THE WRONG ATTEMPT.** Account 22 had just blown;
account 23 was brand new. The agents were still holding 22's mandate when the
fill arrived -- eval2, K 145.04, 0.1450 hedge lots per prop lot -- while the
trade belonged to a fresh eval1 at K 71.70, 0.0717 per lot:

    5.0 prop lots x 0.1450 = 0.72 lots   <- what was placed
    5.0 prop lots x 0.0717 = 0.35 lots   <- what the attempt called for

Twice the size. The prop trade WON 2,499.50, so the hedge lost, and it lost
twice what it should have: 379.23 against the ~179 the attempt was sized for.
**The lineage mismatch cost 200.02 on that one trade**, which is the bug
reported as "sometimes it's bounded to the old blown account and the hedge
gets wrong". `lineage_id: auto`, the stand-down and the mismatch refusal are
the three fixes for it.

AND THE DELETE HID THE EVIDENCE

Attempt 23 was erased 35 seconds after that close, taking the pair with it --
so the books stopped knowing about a 384.27 loss that had really happened. At
14:12:50 the float went 2,615.73 -> 3,000.00, +384.27, restoring it to the
figure it is always restored to. That was never recorded either.

The two are equal and opposite, which is why `reconcile` reads 0.00 drift
today: the books are missing a loss and missing a payment in, and they cancel
exactly. The same masking as attempt 24.

    (no flag)   restore the trade only. The books then show a 384.27 drift,
                correctly pointing at money that arrived with no record.
    --funded    ...and record the 384.27 as money paid into the float, which
                is what the amount, the timing and the landing on exactly
                3,000.00 all say it was.

Only the operator knows. The default cannot invent a cash movement.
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
FUNDED = "--funded" in sys.argv
HEDGE_ACCOUNT = 1
TOPPED_UP_AT = "2026-10-22T14:12:50"

#: Every field read off the surviving events. `k_at_open` is the K it was
#: ACTUALLY sized from -- 145.04, attempt 22's -- not the 71.70 attempt 23
#: called for. Recording the wrong one would erase the only evidence of why
#: this trade lost twice what it should have.
PAIR = {
    "prop_ticket": 2104916384, "hedge_ticket": 2617362430,
    "symbol": "XAUUSDr", "prop_side": "buy", "hedge_side": "sell",
    "lots": 0.72, "k_at_open": 145.0381453744424,
    "prop_entry": 4047.8469999999998, "hedge_entry": 4047.687,
    "basis_points": 159.99999999985448, "hedge_exit": 4052.954,
    "exec_cost": 5.04, "realised_pnl": -379.23, "state": "closed",
    "note": "restored: attempt #23 was erased and took this trade's record "
            "with it. Sized from attempt 22's K (145.04, 0.1450 lots/lot) "
            "while the fill belonged to attempt 23 (71.70, 0.0717) - 0.72 "
            "lots placed against the 0.35 the attempt called for, so it lost "
            "200.02 more than its own sizing would have",
    "opened_at": "2026-10-22T14:09:35.088354",
    "closed_at": "2026-10-22T14:11:54.424361",
    "detect_latency_ms": 31.933000000000003, "fill_latency_ms": 32.538,
    "stage": "eval1", "hedge_account_id": HEDGE_ACCOUNT,
}
LOST = round(PAIR["realised_pnl"] - PAIR["exec_cost"], 2)       # -384.27
TOPPED_UP = abs(LOST)

if not APPLY:
    target = DB + ".rehearsal"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(target + suffix)
        except FileNotFoundError:
            pass
    # `Connection.backup`, not `shutil.copy`: the copy takes the main file and
    # leaves the -wal behind.
    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    DB = target

from tradesync.live.copier import control, fleet                  # noqa: E402
from tradesync.live.hedge import factory

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row
conn.isolation_level = None

before_book = factory.reconcile(conn, HEDGE_ACCOUNT)
before_bank = fleet.bankroll(conn)
live_before = [r["account_id"] for r in conn.execute(
    "SELECT account_id FROM prop_account WHERE closed_at IS NULL "
    "ORDER BY account_id")]

print("BEFORE")
print(f"  float book {before_book['book']:>10,.2f}   broker "
      f"{before_book['broker_balance']:>10,.2f}   drift "
      f"{before_book['drift']:>8,.2f}   agrees {before_book['agrees']}")
print(f"  available  {before_bank['available']:>10,.2f}   in float "
      f"{before_bank['in_hedge_accounts']:>10,.2f}   total "
      f"{before_bank['total']:>10,.2f}   net {before_bank['net']:>10,.2f}")

conn.execute("BEGIN")
if conn.execute("SELECT 1 FROM hedge_position WHERE prop_ticket=?",
                (PAIR["prop_ticket"],)).fetchone():
    conn.execute("ROLLBACK")
    raise SystemExit(f"  {PAIR['prop_ticket']} is already there. Nothing to do.")

cols = ", ".join(PAIR)
conn.execute(f"INSERT INTO hedge_position ({cols}) "
             f"VALUES ({', '.join('?' * len(PAIR))})", tuple(PAIR.values()))
print("\nRESTORING")
print(f"  prop {PAIR['prop_ticket']} -> hedge {PAIR['hedge_ticket']}  "
      f"{PAIR['lots']} {PAIR['symbol']} {PAIR['hedge_side']}")
print(f"    {PAIR['realised_pnl']:+,.2f} less {PAIR['exec_cost']:,.2f} cost "
      f"= {LOST:+,.2f}")
print(f"    sized at K {PAIR['k_at_open']:,.2f} (attempt 22's) on a fill that "
      f"belonged to attempt 23")

moved = 0.0
if FUNDED:
    r = control.cash_add(conn, kind="hedge_funding", amount=TOPPED_UP,
                         hedge_account_id=HEDGE_ACCOUNT, at_ts=TOPPED_UP_AT,
                         note="float topped back up to 3,000 after an "
                              "over-hedged loss — recorded late: the Exness "
                              "balance moved 2,615.73 -> 3,000.00 at 14:12:50 "
                              "with nothing on the books to say so",
                         actor="repair")
    print(f"\n  recorded the {TOPPED_UP:,.2f} that arrived at "
          f"{TOPPED_UP_AT[11:]} -> {r.get('ok')}")
    moved = TOPPED_UP

after_book = factory.reconcile(conn, HEDGE_ACCOUNT)
after_bank = fleet.bankroll(conn)
print("\nAFTER")
print(f"  float book {after_book['book']:>10,.2f}   broker "
      f"{after_book['broker_balance']:>10,.2f}   drift "
      f"{after_book['drift']:>8,.2f}   agrees {after_book['agrees']}")
print(f"  available  {after_bank['available']:>10,.2f}   in float "
      f"{after_bank['in_hedge_accounts']:>10,.2f}   total "
      f"{after_bank['total']:>10,.2f}   net {after_bank['net']:>10,.2f}")

checks = [
    ("the trade is on the record again", conn.execute(
        "SELECT COUNT(*) n FROM hedge_position WHERE prop_ticket=?",
        (PAIR["prop_ticket"],)).fetchone()["n"] == 1),
    ("...attached to the float that took the loss", conn.execute(
        "SELECT hedge_account_id h FROM hedge_position WHERE prop_ticket=?",
        (PAIR["prop_ticket"],)).fetchone()["h"] == HEDGE_ACCOUNT),
    ("...and to no attempt, because the attempt is gone", conn.execute(
        "SELECT account_id a FROM hedge_position WHERE prop_ticket=?",
        (PAIR["prop_ticket"],)).fetchone()["a"] is None),
    # THE LOSS IS A LOSS. It really happened at a real broker and the books
    # have not known about it since the delete.
    ("what the hedge has earned falls by exactly what it lost",
     round(after_bank["hedge_pnl"] - before_bank["hedge_pnl"], 2) == LOST),
    ("...and so does the strategy's result",
     round(after_bank["net"] - before_bank["net"], 2) == LOST),
    ("no attempt is resurrected", conn.execute(
        "SELECT COUNT(*) n FROM prop_account WHERE account_id=23"
    ).fetchone()["n"] == 0),
    ("the live lineage is untouched", [r["account_id"] for r in conn.execute(
        "SELECT account_id FROM prop_account WHERE closed_at IS NULL "
        "ORDER BY account_id")] == live_before),
    ("no fee moved",
     round(after_bank["fees_paid"] - before_bank["fees_paid"], 2) == 0.0),
    ("no withdrawal was invented",
     round(after_bank["hedge_withdrawn"] - before_bank["hedge_withdrawn"],
           2) == 0.0),
]

if FUNDED:
    checks += [
        ("the money paid in is on the books",
         round(after_bank["hedge_funded"] - before_bank["hedge_funded"],
               2) == TOPPED_UP),
        # IT CAME OUT OF THE BANKROLL, so the spendable pot is smaller by it.
        ("...so the bankroll is smaller by it, which is what paying is",
         round(after_bank["available"] - before_bank["available"],
               2) == -TOPPED_UP),
        ("the books still agree with the broker", bool(after_book["agrees"])),
        ("...at the broker's own figure",
         abs(float(after_book["drift"])) < 0.005),
        # AND THE TOTAL FALLS BY THE LOSS, because a loss is a loss: the
        # money went to the market, not to another pocket.
        ("the total falls by exactly what the trade lost",
         round(after_bank["total"] - before_bank["total"], 2) == LOST),
    ]
else:
    checks += [
        ("the drift now points at the money that arrived unrecorded",
         abs(float(after_book["drift"]) - TOPPED_UP) < 0.005),
        ("...which is the honest state until it is recorded",
         not after_book["agrees"]),
    ]

print("\nCHECKS")
for label, held in checks:
    print(f"  {'ok  ' if held else 'FAIL'}  {label}")

if not all(held for _, held in checks):
    conn.execute("ROLLBACK")
    print("\n  ROLLED BACK -- nothing changed.")
    raise SystemExit(1)

if APPLY:
    conn.execute("COMMIT")
    print(f"\n  applied: the {abs(LOST):,.2f} loss is back on the books"
          + (f", and the {TOPPED_UP:,.2f} that restored the float is recorded."
             if FUNDED else ", with the drift left to be explained."))
else:
    conn.execute("ROLLBACK")
    print("\n  rehearsed. Re-run with --apply.")
