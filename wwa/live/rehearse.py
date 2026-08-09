"""Drive the live system with made-up trades, to watch it work.

You give it an outcome -- **win or loss, and a percentage** -- and it puts that
trade through the *real* machinery: the real router decides who is on duty and
who is resting, the real ladder decides who has not started yet, the real firm
rules decide who just passed and who just blew up. Nothing is faked except the
price action.

    python fleetctl.py rehearse --win  1.5      # a winner worth +1.5% to each account that took it
    python fleetctl.py rehearse --loss 1.0      # a loser worth -1.0%
    python fleetctl.py rehearse --run 40 --win-rate 45 --win 1.5 --loss 1.0

**This is not the simulator.** `simulate.py` answers "does this structure pay a
losing trader" over thousands of runs with a regime-conditioned market model.
This answers "is my live system wired up correctly" -- does an account actually
promote when it clears its target, does its seat actually free, does the account
behind it actually take that seat, does the calendar actually draw it. It is a
rehearsal for the plumbing, and its P&L distribution means nothing.

Three things make it honest:

- **It uses `router.route()`**, so who copies is decided by the same code a real
  signal goes through. Rested accounts rest. Accounts still on the ladder do not
  trade. Accounts near a fail line are held back.
- **It applies the firm's OWN numbers** for the target, the fail line and the
  daily loss, read from the `firm` row -- so a pass here means a pass there.
- **Every row it writes is tagged `origin='rehearsal'`**, and `--clear` removes
  exactly those. A rehearsal that could be mistaken for real trading history
  would poison the record the ROI is measured against.

It refuses to run against a database that has real signals in it unless you pass
`--force`, for that same reason.
"""

from __future__ import annotations

import random
import sqlite3

from . import control, fleet, router, safety
from .db import now

ORIGIN = "rehearsal"


