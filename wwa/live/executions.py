"""The durable execution record: open, observe, close, recover.

Phase 1 of docs/production_plan.md. `slave_trades` remains the cache of what is
open right now -- correct for a cache, and what the dashboard reads. Everything
here writes the *record*, which is append-only and never truncated.

**How a close gets recorded, two ways, on purpose.**

  1. **Reported.** The slave EA finds the deal in its own history and posts the
     exact close price, commission and swap to `/executions/closed`. These are
     the numbers the account statement will show.
  2. **Inferred.** The position stops appearing in telemetry. After
     `CLOSE_GRACE_SECONDS` the server closes it at its last known floating
     profit and marks `close_source='inferred'`.

The second exists because the first will miss things: the EA is removed, the
terminal is offline when TP hits, MT5 drops the deal history on a reconnect. A
record that silently omits those trades is worse than one that says "this one is
approximate" -- so `close_source` is a column and every statistic can be filtered
on it.

**The grace period is the whole safety of the inference.** Marking a position
closed the first time it is absent would recreate the bug this phase exists to
fix: a sync arriving mid-reconnect reports zero positions, and the record would
declare the entire fleet flat. Absence has to persist across several syncs before
it counts, and a position that reappears is resurrected loudly.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone

from .db import now

# How long a position must stay absent from telemetry before the server calls it
# closed. Four sync intervals at the EA's 5-second cadence -- long enough that a
# reconnect blip cannot trigger it, short enough that the record is current.
CLOSE_GRACE_SECONDS = int(os.environ.get("WWA_CLOSE_GRACE_SECONDS", "20"))

# Raw telemetry retention. ~17k snapshot rows per account per day at 5s, so this
# is the difference between a database that stays small and one that does not.
SNAPSHOT_RETENTION_DAYS = int(os.environ.get("WWA_SNAPSHOT_RETENTION_DAYS", "7"))

# Deleting hundreds of thousands of rows inside a telemetry request would stall
# it, so pruning runs in bounded batches and simply catches up next time.
PRUNE_BATCH = 5000
PRUNE_INTERVAL_SECONDS = 3600


def _parse(stamp: str | None) -> datetime | None:
    """Timestamps are stored as naive UTC ISO strings (see db.now)."""
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Observing telemetry
# ---------------------------------------------------------------------------

def observe(conn: sqlite3.Connection, slave_id: str, trades, stamp: str,
            account_id: int | None = None) -> None:
    """Fold one slave's reported open positions into the durable record.

    Creates an execution for anything not seen before, refreshes liveness for
    anything still open, and clears the missing marker on anything that came
    back. **This is why Phase 1 needs no EA change to start recording**: the
    existing `/slaves/sync` payload already carries every field an execution row
    needs.
    """
    reported: set[int] = set()

    for t in trades:
        slave_ticket = int(t.slave_ticket)
        reported.add(slave_ticket)

        row = conn.execute(
            "SELECT execution_id, status, master_ticket, order_type "
            "FROM execution WHERE slave_id=? AND slave_ticket=?",
            (slave_id, slave_ticket)).fetchone()

        if row is None:
            conn.execute("""
                INSERT INTO execution
                    (slave_id, account_id, master_ticket, slave_ticket, symbol, order_type,
                     volume, open_price, sl, tp, opened_at, last_seen_at, last_profit, status)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'open')
            """, (slave_id, account_id, int(t.master_ticket), slave_ticket, t.symbol,
                  int(t.type), float(t.volume), float(t.price), float(t.sl), float(t.tp),
                  stamp, stamp, float(t.profit)))
            continue

        if row["status"] == "closed":
            # We called this closed and it is back. Either the grace period was
            # too short or the terminal was offline longer than it. Correct the
            # record and say so -- a silent resurrection would leave a phantom
            # closed trade in the P&L.
            conn.execute("DELETE FROM execution_close WHERE execution_id=?",
                         (row["execution_id"],))
            print(f"[exec] RESURRECTED {slave_id}#{slave_ticket}: reported open again "
                  f"after being closed. Check WWA_CLOSE_GRACE_SECONDS "
                  f"(currently {CLOSE_GRACE_SECONDS}s).", flush=True)

        # IDENTITY IS BACKFILLED, NEVER OVERWRITTEN. A row is created from the
        # first telemetry that mentions the ticket, and that report can predate
        # the terminal knowing which master trade it belongs to -- a pending
        # order that fills within seconds is reported as an unmapped position
        # until the EA promotes it. A master ticket written as 0 then stayed 0
        # for good, and `store/live.py` joins decisions to executions ON the
        # master ticket, so the account showed as SKIPPED on a trade it had
        # taken. Only 0 -> real is allowed: real -> different-real would be the
        # copier losing track of which trade this is, and silently agreeing
        # with it is worse than leaving the contradiction visible.
        master_ticket = int(t.master_ticket)
        if master_ticket > 0 and not int(row["master_ticket"] or 0):
            conn.execute("UPDATE execution SET master_ticket=? WHERE execution_id=?",
                         (master_ticket, row["execution_id"]))
        elif master_ticket > 0 and int(row["master_ticket"]) != master_ticket:
            print(f"[exec] CONFLICT {slave_id}#{slave_ticket}: recorded against master "
                  f"{row['master_ticket']}, now reported as {master_ticket}. Keeping "
                  f"the original.", flush=True)

        # A pending order that fills keeps its row -- the position inherits the
        # order's ticket -- so the row's type and entry are the ORDER's until
        # they are corrected here. `open_price` is what an R multiple is measured
        # from, and the price a limit was placed at is not the price it filled at.
        filled = int(t.type) in (0, 1) and int(row["order_type"] or 0) > 1
        if filled:
            conn.execute("UPDATE execution SET order_type=?, open_price=? "
                         "WHERE execution_id=?",
                         (int(t.type), float(t.price), row["execution_id"]))

        conn.execute("""
            UPDATE execution
               SET status='open', last_seen_at=?, last_profit=?, missing_since=NULL,
                   sl=?, tp=?, volume=?, account_id=COALESCE(account_id, ?)
             WHERE execution_id=?
        """, (stamp, float(t.profit), float(t.sl), float(t.tp), float(t.volume),
              account_id, row["execution_id"]))

    # Anything still open for this slave that was NOT reported starts its clock.
    open_rows = conn.execute(
        "SELECT execution_id, slave_ticket, missing_since FROM execution "
        "WHERE slave_id=? AND status='open'", (slave_id,)).fetchall()
    for row in open_rows:
        if int(row["slave_ticket"]) in reported or row["missing_since"]:
            continue
        conn.execute("UPDATE execution SET missing_since=? WHERE execution_id=?",
                     (stamp, row["execution_id"]))


def sweep_closes(conn: sqlite3.Connection, slave_id: str) -> int:
    """Close anything absent for longer than the grace period. Returns the count."""
    cutoff = _utcnow() - timedelta(seconds=CLOSE_GRACE_SECONDS)
    rows = conn.execute(
        "SELECT execution_id, slave_ticket, missing_since, last_profit, risk_amount "
        "FROM execution WHERE slave_id=? AND status='open' AND missing_since IS NOT NULL",
        (slave_id,)).fetchall()

    closed = 0
    for row in rows:
        missing_at = _parse(row["missing_since"])
        if missing_at is None or missing_at > cutoff:
            continue
        _write_close(
            conn, row["execution_id"],
            closed_at=now(), close_price=None,
            gross_pnl=float(row["last_profit"] or 0.0),
            commission=0.0, swap=0.0,
            risk_amount=row["risk_amount"],
            close_reason="vanished_from_telemetry",
            close_source="inferred")
        closed += 1

    if closed:
        print(f"[exec] {slave_id}: inferred {closed} close(s) after "
              f"{CLOSE_GRACE_SECONDS}s absent", flush=True)
    return closed


# ---------------------------------------------------------------------------
# Closing
# ---------------------------------------------------------------------------

def _write_close(conn, execution_id: int, closed_at: str, close_price,
                 gross_pnl: float, commission: float, swap: float,
                 risk_amount, close_reason: str | None, close_source: str) -> None:
    net = gross_pnl + commission + swap      # MT5 reports both as signed values
    r_multiple = None
    if risk_amount:
        try:
            r_multiple = net / float(risk_amount)
        except ZeroDivisionError:
            r_multiple = None

    conn.execute("""
        INSERT OR REPLACE INTO execution_close
            (execution_id, closed_at, close_price, gross_pnl, commission, swap,
             net_pnl, r_multiple, close_reason, close_source)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (execution_id, closed_at, close_price, gross_pnl, commission, swap,
          net, r_multiple, close_reason, close_source))
    conn.execute("UPDATE execution SET status='closed', missing_since=NULL "
                 "WHERE execution_id=?", (execution_id,))


