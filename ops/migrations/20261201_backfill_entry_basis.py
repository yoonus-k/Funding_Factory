"""Backfill `hedge_position.basis_points` on pairs the agent never measured.

**THE PHASE 0 GATE WAS READING THE TWO WORST FILLS ON THE BOX.** Measured
1 Dec 2026: seven pairs had ever filled, all seven carried both entry
prices, and only two carried a basis -- so `readiness.pairs_observed` was
2 of 20. The two that were measured happened to be the loosest of the
seven (350 and 564 points, against 4, 124, 174, 199 and 263 for the five
that were not), so the median the gate compared against its threshold was
564 while the true median of the same population is 199.

The divisor is the hedge broker's point and this host holds no connection
to that broker -- which is why the old hardcoded 100 was removed and the
column left NULL instead. But it does not have to derive it: every pair
the agent DID report carries it as `basis / |prop_entry - hedge_entry|`,
and on this box both reported pairs give exactly 1000 (Exness raw gold's
0.001 point), eleven days apart, to the digit.

`factory._learned_point_divisor` is that arithmetic, with the guards --
per symbol, per hedge account, snapped to a power of ten, and refusing
when two samples disagree. This script walks the NULL rows through
`factory._recompute_basis`, which now consults it.

Idempotent: a row that already has a basis is skipped by the function
itself, and one with no learnable divisor stays NULL.

**It does not clear the `basis_unmeasured` alert and must not.** That
alert asks whether the AGENT is reporting, and a figure derived here says
nothing about that.
"""
import pathlib
import sys

here = pathlib.Path(__file__).resolve()
for parent in list(here.parents) + [pathlib.Path.cwd()]:
    if (parent / "src" / "tradesync").is_dir():
        sys.path.insert(0, str(parent / "src"))
        break

from tradesync.live import db                      # noqa: E402
from tradesync.live.hedge import factory           # noqa: E402


def main() -> int:
    with db.get_db() as conn:
        return _run(conn)


def _run(conn) -> int:
    rows = conn.execute(
        """SELECT prop_ticket, symbol, prop_entry, hedge_entry,
                  hedge_account_id
             FROM hedge_position
            WHERE basis_points IS NULL
              AND prop_entry IS NOT NULL AND hedge_entry IS NOT NULL
            ORDER BY opened_at""").fetchall()
    if not rows:
        print("nothing to backfill: every paired fill already carries a basis")
        return 0

    done = skipped = 0
    for r in rows:
        div = factory._learned_point_divisor(conn, r["symbol"],
                                             r["hedge_account_id"])
        if not div:
            print(f"  {r['prop_ticket']}: no divisor learnable for "
                  f"{r['symbol']} on hedge account {r['hedge_account_id']}")
            skipped += 1
            continue
        factory._recompute_basis(conn, int(r["prop_ticket"]))
        got = conn.execute(
            "SELECT basis_points FROM hedge_position WHERE prop_ticket=?",
            (r["prop_ticket"],)).fetchone()["basis_points"]
        print(f"  {r['prop_ticket']}: |{r['prop_entry']} - {r['hedge_entry']}|"
              f" x {div:.0f} -> {got} pts")
        done += 1
    conn.commit()

    n = conn.execute("SELECT COUNT(*) n FROM hedge_position "
                     "WHERE basis_points IS NOT NULL").fetchone()["n"]
    print(f"backfilled {done}, skipped {skipped}; {n} pair(s) now measured")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
