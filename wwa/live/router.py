"""The fleet manager: which accounts take this trade, and why not the rest.

Phase 3 of docs/production_plan.md, and the phase the whole plan exists for.

Until now every slave polled `GET /trades/active`, got every open master trade,
and took all of them. Lifetime overlap 100% by construction -- which is the
`copy-all` arm in `checks/doctrine.py` §5, the arm that pays the losing
archetypes **nothing** (bleeder: $0 median, 19 of 25 runs paying zero; the
Revolving Door: $3,225 and 11 of 25). Lot and delay variance do not change that:
they perturb how much R each account realises on a shared outcome, which is
`execution_noise_std`, and the model is explicit that it never flips the outcome.

**Decorrelation can only come from accounts not being alive together.** That is
what this file decides.

The rules are NOT implemented here. `seating_bridge` loads them out of
`wwa/engine/seating.py` -- the same bytes the simulator and `checks/grid.py`
run -- because a live router with its own copy of `on_duty` is the duplicate
model this repository already paid for once.

**Routing is unconditional.** A slave receives the signals routed to it and
nothing else. There is no mode to be in and no switch to forget: a fleet running
this code runs the Revolving Door, because the copy-all arm is the one
`checks/doctrine.py` §5 measures as paying a losing trader nothing, and shipping
it behind a default was shipping the arm that does not work.

The one state that is not "routed" is **no policy at all**, and it fails closed
and loudly: `routed_instructions` raises `NoPolicy`, the slave endpoints answer 503,
and nothing trades until `fleetctl.py policy import` has been run. Falling back
to copy-all there would be the same mistake wearing a different hat -- silently
trading a fleet the router has no opinion about.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from . import fleet
from . import safety
from .db import now, read_risk
from .seating_bridge import (Occupancy, Phase, PolicyShim, SeatingChart,
                            on_duty, rotation_offset)

# Why an account did not take a trade. These are the words the calendar will
# render and the operator will read, so they say what happened rather than which
# branch was taken.
SKIP_HALTED = "halted"
SKIP_NOT_SEATED = "not_seated"
SKIP_PENDING_LADDER = "pending_ladder"
SKIP_RESTING = "resting"
SKIP_NODE_STALE = "node_stale"
SKIP_NODE_UNBOUND = "node_unbound"
SKIP_NEAR_FAIL = "near_fail_line"
SKIP_DAILY_LOCK = "daily_loss_lock"
SKIP_ACCOUNT_CLOSED = "account_closed"
# Phase 4.
SKIP_ACCOUNT_LOCKED = "account_locked"
SKIP_AWAITING_RECON = "awaiting_reconciliation"
SKIP_FLEET_RISK_CAP = "fleet_risk_cap"
COPY_ON_DUTY = "on_duty"

# The same verdicts, in words for an operator.
#
# Beside the constants, because this is where the vocabulary is defined -- and
# `Reason.WHY` deliberately does not know these. That map is the MODEL's words,
# and CLAUDE.md is explicit that growing `models/enums.py` to carry live-only
# states would put one vocabulary in two places. So the direction is the other
# way: the live module supplies its own labels to the chart and the page, and
# anything missing from both still falls through to the raw word with its
# underscores opened out, which is how a NEW verdict shows up readably without
# a third list to remember.
#
# They say what an operator should do about it, not which branch was taken:
# "node_stale" is a fact about a row, "terminal not reporting" is a thing to go
# and fix.
REASON_LABEL = {
    SKIP_HALTED: "fleet halted",
    SKIP_NOT_SEATED: "not seated",
    SKIP_PENDING_LADDER: "waiting for its rung",
    SKIP_RESTING: "resting (rotation)",
    SKIP_NODE_STALE: "terminal not reporting",
    SKIP_NODE_UNBOUND: "no terminal bound",
    SKIP_NEAR_FAIL: "too near the fail line",
    SKIP_DAILY_LOCK: "too near the daily loss limit",
    SKIP_ACCOUNT_CLOSED: "account closed",
    SKIP_ACCOUNT_LOCKED: "routing locked by hand",
    SKIP_AWAITING_RECON: "not reconciled since restart",
    SKIP_FLEET_RISK_CAP: "fleet risk cap reached",
    COPY_ON_DUTY: "on duty",
}


def reason_label(reason: str | None) -> str:
    """An operator's words for a verdict, falling through to the raw one."""
    if reason in REASON_LABEL:
        return REASON_LABEL[reason]
    return str(reason or "").replace("_", " ")


