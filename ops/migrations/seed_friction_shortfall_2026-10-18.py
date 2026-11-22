"""Teach the friction estimator what the stages it has already run cost.

    python seed_friction_shortfall_2026-10-18.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. Nothing is
committed unless every check below holds.

WHAT THIS IS FOR

K is set so that a full max-loss returns everything sunk into the lineage:

    K = sunk / (MLL% - friction allowance)

and the allowance was built from a parts list. `lambda_exec` is commission and
swap, read off `exec_cost`. `lambda_basis` is the gap between the two ENTRY
fills, read off `basis_points`. Neither knows about the exit, which crosses the
spread a second time, and neither knows about either leg filling away from the
quote it was sized against.

Measured on this database, the six stages settled between 12 and 16 Oct 2026:

    stage  acct  prop move%        K   K x move      gross    cost       net
        2    13      -9.829    66.67     655.27     632.51    4.62    627.89
        3    14      -9.162    68.79     630.23     583.50    9.52    573.98
        4    15      -8.896    68.58     610.01     577.96    9.52    568.44
        5    16     +10.188    68.42    -697.05    -699.15    4.76   -703.91
        6    16      -8.942   148.20    1325.22    1257.92   10.36   1247.56
        8    18      -8.944    68.38     611.56     593.34    4.76    588.58
                                        3135.24    2946.08   43.54   2902.54

94% of an arithmetic that promises exactly 100%. In money: 3,600.00 of fees
paid, 3,121.12 returned by the hedges, -478.88 that the model said would come
back and did not.

`Friction.observe_stage_result` now measures that directly from the outcome, so
every stage from here on teaches it. This replays the stages already on the
books so the next mandate is right immediately rather than five attempts and
another ~150 of real money from now.

WHAT IT CHANGES

One row: `factory_friction.state`, which gains `shortfall` and
`shortfall_samples`. Nothing else is touched -- no ledger, no stage, no cash
flow, no K already issued. The next `start_stage` picks it up, and the dashboard
shows it on the Factory tab as "Measured shortfall".

Stage 5 is NOT admissible and the tool will say so: it carried a refusal, so a
prop trade moved the balance in the denominator with nothing opposite it. Its
ratio reads 1.003 where every neighbour reads 0.95, which is a measurement of
the refusal and not of friction.
"""
import json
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
    # `Connection.backup` and not `shutil.copy`: the copy takes the main file
    # and leaves the -wal behind, so the rehearsal runs against a database
    # missing every write since the last checkpoint.
    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    DB = target

from tradesync.live.hedge import hedger                                      # noqa: E402

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row

pol = hedger.policy(conn)
before = hedger.Friction.load(conn)
fr = hedger.Friction.load(conn)
fr.alpha = float(pol["friction_alpha"])

if before.shortfall_samples:
    print(f"the estimator already carries {before.shortfall_samples} stage(s) "
          f"at {before.shortfall:.4%}.")
    print("Seeding again would count them twice. Nothing to do.")
    raise SystemExit(0)

rows = conn.execute("""
    SELECT s.*, a.starting_balance, a.firm_id
      FROM hedge_stage s JOIN prop_account a USING (account_id)
     WHERE s.closed_at IS NOT NULL
       AND s.prop_balance_in IS NOT NULL AND s.prop_balance_out IS NOT NULL
     ORDER BY s.stage_id""").fetchall()

print("REPLAYING EVERY SETTLED STAGE, IN ORDER")
print(f"  {'stage':>5} {'acct':>4} {'move%':>8} {'promised':>10} {'returned':>10} "
      f"{'phi':>8}   verdict")
taken = 0
for s in rows:
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (s["firm_id"],)).fetchone()
    p = hedger.stage_params(conn, firm, s["stage"])
    start = float(s["starting_balance"] or 0.0)
    k = float(s["k_per_percent"] or 0.0)
    move = ((float(s["prop_balance_out"]) - float(s["prop_balance_in"]))
            / start * 100.0) if start else 0.0
    promised = -move * k
    returned = float(s["hedge_pnl"] or 0.0) - float(s["exec_cost"] or 0.0)
    phi = ((promised - returned) / abs(promised)) if promised else float("nan")

    was = fr.shortfall_samples
    # THE PRODUCTION FUNCTION DECIDES, not a copy of its rules. A tool that
    # reimplements the filter can seed what production would have rejected.
    fr.observe_stage_result(
        k=k, mll_points=p.mll_points, moved_points=move,
        hedge_pnl=float(s["hedge_pnl"] or 0.0),
        exec_cost=float(s["exec_cost"] or 0.0),
        refusals=int(s["refusals"] or 0))
    took = fr.shortfall_samples > was
    taken += took
    why = "counted" if took else (
        f"SKIPPED -- {s['refusals']} refusal(s), so prop movement went unhedged"
        if s["refusals"] else "SKIPPED -- too small a denominator to divide by")
    print(f"  {s['stage_id']:>5} {s['account_id']:>4} {move:>8.3f} "
          f"{promised:>10.2f} {returned:>10.2f} {phi:>8.4f}   {why}")

