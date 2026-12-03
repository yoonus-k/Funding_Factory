"""Reconciliation, alerts, locks and the audit trail.

Phase 4 of docs/plans/copier/production_plan.md. The system stops trusting its own arithmetic.

**The broker is truth.** Every `/slaves/sync` already carries the broker's own
answer -- its balance and its open positions -- so every sync is a reconciliation
opportunity and no separate polling loop is needed.

Three principles, each of which is a rule rather than a preference:

  * **Never auto-close anything.** A manual trade and a failed reconciliation
    look identical from here, and closing the wrong one is unrecoverable. Alert
    and let a human decide -- which is what the existing dashboard's rogue-trade
    banner already does, and it is right.
  * **A breach locks one account, not the fleet.** Binning a loser is *normal*
    in this architecture -- field guide rule 02, "bin losers at -6%, no recovery
    attempts". Halting everything because one evaluation died would be the
    system fighting the strategy.
  * **A restart never re-opens.** On boot nothing is routed to an account until
    it has reconciled at least once, so a backend that comes back up after an
    outage cannot re-issue an hour of stale signals.

**Drift is a quality metric before it is a fault.** Our expected balance is built
from the trade record, and a close we only INFERRED carries no commission and no
swap. So a small persistent drift measures how much of the record is approximate;
it is only a fault above the policy's tolerance.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from tradesync.live.guards import notify
from tradesync.live.db import now, set_halt

# Alert kinds. Strings, not an enum, for the same reason `tradesync/models/enums.py`
# gives: they travel through JSON, SQLite and a Telegram message unchanged.
RECON_DRIFT = "recon_drift"
ORPHAN_UNMAPPED = "orphan_unmapped"
ORPHAN_UNROUTED = "orphan_unrouted"
FAIL_BREACH = "fail_line_breach"
DAILY_BREACH = "daily_loss_breach"
TARGET_REACHED = "target_reached"
NODE_STALE = "node_stale"
POSITION_MISMATCH = "position_mismatch"
#: A ladder seat held by an account that is never going to trade again.
DEAD_SEAT = "dead_seat"
#: An eval target lock still on an account that has since reached funded, where
#: it can only ever refuse trades. Raised by whichever tick lifts it.
STALE_TARGET_LOCK = "stale_target_lock"

# The exact reason string written onto `prop_account.routing_lock_reason` when
# an evaluation reaches its target. It is matched, not just displayed --
# `fleet.fleet_view` turns it into `awaiting_pass`, which is what the page draws
# a green badge from and what `control.promote` clears. Substring-matching prose
# in three places would be three places to disagree, so it is one constant.
TARGET_LOCK_REASON = "profit target reached -- waiting on the firm's pass"

#: And the same discipline for the opposite condition. Written onto
#: `routing_lock_reason` when the hedge agent REFUSES to mirror a prop trade.
#:
#: **A REFUSAL MEANS A PROP POSITION IS RUNNING NAKED**, and until now that
#: was announced and nothing more -- the alert is critical, and a critical
#: nobody is in front of is a sentence written to an empty room. The next
#: trade down the same broken path is naked too, and the one after that.
#:
#: Holding the account back is this system acting on the PROP side, which it
#: had never done and which was left open in the multi-hedge plan as a
#: decision rather than a default. The decision is taken: hold it.
#:
#: **It is an ENTRY gate and never an exit** -- the third time that line is
#: written in this repository, after the signal TTL and the pending-order
#: race. The factory cannot and must not close a prop position; the lock
#: stops the account being offered anything NEW. A position already open
#: stays open and is still the operator's to deal with.
#:
#: Matched like the target lock so the page can tell this apart from a
#: fail-line lock, and so `lock_account`'s existing refusal to overwrite an
#: existing lock keeps a breach's own reason on the row.
REFUSAL_LOCK_REASON = "hedge refused -- the next trade would be naked too"

#: **THE FLOAT IS SHORT IS NOT A REFUSAL.** Nothing was refused: the hedge is
#: still placed. It used to borrow the reason above, so a $20 shortfall that
#: lasted five seconds read as a refused hedge and was held until somebody
#: released it. This one is the allocator's own and it lifts it itself.
FLOAT_SHORT_LOCK_REASON = "float short -- the reservations do not fit"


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
# Alerts
# ---------------------------------------------------------------------------

# HOW OFTEN A PERSISTING ALERT IS WRITTEN DOWN.
#
# The docstring below used to assume a 5-second cadence -- "one alert seen 720
# times" in an hour. It is not. `news.observe` calls `raise_alert` from the
# fleet's own poll path, and `api._routed_or_503` says what that is: *"five
# terminals asking every 500 ms is ten calls a second"*. So a condition that
# holds for a day was 864,000 UPDATEs plus 864,000 commits on the same SQLite
# file that carries the live trade record. Measured on 15 Oct 2026:
# `news_calendar_stale` had `seen_count` 1,140,521 in 32 hours and the WAL was
# 8 MB against a 24 MB database.
#
# `notify.push_news`, called one line away from it, is explicitly deduped "so
# the poll path can reach this ten times a second and it posts once".
# `raise_alert` never got the same treatment.
#
# 30 seconds, because `seen_count` is read by a person as "is this still
# happening" and nothing computes from it. A SEVERITY CHANGE is never
# throttled: that is new information, and the whole point of the next commit.
RESIGHT_EVERY_SECONDS = 30


def raise_alert(conn: sqlite3.Connection, kind: str, severity: str, summary: str,
                dedupe_key: str, account_id: int | None = None,
                node_id: str | None = None, detail: dict | None = None,
                once: bool = False) -> int:
    """Raise or refresh an alert. Returns its id.

    Deduplicated on `dedupe_key` while it is live, so a condition that persists
    is one alert re-sighted rather than thousands of alerts. Only the first
    sighting is pushed -- re-notifying every five seconds is how a real alert
    gets muted -- and a re-sighting is written to disk at most every
    `RESIGHT_EVERY_SECONDS`.

    **The severity CAN change, and it is written through immediately.** It used
    not to be: the update carried `last_seen`, `seen_count` and `detail` and
    nothing else, so whichever branch raised an alert first owned its severity
    for the life of that alert. `news._staleness_alert` has a `critical` branch
    and a `warn` branch sharing one dedupe key, which made that a real wrong
    number on the Safety page, in the Telegram floor and in `/health`. An alert
    that ESCALATES also clears `notified_at`, so the channel says so: one
    message followed by silence is indistinguishable from a condition that
    fixed itself.
    """
    stamp = now()
    payload = json.dumps(detail or {}, default=str)

    # **SOME STATES ARE TRUE FOR EVER AND DISMISSING THEM HAS TO MEAN
    # SOMETHING.** The ordinary dedupe is on `cleared_at IS NULL`, so a
    # condition that is still true comes back on the next check -- which is
    # exactly right for a breach, and useless for a state the operator has
    # already acted on. An evaluation that reached its target STAYS at its
    # target until the firm passes it, so the alert returned seconds after
    # every dismissal and the ✕ on the page did nothing anyone could see.
    #
    # `once` latches it: the key is matched whether or not it was cleared, so
    # the alert is raised a single time and dismissing it is final. Put the
    # thing that makes it a NEW occurrence in the key -- the stage, the
    # attempt -- and the next one still announces itself.
    if once and conn.execute(
            "SELECT 1 FROM alert WHERE dedupe_key=? LIMIT 1",
            (dedupe_key,)).fetchone():
        row = conn.execute(
            "SELECT alert_id FROM alert WHERE dedupe_key=? "
            "ORDER BY alert_id DESC LIMIT 1", (dedupe_key,)).fetchone()
        return int(row["alert_id"])

    existing = conn.execute(
        "SELECT alert_id, seen_count, notified_at, severity, last_seen "
        "FROM alert WHERE dedupe_key=? AND cleared_at IS NULL",
        (dedupe_key,)).fetchone()

    if existing:
        rank = notify.SEVERITY_RANK
        escalated = rank.get(severity, 0) > rank.get(existing["severity"], 0)
        changed = severity != existing["severity"]
        since = _parse(existing["last_seen"])
        due = (since is None
               or (_utcnow() - since).total_seconds() >= RESIGHT_EVERY_SECONDS)

        if changed or due:
            conn.execute(
                "UPDATE alert SET last_seen=?, seen_count=?, detail=?, "
                "severity=? WHERE alert_id=?",
                (stamp, existing["seen_count"] + 1, payload, severity,
                 existing["alert_id"]))
        if escalated:
            # It was announced at the lower severity, if at all. Forget that,
            # so the branch below re-announces it at the one it has reached.
            conn.execute("UPDATE alert SET notified_at=NULL WHERE alert_id=?",
                         (existing["alert_id"],))
            print(f"[alert] {severity.upper()} {kind} (was "
                  f"{existing['severity']}): {summary}", flush=True)
        # AN ALERT THAT HAS NEVER BEEN ANNOUNCED IS ANNOUNCED ON ITS NEXT
        # SIGHTING, and this branch is the only place that can do it. Dedupe
        # returns early here, so a condition raised BEFORE the channel existed
        # -- or while it was unconfigured -- was announced never: the fleet
        # went live carrying an open critical seen 97,671 times with nothing in
        # the outbox and nothing in the group, which is the exact failure the
        # channel was built for. The outbox is the record of what was PUSHED,
        # so "no row" means "never pushed"; `enqueue` dedupes on the same key,
        # so this writes once however often the condition is re-sighted.
        if existing["notified_at"] is None or escalated:
            _announce(conn, kind, severity, summary, dedupe_key,
                      account_id, node_id, detail, stamp, existing["alert_id"])
        return existing["alert_id"]

    conn.execute("""
        INSERT INTO alert (kind, severity, account_id, node_id, dedupe_key,
                           raised_at, last_seen, detail)
        VALUES (?,?,?,?,?,?,?,?)
    """, (kind, severity, account_id, node_id, dedupe_key, stamp, stamp, payload))
    alert_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    _announce(conn, kind, severity, summary, dedupe_key, account_id, node_id,
              detail, stamp, alert_id)
    print(f"[alert] {severity.upper()} {kind}: {summary}", flush=True)
    return alert_id


def _announce(conn: sqlite3.Connection, kind: str, severity: str, summary: str,
              dedupe_key: str, account_id, node_id, detail, stamp: str,
              alert_id: int) -> None:
    """Write this alert to the channel's outbox, once, ever."""
    label = None
    if account_id:
        row = conn.execute("SELECT label FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
        # `a1 - FTMO 100K #1`, which is what the fleet table, the calendar and
        # the trade log all call it. The label alone made the channel the one
        # surface that did not say which account id you were looking at.
        label = (f"{notify.acct(account_id)} · {row['label']}".strip(" ·")
                 if row and row["label"] else notify.acct(account_id))

    # THE PUSH IS NOW A ROW, NOT A THREAD. It is written in this same
    # transaction, so an alert and its announcement cannot disagree about
    # having happened, and `tradesync/live/notify.py`'s worker owns the wire.
    # `escalate=True` is the half that was missing: a critical that is still
    # uncleared re-pushes on a schedule, because one message followed by
    # silence is indistinguishable from a condition that fixed itself.
    if notify.enqueue(conn, "alert", f"alert:{dedupe_key}", notify.TOPIC_ALERTS,
                      severity,
                      notify.render_alert(kind, severity, summary, detail,
                                          label or node_id),
                      escalate=True) is not None:
        # "An outbox row exists for this", which is what it now means. Whether
        # it reached Telegram is on the row itself, which is the only place
        # that can answer it honestly.
        conn.execute("UPDATE alert SET notified_at=? WHERE alert_id=?",
                     (stamp, alert_id))


#: Below this, a non-critical alert's resolution is not worth a message --
#: see `clear_alert`. Two minutes: long enough that anything a person could
#: have reacted to still reports its ending, short enough that a condition
#: flickering on its threshold stays off the channel.
QUIET_CLEAR_SECONDS = 120


def clear_alert(conn: sqlite3.Connection, dedupe_key: str) -> int:
    """Close a live alert whose condition has gone away.

    **THE CLEAR IS ALSO A MESSAGE.** An alert used to close in silence, so the
    channel could only ever tell you that things had got worse -- and a
    resolution line is what lets you stop watching. It is threaded under the
    original, so one condition stays one conversation however long it ran.

    This is called on every reconcile for conditions that are not open, which
    is why the SELECT comes first: with nothing to clear it costs one indexed
    lookup and writes nothing.
    """
    row = conn.execute(
        "SELECT alert_id, kind, severity, raised_at, seen_count FROM alert "
        "WHERE dedupe_key=? AND cleared_at IS NULL", (dedupe_key,)).fetchone()
    stamp = now()
    changed = conn.execute(
        "UPDATE alert SET cleared_at=? WHERE dedupe_key=? AND cleared_at IS NULL",
        (stamp, dedupe_key)).rowcount
    if changed and row is not None:
        notify.stop_escalating(conn, f"alert:{dedupe_key}")
        raised = _parse(row["raised_at"])
        held = (_utcnow() - raised).total_seconds() if raised else 0
        # **A RESOLUTION NOBODY NEEDED IS STILL A MESSAGE.** The clear
        # exists so you can stop watching -- and an alert that lived ten
        # seconds never gave you anything to watch. On 9 Nov a condition
        # sitting on its threshold raised and cleared 30 times in a morning
        # and sent 60 messages, every one of them reading "open 0m · seen
        # 1×".
        #
        # The flap itself is fixed where it belongs, in the condition (see
        # `factory._float_is_thin`). This is the backstop for the next one,
        # because there will be a next one: any condition compared against a
        # live number can sit on its line.
        #
        # A CRITICAL always announces its clear, however short. That one is
        # worth a message precisely because it is the one you went and
        # looked at.
        quiet = (row["severity"] != "critical"
                 and held < QUIET_CLEAR_SECONDS)
        if quiet:
            # ...and if the RAISE has not gone out yet, take it back too, so
            # the pair is silent rather than half-reported. Already sent, it
            # stands: an unexplained alert is better than a retracted one.
            conn.execute(
                "UPDATE notification SET state='dropped' "
                " WHERE dedupe_key=? AND state='queued'",
                (f"alert:{dedupe_key}",))
        else:
            notify.enqueue(
                conn, "alert", f"alert:{dedupe_key}:cleared:{row['alert_id']}",
                notify.TOPIC_ALERTS, "info",
                notify.block(f"✅ CLEARED  {row['kind']}", [
                    f"{dedupe_key} · open {notify.age(held)} "
                    f"· seen {row['seen_count']:,}×",
                ]), reply_to_key=f"alert:{dedupe_key}")
    return changed


def open_alerts(conn: sqlite3.Connection, severity: str | None = None) -> list[dict]:
    query = "SELECT * FROM alert WHERE cleared_at IS NULL"
    params: list = []
    if severity:
        query += " AND severity = ?"
        params.append(severity)
    query += " ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, raised_at"
    return [dict(r) for r in conn.execute(query, params)]


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

def audit(conn: sqlite3.Connection, actor: str, action: str,
          subject_type: str | None = None, subject_id=None,
          before: dict | None = None, after: dict | None = None,
          source: str = "api") -> None:
    conn.execute("""
        INSERT INTO audit_log (actor, action, subject_type, subject_id,
                               before_json, after_json, at_ts, source)
        VALUES (?,?,?,?,?,?,?,?)
    """, (actor, action, subject_type, None if subject_id is None else str(subject_id),
          json.dumps(before, default=str) if before else None,
          json.dumps(after, default=str) if after else None, now(), source))
    # THE CHANNEL HANGS OFF HERE RATHER THAN OFF FOURTEEN CALL SITES. Every
    # lifecycle operation already writes this row, carrying the actor, the
    # subject and the before/after -- which is the message. Hooking the one
    # chokepoint means a fifteenth operation cannot ship without an
    # announcement, and `notify.AUDIT_EVENTS` still decides which ones are
    # worth one.
    notify.push_audit(conn, actor, action, subject_type, subject_id, before, after)


# ---------------------------------------------------------------------------
# Per-account routing lock
# ---------------------------------------------------------------------------

def lock_account(conn: sqlite3.Connection, account_id: int, reason: str,
                 actor: str = "system") -> None:
    """Stop routing to ONE account. Not a close, and not a fleet halt.

    The account keeps its seat and its history; it simply stops being offered
    trades until a human looks. Closing it is a separate, deliberate act --
    `fleetctl.py account close` -- because a lock is reversible and a close is
    the firm's verdict, not ours.
    """
    row = conn.execute("SELECT routing_locked FROM prop_account WHERE account_id=?",
                       (account_id,)).fetchone()
    if row is None or row["routing_locked"]:
        return
    conn.execute("UPDATE prop_account SET routing_locked=1, routing_lock_reason=?, "
                 "routing_locked_at=?, updated_at=? WHERE account_id=?",
                 (reason, now(), now(), account_id))
    audit(conn, actor, "lock_account", "prop_account", account_id,
          after={"reason": reason}, source="safety")


def unlock_account(conn: sqlite3.Connection, account_id: int, actor: str) -> bool:
    changed = conn.execute(
        "UPDATE prop_account SET routing_locked=0, routing_lock_reason=NULL, "
        "routing_locked_at=NULL, updated_at=? WHERE account_id=? AND routing_locked=1",
        (now(), account_id)).rowcount
    if changed:
        audit(conn, actor, "unlock_account", "prop_account", account_id, source="cli")
    return bool(changed)


# ---------------------------------------------------------------------------
# Boot guard
# ---------------------------------------------------------------------------

def mark_boot(conn: sqlite3.Connection) -> None:
    """Record that the process (re)started.

    Until an account reconciles after this moment, nothing is routed to it. A
    backend returning from an outage must not re-issue an hour of stale signals
    to a terminal that has been offline just as long.
    """
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('booted_at', ?)",
                 (now(),))
    conn.commit()


