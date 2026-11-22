"""Re-derive lambda without the trades-to-fail divisor, and fix the demo day.

    python retire_n_2026-10-22.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

Two things changed shape underneath the stored state, and both of them are
numbers the live fleet is sized or measured against.

1. LAMBDA IS NO LONGER PER TRADE.

   It used to be `exec_cost / (K x risk%)`, sampled on every settled round
   turn, where `risk%` was the stage's max loss divided by a trades-to-fail
   number typed into the policy form. The trader sizes each trade on its own
   merits -- 1% to 4.5% -- so that denominator was off by whatever the real
   trade was, on every one of the 44 samples behind the stored 0.013845.

   It is now one sample per settled stage:

       lambda := stage exec cost / (K x MLL%)

   which needs no trade count and no nominal risk. The stored value is in the
   old unit, so it is re-derived here from `hedge_stage` -- the same rows
   `close_stage` would have sampled, read in order, through the same EWMA.

   This only moves the PARTS half of the friction allowance. The measured
   `shortfall` is untouched: it was always a stage-level outcome ratio and
   never knew about trades at all. On the live fleet shortfall is the larger
   of the two and therefore still what K is sized against, so K should not
   move -- which is asserted below rather than hoped for.

2. THE DEMO FIRM'S DAY STARTED AT THE WRONG HOUR.

   `daily_reset_hour_utc` is 0 on `demo` and 21 on every other firm. 21:00
   UTC is midnight in Riyadh, which is where this fleet trades; 0 makes the
   day roll at 03:00 Riyadh, so a loss taken between midnight and 3am counts
   against the day before and the fresh allowance arrives three hours late.

   Moving the hour RE-KEYS THE DAY, so every live account under the firm has
   to be dealt with in the same transaction -- otherwise the next snapshot
   sees a rolled day and re-anchors to whatever the balance is at that
   instant, forgiving every loss already taken. `fleet.rekey_the_day` does it
   without forgiving anything, and `control.firm_set` calls it, so this goes
   through that one path rather than writing the column by hand.

   Account 24's books were opened at 14:13 today, which is INSIDE the new
   window -- it begins at 21:00 UTC yesterday. Nothing happened before that
   window opened, so the anchor and the 1,899.50 low describe exactly the
   right stretch of time and only the label is wrong. It is re-keyed, and
   every figure on its daily card is asserted unchanged below.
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
FIRM = "demo"
HOUR = 21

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

from tradesync.live.copier import control, fleet       # noqa: E402
from tradesync.live.hedge import factory, hedger

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row
conn.isolation_level = None

checks: list[tuple[str, bool]] = []
conn.execute("BEGIN")

# ---------------------------------------------------------------- 1. lambda
pol = hedger.policy(conn)
alpha = float(pol["friction_alpha"])
fr = hedger.Friction.load(conn)
before_lam, before_samples = fr.lam, fr.lam_samples
before_shortfall = fr.shortfall

print("LAMBDA")
print(f"  stored      {before_lam:.6f}  over {before_samples} per-trade sample(s)")

rows = conn.execute("""
    SELECT s.stage_id, s.stage, s.k_per_percent, s.exec_cost, s.closed_at,
           a.firm_id
      FROM hedge_stage s JOIN prop_account a USING (account_id)
     WHERE s.closed_at IS NOT NULL AND s.k_per_percent > 0 AND s.exec_cost > 0
     ORDER BY s.closed_at""").fetchall()

firms = {r["firm_id"]: conn.execute("SELECT * FROM firm WHERE firm_id=?",
                                    (r["firm_id"],)).fetchone() for r in rows}
rebuilt = hedger.Friction(alpha=alpha)
samples = []
for r in rows:
    mll = fleet.fail_pct(firms[r["firm_id"]], r["stage"])
    if not mll:
        continue
    k = float(r["k_per_percent"])
    obs = float(r["exec_cost"]) / (k * float(mll))
    rebuilt.observe_stage_cost(exec_cost=float(r["exec_cost"]), k=k,
                               mll_points=float(mll))
    samples.append((r["stage_id"], r["stage"], float(r["exec_cost"]), k,
                    float(mll), obs))

print(f"  re-derived  {rebuilt.lam:.6f}  over {rebuilt.lam_samples} stage(s)")
for stage_id, stage, cost, k, mll, obs in samples:
    print(f"    stage {stage_id:>3} {stage:<7} {cost:>7.2f} / "
          f"({k:,.2f} x {mll:.0f}%) = {obs:.5f}")

# The basis term and the outcome term are not touched: neither ever counted
# trades, so neither changes meaning.
fr.lam = rebuilt.lam
fr.lam_samples = rebuilt.lam_samples
fr.lam_sum = rebuilt.lam_sum

# WHAT IT DOES TO K, which is the only reason any of this matters. Read the
# live lineage's allowance both ways and compare.
live = conn.execute("""
    SELECT l.account_id, l.stage, l.sunk_cost, l.k_per_percent,
           l.friction_allowance, a.firm_id
      FROM hedge_ledger l JOIN prop_account a USING (account_id)
     WHERE l.revoked = 0 AND a.closed_at IS NULL""").fetchall()

print("\nWHAT K WOULD BE")
k_moves = []
for r in live:
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (r["firm_id"],)).fetchone()
    p = hedger.stage_params(conn, firm, r["stage"])
    allowance = fr.per_unit_k(
        p, cost_aware=bool(pol["cost_aware_sizing"]),
        include_basis=bool(pol["include_basis_in_lambda"]),
        max_share=float(pol["max_friction_share"]))
    denom = max(p.mll_points - allowance, p.mll_points * 0.5)
    k_new = float(pol["hedge_ratio"]) * float(r["sunk_cost"]) / denom
    k_old = float(r["k_per_percent"])
    print(f"  #{r['account_id']} {r['stage']:<7} allowance "
          f"{float(r['friction_allowance']):.4f} -> {allowance:.4f}   "
          f"K {k_old:,.4f} -> {k_new:,.4f}")
    k_moves.append(abs(k_new - k_old))

checks += [
    ("lambda is re-derived from settled stages, not per-trade samples",
     rebuilt.lam_samples > 0 and rebuilt.lam > 0),
    ("...and it is a different number, because the unit changed",
     abs(rebuilt.lam - before_lam) > 1e-6),
    # THE OUTCOME MEASURE IS UNTOUCHED. It never counted trades, so a change
    # in it here would mean this tool had reached something it should not.
    ("the measured shortfall is not touched",
     abs(fr.shortfall - before_shortfall) < 1e-12),
    # ...AND K DOES NOT MOVE, because shortfall x MLL is the larger of the
    # two estimates on this fleet and therefore what the allowance already
    # is. If this fails, the parts estimate has overtaken the outcome one and
    # that is a decision for a person, not for a migration.
    ("K on every live lineage is unchanged",
     all(d < 0.005 for d in k_moves)),
]

fr.save(conn)

# ------------------------------------------------------- 2. the demo day
print("\nTHE DEMO FIRM'S DAY")
firm_before = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                           (FIRM,)).fetchone()
if firm_before is None:
    raise SystemExit(f"no firm {FIRM!r}")
print(f"  rollover hour  {int(firm_before['daily_reset_hour_utc'] or 0):02d}:00Z"
      f" -> {HOUR:02d}:00Z")

live_accounts = conn.execute(
    "SELECT account_id, balance, daily_start_balance, day_low_balance, "
    "       day_low_equity, day_rollover_date "
    "  FROM prop_account WHERE firm_id=? AND closed_at IS NULL",
    (FIRM,)).fetchall()

# WHAT THE DAILY CARD SAYS BEFORE THE MOVE. Every one of these figures has
# to survive it -- that is the difference between re-keying a day and
# resetting one.
room_before = {}
for r in live_accounts:
    account_id = int(r["account_id"])
    print(f"  #{account_id}  anchor {float(r['daily_start_balance'] or 0):,.2f}"
          f"  lows {float(r['day_low_balance'] or 0):,.2f} /"
          f" {float(r['day_low_equity'] or 0):,.2f}"
          f"  key {r['day_rollover_date']}")
    room_before[account_id] = factory.daily_room(conn, conn.execute(
        "SELECT * FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()) or {}

r = control.firm_set(conn, FIRM, {"daily_reset_hour_utc": HOUR})
print(f"  firm_set -> ok={r.get('ok')} day={r.get('day')} "
      f"left_alone={r.get('left_alone')}")
after = conn.execute("SELECT daily_reset_hour_utc FROM firm WHERE firm_id=?",
                     (FIRM,)).fetchone()
checks += [
    ("the hour is set", bool(r.get("ok"))),
    ("...to 21:00 UTC, which is midnight in Riyadh",
     int(after["daily_reset_hour_utc"]) == HOUR),
    # NOT ONE ACCOUNT LEFT CARRYING A DEAD KEY. "left" means the day began
    # before the new window and nothing here knows what the balance was then.
    ("no live account is left carrying the old key", not r.get("left_alone")),
]

for a in live_accounts:
    account_id = int(a["account_id"])
    row = conn.execute(
        "SELECT daily_start_balance, day_low_balance, day_low_equity, "
        "       day_rollover_date FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()
    was = room_before.get(account_id) or {}
    isnow = factory.daily_room(conn, conn.execute(
        "SELECT * FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()) or {}
    print(f"  #{account_id} key {a['day_rollover_date']} -> "
          f"{row['day_rollover_date']}")
    print(f"      anchor {float(row['daily_start_balance'] or 0):,.2f}"
          f"  lost {float(isnow.get('lost') or 0):,.2f}"
          f"  floor {float(isnow.get('floor') or 0):,.2f}"
          f"  resets {isnow.get('resets_at')}")
    # **THE DAY IS RE-LABELLED, NOT RESET.** If any of these move, the hour
    # change has handed back a loss the firm is still counting.
    checks += [
        (f"#{account_id} keeps its anchor",
         abs(float(row["daily_start_balance"] or 0)
             - float(a["daily_start_balance"] or 0)) < 0.005),
        (f"#{account_id} keeps the day's low balance",
         abs(float(row["day_low_balance"] or 0)
             - float(a["day_low_balance"] or 0)) < 0.005),
        (f"#{account_id} keeps the day's low equity",
         abs(float(row["day_low_equity"] or 0)
             - float(a["day_low_equity"] or 0)) < 0.005),
        (f"#{account_id} still counts what it has lost today",
         abs(float(isnow.get("lost") or 0)
             - float(was.get("lost") or 0)) < 0.005),
        (f"#{account_id} keeps the same floor",
         abs(float(isnow.get("floor") or 0)
             - float(was.get("floor") or 0)) < 0.005),
        # ...and the day now ENDS at the firm's hour, which is the point.
        (f"#{account_id} rolls at {HOUR:02d}:00 UTC",
         str(isnow.get("resets_at") or "")[11:16] == f"{HOUR:02d}:00"),
    ]

# ------------------------------------------------- 3. phase 2's own line
print("\nEACH EVALUATION PHASE HAS ITS OWN FAIL LINE")
for r in conn.execute("SELECT firm_id, eval_fail_pct, eval2_fail_pct, "
                      "funded_fail_pct FROM firm ORDER BY firm_id"):
    print(f"  {r['firm_id']:<18} P1 -{float(r['eval_fail_pct']):.0f}%  "
          f"P2 -{float(r['eval2_fail_pct'] or r['eval_fail_pct']):.0f}%  "
          f"funded -{float(r['funded_fail_pct']):.0f}%")
checks.append(("every firm says phase 2's line out loud", conn.execute(
    "SELECT COUNT(*) n FROM firm WHERE eval2_fail_pct IS NULL"
).fetchone()["n"] == 0))

print("\nCHECKS")
for label, held in checks:
    print(f"  {'ok  ' if held else 'FAIL'}  {label}")

if not all(held for _, held in checks):
    conn.execute("ROLLBACK")
    print("\n  ROLLED BACK -- nothing changed.")
    raise SystemExit(1)

if APPLY:
    conn.execute("COMMIT")
    print("\n  applied.")
else:
    conn.execute("ROLLBACK")
    print("\n  rehearsed. Re-run with --apply.")