class NoPolicy(RuntimeError):
    """No fleet policy has been configured. Routing cannot be guessed."""


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

def current_policy(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM fleet_policy WHERE effective_to IS NULL "
        "ORDER BY policy_id DESC LIMIT 1").fetchone()
    if row is None:
        raise NoPolicy(
            "no fleet policy. `fleetctl.py policy import --file ../wwa/config/defaults.yaml`")
    return row


# ---------------------------------------------------------------------------
# Seating -- computed by SeatingChart, persisted here
# ---------------------------------------------------------------------------

def _chart(conn: sqlite3.Connection, policy: sqlite3.Row) -> SeatingChart:
    """A `SeatingChart` restored from the database.

    The real class, driven by a `PolicyShim` that answers the same three
    questions `SimulationConfig` does. Restoring rather than keeping one in
    memory means the router is stateless between requests and two processes
    cannot disagree about who is sitting where.
    """
    chart = SeatingChart(PolicyShim(policy))
    rows = conn.execute(
        "SELECT account_id, phase, seat_index, from_seq, start_seq, to_seq, exit_reason "
        "FROM occupancy ORDER BY occupancy_id").fetchall()
    chart.restore([
        Occupancy(account_id=r["account_id"], phase=r["phase"], seat=r["seat_index"],
                  from_step=r["from_seq"], start_step=r["start_seq"],
                  to_step=r["to_seq"], exit_reason=r["exit_reason"])
        for r in rows])
    return chart


def current_seq(conn: sqlite3.Connection) -> int:
    """The next signal's sequence number -- the model's `step`."""
    row = conn.execute("SELECT COALESCE(MAX(seq), -1) + 1 FROM signal").fetchone()
    return int(row[0])


class _Seatable:
    """What `SeatingChart.sit` writes back to. The simulator hands it an
    `AccountState`; all it actually touches is these four attributes."""

    __slots__ = ("account_id", "seat", "rotation_offset", "start_step", "next_active_step")

    def __init__(self, account_id: int):
        self.account_id = account_id
        self.seat = -1
        self.rotation_offset = 0
        self.start_step = 0
        self.next_active_step = 0


def seat_account(conn: sqlite3.Connection, account_id: int, phase: str,
                 seq: int | None = None) -> dict:
    """Give an account a seat at a level, on the ladder.

    Every number here comes out of `SeatingChart`: which seat is free (longest
    empty first, never lowest index), what its duty offset is, and which trade it
    may first take. Two accounts seated on the same signal do NOT start on the
    same signal -- `start_step_for` pushes the second one a rung on.
    """
    policy = current_policy(conn)
    seq = current_seq(conn) if seq is None else seq
    chart = _chart(conn, policy)

    slot = chart.free_seat(phase)
    if slot is None:
        return {"seated": False,
                "error": f"{phase} is full ({policy[f'{phase}_seats']} seats)"}

    holder = _Seatable(account_id)
    chart.sit(holder, phase, seq)

    stamp = now()
    conn.execute("""
        INSERT INTO occupancy (account_id, phase, seat_index, from_seq, start_seq, from_ts)
        VALUES (?,?,?,?,?,?)
    """, (account_id, phase, holder.seat, seq, holder.start_step, stamp))
    conn.execute("""
        INSERT INTO seat (phase, seat_index, occupant_id) VALUES (?,?,?)
        ON CONFLICT(phase, seat_index) DO UPDATE SET occupant_id=excluded.occupant_id
    """, (phase, holder.seat, account_id))
    conn.execute("UPDATE prop_account SET phase=?, updated_at=? WHERE account_id=?",
                 (phase, stamp, account_id))
    conn.commit()
    return {"seated": True, "phase": phase, "seat_index": holder.seat,
            "start_seq": holder.start_step, "rotation_offset": holder.rotation_offset,
            "rungs_waited": (holder.start_step - seq)}