print(f"\n  {taken} of {len(rows)} stage(s) counted")
print(f"  shortfall  {before.shortfall:.4%} -> {fr.shortfall:.4%} "
      f"(EWMA alpha {fr.alpha})")

print("\nWHAT THE NEXT MANDATE WOULD BE SIZED AT")
acct = conn.execute(
    "SELECT a.*, l.sunk_cost FROM prop_account a JOIN hedge_ledger l "
    "USING (account_id) WHERE a.closed_at IS NULL AND l.revoked = 0 "
    "ORDER BY a.account_id DESC LIMIT 1").fetchone()
k_before = k_after = allow_before = allow_after = 0.0
if acct is not None:
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (acct["firm_id"],)).fetchone()
    p = hedger.stage_params(conn, firm, acct["phase"])
    sunk = float(acct["sunk_cost"])
    kw = dict(cost_aware=bool(pol["cost_aware_sizing"]),
              include_basis=bool(pol["include_basis_in_lambda"]),
              max_share=float(pol["max_friction_share"]))
    allow_before = before.per_unit_k(p, **kw)
    allow_after = fr.per_unit_k(p, **kw)
    k_before = sunk / max(p.mll_points - allow_before, p.mll_points * 0.1)
    k_after = sunk / max(p.mll_points - allow_after, p.mll_points * 0.1)
    print(f"  account {acct['account_id']} ({acct['phase']}), sunk {sunk:,.2f}, "
          f"max-loss {p.mll_points}%")
    print(f"  allowance  {allow_before:.4f} -> {allow_after:.4f} points")
    print(f"  K          {k_before:.4f} -> {k_after:.4f} "
          f"({(k_after / k_before - 1) * 100:+.2f}%)")
    print(f"  a full max-loss would return "
          f"{k_after * p.mll_points * (1 - fr.shortfall):,.2f} against "
          f"{sunk:,.2f} sunk")

# Taken BEFORE the write, or the comparisons below compare a number to itself.
rows_before = {t: conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
               for t in ("cash_flow", "hedge_ledger", "hedge_stage",
                         "hedge_position", "prop_account")}
ledger_before = [dict(r) for r in conn.execute(
    "SELECT * FROM hedge_ledger ORDER BY account_id")]

conn.execute("BEGIN")
fr.save(conn)
after = hedger.Friction.load(conn)

checks = [
    ("the shortfall was written", after.shortfall_samples == taken),
    ("...and is a believable fraction", 0.0 < after.shortfall < 0.25),
    ("the parts estimates were not disturbed",
     (after.lam, after.lam_basis, after.lam_samples, after.basis_samples)
     == (before.lam, before.lam_basis, before.lam_samples, before.basis_samples)),
    ("...nor the trades-per-stage history",
     after.trades_per_stage == before.trades_per_stage),
    # THE WHOLE POINT, stated as the invariant it restores: a full max-loss
    # returns the sunk cost, net of the friction actually measured.
    ("a full max-loss now returns the sunk cost",
     acct is None or abs(k_after * hedger.stage_params(
         conn, conn.execute("SELECT * FROM firm WHERE firm_id=?",
                            (acct["firm_id"],)).fetchone(), acct["phase"]
     ).mll_points * (1 - after.shortfall) - float(acct["sunk_cost"])) < 1.0),
    ("K went up, because the hedge was under-sized, not over",
     acct is None or k_after >= k_before),
    ("...and not by a silly amount", acct is None or k_after < k_before * 1.25),
    # ONE ROW CHANGES AND IT IS NOT A ROW ABOUT MONEY. The estimator feeds
    # the NEXT mandate; nothing already issued, recorded or paid may move.
    ("every ledger row is byte for byte what it was",
     [dict(r) for r in conn.execute(
         "SELECT * FROM hedge_ledger ORDER BY account_id")] == ledger_before),
    ("no row was added to or removed from any book",
     {t: conn.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
      for t in rows_before} == rows_before),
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
    print(f"\napplied: shortfall {after.shortfall:.4%} from {taken} stage(s). "
          f"The next start_stage sizes K from it.")
    print("  " + json.dumps(json.loads(after.state_json()), indent=2)
          .replace("\n", "\n  "))
else:
    conn.execute("ROLLBACK")
    print(f"\nrehearsed: would write shortfall {after.shortfall:.4%} "
          f"from {taken} stage(s). Re-run with --apply.")