def record_close(conn: sqlite3.Connection, slave_id: str, deal,
                 account_id: int | None = None) -> str:
    """An exact close, reported by the terminal from its own deal history.

    Returns a short outcome word for the response, so a slave replaying its
    history can tell "recorded" from "I already had that one".
    """
    row = conn.execute(
        "SELECT execution_id, status, risk_amount FROM execution "
        "WHERE slave_id=? AND slave_ticket=?", (slave_id, int(deal.slave_ticket))).fetchone()

    if row is None:
        # A close for a position we never saw open -- the EA opened it while the
        # backend was down. Record the execution from the close payload so the
        # trade exists in the history at all; open_price is what the EA reports.
        conn.execute("""
            INSERT INTO execution
                (slave_id, account_id, master_ticket, slave_ticket, symbol, order_type,
                 volume, open_price, sl, tp, risk_amount, opened_at, last_seen_at,
                 last_profit, status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open')
        """, (slave_id, account_id, int(deal.master_ticket), int(deal.slave_ticket), deal.symbol,
              int(deal.order_type), float(deal.volume), float(deal.open_price),
              None, None, deal.risk_amount,
              deal.opened_at or deal.closed_at, deal.closed_at, float(deal.gross_pnl)))
        execution_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        outcome = "backfilled"
        risk_amount = deal.risk_amount
    else:
        execution_id = row["execution_id"]
        # An exact report always supersedes an inference, so a duplicate report
        # is not an error -- it is how a reconnecting EA repairs the record.
        outcome = "updated" if row["status"] == "closed" else "recorded"
        risk_amount = deal.risk_amount if deal.risk_amount else row["risk_amount"]
        if deal.risk_amount:
            conn.execute("UPDATE execution SET risk_amount=? WHERE execution_id=?",
                         (float(deal.risk_amount), execution_id))

    _write_close(conn, execution_id,
                 closed_at=deal.closed_at or now(),
                 close_price=deal.close_price,
                 gross_pnl=float(deal.gross_pnl),
                 commission=float(deal.commission),
                 swap=float(deal.swap),
                 risk_amount=risk_amount,
                 close_reason=deal.close_reason,
                 close_source="reported")
    return outcome