def stand_account(conn: sqlite3.Connection, account_id: int, reason: str,
                  seq: int | None = None) -> bool:
    """Free the seat this account holds and close its tenancy.

    `to_seq` is the last signal the account actually HELD the seat, inclusive --
    the same convention as the simulator's `Occupancy.to_step`, and what the
    calendar draws the tenancy bar to. A tenancy may therefore never end before
    it began: an account promoted before the fleet has taken a single trade
    would otherwise get `to_seq = -1` against `from_seq = 0` and draw backwards.
    """
    seq = current_seq(conn) if seq is None else seq
    row = conn.execute(
        "SELECT occupancy_id, phase, seat_index, from_seq FROM occupancy "
        "WHERE account_id=? AND to_seq IS NULL ORDER BY occupancy_id DESC LIMIT 1",
        (account_id,)).fetchone()
    if row is None:
        return False
    seq = max(int(seq), int(row["from_seq"]))
    conn.execute("UPDATE occupancy SET to_seq=?, to_ts=?, exit_reason=? WHERE occupancy_id=?",
                 (seq, now(), reason, row["occupancy_id"]))
    conn.execute("UPDATE seat SET occupant_id=NULL, vacated_seq=? "
                 "WHERE phase=? AND seat_index=?", (seq, row["phase"], row["seat_index"]))
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------

def _stale(last_ping: str | None, limit_seconds: int) -> bool:
    if not last_ping:
        return True
    try:
        age = (datetime.now(timezone.utc).replace(tzinfo=None)
               - datetime.fromisoformat(last_ping)).total_seconds()
    except ValueError:
        return True
    return age > limit_seconds


def risk_pct_for(account: sqlite3.Row, policy: sqlite3.Row) -> float:
    """What one trade on this account may lose, in percent of its balance.

    **The account owns this number, not the policy and not the phase.** It used
    to be read off `fleet_policy` by level, which meant every account at a level
    risked the same and no single one could be turned down -- and since the
    figure was never sent to the terminal, the slave sized off a hand-typed
    account-size ratio and the policy's risk columns decided nothing whatsoever.

    `max_risk_pct` still clips it: a per-account number the operator can raise
    needs a fleet-wide ceiling above it, or one bad edit sizes one order at 40%.
    """
    return min(float(account["risk_pct"] or 0.0),
               float(policy["max_risk_pct"] or 100.0))


