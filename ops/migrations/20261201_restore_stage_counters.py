#!/usr/bin/env python3
"""Put back the stage counters a re-freeze zeroed, from `hedge_stage`.

**WHAT HAPPENED.** `hedger.start_stage`'s upsert did
`friction_accrued=0, stage_hedge_pnl=0, stage_trades=0` unconditionally.
That is right at a real stage boundary and wrong for the other caller:
`factory.edit_lineage` re-freezes the SAME stage to correct a mis-typed fee
or carried-in, and the reset threw away everything the open stage had
measured.

Triggered on 1 Dec 2026 by a `carried_in` correction of 37.82 on account 2,
which was funded and mid-climb with three settled pairs behind it. It lost
`stage_hedge_pnl` -244.762, `friction_accrued` 0.98 and `stage_trades` 3.

**NO MONEY MOVED AND NOTHING IS LOST.** `hedge_stage` keeps its own row per
stage and still holds all three, which is why this is recoverable at all --
two records of the same money, and for once the redundancy paid. What the
zeroes broke is a READING: `factory.state` computes
`recovered_banked = stage_hedge_pnl - friction_accrued`, so the Sunk & cover
card went from -9.04 net at 98% covered to **+236.70 at 125% covered** --
over-cover, which is F4's own signature and the one direction `hedger.py`
says the system must never drift in -- reported on a lineage that was in
fact correctly covered.

The cause is fixed in `start_stage`: the three counters are kept when
`hedge_ledger.stage` equals the incoming stage, and
`test_a_refreeze_keeps_what_the_stage_has_already_measured` holds it there.
This script is only the repair of the row that was already damaged.

Idempotent: it copies `hedge_stage`'s figures onto the ledger for whichever
stage is OPEN, so running it twice writes the same values. It touches no
account whose ledger already agrees.

    tradesync python ops/migrations/20261201_restore_stage_counters.py --dry
    tradesync python ops/migrations/20261201_restore_stage_counters.py --apply
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# The repo checkout keeps the package under `src/`; the VPS unpacks it at
# /opt/tradesync with no `src`. Try both and let the import decide, rather
# than assuming a depth -- running this from /tmp on the box raised
# IndexError on `parents[2]` before the first line of work.
_here = Path(__file__).resolve()
for _cand in (*(p / "src" for p in _here.parents), *_here.parents,
              Path.cwd() / "src", Path.cwd()):
    if (_cand / "tradesync" / "live" / "db.py").exists():
        sys.path.insert(0, str(_cand))
        break

from tradesync.live import db  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="write the values; without it nothing is changed")
    ap.add_argument("--dry", action="store_true", help="the default")
    args = ap.parse_args()

    with db.get_db() as conn:
        # The OPEN stage of every lineage with a ledger, and what that
        # stage's own row says it has measured. `hedge_stage.hedge_pnl` is
        # GROSS and `exec_cost` is separate -- the same convention the
        # ledger's two columns use, so these map across one for one.
        rows = conn.execute("""
            SELECT l.account_id,
                   l.stage                AS ledger_stage,
                   l.stage_hedge_pnl      AS had_pnl,
                   l.friction_accrued     AS had_cost,
                   l.stage_trades         AS had_n,
                   s.stage_id, s.hedge_pnl, s.exec_cost, s.pairs
              FROM hedge_ledger l
              JOIN hedge_stage s
                ON s.account_id = l.account_id
               AND s.stage      = l.stage
               AND s.outcome    = 'running'
             WHERE l.retired_at IS NULL
        """).fetchall()

        changed = 0
        for r in rows:
            want = (round(float(r["hedge_pnl"] or 0.0), 6),
                    round(float(r["exec_cost"] or 0.0), 6),
                    int(r["pairs"] or 0))
            have = (round(float(r["had_pnl"] or 0.0), 6),
                    round(float(r["had_cost"] or 0.0), 6),
                    int(r["had_n"] or 0))
            if want == have:
                print(f"account {r['account_id']} ({r['ledger_stage']}): "
                      f"already agrees, left alone")
                continue
            changed += 1
            print(f"account {r['account_id']} ({r['ledger_stage']}):")
            print(f"    stage_hedge_pnl   {have[0]:>12} -> {want[0]}")
            print(f"    friction_accrued  {have[1]:>12} -> {want[1]}")
            print(f"    stage_trades      {have[2]:>12} -> {want[2]}")
            if args.apply:
                conn.execute("""
                    UPDATE hedge_ledger
                       SET stage_hedge_pnl=?, friction_accrued=?,
                           stage_trades=?, updated_at=?
                     WHERE account_id=?
                """, (want[0], want[1], want[2], db.now(), r["account_id"]))

        if not rows:
            print("no open stage on any live lineage - nothing to restore")
        if args.apply:
            conn.commit()
            print(f"\napplied to {changed} lineage(s)")
        else:
            print(f"\nDRY RUN - {changed} lineage(s) would change. "
                  f"Re-run with --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
