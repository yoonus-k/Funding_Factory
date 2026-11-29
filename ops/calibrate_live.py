"""Solve a trader profile from the operator's OWN measured record.

Phase 6 of docs/plans/copier/production_plan.md — closing the loop. Until now every run of
this simulator was one of five archetypes from the field guide's p4. Those are
illustrations of somebody else. Once the trade copier has a few hundred closed
trades in it, the trader the model runs can be a **measurement of you**.

    python ops/calibrate_live.py                       # report
    python ops/calibrate_live.py --write               # write profiles/live.yaml
    python ops/calibrate_live.py --db path/to/tradesync.db --name live_q3

**Which "realized R" this measures, and why it is the master's.** `CLAUDE.md`
is explicit that calibration measures the *trade stream* — one account, every
trade, no rotation — because that is what the guide's "net return" describes.
`get_diagnostics()["realized_r_per_trade"]` is fleet-weighted and will differ,
since accounts are promoted out of winning streaks and blown out of losing ones.
So this reads the **master's own signals**, deduplicated across the fleet: one
trader, one trade, exactly as the model assumes.

**It refuses to guess from too little.** A win rate from thirty trades has a
confidence interval wide enough to contain most of the archetypes, and a profile
that looks measured but is not is worse than an archetype that admits what it
is. `MIN_TRADES` is the floor and `--force` is the override, which prints the
interval so the number is read as what it is.

**R comes from `close_source='reported'` where it can.** An inferred close
carries no commission and no swap, so including it biases R upward by exactly
the cost of trading. The report says how much of the sample is exact.
"""

from __future__ import annotations

import argparse
import math
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from tools.calibrate_profiles import RR_STD, TRADE_ACCEPTANCE, measure, solve  # noqa: E402
from tradesync.store.live import DEFAULT_LIVE_DB  # noqa: E402

PROFILE_DIR = ROOT / "tradesync" / "config" / "profiles"

# Below this the interval is wider than the spread between the guide's own
# archetypes, so "measured" would be a claim the data cannot support.
MIN_TRADES = 200