def evaluate(conn: sqlite3.Connection, seq: int, policy: sqlite3.Row,
             halted: bool) -> list[dict]:
    """One verdict per seated account for the signal at `seq`.

    The order is the one in the plan, and it stops at the first `skip`, so the
    reason recorded is the FIRST thing that disqualified the account rather than
    whichever check happened to run last:

        halted -> node unbound -> node stale -> account closed
               -> not seated -> ladder -> duty cycle
               -> daily loss proximity -> fail-line proximity

    Alerting, reconciliation and orphan detection stay in Phase 4; the two
    proximity checks are here because Phase 2 already computes the headroom and
    leaving a known-unsafe route open when the number is sitting right there
    would be a choice, not an omission.
    """
    rows = conn.execute("""
        SELECT a.*, f.daily_loss_pct, f.drawdown_is_trailing,
               f.eval_p1_target_pct, f.eval_p2_target_pct, f.eval_fail_pct,
               f.funded_lock_pct, f.funded_fail_pct,
               o.seat_index, o.start_seq, o.phase AS seat_phase,
               n.node_id, n.last_ping
          FROM prop_account a
          JOIN firm f USING (firm_id)
          LEFT JOIN occupancy o
                 ON o.account_id = a.account_id AND o.to_seq IS NULL
          LEFT JOIN node n ON n.account_id = a.account_id AND n.role = 'slave'
         ORDER BY a.account_id
    """).fetchall()

    # A restart never re-opens: nothing is routed to an account until it has
    # reported to us since the process started, so a backend returning from an
    # outage cannot re-issue an hour of stale signals.
    reconciled = safety.reconciled_since_boot(conn)

    verdicts: list[dict] = []
    for row in rows:
        phase = row["seat_phase"] or row["phase"]
        seat_index = row["seat_index"]
        offset = None
        if seat_index is not None:
            on, off = PolicyShim(policy).rotation_for(phase)
            offset = rotation_offset(seat_index, on, off)

        verdict = {"account_id": row["account_id"], "node_id": row["node_id"],
                   "phase": phase, "seat_index": seat_index,
                   "rotation_offset": offset, "decision": "skip",
                   "computed_volume": None, "computed_risk_pct": None}

        def skip(reason: str) -> dict:
            verdict["reason"] = reason
            return verdict

        if halted:
            verdicts.append(skip(SKIP_HALTED))
            continue
        if row["node_id"] is None:
            verdicts.append(skip(SKIP_NODE_UNBOUND))
            continue
        if _stale(row["last_ping"], int(policy["node_stale_seconds"])):
            # And no backfill when it returns: a forty-minute-late entry is a
            # different trade, not the one that was signalled.
            verdicts.append(skip(SKIP_NODE_STALE))
            continue
        if row["closed_at"]:
            verdicts.append(skip(SKIP_ACCOUNT_CLOSED))
            continue
        if row["routing_locked"]:
            # One account stopped, not the fleet. Binning a loser is normal here.
            verdicts.append(skip(SKIP_ACCOUNT_LOCKED))
            continue
        if row["account_id"] not in reconciled:
            verdicts.append(skip(SKIP_AWAITING_RECON))
            continue
        if seat_index is None:
            verdicts.append(skip(SKIP_NOT_SEATED))
            continue
        if seq < int(row["start_seq"]):
            # THE LADDER. Bought and paid for, but its rung has not come up.
            verdicts.append(skip(SKIP_PENDING_LADDER))
            continue

        on, off = PolicyShim(policy).rotation_for(phase)
        if not on_duty(seq, offset, on, off):
            # THE DUTY CYCLE. The mechanism the strategy is named after.
            verdicts.append(skip(SKIP_RESTING))
            continue

        room = fleet.headroom(row, row)
        base = float(row["starting_balance"] or 0.0)
        if room["daily"] is not None and row["daily_start_balance"]:
            allowance = row["daily_start_balance"] * (row["daily_loss_pct"] / 100.0)
            if allowance > 0 and room["daily"] < allowance * (
                    float(policy["daily_proximity_pct"]) / 100.0):
                verdicts.append(skip(SKIP_DAILY_LOCK))
                continue
        if room["fail"] is not None and base:
            fail_pct = (row["eval_fail_pct"] if phase in Phase.EVALUATIONS
                        else row["funded_fail_pct"])
            allowance = base * (float(fail_pct) / 100.0)
            if allowance > 0 and room["fail"] < allowance * (
                    float(policy["fail_proximity_pct"]) / 100.0):
                verdicts.append(skip(SKIP_NEAR_FAIL))
                continue

        risk_pct = risk_pct_for(row, policy)
        verdict["decision"] = "copy"
        verdict["reason"] = COPY_ON_DUTY
        verdict["computed_risk_pct"] = risk_pct
        # Risk in account currency. Turning it into lots needs the symbol's
        # contract specs, which only the terminal has -- so the slave still sizes
        # the order, from a risk figure the server decided. `computed_risk_pct`
        # is the half that travels: it rides out on `/trades/active`, and the
        # slave multiplies it by its own balance and the stop distance.
        verdict["computed_volume"] = round((row["balance"] or base) * risk_pct / 100.0, 2)
        verdicts.append(verdict)

    return _apply_fleet_cap(verdicts, policy)


def _apply_fleet_cap(verdicts: list[dict], policy) -> list[dict]:
    """Cap simultaneous exposure across the whole fleet.

    `CLAUDE.md`: "any future work that improves throughput by adding parallelism
    is buying median with tail risk." Seats decide how many accounts exist; this
    decides how much of the bankroll can be at risk on one trade regardless.

    Evaluations are dropped before funded accounts, because a funded seat took
    two evaluations and a fee to reach and an evaluation costs one fee to
    replace. Within a level, the highest account id goes first -- arbitrary, but
    deterministic, which matters more."""
    cap = float(policy["max_fleet_risk_pct"] or 100.0)
    copies = [v for v in verdicts if v["decision"] == "copy"]
    total = sum(v["computed_risk_pct"] or 0.0 for v in copies)
    if total <= cap:
        return verdicts

    order = {Phase.EVAL1: 0, Phase.EVAL2: 1, Phase.FUNDED: 2}
    for v in sorted(copies, key=lambda v: (order.get(v["phase"], 0), -v["account_id"])):
        if total <= cap:
            break
        total -= v["computed_risk_pct"] or 0.0
        v["decision"] = "skip"
        v["reason"] = SKIP_FLEET_RISK_CAP
        v["computed_volume"] = None
    return verdicts