# ---------------------------------------------------------------------------
# Recovery
# ---------------------------------------------------------------------------

def open_map(conn: sqlite3.Connection, slave_id: str) -> list[dict]:
    """The `master_ticket -> slave_ticket` mapping for a slave's open positions.

    Reads the record, not the cache. This is the B4 fix: the old endpoint read
    `slave_trades`, which `/slaves/sync` had just deleted and rewritten from
    whatever the terminal happened to report.

    The response shape is unchanged, so no EA needs updating for this.
    """
    rows = conn.execute(
        "SELECT master_ticket, slave_ticket FROM execution "
        "WHERE slave_id=? AND status='open' ORDER BY execution_id", (slave_id,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Telemetry and the command log
# ---------------------------------------------------------------------------

def snapshot(conn: sqlite3.Connection, node_id: str, role: str, account,
             open_positions: int, floating_pnl: float, stamp: str,
             account_id: int | None = None) -> None:
    """Append one telemetry row.

    Append-only, where `master_accounts` / `slave_accounts` are INSERT OR REPLACE.
    Those still hold "latest", which is what the dashboard wants; this holds the
    series, so a drawdown breach that lasted ninety seconds and recovered leaves
    a trace instead of being overwritten.
    """
    conn.execute("""
        INSERT INTO account_snapshot
            (node_id, account_id, role, ts, balance, equity, margin_level,
             floating_pnl, open_positions)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (node_id, account_id, role, stamp, float(account.balance),
          float(account.equity), float(account.margin_level),
          float(floating_pnl), int(open_positions)))


def log_signal_event(conn: sqlite3.Connection, master_ticket: int, kind: str,
                     issued_by: str, symbol=None, order_type=None,
                     price=None, sl=None, tp=None, volume=None) -> None:
    """Append one command against a master ticket.

    The signal tables are updated in place, so they hold only the latest state.
    This holds the sequence -- which is what a disputed fill needs, and what
    Phase 3's routing decisions will hang off.
    """
    conn.execute("""
        INSERT INTO signal_event
            (master_ticket, kind, symbol, order_type, price, sl, tp, volume, at_ts, issued_by)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (int(master_ticket), kind, symbol, order_type, price, sl, tp, volume,
          now(), issued_by))


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

def maybe_prune(conn: sqlite3.Connection) -> int:
    """Delete old raw snapshots, at most once an hour, in one bounded batch.

    Runs opportunistically off a telemetry request rather than from a timer, so
    the deployment stays a single service. The batch cap is what keeps that
    honest: a request never blocks on an unbounded DELETE, and whatever is left
    over is taken next hour.

    Only `account_snapshot` is pruned. Executions and closes are the record and
    are never deleted here.
    """
    last = conn.execute("SELECT value FROM meta WHERE key='last_prune_at'").fetchone()
    last_at = _parse(last["value"]) if last else None
    if last_at and (_utcnow() - last_at).total_seconds() < PRUNE_INTERVAL_SECONDS:
        return 0

    cutoff = (_utcnow() - timedelta(days=SNAPSHOT_RETENTION_DAYS)).isoformat()
    deleted = conn.execute(
        "DELETE FROM account_snapshot WHERE snapshot_id IN ("
        "  SELECT snapshot_id FROM account_snapshot WHERE ts < ? LIMIT ?)",
        (cutoff, PRUNE_BATCH)).rowcount
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_prune_at', ?)",
                 (now(),))
    conn.commit()
    if deleted:
        print(f"[exec] pruned {deleted} snapshot row(s) older than "
              f"{SNAPSHOT_RETENTION_DAYS}d", flush=True)
    return deleted