def wilson(wins: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """95% confidence interval for a win rate. Wilson, not normal-approximation:
    at the sample sizes a real fleet produces early on, the normal interval runs
    off the end of [0, 1] and stops meaning anything."""
    if total == 0:
        return (0.0, 1.0)
    p = wins / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return (max(0.0, centre - spread), min(1.0, centre + spread))


def read_record(path: Path, reported_only: bool) -> dict:
    """The master's trade stream, deduplicated across the fleet.

    One signal is one trade the trader took, however many accounts copied it.
    Averaging over executions instead would weight a signal by how many accounts
    happened to be on duty for it, which is a property of the rotation and not
    of the trader.
    """
    if not path.exists():
        raise SystemExit(f"no live database at {path}\n"
                         "  scp root@<vps>:/var/backups/tradesync/<latest>.db .")

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        where = "WHERE c.close_source='reported'" if reported_only else ""
        rows = conn.execute(f"""
            SELECT s.master_ticket,
                   AVG(c.net_pnl)    AS net_pnl,
                   AVG(c.r_multiple) AS r_multiple,
                   MIN(c.closed_at)  AS closed_at,
                   SUM(CASE WHEN c.close_source='reported' THEN 1 ELSE 0 END) AS reported,
                   COUNT(*)          AS copies
              FROM execution e
              JOIN execution_close c USING (execution_id)
              JOIN signal s ON s.master_ticket = e.master_ticket
              {where}
             GROUP BY s.master_ticket
             ORDER BY MIN(c.closed_at)
        """).fetchall()
    finally:
        conn.close()

    # A signal every account happened to skip contributes nothing and is not a
    # trade the trader took -- it never reaches this join.
    trades = [r for r in rows if r["net_pnl"] is not None]
    with_r = [r for r in trades if r["r_multiple"] is not None]
    wins = sum(1 for r in trades if r["net_pnl"] > 0)
    reported = sum(r["reported"] for r in trades)
    copies = sum(r["copies"] for r in trades)

    return {
        "trades": len(trades),
        "wins": wins,
        "win_rate": wins / len(trades) if trades else 0.0,
        "r_per_trade": (sum(r["r_multiple"] for r in with_r) / len(with_r)
                        if with_r else None),
        "trades_with_r": len(with_r),
        "reported_share": reported / copies if copies else 0.0,
        "executions": copies,
        "first": trades[0]["closed_at"] if trades else None,
        "last": trades[-1]["closed_at"] if trades else None,
    }


TEMPLATE = """\
# {label} -- calibrated from THIS OPERATOR'S OWN measured record.
#
# Not an archetype. The two numbers below were solved so that the model's
# realized win rate and R per trade match what the trade copier actually
# recorded; rerun ops/calibrate_live.py to reproduce them.
#
# Nominal is not realized: `win_prob` passes through a regime shift, a shared
# shock and a sigmoid before it becomes an outcome, and `rr_mean` is the centre
# of a clipped lognormal rather than the mean of the winners it produces. That
# is why this is a search and not a transcription.
name: {name}
label: {label}
description: >
  Measured from {trades} master signals closed between {first} and {last},
  copied {executions} times across the fleet. Solved, not chosen.
source: "live: {db} ({measured_at})"

win_prob: {win_prob:.4f}
rr_mean: {rr_mean:.4f}
rr_std: {rr_std}
trade_acceptance: {trade_acceptance}    # the trader takes every valid setup; nothing is skipped

calibrated: true
realized_r_per_trade: {realized_r:.4f}
target_win_rate: {win_rate:.4f}
target_net_return_pct: {net_return_pct:.4f}
target_rd_locked: 0
notes: >
  Live target: {win_rate:.4f} win rate ({wins}/{trades}, 95% CI
  {ci_low:.3f}-{ci_high:.3f}), {target_r:+.4f} R per trade over {trades_with_r}
  trades that carried a risk amount. {reported_share:.0%} of executions were
  exact broker reports; the rest were inferred from telemetry and carry no
  commission or swap, which biases R upward.
  Measured back out of the model: {realized_wr:.4f} win rate, {realized_r:+.4f} R.
  target_rd_locked is 0 because there is no guide figure to compare against --
  what the Revolving Door extracts from THIS trader is the thing being measured,
  not an expectation.
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(DEFAULT_LIVE_DB))
    parser.add_argument("--name", default="live")
    parser.add_argument("--label", default="Live (measured)")
    parser.add_argument("--write", action="store_true", help="write the profile YAML")
    parser.add_argument("--force", action="store_true",
                        help=f"solve from fewer than {MIN_TRADES} trades anyway")
    parser.add_argument("--include-inferred", action="store_true",
                        help="use inferred closes too; R will be biased upward")
    args = parser.parse_args()

    path = Path(args.db)
    record = read_record(path, reported_only=not args.include_inferred)

    print(f"\n{'=' * 70}\nTHE RECORD — {path.name}\n{'=' * 70}")
    print(f"  master signals closed : {record['trades']}")
    print(f"  executions behind them: {record['executions']}")
    print(f"  window                : {record['first']} .. {record['last']}")
    low, high = wilson(record["wins"], record["trades"])
    print(f"  win rate              : {record['win_rate']:.4f} "
          f"({record['wins']}/{record['trades']}, 95% CI {low:.3f}–{high:.3f})")
    if record["r_per_trade"] is None:
        print("\n  No trade carries a risk amount, so R cannot be measured.")
        print("  Update Trade_S.mq5 -- it sends `risk_amount` on every closed deal,")
        print("  and without it a trade counts toward P&L but not toward R.")
        return 1
    print(f"  R per trade           : {record['r_per_trade']:+.4f} "
          f"over {record['trades_with_r']} trades")
    print(f"  exact broker reports  : {record['reported_share']:.0%} of executions")

    if record["trades"] < MIN_TRADES and not args.force:
        print(f"\n  REFUSING to calibrate from {record['trades']} trades.")
        print(f"  The 95% interval on the win rate is {low:.3f}–{high:.3f}, which is wider")
        print("  than the spread between the guide's own archetypes -- a profile solved")
        print("  from this would look measured without being it.")
        print(f"  Collect {MIN_TRADES - record['trades']} more, or pass --force and read")
        print("  the interval above as part of the answer.")
        return 1

    print(f"\n{'=' * 70}\nSOLVING\n{'=' * 70}")
    print("  Bisecting nominal win_prob, then nominal rr_mean, against the model's")
    print("  own market stream. This takes a minute.")
    win_prob, rr_mean = solve(record["win_rate"], record["r_per_trade"])
    realized_wr, realized_r = measure(win_prob, rr_mean)

    print(f"\n  nominal win_prob : {win_prob:.4f}   -> realized {realized_wr:.4f} "
          f"(target {record['win_rate']:.4f})")
    print(f"  nominal rr_mean  : {rr_mean:.4f}   -> realized {realized_r:+.4f} R "
          f"(target {record['r_per_trade']:+.4f})")

    # Net return over the guide's own reference window, so the number is
    # comparable to the archetypes' `target_net_return_pct` at a glance.
    net_return_pct = record["r_per_trade"] * 100 * 1.0

    text = TEMPLATE.format(
        name=args.name, label=args.label, db=path.name,
        measured_at=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        trades=record["trades"], wins=record["wins"],
        executions=record["executions"], first=record["first"], last=record["last"],
        win_prob=win_prob, rr_mean=rr_mean, rr_std=RR_STD,
        trade_acceptance=TRADE_ACCEPTANCE,
        realized_r=realized_r, realized_wr=realized_wr,
        win_rate=record["win_rate"], target_r=record["r_per_trade"],
        trades_with_r=record["trades_with_r"],
        reported_share=record["reported_share"],
        ci_low=low, ci_high=high, net_return_pct=net_return_pct)

    target = PROFILE_DIR / f"{args.name}.yaml"
    if not args.write:
        print(f"\n{'=' * 70}\nWOULD WRITE {target}\n{'=' * 70}")
        print(text)
        print("  Pass --write to save it.")
        return 0

    target.write_text(text, encoding="utf-8")
    print(f"\n  wrote {target}")
    print(f"  run it:  python simulate.py --profile {args.name} --cycles 12 --no-sweep")
    print("  This is the whole point of Phase 6: the fleet is now being tested")
    print("  against YOUR edge, not against one of the guide's five illustrations.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