def route(conn: sqlite3.Connection, signal_id: int, seq: int) -> dict:
    """Evaluate every account against one signal and record every verdict.

    Skips are written as well as copies. That is the point: a decision table
    with only the copies in it cannot answer "why did A3 not take that trade",
    which is the question the rotation calendar exists to answer.
    """
    policy = current_policy(conn)
    halted = bool(read_risk(conn)["is_halted"])
    verdicts = evaluate(conn, seq, policy, halted)

    stamp = now()
    for v in verdicts:
        conn.execute("""
            INSERT INTO routing_decision
                (signal_id, seq, account_id, node_id, decision, reason, phase,
                 seat_index, rotation_offset, computed_volume, computed_risk_pct,
                 policy_id, decided_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(signal_id, account_id) DO NOTHING
        """, (signal_id, seq, v["account_id"], v["node_id"], v["decision"], v["reason"],
              v["phase"], v["seat_index"], v["rotation_offset"], v["computed_volume"],
              v["computed_risk_pct"], policy["policy_id"], stamp))
    conn.commit()

    copies = [v for v in verdicts if v["decision"] == "copy"]
    return {"seq": seq, "evaluated": len(verdicts), "copy": len(copies),
            "skip": len(verdicts) - len(copies), "reasons": _tally(verdicts)}


def _tally(verdicts) -> dict:
    out: dict[str, int] = {}
    for v in verdicts:
        out[v["reason"]] = out.get(v["reason"], 0) + 1
    return out


def forecast(conn: sqlite3.Connection) -> dict:
    """What the fleet would do with the NEXT signal, decided now.

    **`route` without the INSERT.** Same policy, same halt flag, same
    `evaluate`, same fleet cap -- the only difference is that `seq` is the
    sequence number nothing has claimed yet and nothing is written down. That
    is deliberate to the point of being the whole design: a second function
    that worked out who was due next would be a copy of the routing rules, and
    this repository has already shipped one duplicated model and spent a
    rebuild removing it. If the ghost column and the real decision ever
    disagree, it is because the fleet changed between them, never because two
    implementations drifted.

    **It is a forecast in one respect only.** Seats, ladder rungs and duty
    offsets are arithmetic on `seq` and cannot change on their own, so who is
    ON is exact. The rest of `evaluate` reads state that moves without a signal
    arriving -- a terminal goes quiet and its verdict becomes `node_stale`, a
    floating loss eats into headroom and it becomes `near_fail_line`. Those are
    true when asked and not promises. The page re-asks on every poll.

    Writes nothing, so it is safe to call on a GET.
    """
    policy = current_policy(conn)
    halted = bool(read_risk(conn)["is_halted"])
    seq = current_seq(conn)
    verdicts = evaluate(conn, seq, policy, halted)
    copies = [v for v in verdicts if v["decision"] == "copy"]
    return {"seq": seq, "verdicts": verdicts, "copy": len(copies),
            "skip": len(verdicts) - len(copies), "reasons": _tally(verdicts),
            "halted": halted}


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def routed_instructions(conn: sqlite3.Connection, node_id: str) -> dict[int, float]:
    """Master tickets this node is cleared to copy, each with its risk percent.

    An empty mapping is a real answer -- a resting account, an account still on
    its ladder rung, an account near a fail line. `NoPolicy` is the other thing
    entirely: the router cannot have an opinion yet, and the caller must say so
    rather than serve either everything or nothing.

    **The TTL gates ENTRY, not continued existence, and conflating the two
    closed live positions.** `expires_at` exists so a slave back from an hour
    offline does not open everything it missed at prices an hour stale. But the
    slave reads absence from `/trades/active` as "the master closed it", so
    dropping a ticket at TTL told every terminal to flatten a position the
    master still held -- at the default 120 seconds, roughly two minutes after
    entry. Once a decision has been DELIVERED the instruction stands until the
    master's trade actually closes, which `active_trades.status` decides and
    `/trades/active` already filters on.
    """
    current_policy(conn)        # raises NoPolicy; an unrouted fleet does not trade
    rows = conn.execute("""
        SELECT s.master_ticket, d.computed_risk_pct FROM routing_decision d
          JOIN signal s USING (signal_id)
         WHERE d.node_id = ? AND d.decision = 'copy' AND s.status = 'open'
           AND (d.delivered_at IS NOT NULL OR s.expires_at > ?)
    """, (node_id, now())).fetchall()
    return {int(r["master_ticket"]): float(r["computed_risk_pct"] or 0.0)
            for r in rows if r["master_ticket"] is not None}


