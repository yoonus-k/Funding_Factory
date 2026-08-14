"""Firms, accounts and nodes: who is who.

Phase 2 of docs/production_plan.md. Until now the system knew `Slv_3` and
nothing else -- not which firm it belonged to, not which login, not which rules
applied, not what the evaluation cost. **You cannot route to accounts you cannot
name**, so this is what Phase 3's fleet manager is built on.

Three things live here:

  * **Resolution.** `account_for_node` turns the `slave_id` on every telemetry
    post into an `account_id`, which is then stamped onto executions and
    snapshots. Nodes self-register the first time they sync, so the operator
    binds an already-listed node rather than typing its name in.
  * **Derivation.** `headroom` answers, from the firm's own numbers, how far an
    account is from its target, its fail line and its daily loss limit. Pure
    read: Phase 4 is where anything acts on it.
  * **The bankroll.** `cash_flow` is the only place fees and payouts are
    recorded, because MT5 does not know about either.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from . import safety
from .db import now

# Shared with `wwa/config/firms/*.yaml` -- these are the columns `firm import`
# copies straight across, so the live rules and the simulator's cannot drift.
YAML_FIRM_FIELDS = (
    "eval_fee", "eval_start_balance", "eval_p1_target_pct", "eval_p2_target_pct",
    "eval_fail_pct", "funded_start_balance", "funded_lock_pct", "funded_fail_pct",
    "funded_profit_split_pct",
)

# Everything else on the firm row is live-only. It cannot go in the YAML:
# `presets._build` raises on any key `FirmRules` has no field for, so adding
# `daily_loss_pct` there would break every simulator run. Phase 6 moves them.
LIVE_ONLY_FIRM_FIELDS = (
    "daily_loss_pct", "drawdown_is_trailing", "min_trading_days",
    "consistency_max_day_pct", "news_blackout_minutes", "weekend_holding_allowed",
    "payout_cycle_days", "eval_fee_refundable", "copy_trading_allowed",
    "max_funded_accounts", "terms_url", "terms_reviewed_at", "notes",
)

# No ping for this long and the node is not somewhere to send a trade.
STALE_AFTER_SECONDS = 30


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

def register_node(conn: sqlite3.Connection, node_id: str, role: str,
                  broker: str | None, stamp: str) -> int | None:
    """Record that this node exists and is alive; return the account it is bound to.

    Self-registration on purpose. The alternative -- refusing telemetry from an
    unknown node -- would mean a terminal that is genuinely trading goes
    unrecorded because of a bookkeeping gap, which is exactly the failure Phase 1
    exists to prevent. An unbound node is listed, visibly unbound, and its
    executions carry a null `account_id` until someone binds it.
    """
    conn.execute("""
        INSERT INTO node (node_id, role, broker, first_seen, last_ping)
        VALUES (?,?,?,?,?)
        ON CONFLICT(node_id) DO UPDATE SET last_ping=excluded.last_ping,
                                           broker=COALESCE(excluded.broker, node.broker)
    """, (node_id, role, broker, stamp, stamp))
    row = conn.execute("SELECT account_id FROM node WHERE node_id=?", (node_id,)).fetchone()
    return row["account_id"] if row else None


def bind_node(conn: sqlite3.Connection, node_id: str, account_id: int) -> dict:
    """Point a SLAVE node at an account, and backfill its history.

    Backfilling matters: a node that has been trading unbound already has
    executions and snapshots with a null `account_id`, and leaving them null
    would make the account's own record start on the day someone got round to
    the paperwork.

    **A master cannot be bound, and the refusal is the point.** The master is
    where the trader places trades — a demo, most likely, and off this VPS. It
    holds no seat, takes no ladder rung, has no phase to pass and no drawdown
    limit to breach; its lot sizes are not copied and its balance is not part of
    the bankroll. Binding it to a prop account would put a signal source into
    the fleet, and everything downstream believes what `node.account_id` says:
    `/master/sync` would write a demo balance over the evaluation's cached
    state, `fleet_view` would compute headroom against it, and the account would
    appear to be trading on a terminal that never receives an instruction.
    """
    role = conn.execute("SELECT role FROM node WHERE node_id=?", (node_id,)).fetchone()
    if role and role["role"] == "master":
        raise ValueError(
            f"{node_id} is the master -- the signal source, not a prop account. "
            "It is where trades are placed, not where they are copied, so it "
            "holds no seat and no phase. Bind the slaves instead.")

    conn.execute("UPDATE node SET account_id=? WHERE node_id=?", (account_id, node_id))
    executions = conn.execute(
        "UPDATE execution SET account_id=? WHERE slave_id=? AND account_id IS NULL",
        (account_id, node_id)).rowcount
    snapshots = conn.execute(
        "UPDATE account_snapshot SET account_id=? WHERE node_id=? AND account_id IS NULL",
        (account_id, node_id)).rowcount

    # Seed the account's cached state from the node's most recent telemetry, so
    # `account list` and `/fleet` are right immediately instead of showing blank
    # balances and a null daily limit until the next sync arrives.
    latest = conn.execute(
        "SELECT balance, equity, ts FROM account_snapshot WHERE node_id=? "
        "ORDER BY ts DESC LIMIT 1", (node_id,)).fetchone()
    if latest:
        touch_account(conn, account_id, latest["balance"], latest["equity"], latest["ts"])

    conn.commit()
    return {"executions_backfilled": executions, "snapshots_backfilled": snapshots,
            "seeded_from_telemetry": bool(latest)}


def node_status(last_ping: str | None) -> str:
    if not last_ping:
        return "never seen"
    try:
        age = (datetime.now(timezone.utc).replace(tzinfo=None)
               - datetime.fromisoformat(last_ping)).total_seconds()
    except ValueError:
        return "unknown"
    return "online" if age <= STALE_AFTER_SECONDS else "stale"


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

def touch_account(conn: sqlite3.Connection, account_id: int, balance: float,
                  equity: float, stamp: str) -> None:
    """Fold a telemetry tick into the account's cached state.

    Also rolls `daily_start_balance` when the UTC date changes, which is what
    the firm's daily loss limit is measured against. The firm's real rollover is
    its own server hour, not midnight UTC -- Phase 4 reads it off the firm row;
    this is close enough to make the number visible in the meantime and is
    labelled as such in `headroom`.
    """
    row = conn.execute(
        "SELECT starting_balance, peak_balance, trough_balance, daily_start_balance, "
        "day_rollover_date, max_drawdown_pct FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()
    if row is None:
        return

    today = stamp[:10]
    daily_start = row["daily_start_balance"]
    if row["day_rollover_date"] != today or daily_start is None:
        daily_start = balance

    peak = max(row["peak_balance"] or balance, balance)
    trough = min(row["trough_balance"] or balance, balance)
    drawdown = (peak - balance) / peak if peak else 0.0

    conn.execute("""
        UPDATE prop_account
           SET balance=?, broker_balance=?, equity=?, peak_balance=?, trough_balance=?,
               daily_start_balance=?, day_rollover_date=?,
               max_drawdown_pct=MAX(max_drawdown_pct, ?), updated_at=?
         WHERE account_id=?
    """, (balance, balance, equity, peak, trough, daily_start, today,
          max(0.0, drawdown), stamp, account_id))


def headroom(account: sqlite3.Row, firm: sqlite3.Row) -> dict:
    """How far this account is from each line that matters, from the firm's numbers.

    Every figure is a *distance in account currency*, positive meaning room left.
    `None` means the firm has not declared that rule, which is different from
    "no room" and must not be rendered as zero.
    """
    balance = account["balance"]
    if balance is None:
        return {"target": None, "fail": None, "daily": None, "daily_basis": None}

    phase = account["phase"]
    base = account["starting_balance"]
    if phase == "eval1":
        target_pct, fail_pct = firm["eval_p1_target_pct"], firm["eval_fail_pct"]
    elif phase == "eval2":
        target_pct, fail_pct = firm["eval_p2_target_pct"], firm["eval_fail_pct"]
    else:
        target_pct, fail_pct = firm["funded_lock_pct"], firm["funded_fail_pct"]

    # Trailing drawdown measures from the peak, static from the starting balance.
    # Getting this backwards understates the distance to a breach on a winning
    # account, which is the one place you least want to be wrong.
    fail_from = (account["peak_balance"] or base) if firm["drawdown_is_trailing"] else base

    daily = None
    if firm["daily_loss_pct"] is not None and account["daily_start_balance"]:
        daily_floor = account["daily_start_balance"] * (1 - firm["daily_loss_pct"] / 100.0)
        daily = balance - daily_floor

    return {
        "target": base * (1 + target_pct / 100.0) - balance,
        "fail": balance - fail_from * (1 - fail_pct / 100.0),
        "daily": daily,
        # Named so a reader knows the daily figure rolls at midnight UTC and not
        # at the firm's own hour. An unlabelled approximation is a lie.
        "daily_basis": "utc_midnight" if daily is not None else None,
    }


def trading_days(conn: sqlite3.Connection, account_id: int) -> int:
    """Distinct dates this account closed a trade on -- the min_trading_days input.

    Derived, not counted into a column. A stored counter is one more thing that
    can drift from the trade log it is supposed to summarise.
    """
    row = conn.execute("""
        SELECT COUNT(DISTINCT substr(c.closed_at, 1, 10))
          FROM execution e JOIN execution_close c USING (execution_id)
         WHERE e.account_id = ?
    """, (account_id,)).fetchone()
    return row[0] if row else 0


# ---------------------------------------------------------------------------
# The bankroll
# ---------------------------------------------------------------------------

def bankroll(conn: sqlite3.Connection) -> dict:
    """Fees out, payouts in, capital in, and what is left to spend.

    **`net` and `available` are two different questions and this used to answer
    only half of one of them.** `net` is the STRATEGY's result -- payouts received
    less fees paid -- and says nothing about whether you can afford the next
    evaluation. `available` is the BUDGET: the capital you put in, less what you
    took back out, plus what the strategy returned. An operator deciding whether
    to buy another $100K account is asking the second question, and before v12
    there was no deposit to ask it against.

    Deliberately not `net_equity`: the simulator's headline number double-counts
    each payout (it lands in the bankroll AND in the locked total) and is not a
    cash figure. Both of these are.

    Balances on the prop accounts themselves are NOT in here. That money is the
    firm's until a payout clears -- counting it would report a fortune on five
    evaluations that could all fail tomorrow.
    """
    rows = conn.execute(
        "SELECT kind, SUM(amount) AS total, COUNT(*) AS n FROM cash_flow GROUP BY kind"
    ).fetchall()
    by_kind = {r["kind"]: {"total": round(r["total"], 2), "count": r["n"]} for r in rows}

    def total_of(*kinds: str) -> float:
        return sum(v["total"] for k, v in by_kind.items() if k in kinds)

    deposited = total_of("deposit")
    withdrawn = -total_of("withdrawal")
    # A chargeback is money taken back off you, so it spends like a fee.
    fees = -total_of("eval_fee", "chargeback")
    payouts = total_of("payout", "fee_refund")
    adjustments = total_of("adjustment")
    available = deposited - withdrawn + payouts - fees + adjustments
    return {
        "net": round(payouts - fees, 2),
        "available": round(available, 2),
        "deposited": round(deposited, 2),
        "withdrawn": round(withdrawn, 2),
        "fees_paid": round(fees, 2),
        "received": round(payouts, 2),
        "adjustments": round(adjustments, 2),
        "fee_count": by_kind.get("eval_fee", {}).get("count", 0),
        "roi_pct": round((payouts - fees) / fees * 100.0, 2) if fees else None,
        "by_kind": by_kind,
    }


def cash_ledger(conn: sqlite3.Connection, limit: int = 200) -> list[dict]:
    """Every movement, newest first, with a running balance read BACKWARDS.

    The running figure is what makes a ledger a ledger rather than a list: it is
    the answer to "what did I have after this happened", which is the only way to
    see the budget dip and recover. It is computed here rather than in the page
    because it has to survive the `limit` -- the oldest row shown must still carry
    the true balance at that moment, not a total of the rows that fit on screen.
    """
    rows = conn.execute("""
        SELECT c.flow_id, c.account_id, c.firm_id, c.kind, c.amount, c.currency,
               c.at_ts, c.reference, c.entered_by, c.note, a.label AS account_label
          FROM cash_flow c
          LEFT JOIN prop_account a USING (account_id)
         ORDER BY c.at_ts DESC, c.flow_id DESC
         LIMIT ?
    """, (limit,)).fetchall()
    running = bankroll(conn)["available"]
    out = []
    for row in rows:
        entry = dict(row)
        entry["running"] = round(running, 2)
        running -= row["amount"]
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# The read model
# ---------------------------------------------------------------------------

def fleet_view(conn: sqlite3.Connection, include_closed: bool = False) -> dict:
    """Every account with its firm, its node, its headroom and its live P&L."""
    where = "" if include_closed else "WHERE a.closed_at IS NULL"
    rows = conn.execute(f"""
        SELECT a.*, f.label AS firm_label, f.daily_loss_pct, f.drawdown_is_trailing,
               f.eval_p1_target_pct, f.eval_p2_target_pct, f.eval_fail_pct,
               f.funded_lock_pct, f.funded_fail_pct, f.min_trading_days, f.eval_fee,
               n.node_id, n.role AS node_role, n.last_ping,
               o.seat_index, o.phase AS seat_phase, o.start_seq
          FROM prop_account a
          JOIN firm f USING (firm_id)
          -- `role<>'master'` belt-and-braces: binding one is refused and v10
          -- unbinds any that survived, but an account whose terminal is the
          -- signal source is a wrong answer worth making unreachable.
          LEFT JOIN node n ON n.account_id = a.account_id AND n.role <> 'master'
          -- The seat it holds RIGHT NOW. `to_seq IS NULL` is what "still
          -- sitting there" means; an account that has left keeps its history
          -- rows, so without that clause a promoted account reports two seats.
          LEFT JOIN occupancy o ON o.account_id = a.account_id AND o.to_seq IS NULL
          {where}
         ORDER BY a.firm_id, a.account_id
    """).fetchall()

    accounts = []
    for row in rows:
        room = headroom(row, row)
        days = trading_days(conn, row["account_id"])
        realised = conn.execute("""
            SELECT COUNT(*) AS trades, SUM(c.net_pnl) AS pnl
              FROM execution e JOIN execution_close c USING (execution_id)
             WHERE e.account_id = ?
        """, (row["account_id"],)).fetchone()
        accounts.append({
            "account_id": row["account_id"],
            "label": row["label"],
            "firm_id": row["firm_id"],
            "firm_label": row["firm_label"],
            "broker_login": row["broker_login"],
            "broker_server": row["broker_server"],
            "external_ref": row["external_ref"],
            "phase": row["phase"],
            "status": row["status"],
            "balance": row["balance"],
            "equity": row["equity"],
            "starting_balance": row["starting_balance"],
            "max_drawdown_pct": row["max_drawdown_pct"],
            # What one trade here may lose. The slave sizes from it, so it is
            # fleet-table information and not a settings-page detail.
            "risk_pct": row["risk_pct"],
            "headroom": room,
            "trading_days": days,
            "min_trading_days": row["min_trading_days"],
            "closed_trades": realised["trades"] or 0,
            "realised_pnl": round(realised["pnl"], 2) if realised["pnl"] is not None else 0.0,
            "node": row["node_id"],
            "node_status": node_status(row["last_ping"]),
            # The seat it holds now, and the signal its ladder rung comes up on.
            # `seat` is None for an account that has been bought but not seated
            # -- a real and common state, and not the same as seat 0.
            "seat": row["seat_index"],
            "seat_phase": row["seat_phase"],
            "start_seq": row["start_seq"],
            # Phase 4. A locked account keeps its seat and its history; it just
            # stops being offered trades. Not the same as closed.
            "routing_locked": bool(row["routing_locked"]),
            "routing_lock_reason": row["routing_lock_reason"],
            # A lock that is GOOD NEWS, and the page must not draw it in the
            # same red as a fail-line breach. Derived here rather than by
            # matching the reason string in the browser, so the one place that
            # knows what a target lock looks like is `safety`.
            "awaiting_pass": row["routing_lock_reason"] == safety.TARGET_LOCK_REASON,
        })

    # A master is never bound, so it would sit in `unbound_nodes` forever
    # reading as an unfinished job -- and the obvious way to "finish" it is the
    # one thing `bind_node` refuses. It gets its own key, because "is the signal
    # source alive" is a question the fleet page should answer plainly: nothing
    # is copied while the master is offline, however healthy the slaves look.
    masters = [dict(r) | {"status": node_status(r["last_ping"])}
               for r in conn.execute(
                   "SELECT node_id, role, broker, first_seen, last_ping FROM node "
                   "WHERE role='master' ORDER BY node_id")]

    unbound = [dict(r) | {"status": node_status(r["last_ping"])}
               for r in conn.execute(
                   "SELECT node_id, role, broker, first_seen, last_ping FROM node "
                   "WHERE account_id IS NULL AND role<>'master' ORDER BY node_id")]

    return {
        "accounts": accounts,
        "masters": masters,
        "unbound_nodes": unbound,
        "bankroll": bankroll(conn),
    }