def booted_at(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key='booted_at'").fetchone()
    return row["value"] if row else None


def reconciled_since_boot(conn: sqlite3.Connection) -> set[int]:
    """Accounts that have reported to us since the process started."""
    boot = booted_at(conn)
    if not boot:
        return set()
    rows = conn.execute(
        "SELECT DISTINCT account_id FROM reconciliation WHERE at_ts >= ?", (boot,)).fetchall()
    return {r["account_id"] for r in rows}


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------

def expected_balance(conn: sqlite3.Connection, account_id: int) -> float | None:
    """What the trade record says this account should hold.

    Starting balance plus every closed trade's net P&L. Deliberately built from
    the record rather than read from the cache, because comparing the cache to
    the broker would compare the broker to itself -- `touch_account` sets it
    from telemetry.

    Plus `recon_baseline`, which is how a KNOWN gap is expressed. An emptied
    record -- a reset, an import that only went back so far -- leaves our number
    provably too low by the profit whose rows went with it, and no future sync
    can ever close that. Without somewhere to put it the alert is unclearable,
    and an alert that cannot be cleared is one you learn to scroll past,
    including on the day it is the orphan one. It is NOT folded into
    `starting_balance`: that number is what the profit target and the fail line
    are measured from, and silencing an alert must not move the two lines the
    firm judges the account on.
    """
    row = conn.execute(
        "SELECT starting_balance, recon_baseline FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()
    if row is None or row["starting_balance"] is None:
        return None
    since = _books_reset_at(conn, account_id)
    realised = conn.execute("""
        SELECT COALESCE(SUM(c.net_pnl), 0.0)
          FROM execution e JOIN execution_close c USING (execution_id)
         WHERE e.account_id = ?
           AND (? IS NULL OR c.closed_at > ?)
    """, (account_id, since, since)).fetchone()[0]
    return (float(row["starting_balance"]) + float(realised or 0.0)
            + float(row["recon_baseline"] or 0.0))


def _books_reset_at(conn: sqlite3.Connection, account_id: int) -> str | None:
    """When this account's books were last reset to a fresh base, or None.

    **A PASS RESETS THE BALANCE AND THE SUM ABOVE DID NOT KNOW IT.**
    `starting_balance` moves to the new level's base when a phase is cleared --
    live the firm issues an entirely new set of broker books at that figure --
    while `SUM(every close)` went on carrying every trade the account ever
    closed. So the moment any account passed anything, our number stood exactly
    its accumulated profit above the broker's, for ever, and no later sync
    could close it.

    Measured on account 2: funded on 29 Nov, five closes before the pass
    summing 5,066.45 and one after it worth 2,487.16. `recon_drift` read ours
    107,553.61 against a broker 102,487.16 -- a delta of 5,066.45 to the cent,
    ten times the tolerance -- and had been raised 2,154 times, cleared by hand
    four times, and come straight back on every one.

    **That is worse than a wrong number, it is a blinded guard.** `recon_drift`
    exists to catch a close never recorded, a trade placed by hand, an EA
    sizing wrong; none of them are visible underneath a permanent one. This is
    the same lesson `recon_baseline` was added for in v13 and the same remedy
    does NOT apply: a baseline is for a gap that can never close, and this one
    is arithmetic we already hold.

    `store/live.py` has solved this for the balance chart since the day it was
    written -- `RESET_TO` maps the three resetting reasons to the level whose
    base they reset to. The asymmetry between that function and this one was
    the whole defect.

    Two kinds of reset, and both are recorded:
      * `phase_transition` -- clearing a level. `balance_at` on account 2's row
        reads 105,066.45, which is the figure this function exists to discard.
      * `payout_request` -- a funded lock pays the profit out and the balance
        returns to its base. The account keeps its seat, so there is no
        transition row to read it off.

    Returns the later of the two, or None when the account has never reset, in
    which case the caller sums everything exactly as before.
    """
    stamps = [r[0] for r in conn.execute(
        "SELECT MAX(at_ts) FROM phase_transition WHERE account_id=?",
        (account_id,))]
    stamps += [r[0] for r in conn.execute(
        "SELECT MAX(requested_at) FROM payout_request WHERE account_id=?",
        (account_id,))]
    real = [s for s in stamps if s]
    return max(real) if real else None


def reconcile(conn: sqlite3.Connection, account_id: int, node_id: str,
              broker_balance: float, broker_trades, policy) -> dict:
    """Compare what we believe about an account to what the broker just said.

    Called from `/slaves/sync`, where the telemetry post IS the broker's report.
    Returns the verdict; raises and clears alerts as a side effect.
    """
    ours = expected_balance(conn, account_id)
    delta = None if ours is None else round(broker_balance - ours, 2)

    reported = {int(t.slave_ticket) for t in broker_trades}
    our_open = conn.execute(
        "SELECT slave_ticket, master_ticket FROM execution "
        "WHERE account_id=? AND status='open'", (account_id,)).fetchall()
    our_tickets = {int(r["slave_ticket"]) for r in our_open}

    orphans = _orphans(conn, account_id, broker_trades)
    verdict = "match"
    detail: dict = {"orphans": orphans}

    tolerance = max(float(policy["recon_tolerance_abs"]),
                    abs(broker_balance) * float(policy["recon_tolerance_pct"]) / 100.0)
    if delta is not None and abs(delta) > tolerance:
        verdict = "drift"
        detail["balance"] = {"ours": ours, "broker": broker_balance,
                             "delta": delta, "tolerance": round(tolerance, 2)}
        inferred = conn.execute("""
            SELECT COUNT(*) FROM execution e JOIN execution_close c USING (execution_id)
             WHERE e.account_id=? AND c.close_source='inferred'
        """, (account_id,)).fetchone()[0]
        detail["inferred_closes"] = inferred
        # Whatever gap has already been acknowledged, so the alert says what it
        # is measured ON TOP OF rather than looking like the whole story.
        baseline = conn.execute(
            "SELECT recon_baseline FROM prop_account WHERE account_id=?",
            (account_id,)).fetchone()["recon_baseline"]
        if baseline:
            detail["balance"]["baseline"] = round(float(baseline), 2)
        raise_alert(
            conn, RECON_DRIFT, "warn",
            f"balance differs from the record by {delta:+,.2f} "
            f"(tolerance {tolerance:,.2f}; {inferred} inferred close(s))",
            dedupe_key=f"{RECON_DRIFT}:{account_id}", account_id=account_id,
            node_id=node_id, detail=detail)
    else:
        clear_alert(conn, f"{RECON_DRIFT}:{account_id}")

    # A position we think is open that the broker does not report is normal for
    # `CLOSE_GRACE_SECONDS` -- `executions.sweep_closes` owns that. Only the
    # reverse is a mismatch worth naming here.
    if reported - our_tickets:
        detail["unknown_positions"] = sorted(reported - our_tickets)

    if orphans:
        verdict = "breach"
        kinds = {o["kind"] for o in orphans}
        kind = ORPHAN_UNROUTED if ORPHAN_UNROUTED in kinds else ORPHAN_UNMAPPED
        raise_alert(
            conn, kind, "critical",
            f"{len(orphans)} position(s) open on this account that the router did "
            f"not authorise. NOT closed automatically -- check the terminal.",
            dedupe_key=f"orphan:{account_id}", account_id=account_id,
            node_id=node_id, detail={"orphans": orphans})
    else:
        clear_alert(conn, f"orphan:{account_id}")

    _record_reconciliation(conn, account_id, ours, broker_balance, delta,
                           len(our_tickets), len(reported), len(orphans), verdict,
                           detail)
    return {"verdict": verdict, "delta": delta, "orphans": len(orphans)}


# How long a run of IDENTICAL reconciliations may go unrecorded. The heartbeat
# is what keeps "quiet" distinguishable from "absent": with change-only writes,
# a fleet that has been flat all day and a fleet whose terminals died at 09:00
# would leave the same empty stretch in the table.
RECON_HEARTBEAT_SECONDS = int(os.environ.get("TRADESYNC_RECON_HEARTBEAT_SECONDS", "300"))


def _record_reconciliation(conn, account_id: int, ours, broker_balance, delta,
                           our_open: int, broker_open: int, orphan_count: int,
                           verdict: str, detail: dict) -> bool:
    """Store this comparison IF it says something the last one did not.

    **The comparison runs on every sync and always did -- this is only about
    what gets written down.** Every `/slaves/sync` is the broker's own report,
    which is what lets `check_limits`, the orphan detector and the stale-node
    check run with no polling loop anywhere; that is the design and it is not
    what changed. What changed is that the result was also INSERTed every time,
    at 720 rows per hour per account, into a table nothing prunes.

    Measured on the live fleet before this: 69,785 rows, every one of them
    `verdict='match'`, and per account ~14,000 rows carrying **one** distinct
    (our_balance, broker_balance, our_open, broker_open) tuple. Fourteen
    thousand copies of one fact. Meanwhile every reader wants the newest row and
    nothing else -- `/reconciliation` and `control.reconciliations` take
    `ORDER BY recon_id DESC LIMIT n`, `store/live.py` takes `MAX(at_ts)`,
    `system_reset` and `account_rebaseline` take the latest per account.

    Four reasons to write, and the last one is not optional:

      * the **verdict** changed -- a drift opening or clearing is the event;
      * the **open counts** or the **orphan count** moved;
      * either **balance** moved at all -- a trade closed, or the broker paid
        a swap. Not gated on the tolerance: the tolerance decides whether a gap
        is an ALERT, and a balance series that only records the alarming moves
        cannot show what the balance was doing before one;
      * **nothing has been written for `RECON_HEARTBEAT_SECONDS`**, so a quiet
        account still leaves a trail.

    And one hard rule on top: **the first reconciliation after a process start
    is always written.** `reconciled_since_boot` reads this table to decide
    whether an account may be routed to at all, so an unchanged account whose
    row was suppressed would be an account the fleet refuses to trade -- a
    retention change silently becoming a routing change, which is the worst
    shape this repo's failures take.
    """
    last = conn.execute("""
        SELECT at_ts, our_balance, broker_balance, our_open_count,
               broker_open_count, orphan_count, verdict
          FROM reconciliation WHERE account_id=?
         ORDER BY recon_id DESC LIMIT 1
    """, (account_id,)).fetchone()

    stamp = now()
    boot = booted_at(conn)
    write = last is None or (boot and last["at_ts"] < boot)
    if not write:
        moved = (
            last["verdict"] != verdict
            or int(last["our_open_count"] or 0) != int(our_open)
            or int(last["broker_open_count"] or 0) != int(broker_open)
            or int(last["orphan_count"] or 0) != int(orphan_count)
            or _moved(last["broker_balance"], broker_balance)
            or _moved(last["our_balance"], ours)
        )
        since = _parse(last["at_ts"])
        age = ((_parse(stamp) - since).total_seconds() if since
               else RECON_HEARTBEAT_SECONDS)
        write = moved or age >= RECON_HEARTBEAT_SECONDS
    if not write:
        return False

    conn.execute("""
        INSERT INTO reconciliation (account_id, at_ts, our_balance, broker_balance,
                                    balance_delta, our_open_count, broker_open_count,
                                    orphan_count, verdict, detail)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (account_id, stamp, ours, broker_balance, delta, our_open,
          broker_open, orphan_count, verdict, json.dumps(detail, default=str)))
    return True


def _moved(before, after) -> bool:
    """Did a money figure change? A cent, not an epsilon.

    Balances are stored as floats and arrive from the terminal already rounded
    to the broker's own precision, so `!=` would be honest here -- but a figure
    we compute (`expected_balance` sums every close) can differ from itself in
    the last bit across two runs, and a heartbeat table that fires on floating
    point noise is the thing this function exists to stop.
    """
    if before is None or after is None:
        return (before is None) != (after is None)
    return round(abs(float(after) - float(before)), 2) >= 0.01


def _orphans(conn: sqlite3.Connection, account_id: int, broker_trades) -> list[dict]:
    """Positions the router did not authorise.

    Two kinds, and the distinction matters when you go to look at the terminal:

      * `unmapped`   -- no signal has that master ticket. Somebody clicked Buy
                        on the slave, or the master's signal never arrived.
      * `unrouted`   -- the signal exists and this account's verdict was `skip`.
                        The EA is not obeying the router, or somebody opened the
                        position by hand.

    Both are always counted. This used to return nothing unless dispatch was in
    enforce mode, which was correct while a shadow fleet was *supposed* to take
    everything; routing is unconditional now, so a position the router did not
    authorise is a fault wherever it came from.
    """
    out = []
    for t in broker_trades:
        master_ticket = int(t.master_ticket)
        if master_ticket <= 0:
            out.append({"kind": ORPHAN_UNMAPPED, "slave_ticket": int(t.slave_ticket),
                        "symbol": t.symbol, "master_ticket": master_ticket})
            continue
        row = conn.execute("""
            SELECT d.decision FROM signal s
              LEFT JOIN routing_decision d
                     ON d.signal_id = s.signal_id AND d.account_id = ?
             WHERE s.master_ticket = ? ORDER BY s.seq DESC LIMIT 1
        """, (account_id, master_ticket)).fetchone()
        if row is None:
            out.append({"kind": ORPHAN_UNMAPPED, "slave_ticket": int(t.slave_ticket),
                        "symbol": t.symbol, "master_ticket": master_ticket})
        elif row["decision"] != "copy":
            out.append({"kind": ORPHAN_UNROUTED, "slave_ticket": int(t.slave_ticket),
                        "symbol": t.symbol, "master_ticket": master_ticket,
                        "verdict": row["decision"]})
    return out


# ---------------------------------------------------------------------------
# Limit breaches
# ---------------------------------------------------------------------------

#: The exact reason string a daily-breach lock carries, so the release below
#: can tell it from a fail-line lock or one a human set. Named rather than
#: repeated: two copies of a string that must match is a bug waiting for a
#: typo, and the thing it would silently stop doing is releasing the lock.
DAILY_LOCK_REASON = "daily loss limit breached"

#: **THE LOCKS THAT DO NOT COME BACK.** A locked account is not necessarily a
#: dead one: a DAILY breach clears when the day rolls, and a target lock is a
#: WIN waiting on the firm. Only the fail line is terminal -- the firm has
#: already decided. Counting the other two as dead would have the ladder
#: nagging to close an account that is about to trade again tomorrow, or one
#: that is waiting to be paid.
TERMINAL_LOCK_REASONS = ("fail line breached",)


def check_limits(conn: sqlite3.Connection, account_id: int, account, firm,
                 headroom: dict) -> list[str]:
    """Has this account crossed a line the firm cares about?

    A breach **locks** the account and alerts. It does not close it and it does
    not halt the fleet: the firm decides whether an account is dead, and binning
    losers is what this architecture does on purpose.
    """
    breached = []

    if headroom.get("fail") is not None and headroom["fail"] <= 0:
        breached.append(FAIL_BREACH)
        lock_account(conn, account_id, "fail line breached")
        raise_alert(
            conn, FAIL_BREACH, "critical",
            f"balance {account['balance']:,.2f} is past the fail line. Routing to "
            "this account is LOCKED. Confirm with the firm, then "
            "`fleetctl.py account close`.",
            dedupe_key=f"{FAIL_BREACH}:{account_id}", account_id=account_id,
            detail={"balance": account["balance"], "headroom": headroom})
    else:
        clear_alert(conn, f"{FAIL_BREACH}:{account_id}")

    if headroom.get("daily") is not None and headroom["daily"] <= 0:
        breached.append(DAILY_BREACH)
        lock_account(conn, account_id, DAILY_LOCK_REASON)
        raise_alert(
            conn, DAILY_BREACH, "critical",
            f"daily loss limit breached (-{firm['daily_loss_pct']}% of the "
            f"{account['starting_balance']:,.2f} it started with, measured "
            f"from today's {account['daily_start_balance']:,.2f}). "
            "Routing LOCKED.",
            dedupe_key=f"{DAILY_BREACH}:{account_id}", account_id=account_id,
            detail={"balance": account["balance"], "headroom": headroom})
    else:
        clear_alert(conn, f"{DAILY_BREACH}:{account_id}")
        # **AND LET THE LOCK GO WITH IT.** A lock that outlives its
        # condition is the same fault as an alert that does, and this one
        # was worse: the alert cleared on the next tick while the lock stayed
        # for ever, so an account read "online" with no alert against it and
        # quietly took no trades. Four of them sat like that from 22:00:02 on
        # 4 Nov.
        #
        # ONLY THE DAILY LOCK. The daily allowance genuinely resets -- that
        # is what makes it daily -- so a day with room again is a real
        # answer to the question that locked it. A FAIL-line lock is not
        # released here and must not be: that line does not reset, and the
        # firm's verdict is not something this can infer from a balance
        # ticking back up. `routing_lock_reason` is what tells them apart, so
        # a lock set by a human or by any other rule is left exactly alone.
        row = conn.execute(
            "SELECT routing_lock_reason FROM prop_account WHERE account_id=?",
            (account_id,)).fetchone()
        if row is not None and row["routing_lock_reason"] == DAILY_LOCK_REASON:
            unlock_account(conn, account_id, "safety")

    # THE ONLY LINE THAT WAS WATCHED IN ONE DIRECTION. Two of this account's
    # three lines killed it and alerted; the third one PASSES it and said
    # nothing, so an evaluation could clear its target on a Friday and keep
    # trading against a limit it had already beaten -- risking a pass that was
    # already earned -- until someone happened to read the "to target" column.
    #
    # SO IT LOCKS. A pass is worth more than the next trade: once the target is
    # met, every further trade on this account is pure downside, because the
    # firm pays on the target being reached and not on how far past it you got.
    # This is the one lock in the file that is not a fault -- `FAIL_BREACH`
    # locks a corpse, this one protects a win -- but the mechanism is right for
    # both: routing stops, the seat and the history stay, and a human decides
    # what happens next.
    #
    # It still does NOT promote. A pass is the firm's decision, arriving by
    # email, and `control.promote` is where you record that it arrived -- which
    # also unlocks, because what comes back is a new account at a new level.
    # Funded accounts are exempt: their "target" is the payout lock, a thing you
    # claim repeatedly rather than a level you clear, and locking on it would
    # stop every profitable funded account permanently.
    at_target = (account["phase"] != "funded"
                 and headroom.get("target") is not None and headroom["target"] <= 0)
    if at_target:
        lock_account(conn, account_id, TARGET_LOCK_REASON)
        raise_alert(
            conn, TARGET_REACHED, "warn",
            f"balance {account['balance']:,.2f} has reached the {account['phase']} "
            f"profit target. ROUTING IS STOPPED so the pass cannot be traded away. "
            f"Ask the firm for it, then record it with `fleetctl.py account promote` "
            f"(or the promote button in its row) -- including the NEW login, because "
            f"the firm issues fresh books.",
            # ONCE, and keyed by the STAGE. The account stays at its target
            # until the firm passes it, so without this the alert came back on
            # the next snapshot -- every five seconds, for days -- and could
            # not be dismissed. The standing record is the routing lock and the
            # `awaiting_pass` badge on its row, not a line in the alert table.
            # A new stage is a new key, so the next target still announces
            # itself.
            dedupe_key=f"{TARGET_REACHED}:{account_id}:{account['phase']}",
            account_id=account_id, once=True,
            detail={"balance": account["balance"], "headroom": headroom,
                    "phase": account["phase"]})
    elif account["routing_lock_reason"] != TARGET_LOCK_REASON:
        # Cleared only while the account is not *held* at target. An open
        # position can still drag the balance back under the line after routing
        # has stopped, and withdrawing the alert there would leave an account
        # that is not trading with nothing on the page saying why.
        clear_alert(conn, f"{TARGET_REACHED}:{account_id}")
        clear_alert(conn, f"{TARGET_REACHED}:{account_id}:{account['phase']}")
    elif account["phase"] == "funded":
        # **A TARGET LOCK ON A FUNDED ACCOUNT IS ALWAYS STALE, AND NOTHING
        # USED TO NOTICE.** The branch above is deliberately narrow -- a
        # genuinely-at-target account whose floating P&L dips back under the
        # line must keep its lock -- which left exactly one gap: a lock earned
        # at an eval stage and carried into funded by a promotion path that
        # forgot to lift it. `at_target` is gated on `phase != "funded"` a few
        # lines up, so from here on nothing re-examines it; `router.evaluate`
        # measures the lock against the NEW stage's headroom, which is a
        # distance still to go, so its clearance is negative and no trade of
        # any size can satisfy it. The account is bound, online, healthy on
        # every screen, and silent forever.
        #
        # `factory.advance` was the path that forgot, and it is fixed at
        # source. This is the net under it: the rule "funded accounts are
        # exempt from this lock" is already decided above, so enforcing it
        # here cannot misfire, and it makes the next forgetful path a
        # five-second outage instead of an open-ended one.
        if unlock_account(conn, account_id, "safety"):
            raise_alert(
                conn, STALE_TARGET_LOCK, "warn",
                f"account {account_id} was still carrying the eval target lock "
                f"after reaching funded, so nothing was being routed to it. The "
                f"lock has been lifted automatically -- funded accounts are "
                f"exempt from it, because the funded 'target' is a payout lock "
                f"claimed repeatedly rather than a level cleared once. Check "
                f"whether a trade was missed.",
                dedupe_key=f"{STALE_TARGET_LOCK}:{account_id}",
                account_id=account_id, once=True,
                detail={"phase": account["phase"], "headroom": headroom})
        clear_alert(conn, f"{TARGET_REACHED}:{account_id}")
        clear_alert(conn, f"{TARGET_REACHED}:{account_id}:{account['phase']}")

    return breached


def check_dead_seats(conn: sqlite3.Connection) -> dict:
    """A ladder seat held by an account that will never trade again.

    **THE FACTORY BURIES ITS OWN DEAD AND THE LADDER DOES NOT.** When a factory
    lineage blows, `factory.py` calls `control.account_close(..., "blown")`,
    which stands the account down and frees whatever it held. Nothing does that
    on the ladder side: `check_limits` LOCKS an account that breaches its fail
    line -- routing stops, which is the urgent half -- and then leaves it
    sitting in its seat. The seat is occupied by a corpse.

    That costs nothing while the factory produces one graduate at a time into
    five seats. It starts costing exactly when graduations outpace blow-ups,
    which is the condition the funded-only ladder is built for: the next
    graduate is refused a seat that is not really in use.

    So this does not CLOSE anything -- the firm's verdict and the operator's
    are allowed to differ, and an automatic close on a bad reading costs more
    than a held seat does. It says the seat is dead, names it, and counts it.

    Returns the count and the seats, for the ladder card to show.
    """
    rows = conn.execute("""
        SELECT o.account_id, o.phase, o.seat_index,
               a.label, a.routing_lock_reason, a.closed_at
          FROM occupancy o JOIN prop_account a USING (account_id)
         WHERE o.to_seq IS NULL
    """).fetchall()

    dead = []
    for row in rows:
        # A closed account still holding a seat is a bug rather than a
        # judgement call, and it belongs in the same count: either way the
        # seat is not available and nothing on the page said so.
        finished = (row["closed_at"] is not None
                    or (row["routing_lock_reason"] or "") in TERMINAL_LOCK_REASONS)
        key = f"{DEAD_SEAT}:{row['account_id']}"
        if not finished:
            clear_alert(conn, key)
            continue
        who = row["label"] or f"account {row['account_id']}"
        seat = f"{row['phase']} S{int(row['seat_index']) + 1}"
        dead.append({"account_id": int(row["account_id"]), "phase": row["phase"],
                     "seat_index": int(row["seat_index"]), "label": row["label"],
                     "seat": seat,
                     "reason": "closed" if row["closed_at"] is not None
                               else (row["routing_lock_reason"] or "")})
        raise_alert(
            conn, DEAD_SEAT, "warn",
            f"{seat} is held by {who}, which is finished "
            f"({'closed' if row['closed_at'] is not None else row['routing_lock_reason']}). "
            "It will not trade again -- close it to free the seat for the next "
            "graduate.",
            key, account_id=int(row["account_id"]),
            detail={"phase": row["phase"], "seat_index": int(row["seat_index"])},
            once=True)
    return {"count": len(dead), "seats": dead}


def check_stale_nodes(conn: sqlite3.Connection, limit_seconds: int) -> int:
    """Alert on terminals that have stopped reporting.

    A stale node is already refused by the router, but silence is exactly the
    failure you do not notice: nothing errors, trades simply stop copying.

    **THE MASTER IS INCLUDED, AND IT USED TO BE THE ONE NODE EXCLUDED.** The
    filter was `account_id IS NOT NULL`, and a master is deliberately unbound --
    `fleet.bind_node` refuses one -- so the single node whose silence means
    *nothing trades at all* was the only one this could not see. On 1 September
    an unattended upgrade restarted the display stack; the five slaves came back
    and the master did not, because it was outside the launcher's `ALL` list.
    Nine hours later the fleet was still reading healthy. An unbound SLAVE is
    still skipped: it is a leftover, not a terminal anyone is waiting on.
    """
    cutoff = (_utcnow() - timedelta(seconds=limit_seconds)).isoformat()
    rows = conn.execute("""
        SELECT n.node_id, n.last_ping, n.account_id, n.role, a.label
          FROM node n LEFT JOIN prop_account a USING (account_id)
         WHERE n.account_id IS NOT NULL OR n.role='master'
    """).fetchall()
    stale = 0
    for row in rows:
        key = f"{NODE_STALE}:{row['node_id']}"
        if row["last_ping"] and row["last_ping"] >= cutoff:
            clear_alert(conn, key)
            continue
        stale += 1
        held = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(volume), 0) AS lots, "
            "       COALESCE(SUM(last_profit), 0) AS pnl "
            "  FROM execution WHERE account_id=? AND status='open'",
            (row["account_id"],)).fetchone()
        open_count = int(held["n"] or 0)
        parts = [f"{row['node_id']} has not reported since "
                 f"{row['last_ping'] or 'ever'}"]
        if row["role"] == "master":
            parts.append("It is the SIGNAL SOURCE, so nothing is being copied "
                         "at all -- every slave below it can look perfectly "
                         "healthy and still be idle.")
        else:
            parts.append(
                f"Routing to {row['label'] or row['account_id']} has stopped.")
        if open_count:
            parts.append(f"{open_count} position(s) open, "
                         f"{float(held['lots']):.2f} lots, "
                         f"{float(held['pnl']):+,.2f} floating.")
            parts.append("They are NOT being managed.")
        summary = chr(10).join(parts)
        raise_alert(conn, NODE_STALE, "warn", summary,
                    dedupe_key=key, account_id=row["account_id"],
                    node_id=row["node_id"],
                    detail={"last_ping": row["last_ping"],
                            "open_positions": open_count,
                            "floating": round(float(held["pnl"] or 0), 2)})
    return stale


def systemic_halt_check(conn: sqlite3.Connection) -> bool:
    """Trip the fleet halt only for things that are wrong with the SYSTEM.

    One account blowing up is the strategy working. Several at once, or the
    router being disobeyed, is the system not working -- and that is the only
    kind of thing that should stop everything.
    """
    if conn.execute("SELECT is_halted FROM risk_state WHERE id=1").fetchone()["is_halted"]:
        return False

    unrouted = conn.execute(
        "SELECT COUNT(*) FROM alert WHERE kind=? AND cleared_at IS NULL",
        (ORPHAN_UNROUTED,)).fetchone()[0]
    if unrouted:
        set_halt(conn, True, "router is being disobeyed (unrouted positions)", "system")
        audit(conn, "system", "auto_halt", "fleet", None,
              after={"reason": ORPHAN_UNROUTED, "accounts": unrouted}, source="safety")
        notify.enqueue(conn, "halt", f"halt:auto:{ORPHAN_UNROUTED}:{now()}",
                       notify.TOPIC_ALERTS, "critical",
                       notify.block("⏻ FLEET HALTED", [
                           "by system",
                           "reason the router is being disobeyed",
                           notify.RULE,
                           f"{unrouted} account(s) hold positions the router did",
                           "not authorise. Every route is now refused.",
                           "",
                           "A halt is not a flatten. Open positions stay open,",
                           "still follow the master, and still close with it.",
                       ], notify.link_to("#fleet")), pin=True, escalate=True)
        return True

    recent = (_utcnow() - timedelta(minutes=30)).isoformat()
    breaches = conn.execute(
        "SELECT COUNT(DISTINCT account_id) FROM alert "
        "WHERE kind IN (?,?) AND raised_at >= ? AND cleared_at IS NULL",
        (FAIL_BREACH, DAILY_BREACH, recent)).fetchone()[0]
    if breaches >= 3:
        set_halt(conn, True, f"{breaches} accounts breached within 30 minutes", "system")
        audit(conn, "system", "auto_halt", "fleet", None,
              after={"reason": "multi_breach", "accounts": breaches}, source="safety")
        notify.enqueue(conn, "halt", f"halt:auto:multi_breach:{now()}",
                       notify.TOPIC_ALERTS, "critical",
                       notify.block("⏻ FLEET HALTED", [
                           "by system",
                           "reason several accounts breached at once",
                           notify.RULE,
                           f"{breaches} accounts breached a limit within 30",
                           "minutes. That is not one bad evaluation.",
                           "",
                           "A halt is not a flatten. Open positions stay open,",
                           "still follow the master, and still close with it.",
                       ], notify.link_to("#fleet")), pin=True, escalate=True)
        return True
    return False