def mark_delivered(conn: sqlite3.Connection, node_id: str, tickets) -> None:
    """Record that a node actually collected its instructions."""
    if not tickets:
        return
    marks = ",".join("?" * len(tickets))
    conn.execute(f"""
        UPDATE routing_decision SET delivered_at = ?
         WHERE delivered_at IS NULL AND node_id = ? AND decision = 'copy'
           AND signal_id IN (SELECT signal_id FROM signal WHERE master_ticket IN ({marks}))
    """, [now(), node_id, *list(tickets)])
    conn.commit()


def expire_signals(conn: sqlite3.Connection) -> int:
    """Retire signals past their TTL.

    A slave that has been offline an hour must not come back and open everything
    it missed at prices an hour stale.

    A signal somebody already ACTED on is not stale, it is running, and retiring
    it here would pull the ticket out of `routed_instructions` and have every
    terminal holding that position close it. Only undelivered signals expire --
    the same distinction that function draws, and it has to be drawn in both
    places or wiring this into a sweep would re-introduce the bug it documents.
    """
    try:
        policy = current_policy(conn)
    except NoPolicy:
        return 0
    cutoff = (datetime.now(timezone.utc).replace(tzinfo=None)
              - timedelta(seconds=int(policy["signal_ttl_seconds"]))).isoformat()
    return conn.execute("""
        UPDATE signal SET status='expired'
         WHERE status='open' AND received_at < ?
           AND signal_id NOT IN (SELECT signal_id FROM routing_decision
                                  WHERE delivered_at IS NOT NULL)
    """, (cutoff,)).rowcount


# ---------------------------------------------------------------------------
# Read model
# ---------------------------------------------------------------------------

def overlap(conn: sqlite3.Connection) -> dict:
    """Share of signals that two accounts both took -- the number to watch.

    `CLAUDE.md`: "if `avg_lifetime_overlap` climbs, the fleet is collapsing into
    one account regardless of how many are open." The doctrine measurement is
    23% for copy-all and 10% for the Revolving Door; this is the live equivalent,
    and since routing is unconditional it is what the fleet actually did.
    """
    # Only signals that became TRADES. A pending order is routed at placement
    # and takes its step when it fills, so one still waiting -- or cancelled
    # without ever filling -- has no step and no place in an overlap measured in
    # trades. Counting it would credit an account with a trade it never took.
    rows = conn.execute(
        "SELECT s.seq, d.account_id FROM routing_decision d JOIN signal s USING (signal_id) "
        "WHERE d.decision='copy' AND s.seq IS NOT NULL").fetchall()
    by_account: dict[int, set[int]] = {}
    for r in rows:
        by_account.setdefault(r["account_id"], set()).add(r["seq"])

    accounts = sorted(by_account)
    pairs = []
    for i, a in enumerate(accounts):
        for b in accounts[i + 1:]:
            shorter = min(len(by_account[a]), len(by_account[b]))
            if not shorter:
                continue
            pairs.append(len(by_account[a] & by_account[b]) / shorter)

    signals = conn.execute("SELECT COUNT(*) FROM signal").fetchone()[0]
    return {
        "accounts_trading": len(accounts),
        "signals": signals,
        "avg_pairwise_overlap": round(sum(pairs) / len(pairs), 4) if pairs else None,
        "effective_accounts": (round(len(accounts) * (1 - sum(pairs) / len(pairs)) + 1, 2)
                               if pairs else float(len(accounts))),
        "trades_per_account": {a: len(s) for a, s in sorted(by_account.items())},
    }


def recent(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """The last N signals with their per-account verdicts. The calendar, in text."""
    # By arrival, not by step. A pending order that has not filled has no step
    # yet, and SQLite sorts NULL last on a DESC -- so "recent" would bury the
    # one signal that is live right now at the bottom of the list.
    signals = conn.execute(
        "SELECT * FROM signal ORDER BY signal_id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for s in signals:
        decisions = conn.execute("""
            SELECT d.account_id, a.label, d.decision, d.reason, d.seat_index,
                   d.phase, d.computed_risk_pct, d.delivered_at
              FROM routing_decision d
              LEFT JOIN prop_account a USING (account_id)
             WHERE d.signal_id = ? ORDER BY d.account_id
        """, (s["signal_id"],)).fetchall()
        out.append({**dict(s), "decisions": [dict(d) for d in decisions]})
    return out