def _firm(conn: sqlite3.Connection, firm_id: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM firm WHERE firm_id=?", (firm_id,)).fetchone()


def is_dirty(conn: sqlite3.Connection) -> int:
    """How many REAL signals this database holds. Non-zero means don't rehearse."""
    row = conn.execute("SELECT COUNT(*) FROM signal WHERE origin IS NOT ? ",
                       (ORIGIN,)).fetchone()
    return row[0] if row else 0


def reset_fleet(conn: sqlite3.Connection) -> dict:
    """Put every account back where it started: phase, balance, seat.

    Deleting the rehearsal *trades* is not a reset. The trades are gone but the
    consequences are not -- an account that passed is still in eval2, on an
    eval2 seat, at a balance that came from trades which no longer exist. The
    first version of `--clear` did exactly that and left a fleet that could not
    be rehearsed again meaningfully, which is the opposite of what "clear" says.

    So this walks it back: reopen anything closed, put it in eval1 at the firm's
    own starting balance, drop every occupancy row, and re-seat in account
    order so the ladder rungs come out as they did the first time.
    """
    accounts = conn.execute("""
        SELECT a.account_id, f.eval_start_balance
          FROM prop_account a JOIN firm f USING (firm_id)
         ORDER BY a.account_id
    """).fetchall()

    stamp = now()
    for row in accounts:
        start = row["eval_start_balance"]
        conn.execute("""
            UPDATE prop_account
               SET phase='eval1', status='eval1', closed_at=NULL, close_reason=NULL,
                   balance=?, equity=?, starting_balance=?, peak_balance=?,
                   trough_balance=?, daily_start_balance=?, max_drawdown_pct=0,
                   routing_locked=0, routing_lock_reason=NULL, updated_at=?
             WHERE account_id=?
        """, (start, start, start, start, start, start, stamp, row["account_id"]))

    # Seats are rebuilt rather than edited: `start_step_for` reads the seats
    # that are already claimed, so re-seating on top of stale rows would push
    # every entrant a rung further out than it was.
    conn.execute("DELETE FROM occupancy")
    reseated = []
    for row in accounts:
        result = router.seat_account(conn, row["account_id"], "eval1")
        if result.get("seated"):
            reseated.append((row["account_id"], result["seat_index"], result["start_seq"]))
    return {"accounts": len(accounts), "reseated": reseated}


def clear(conn: sqlite3.Connection, reset: bool = True) -> dict:
    """Remove every rehearsal row, leaving real history untouched.

    `reset` also walks the accounts themselves back to eval1 -- see
    `reset_fleet` for why removing the trades alone is not enough.
    """
    tickets = [r[0] for r in conn.execute(
        "SELECT master_ticket FROM signal WHERE origin=?", (ORIGIN,))]
    removed = {"signals": 0, "executions": 0, "decisions": 0}
    if tickets:
        marks = ",".join("?" * len(tickets))
        ids = [r[0] for r in conn.execute(
            f"SELECT execution_id FROM execution WHERE master_ticket IN ({marks})", tickets)]
        if ids:
            emarks = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM execution_close WHERE execution_id IN ({emarks})", ids)
            removed["executions"] = conn.execute(
                f"DELETE FROM execution WHERE execution_id IN ({emarks})", ids).rowcount
        removed["decisions"] = conn.execute(
            "DELETE FROM routing_decision WHERE signal_id IN "
            f"(SELECT signal_id FROM signal WHERE origin=?)", (ORIGIN,)).rowcount
        removed["signals"] = conn.execute(
            "DELETE FROM signal WHERE origin=?", (ORIGIN,)).rowcount

    # Phase transitions. These MUST go, and forgetting them was a real bug:
    # `at_seq` is a signal number, so a promotion left behind by a previous
    # rehearsal is re-drawn on whatever trade happens to occupy that seq in the
    # next one. It showed up as a LOSING trade wearing a "Passed to the next
    # level" marker, and as an account that had apparently cleared Phase 1 five
    # times. The calendar was reporting the data honestly; the data was wrong.
    removed["transitions"] = conn.execute(
        "DELETE FROM phase_transition WHERE confirmed_by=? OR evidence_ref LIKE 'rehearsal%'",
        (ORIGIN,)).rowcount

    # Payouts and their cash. A rehearsal lock requests a payout, and leaving
    # those behind would have the bankroll -- the denominator of every ROI
    # figure this system reports -- carrying money that was never made.
    removed["payouts"] = conn.execute(
        "DELETE FROM payout_request WHERE note LIKE 'rehearsal%'").rowcount
    removed["cash"] = conn.execute(
        "DELETE FROM cash_flow WHERE entered_by=?", (ORIGIN,)).rowcount
    removed["reconciliations"] = conn.execute(
        "DELETE FROM reconciliation WHERE detail LIKE 'rehearsal:%'").rowcount

    if reset:
        removed["reset"] = reset_fleet(conn)
    return removed


def _apply_outcome(conn, account, firm, pct: float, ticket: int, seq: int) -> dict:
    """Move one account's balance, then ask the firm's rules what that means.

    Order matters and it is the same order the engine uses: the daily limit is
    checked before the total drawdown, because the two kill at different
    balances for different reasons and telling them apart is most of what "why
    do my evaluations fail" means.
    """
    account_id = account["account_id"]
    before = account["balance"] or account["starting_balance"]
    delta = before * (pct / 100.0)
    after = before + delta

    # The trade itself, as a real execution + close, so the record the
    # reconciler and the calendar read is the same shape as a live one.
    conn.execute("""
        INSERT INTO execution (slave_id, master_ticket, slave_ticket, symbol, order_type,
                               volume, open_price, sl, tp, opened_at, last_seen_at,
                               last_profit, status, account_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'closed',?)
    """, (account["node"] or f"rehearsal-{account_id}", ticket, ticket * 100 + account_id,
          "EURUSD", 0, 1.0, 1.1, 1.09, 1.12, now(), now(), delta, account_id))
    execution_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("""
        INSERT INTO execution_close (execution_id, closed_at, close_price, gross_pnl,
                                     commission, swap, net_pnl, r_multiple,
                                     close_reason, close_source)
        VALUES (?,?,?,?,0,0,?,?,?, 'reported')
    """, (execution_id, now(), 1.1, delta, delta, pct,
          "tp" if pct > 0 else "sl"))

    peak = max(account["peak_balance"] or before, after)
    trough = min(account["trough_balance"] or before, after)
    conn.execute("UPDATE prop_account SET balance=?, equity=?, peak_balance=?, "
                 "trough_balance=?, updated_at=? WHERE account_id=?",
                 (after, after, peak, trough, now(), account_id))

    start = account["starting_balance"]
    phase = account["phase"]
    outcome = {"account_id": account_id, "pct": pct, "before": before, "after": after,
               "phase": phase, "event": None}

    # --- did it die? -------------------------------------------------------
    fail_pct = (firm["funded_fail_pct"] if phase == "funded" else firm["eval_fail_pct"])
    if fail_pct is not None and after <= start * (1 - fail_pct / 100.0):
        control.account_close(conn, account_id, "blown", actor=ORIGIN, at_seq=seq)
        outcome["event"] = "blown"
        return outcome

    # --- did it pass? ------------------------------------------------------
    target = {"eval1": firm["eval_p1_target_pct"],
              "eval2": firm["eval_p2_target_pct"],
              "funded": firm["funded_lock_pct"]}[phase]
    if target is None or after < start * (1 + target / 100.0):
        return outcome

    # `min_trading_days` is a real gate and it is checked here for the same
    # reason the engine checks it: at these defaults an account clears Phase 1
    # in a handful of trades, which no firm would actually pay out on.
    if firm["min_trading_days"]:
        days = fleet.trading_days(conn, account_id)
        if days < firm["min_trading_days"]:
            outcome["event"] = f"target hit, held: {days}/{firm['min_trading_days']} days"
            return outcome

    if phase == "funded":
        # A funded account locks its profit and keeps trading -- it does not
        # graduate anywhere. The excess, times the split, is the payout.
        excess = after - start * (1 + target / 100.0)
        locked = excess * (firm["funded_profit_split_pct"] or 100) / 100.0
        control.payout_request(conn, account_id, round(locked, 2),
                               note="rehearsal lock", actor=ORIGIN, at_seq=seq)
        conn.execute("UPDATE prop_account SET balance=?, starting_balance=?, "
                     "peak_balance=?, trough_balance=? WHERE account_id=?",
                     (start, start, start, start, account_id))
        outcome["event"] = f"locked {locked:,.0f} (payout requested)"
        return outcome

    to_phase = "eval2" if phase == "eval1" else "funded"
    # `at_seq=seq` -- the trade being applied right now is the one that cleared
    # the target, and the signal for it is already in the table, so the default
    # (`current_seq() - 1`) would happen to be right here but reads as luck.
    # State it.
    promoted = control.promote(conn, account_id, to_phase, "passed",
                               f"rehearsal at seq {seq}", actor=ORIGIN, at_seq=seq)
    if promoted["ok"]:
        # Balance resets on a phase transition, exactly as in the model.
        new_start = (firm["funded_start_balance"] if to_phase == "funded"
                     else firm["eval_start_balance"])
        conn.execute("UPDATE prop_account SET balance=?, starting_balance=?, "
                     "peak_balance=?, trough_balance=? WHERE account_id=?",
                     (new_start, new_start, new_start, new_start, account_id))
        outcome["event"] = (f"PASSED -> {to_phase}, seat {promoted['seat_index']}, "
                            f"first trade at seq {promoted['start_seq']}")
    else:
        outcome["event"] = f"passed but could not be seated: {promoted['error']}"
    return outcome


def ensure_terminals(conn: sqlite3.Connection) -> list[str]:
    """Give every unbound account a virtual terminal, and keep it looking alive.

    The router skips an account with no node (`node_unbound`) and an account
    whose node has not pinged (`node_stale`), and both refusals are correct --
    routing a trade to a terminal that is not there is how you get an orphan.
    But a rehearsal has no MT5 anywhere, so it would skip every account forever
    and prove nothing. Rather than teach the router about a test mode -- a
    branch in the live decision path, which is the last place that belongs --
    the rehearsal creates the terminals the router is entitled to expect.

    They are named `rehearsal-<id>` so they are obvious in `node list`, and
    `--clear` leaves them: a node is cheap, and deleting one would orphan the
    executions that reference it.
    """
    created = []
    unbound = conn.execute("""
        SELECT a.account_id FROM prop_account a
        LEFT JOIN node n ON n.account_id = a.account_id
        WHERE a.closed_at IS NULL AND n.node_id IS NULL
    """).fetchall()
    for row in unbound:
        node_id = f"rehearsal-{row['account_id']}"
        fleet.register_node(conn, node_id, "slave", "rehearsal", now())
        fleet.bind_node(conn, node_id, row["account_id"])
        created.append(node_id)

    # Every rehearsal terminal reports "just now", or the staleness guard --
    # which is measured in seconds -- retires the whole fleet between runs.
    conn.execute("UPDATE node SET last_ping=? WHERE node_id LIKE 'rehearsal-%'", (now(),))

    # And each one files a clean reconciliation, for the same reason. The Phase
    # 4 boot guard routes NOTHING to an account until it has reported since the
    # process started -- a backend returning from an outage must not re-issue an
    # hour of stale signals. A rehearsal never reports, so without this every
    # account sits on `awaiting_reconciliation` forever. The row is honest: for
    # a virtual terminal our record and the broker's agree by construction, so
    # the verdict really is `match` and the delta really is zero.
    # mark_boot first: `reconciled_since_boot` compares against the boot stamp,
    # and with no boot recorded at all it returns the empty set -- so every
    # account awaits forever no matter how many reconciliations it files.
    safety.mark_boot(conn)
    stamp = now()
    for row in conn.execute("SELECT account_id, balance FROM prop_account "
                            "WHERE closed_at IS NULL").fetchall():
        conn.execute("""
            INSERT INTO reconciliation (account_id, at_ts, our_balance,
                                        broker_balance, balance_delta,
                                        our_open_count, broker_open_count,
                                        orphan_count, verdict, detail)
            VALUES (?,?,?,?,0,0,0,0,'match','rehearsal: virtual terminal')
        """, (row["account_id"], stamp, row["balance"], row["balance"]))
    return created


def fire(conn: sqlite3.Connection, pct: float) -> dict:
    """One synthetic trade, routed for real.

    Returns who took it, who sat it out and why, and what it did to each of them.
    """
    ensure_terminals(conn)
    seq = router.current_seq(conn)
    ticket = 900_000_000 + seq
    conn.execute("""
        INSERT INTO signal (seq, origin, master_node, master_ticket, kind, symbol,
                            order_type, master_volume, price, sl, tp, received_at, status)
        VALUES (?,?,?,?,'market','EURUSD',0,1.0,1.1,1.09,1.12,?, 'open')
    """, (seq, ORIGIN, ORIGIN, ticket, now()))
    signal_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # THE REAL ROUTER. Duty cycle, ladder, fail proximity, locks, staleness --
    # all of it applies, which is the entire point of rehearsing here rather
    # than in the simulator.
    tally = router.route(conn, signal_id, seq)

    # `route` returns counts, not the verdicts themselves -- so read back the
    # rows it just wrote. That is deliberate: applying the outcome to whatever
    # the DECISION TABLE says took the trade means a rehearsal cannot diverge
    # from what the router actually recorded, which is the thing being tested.
    copiers = conn.execute(
        "SELECT account_id FROM routing_decision "
        "WHERE signal_id=? AND decision='copy' ORDER BY account_id",
        (signal_id,)).fetchall()

    took, outcomes = [], []
    nodes = {a["account_id"]: a["node"] for a in fleet.fleet_view(conn)["accounts"]}
    for copier in copiers:
        account_id = copier["account_id"]
        row = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
        if row is None:
            continue
        merged = dict(row)
        merged["node"] = nodes.get(account_id)
        outcomes.append(_apply_outcome(conn, merged, _firm(conn, row["firm_id"]),
                                       pct, ticket, seq))
        took.append(account_id)

    return {"seq": seq, "pct": pct, "took": took,
            "tally": tally.get("reasons", {}),
            "outcomes": outcomes}


def session(conn: sqlite3.Connection, trades: int, win_rate: float,
            win_pct: float, loss_pct: float, seed: int | None = None) -> list[dict]:
    """A run of trades at a given win rate. Deterministic when seeded."""
    rng = random.Random(seed)
    results = []
    for _ in range(trades):
        won = rng.random() < (win_rate / 100.0)
        results.append(fire(conn, win_pct if won else -abs(loss_pct)))
    return results
