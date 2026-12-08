"""The fleet manager: which accounts take this trade, and why not the rest.

Phase 3 of docs/plans/copier/production_plan.md, and the phase the whole plan exists for.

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
`tradesync/engine/seating.py` -- the same bytes the simulator and `checks/grid.py`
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

from tradesync.live.copier import fleet
from tradesync.live.guards import news
from tradesync.live.guards import safety
from tradesync.live.db import now, read_risk
from tradesync.live.copier.seating_bridge import (Occupancy, Phase, PolicyShim, SeatingChart,
                            on_duty, rotation_offset)

# Why an account did not take a trade. These are the words the calendar will
# render and the operator will read, so they say what happened rather than which
# branch was taken.
SKIP_HALTED = "halted"
# Second in the order, and deliberately so: a restricted release is fleet-wide
# and is nobody's account's fault, which puts it in the same tier as the kill
# switch rather than down among the per-account gates.
SKIP_NEWS_BLACKOUT = news.NEWS_REASON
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
# A factory account that the hedge agent is not actually watching. See
# `factory.prop_is_watching`: the copier may feed a hedged account, but only
# while the prop agent is on that account's own broker login.
SKIP_FACTORY_UNWATCHED = "factory_unwatched"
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
    SKIP_NEWS_BLACKOUT: "news blackout",
    SKIP_NOT_SEATED: "not seated",
    SKIP_PENDING_LADDER: "waiting for its rung",
    SKIP_RESTING: "resting (rotation)",
    SKIP_NODE_STALE: "terminal not reporting",
    SKIP_NODE_UNBOUND: "no terminal bound",
    SKIP_NEAR_FAIL: "too near the fail line",
    SKIP_DAILY_LOCK: "too near the daily loss limit",
    SKIP_ACCOUNT_CLOSED: "account closed",
    # **NOT "BY HAND".** Most of these locks are not. `safety` locks an
    # account when it breaches the fail line, when it breaches the daily
    # limit, and -- the one that is not a fault -- when it REACHES ITS
    # TARGET. Calling every one of them "by hand" sent an operator looking
    # for a switch they had never flipped, on the one lock that exists to
    # protect them. The real reason travels on the verdict's `detail`.
    SKIP_ACCOUNT_LOCKED: "routing locked",
    SKIP_AWAITING_RECON: "not reconciled since restart",
    SKIP_FLEET_RISK_CAP: "fleet risk cap reached",
    SKIP_FACTORY_UNWATCHED: "hedged, but the prop agent is not on it",
    # v54: one factory account per signal. The words live with the rules in
    # `hedge/fleetroute.py`; these are the short forms for the calendar.
    "factory_not_chosen": "another factory account took it",
    "factory_busy": "already in a trade",
    "factory_float_short": "the float cannot carry it",
    "factory_symbol_cap": "enough open on this symbol",
    "factory_firm_opposite": "opposite side open at the same firm",
    "factory_float_unknown": "no fresh float reading",
    "factory_no_ledger": "no hedge ledger",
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
            "no fleet policy. `fleetctl.py policy import --file ../tradesync/config/defaults.yaml`")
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

    **AN ACCOUNT HOLDS ONE SEAT, and nothing enforced that.** This function found
    a free seat and INSERTed; called twice on the same account it wrote a *second*
    open tenancy, and `evaluate` LEFT JOINs `occupancy ON to_seq IS NULL` -- so
    the account came back twice in the verdict list, was decided on twice for one
    signal, and the same trade was routed to its terminal twice. One press of a
    button labelled "seat it" on a row already showing S1 was the whole recipe.
    `stand_account` first; `promote`, `reseat_all` and `reset_fleet` all already
    do, which is why none of them ever hit this.
    """
    # THE BACKSTOP FOR THE CLAUSE IN `evaluate`. Excluding a factory lineage
    # from the candidate set stops a signal reaching it; it does not stop
    # somebody giving it a seat, and a seated account with a slave terminal
    # bound to it is one `role` string away from being traded by the copier.
    # Here rather than only in `control.seat`, because `promote` and
    # `reseat_all` reach this function without coming through there.
    if fleet.is_factory_account(conn, account_id):
        return {"seated": False,
                "error": f"account {account_id} belongs to the Funding Factory. "
                         "It is driven by the prop agent and mirrored by the "
                         "hedge agent -- the ladder must not route to it. Use "
                         "the Factory tab."}

    held = conn.execute(
        "SELECT phase, seat_index FROM occupancy "
        "WHERE account_id=? AND to_seq IS NULL ORDER BY occupancy_id DESC LIMIT 1",
        (account_id,)).fetchone()
    if held is not None:
        return {"seated": False,
                "error": f"account {account_id} already holds {held['phase']} seat "
                         f"S{int(held['seat_index']) + 1} -- unseat it first"}

    policy = current_policy(conn)
    seq = current_seq(conn) if seq is None else seq
    chart = _chart(conn, policy)

    slot = chart.free_seat(phase)
    if slot is None:
        # **"FULL" AND "RETIRED" ARE DIFFERENT ANSWERS.** A band configured to
        # zero seats is not a band that ran out -- it is one the ladder no
        # longer runs, because the factory carries eval1 and eval2 now and
        # hands an account over at the first payout. Saying "full (0 seats)"
        # would send someone looking for a seat to free.
        if int(policy[f"{phase}_seats"] or 0) <= 0:
            return {"seated": False,
                    "error": f"{phase} has no seats on the ladder -- the "
                             "Funding Factory carries an account to funded and "
                             "hands it over at the first payout. Seat it at "
                             "funded, or give the band seats in fleet policy."}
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

    **A RISK_PCT NEAR ZERO IS A LEGITIMATE SETTING AND MUST NOT BE "FIXED".**
    The live account has run at `0.001`, which is $1 on a $100k base and looks
    exactly like a misplaced decimal point. It is deliberate: FundedNext
    requires a minimum number of distinct TRADING DAYS before a phase can be
    cleared, and the cheapest way to tick one off is an order at the broker's
    minimum lot. Sizing to ~$1 is how you get `0.01` lots out of
    `RawRiskLots` without putting real money at risk on a day that exists only
    to be counted.

    So the fleet is not "trading air" -- it is trading the calendar, and the
    real position on that account comes from elsewhere. Anyone reading this
    column as a fault should ask what the firm's `min_trading_days` is first.
    Recorded here because the obvious correction -- setting it back to 1.0 --
    would put a full-size order on a live evaluation on a day nobody intended
    to trade.
    """
    return min(float(account["risk_pct"] or 0.0),
               float(policy["max_risk_pct"] or 100.0))


def risk_amount_for(account, policy) -> float:
    """What one trade on this account may lose, in account currency.

    **A PERCENT OF THE STARTING BALANCE, NOT OF THE BALANCE TODAY.** Both
    halves of this system used to size from the balance as it stood -- here,
    and `RawRiskLots` in the slave EA -- while every line that number is
    measured against is fixed to the opening figure: the fail line, the daily
    line, the profit target, and K itself, which `hedger.start_stage`
    denominates "per percentage point OF THE STARTING BALANCE".

    So "3.33%" meant a different sum on every trade, and the arithmetic the
    whole model is explained with never closed:

        off the balance today            off the starting balance
          1: 3,330.00 -> 96,670.00         1: 3,330.00 -> 96,670.00
          2: 3,219.11 -> 93,450.89         2: 3,330.00 -> 93,340.00
          3: 3,111.91 -> 90,338.97         3: 3,330.00 -> 90,010.00
          total 9.66%, still alive         total 9.99%, blown as intended

    Three losses at the operator's number are supposed to be the whole
    allowance and the whole sunk cost back. On the left they are nine tenths
    of it, and the stage returns nine tenths of what it was priced to return.

    Falls back to the balance only when there is no starting figure at all,
    which is an account that has never been given one.
    """
    base = float(account["starting_balance"] or 0.0)
    if base <= 0:
        base = float(account["balance"] or 0.0)
    return round(base * risk_pct_for(account, policy) / 100.0, 2)


def wire_risk_pct(amount: float, balance: float) -> float:
    """The percent to SEND so the terminal arrives at `amount`.

    The slave multiplies what it is sent by its own balance
    (`RawRiskLots`: `ACCOUNT_BALANCE * risk_pct / 100`), so a figure meant as
    a percent of the STARTING balance -- or a cap computed in currency -- has
    to be re-expressed before it goes on the wire:

        sent = amount / balance x 100
        3,330.00 / 96,652.96 x 100 = 3.4453%  ->  the EA places 3,330.00

    **This is the only reason the number on the wire differs from the number
    on the card**, and it is a unit conversion, not a decision. The operator's
    own figure stays in `prop_account.risk_pct` and is what the dashboard
    shows; this is what makes the terminal honour it. Doing it here rather
    than in the EA is deliberate: algo trading is going away on prop accounts,
    and a fix that needs an EA redistributed is a fix that does not land.
    """
    if balance <= 0:
        return 0.0
    return round(amount / balance * 100.0, 4)


def proximity_floor(allowance: float, pct) -> float:
    """The last slice of an allowance, as a distance in account currency.

    **THE SAME NUMBER MEANS DIFFERENT THINGS ON THE TWO LINES, because the two
    lines are different kinds of death.**

      * On the DAILY line it is a REFUSAL. Nothing good happens at that line,
        so the last of the day's allowance is simply not traded -- see
        `daily_floor`, which takes the stricter of this and one full loss.

      * On the FAIL line it is a WARNING, and it used to be a refusal. That
        was wrong, and it was wrong in the one band the capping machinery was
        built for. `cap_to_room` sizes a trade so its stop lands exactly ON
        the fail line, which is the designed death: the account ends and the
        hedge pays out at the same price, returning the sunk cost in full.
        Refusing the trade for being near the line stopped that from ever
        happening -- 17 Nov 2026, account on 91,324.21 with 1,324.21 to a
        90,000 line and `fail_proximity_pct` at 20% of 10,000, so routing shut
        down over the last 2% of the account and the master's order was copied
        by nobody. The last 1.3% is exactly what the cap exists to trade.

    What refuses on the fail side instead is the cushion: `cap_to_room`
    subtracts `fail_buffer_pct` and routing refuses once that leaves nothing,
    which is the honest test -- "is there a trade in here at all" rather than
    "are we close to the line".
    """
    return allowance * (float(pct or 0.0) / 100.0)


def cap_to_room(wanted: float, room: float, cushion: float) -> float:
    """The most this trade may risk against one line, in account currency.

    **CAP, DO NOT SKIP.** Refusing the trade leaves the account parked short
    of its line taking nothing, and -- the case that actually breaks the model
    -- it does nothing about a stop that sits BEYOND the line. Price walks
    down, the account breaches its limit and the firm fails it while the
    position is still open, because its stop has not been reached; the hedge's
    take profit is a mirror of that stop, so the hedge does not pay out at the
    moment the account dies. It is left running against a dead account, and
    returning the sunk cost at the moment of failure is the one thing it
    exists to do.

    Sizing so the loss AT THE MASTER'S OWN STOP equals the room left puts the
    account on the line at the same price the stop sits at -- and that is the
    same price as the hedge's take profit. The account's death and the hedge's
    payout become one event, which is what makes the cover exact.

    The stop price itself is never moved: the copy stays faithful and the
    mirror's price is untouched.
    """
    return min(wanted, round(room - cushion, 2))


def daily_floor(account: sqlite3.Row, policy: sqlite3.Row, base: float,
                risk_amount: float) -> float:
    """How much of the day's allowance must be left for one more trade.

    **The gate knew the limit and not the trade.** `daily_proximity_pct` stops
    routing at a fixed fraction of the day's allowance -- 20% of a 5% limit is
    "stop once the account is 4% down" -- which is a sound floor and says
    nothing whatever about whether the order about to go out can fit in what
    remains. At 0.95% risk against a $1,000 floor it held by $50, a margin
    between two settings that have never heard of each other; at the policy's
    own 4.5% ceiling it would have waved through a trade risking $4,500 with
    $1,000 of room. A guard against breaching the account has to know how big
    the next loss can be.

    So it is the STRICTER of the two, and both are kept:

      * `daily_proximity_pct` -- the floor. Stops the last of the allowance
        being nibbled away by trades each individually small enough to fit.
      * `risk_amount + daily_buffer_pct` -- one full loss, plus a cushion for
        the commission, swap and slippage that make a "1R" loss cost slightly
        more than 1R. Same unit and same reason as `target_buffer_pct`: percent
        of the account base, so 0.2 is $200 on $100k.

    Returned as a distance the caller compares with `<=`, so a firm limit of
    exactly one trade's risk stops rather than squeaking through.
    """
    # The INITIAL balance, not the day's opening one -- see
    # `fleet.daily_allowance`. The guard sizes its proximity from the firm's
    # grant, and the firm grants a percent of what the account started at.
    # `base` IS that figure, already read by the caller, so this neither
    # re-reads the row nor requires a column of it.
    allowance = fleet.daily_allowance(base, account["daily_loss_pct"]) or 0.0
    proximity = allowance * (float(policy["daily_proximity_pct"] or 0.0) / 100.0)
    cushion = base * (float(_policy_get(policy, "daily_buffer_pct", 0.2) or 0.0) / 100.0)
    return max(proximity, risk_amount + cushion)


def _policy_get(policy, name: str, default: float) -> float:
    """A policy row from before the column existed still has to answer."""
    try:
        value = policy[name]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def trimmed_tp(signal, room: dict, phase: str, risk_amount: float,
               buffer_pct: float, base: float) -> float | None:
    """Where to put THIS account's take profit, or None to send the master's.

    **An evaluation that clears its target keeps nothing it wins past the line.**
    Passing resets the balance to the next level's base, so an account that
    needed 3% and took 8% promotes to exactly the same Phase 2 account as one
    that took 3%. Everything above the target is deleted -- while the trade can
    still reverse and cost the pass that was already earned. Holding there is a
    trade whose upside is zero and whose downside is the thing you came for,
    which is the one case where cutting a winner short is not a mistake.

    `safety.check_limits` already says this in words and acts on it BETWEEN
    trades: once the target is met it stops routing so "the pass cannot be
    traded away". It simply cannot reach inside a position that is already open.
    This is the same rule, applied at the only other moment available -- entry.

    **Funded accounts are exempt and must stay that way.** Their threshold is
    `funded_lock_pct`, a thing claimed repeatedly rather than a level cleared
    once, so every dollar past it is real money at the profit split. Trimming
    there would cap the only account that actually pays.

    The arithmetic needs no contract specs, because it is all in R. The slave
    sizes so that the stop distance costs `risk_amount`, so a move of `n` stop
    distances is worth `n x risk_amount` whatever the symbol -- and the profit
    still wanted is `room["target"] + buffer`. Hence
    `tp = entry + (needed / risk_amount) x stop_distance`, in the trade's own
    direction. That is why this can live on the server at all.

    Returns None -- meaning "send the master's TP untouched" -- when the account
    is funded, when the buffer is off, when there is no stop to measure from,
    when the headroom is unknown, or when the master's own TP is already at or
    inside the line. **Never extends a target the trader set closer than ours.**
    """
    if phase not in Phase.EVALUATIONS:
        return None
    if buffer_pct <= 0 or not risk_amount or risk_amount <= 0:
        return None
    entry = float(signal["price"] or 0.0)
    stop = float(signal["sl"] or 0.0)
    if entry <= 0 or stop <= 0:
        return None
    # A stop limit ENTERS at its limit price, not at the price it is armed at,
    # and the R multiple is measured from where the position opens.
    limit = float(signal["stoplimit"] or 0.0)
    if limit > 0:
        entry = limit
    distance = abs(entry - stop)
    if distance <= 0:
        return None
    needed = room.get("target")
    if needed is None or needed <= 0:
        return None

    # The buffer is what stands between "we aimed at the line" and "we landed
    # on the wrong side of it": commission and swap come off the profit, and
    # the fill is not the price this was computed from.
    needed += base * (buffer_pct / 100.0)
    direction = 1.0 if entry > stop else -1.0
    tp = entry + direction * (needed / risk_amount) * distance

    master_tp = float(signal["tp"] or 0.0)
    if master_tp > 0:
        # The trader's own target is nearer than the line we need. Leave it --
        # this shortens trades, it never lengthens them.
        if (direction > 0 and master_tp <= tp) or (direction < 0 and master_tp >= tp):
            return None
    return round(tp, 5)


def evaluate(conn: sqlite3.Connection, seq: int, policy: sqlite3.Row,
             halted: bool, signal: sqlite3.Row | None = None,
             guard: "news.Guard | None" = None) -> list[dict]:
    """One verdict per seated account for the signal at `seq`.

    The order is the one in the plan, and it stops at the first `skip`, so the
    reason recorded is the FIRST thing that disqualified the account rather than
    whichever check happened to run last:

        halted -> NEWS BLACKOUT -> node unbound -> node stale -> account closed
               -> routing locked -> awaiting recon -> not seated -> ladder
               -> duty cycle
               -> daily loss room (see `daily_floor`) -> fail-line proximity

    Alerting, reconciliation and orphan detection stay in Phase 4; the two
    proximity checks are here because Phase 2 already computes the headroom and
    leaving a known-unsafe route open when the number is sitting right there
    would be a choice, not an omission.

    `guard` arrives resolved from the caller for the same reason `halted` does --
    one answer for the whole signal, so two accounts cannot be decided against
    two different instants. It is built here when a caller does not supply one,
    which keeps every existing call site working.
    """
    # **A FACTORY LINEAGE IS A CANDIDATE NOW, AND IT USED TO BE EXCLUDED
    # OUTRIGHT.**
    #
    # The clause that lived here read `NOT IN (FACTORY_OWNED_IDS)`, because a
    # hedged account the copier traded was naked prop exposure -- the hedge
    # agent could not see slave-EA fills, so the mirror never happened and the
    # drawdown the hedge is sized against moved anyway.
    #
    # That premise is gone. `roles/prop.py` diffs the whole position set every
    # tick and does not care who opened a position, so with the prop agent on
    # the account's terminal a copied fill is mirrored exactly as a
    # hand-placed one is. The rule survives as a CONDITION rather than a ban:
    # `factory.prop_is_watching`, checked below, per account, per signal, and
    # failing closed -- lose the agent and the next signal is skipped with the
    # reason named.
    #
    # What this does NOT change is the ladder. A factory account takes no
    # seat, no rung and no rotation slot: those exist to share one signal
    # across many accounts and the factory has one. `router.seat_account` and
    # `control.seat` still refuse it, unchanged, because it never needs a seat
    # -- the three gates are skipped for it below instead.
    #
    # It goes in THIS query and not in the four callers because `evaluate` is
    # the single definition of a routing decision: `route` writes from it,
    # `forecast` draws the ghost column from it, and `rehearse` replays it.
    #
    # **AND A CLOSED ACCOUNT IS NOT A CANDIDATE AT ALL.** It was skipped
    # rather than excluded, which was harmless only because nothing closed
    # was ever in the set: the factory's settled lineages were filtered out
    # by the clause above, and the ladder rarely closes one. Dropping that
    # clause put TWELVE dead lineages -- accounts 25 to 36, every attempt
    # this factory has ever settled -- into the forecast, and because
    # `node_unbound` is checked BEFORE `closed_at` they arrived as a
    # permanent "no terminal bound" in the calendar's fault tally. That is
    # the precise warning suite 32 already calls one nobody reads.
    #
    # A closed account cannot be routed to under any condition, so it is not
    # an answer to "who would copy the next trade" and does not belong in
    # the list the question returns.
    #
    # IMPORTED HERE, NOT AT THE TOP. `factory` imports `control`, and
    # `control` imports this module -- so a module-level import would close
    # the ring and whichever of the three loaded first would win. One local
    # import on a path that already takes a database round trip costs
    # nothing and keeps the ring open.
    from tradesync.live.hedge import factory

    factory_ids = fleet.factory_account_ids(conn)
    rows = conn.execute("""
        SELECT a.*, f.daily_loss_pct, f.drawdown_is_trailing,
               f.eval_p1_target_pct, f.eval_p2_target_pct, f.eval_fail_pct,
               f.eval2_fail_pct,
               f.funded_lock_pct, f.funded_fail_pct, f.daily_reset_hour_utc,
               f.news_blackout_minutes,
               f.eval_max_risk_pct, f.funded_max_risk_pct,
               f.eval1_dd_kind, f.eval2_dd_kind, f.funded_dd_kind, f.dd_stops_at_start, hl.dd_peak,
               o.seat_index, o.start_seq, o.phase AS seat_phase,
               n.node_id, n.last_ping
          FROM prop_account a
          JOIN firm f USING (firm_id)
          LEFT JOIN occupancy o
                 ON o.account_id = a.account_id AND o.to_seq IS NULL
          LEFT JOIN node n ON n.account_id = a.account_id AND n.role = 'slave'
          LEFT JOIN hedge_ledger hl ON hl.account_id = a.account_id AND hl.retired_at IS NULL AND hl.stage = a.phase
         WHERE a.closed_at IS NULL
         ORDER BY a.account_id
    """).fetchall()
    if guard is None:
        guard = news.guard(conn, policy)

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
                   # Which line shrank this trade, or None. Present on EVERY
                   # verdict so a consumer never has to ask whether the key
                   # exists -- a skip simply was not capped.
                   "capped_by": None,
                   # Inside the last `fail_proximity_pct` of the max loss, or
                   # None. A fact to report, not a decision -- see
                   # `proximity_floor`.
                   "near_fail": None,
                   "computed_volume": None, "computed_risk_pct": None,
                   "tp_override": None}

        def skip(reason: str) -> dict:
            verdict["reason"] = reason
            return verdict

        if halted:
            verdicts.append(skip(SKIP_HALTED))
            continue
        # THE NEWS BLACKOUT. Second, because it is fleet-wide and is not this
        # account's fault -- the same tier as the kill switch, and above every
        # gate that says something about the terminal or the evaluation.
        #
        # The firm's own published window is a FLOOR here, never the setting:
        # `firm.news_blackout_minutes` is what the firm holds this account to and
        # `policy.news_block_lead_minutes` is what we choose to operate at, so
        # the effective window is the wider of the two and it is computed PER
        # ACCOUNT. Two firms on one fleet can print different numbers.
        if guard.blocks(row["news_blackout_minutes"]):
            verdicts.append(skip(SKIP_NEWS_BLACKOUT))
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
            # Unreachable while the query filters them, and kept because the
            # query is the kind of thing that gets edited. A closed account
            # reaching here is a bug, and saying so costs one comparison.
            verdicts.append(skip(SKIP_ACCOUNT_CLOSED))
            continue
        # **THE TARGET LOCK IS THE ONE LOCK THAT PROTECTS A WIN**, and it is
        # the only one that can be reasoned past. The others lock a corpse: a
        # breached fail line, a breached day, an operator stopping an account.
        # This one fires the moment an evaluation makes its target, because
        # from then on every further trade is pure downside -- the firm pays
        # on the target being reached, not on how far past it you got.
        #
        # But "pure downside" is a statement about SIZE, and a trade that
        # cannot give the target back is not what it is protecting against.
        # Firms also require a minimum number of trading days, so a passed
        # account still has to show up and trade -- and with this lock
        # absolute, the only way to do that was to unlock a winning account
        # by hand and remember to lock it again. An account left unlocked at
        # 3.33% is exactly the loss the guard was written to prevent.
        #
        # So the decision is DEFERRED until the trade has been sized, and
        # taken below against what it actually risks.
        target_lock = bool(row["routing_locked"]) and str(
            row["routing_lock_reason"] or "") == safety.TARGET_LOCK_REASON
        if row["routing_locked"] and not target_lock:
            # One account stopped, not the fleet. Binning a loser is normal here.
            # The reason travels: "locked" is a state, "fail line breached" is
            # the thing to go and read.
            verdict["detail"] = str(row["routing_lock_reason"] or "")
            verdicts.append(skip(SKIP_ACCOUNT_LOCKED))
            continue
        if row["account_id"] not in reconciled:
            verdicts.append(skip(SKIP_AWAITING_RECON))
            continue

        # **THE FACTORY'S ONE ACCOUNT SKIPS THE THREE LADDER GATES AND NO
        # OTHERS.** Seating, the rung and the rotation all answer the same
        # question -- how to share one signal across many accounts -- and the
        # factory has one. Every gate that is about SAFETY stays: the news
        # blackout and the terminal checks are above, the daily room and the
        # fail-line proximity are below, and this account passes all of them
        # like any other.
        #
        # In their place, the one question that is specific to it.
        if row["account_id"] in factory_ids:
            watching, why = factory.prop_is_watching(conn, row["account_id"])
            if not watching:
                # The reason travels, because "the prop agent is on login
                # 472872008, not this account's 511372903" is a thing to go
                # and fix and "factory_unwatched" is not.
                verdict["detail"] = why
                verdicts.append(skip(SKIP_FACTORY_UNWATCHED))
                continue
        else:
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
        balance = float(row["balance"] or 0.0) or base
        risk_amount = risk_amount_for(row, policy)
        # **THE FIRM'S OWN CAP ON ONE TRADE** (v55). A firm that allows at
        # most 3% on a trade fails or refuses a payout on a 4% one, whatever
        # our policy says; the copier sizes to the smaller of the two.
        firm_cap = row["funded_max_risk_pct" if str(phase) == "funded"
                       else "eval_max_risk_pct"]
        if firm_cap and base and risk_amount > base * float(firm_cap) / 100.0:
            risk_amount = base * float(firm_cap) / 100.0
            verdict["firm_capped"] = float(firm_cap)

        # **A TRADE THAT CANNOT GIVE THE TARGET BACK MAY PASS THE TARGET
        # LOCK.** `room["target"]` is the distance still to go and is NEGATIVE
        # once the target is made, so its negation is how far past the line
        # this account already is. If a full loss on this trade still leaves
        # it at or above the target, the pass is not at stake and the lock has
        # nothing to say about it.
        #
        # Measured in money rather than lots on purpose: this function has no
        # contract specs -- see `evaluate` on why it is all in R -- and the
        # thing the lock protects is a balance, not a volume. Everything else
        # still applies; the daily gate below is what stops a passed account
        # a long way above its target taking a large trade on this exemption.
        if target_lock:
            above_target = -float(room["target"] or 0.0)
            if risk_amount > above_target:
                verdict["detail"] = (
                    f"the target is made and this trade risks "
                    f"{risk_amount:,.2f}, which is more than the "
                    f"{above_target:,.2f} it is clear by - it could give the "
                    f"pass back. A trade small enough to be a trading-day "
                    f"entry would be copied")
                verdicts.append(skip(SKIP_ACCOUNT_LOCKED))
                continue
            verdict["detail"] = (
                f"target made and routing locked, but this risks "
                f"{risk_amount:,.2f} against {above_target:,.2f} of clearance "
                f"- it cannot give the pass back, so it is copied as a "
                f"trading-day entry")

        # **THE TWO LINES ARE NOT THE SAME KIND OF LINE, and treating them
        # alike was dangerous.**
        #
        # THE FAIL LINE is where the hedge is sized to pay out: K returns the
        # sunk cost over the whole max-loss fall, so an account that dies
        # exactly there dies with the stake recovered. Capping a trade so its
        # stop lands on that line is therefore the GOOD death -- the account
        # ends and the hedge pays out at the same price. Letting the stop sit
        # BEYOND it is the bad one: the firm fails the account while the
        # position is still open, the mirror's take profit is never reached,
        # and the hedge goes on running against a dead account.
        #
        # THE DAILY LINE kills the account too, and the hedge has returned
        # only K x the fall so far -- a fraction of the stake. There is no
        # version of hitting it that is worth engineering towards, so a trade
        # that does not fit inside the day's remaining room is REFUSED, not
        # shrunk to fit it. Sizing one to land exactly on the daily line would
        # be aiming at the worst outcome available, and the first slip past it
        # loses the account for a fraction of the sunk cost.
        #
        # Order matters: the fail cap runs FIRST, so the daily gate judges the
        # size that would actually be sent rather than the one that was asked
        # for.
        capped_by = None
        if room["fail"] is not None and base:
            # The PHASE's own line -- `fleet.fail_pct` is the one
            # definition, and phase 2 may carry its own.
            fail_pct = fleet.fail_pct(row, str(phase))
            allowance = base * (float(fail_pct) / 100.0)
            if allowance > 0:
                # **BEING NEAR THE FAIL LINE IS NOT A REASON TO REFUSE**, it
                # is the reason the cap exists. Noted and announced, never
                # acted on. See `proximity_floor`.
                floor = proximity_floor(
                    allowance, policy["fail_proximity_pct"])
                if room["fail"] < floor:
                    verdict["near_fail"] = (
                        f"{room['fail']:,.2f} to the fail line, inside the "
                        f"last {float(policy['fail_proximity_pct'] or 0):g}% "
                        f"of the {allowance:,.2f} max loss ({floor:,.2f}). The "
                        f"stop is sized onto the line, so the hedge pays out "
                        f"at the moment the account would fail")
                fit = cap_to_room(risk_amount, room["fail"], base * (
                    float(_policy_get(policy, "fail_buffer_pct", 0.2)) / 100.0))
                if fit < risk_amount:
                    risk_amount, capped_by = fit, SKIP_NEAR_FAIL

        if room["daily"] is not None and row["daily_start_balance"]:
            # `daily_floor` takes the stricter of the proximity floor and one
            # full loss plus a cushion -- so this refuses both an account
            # trading too near the line and a trade too big for what is left.
            need = daily_floor(row, policy, base, risk_amount)
            if room["daily"] <= need:
                verdict["detail"] = (
                    f"{room['daily']:,.2f} of the day's allowance left and "
                    f"this trade needs {need:,.2f} "
                    f"({risk_amount:,.2f} of risk plus the cushion). NOT "
                    f"sized down to fit: the daily line is a bad place to "
                    f"die -- the hedge has only returned part of the stake by "
                    f"then, and a slip past it loses the account for that "
                    f"fraction. It waits for the day to roll.")
                verdicts.append(skip(SKIP_DAILY_LOCK))
                continue

        # **A CAP SO SMALL THE TERMINAL CANNOT HONOUR IT IS NOT A CAP.**
        # `RiskLots` clamps UP to the broker's minimum lot and says in its own
        # comment that doing so "silently overshoots the risk, and on a prop
        # account that is the failure this whole system exists to avoid". A
        # server that hands down a figure the terminal can only breach has
        # refused nothing. There is no room left worth trading: say so.
        if risk_amount <= 0:
            _left = room["fail"] if room["fail"] is not None else 0.0
            verdict["detail"] = (
                f"{_left:,.2f} to the fail line and the cushion alone is "
                f"wider than that - there is no trade left to size into. "
                f"This, not nearness to the line, is what stops routing on "
                f"the fail side")
            verdicts.append(skip(capped_by or SKIP_NEAR_FAIL))
            continue

        verdict["decision"] = "copy"
        verdict["reason"] = COPY_ON_DUTY
        verdict["capped_by"] = capped_by
        if capped_by:
            wanted = risk_amount_for(row, policy)
            verdict["detail"] = (
                f"sized down from {wanted:,.2f} to {risk_amount:,.2f} so the "
                f"stop lands on "
                + ("the daily line" if capped_by == SKIP_DAILY_LOCK
                   else "the fail line")
                + " rather than past it")
        # **WHAT GOES ON THE WIRE IS A UNIT CONVERSION, NOT A DECISION.**
        # The operator's percent is of the starting balance and a cap is in
        # currency; the terminal multiplies by its own balance. See
        # `wire_risk_pct`.
        verdict["computed_risk_pct"] = wire_risk_pct(risk_amount, balance)
        # Risk in account currency. Turning it into lots needs the symbol's
        # contract specs, which only the terminal has -- so the slave still sizes
        # the order, from a risk figure the server decided. `computed_risk_pct`
        # is the half that travels: it rides out on `/trades/active`, and the
        # slave multiplies it by its own balance and the stop distance.
        #
        # Computed ABOVE the daily gate now, because that gate needs to know how
        # much this trade can lose before it decides whether to send it.
        verdict["computed_volume"] = risk_amount
        # `signal` is None from `forecast`, which asks who WOULD copy the next
        # trade and has no trade to ask about. The ghost column shows who, not
        # at what price, so there is nothing to compute and nothing to show.
        if signal is not None:
            verdict["tp_override"] = trimmed_tp(
                signal, room, phase, verdict["computed_volume"],
                float(policy["target_buffer_pct"] or 0.0), base)
        verdicts.append(verdict)

    # **ONE FACTORY ACCOUNT PER SIGNAL** (v54). Every factory account that
    # survived the safety gates above is a candidate; the routing rule picks
    # exactly one whose need fits the free float, and the rest become skips
    # with the reason named. Before this they ALL copied -- copy-all, the
    # simulator's worst case on a shared float. See `hedge/fleetroute.py`.
    from tradesync.live.hedge import fleetroute
    verdicts = fleetroute.route_signal(conn, verdicts, signal, factory_ids)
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
        v["tp_override"] = None
    return verdicts


def route(conn: sqlite3.Connection, signal_id: int, seq: int) -> dict:
    """Evaluate every account against one signal and record every verdict.

    Skips are written as well as copies. That is the point: a decision table
    with only the copies in it cannot answer "why did A3 not take that trade",
    which is the question the rotation calendar exists to answer.
    """
    policy = current_policy(conn)
    halted = bool(read_risk(conn)["is_halted"])
    # The signal itself, because an evaluation's take profit is trimmed to its
    # own remaining headroom and that needs the entry and the stop.
    signal = conn.execute("SELECT * FROM signal WHERE signal_id=?",
                          (signal_id,)).fetchone()
    verdicts = evaluate(conn, seq, policy, halted, signal,
                        news.guard(conn, policy))

    stamp = now()
    for v in verdicts:
        conn.execute("""
            INSERT INTO routing_decision
                (signal_id, seq, account_id, node_id, decision, reason, phase,
                 seat_index, rotation_offset, computed_volume, computed_risk_pct,
                 tp_override, policy_id, decided_at,
                 factory_need, factory_free, factory_rule, factory_shadow)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(signal_id, account_id) DO NOTHING
        """, (signal_id, seq, v["account_id"], v["node_id"], v["decision"], v["reason"],
              v["phase"], v["seat_index"], v["rotation_offset"], v["computed_volume"],
              v["computed_risk_pct"], v.get("tp_override"),
              policy["policy_id"], stamp,
              v.get("factory_need"), v.get("factory_free"),
              v.get("factory_rule"), v.get("factory_shadow")))
    # The turns pointer, the override, and a signal nobody could take.
    from tradesync.live.hedge import fleetroute
    fleetroute.record(conn, signal_id, verdicts)
    _announce(conn, signal, verdicts)
    conn.commit()

    copies = [v for v in verdicts if v["decision"] == "copy"]
    return {"seq": seq, "evaluated": len(verdicts), "copy": len(copies),
            "skip": len(verdicts) - len(copies), "reasons": _tally(verdicts)}


#: Skips that are the strategy working rather than something to go and fix.
#: An alert per rotation step is how an operator learns to ignore alerts.
QUIET_SKIPS = frozenset({SKIP_RESTING, SKIP_PENDING_LADDER, SKIP_NOT_SEATED,
                         # One factory account per signal: the others not
                         # taking it is routing working, not a fault. A
                         # signal NOBODY took is `factory_missed`, raised
                         # by `fleetroute.record`.
                         "factory_not_chosen", "factory_busy",
                         "factory_float_short", "factory_symbol_cap",
                         "factory_firm_opposite", "factory_float_unknown"})


def _announce(conn: sqlite3.Connection, signal, verdicts: list[dict]) -> None:
    """Say out loud what was refused, and what was sized down.

    **A REFUSAL USED TO BE WRITTEN AND NEVER SPOKEN.** `routing_decision.reason`
    was the only record, rendered in one calendar the operator may not have
    open, while a hedge refusal on the other side of the same trade raises a
    `critical` and reaches the channel. Both halves say "this trade did not
    happen the way you expected"; only one of them said it where anyone was
    listening.

    12 Nov 2026: three master orders in a row were refused with
    `daily_loss_lock`, correctly -- the account was 3,347.04 down on the day
    with 1,652.96 of room and the risk setting asked for 3,218.54. Nothing
    anywhere said so, and the operator's reasonable conclusion was that the
    copier was broken.

    Alerts carry the dedupe key `routing_skipped:<ticket>:<account>`, so a
    standing condition is ONE line per signal per account rather than one per
    poll, and `safety.raise_alert` pushes only the first sighting.
    """
    ticket = None if signal is None else signal["master_ticket"]
    if ticket is None:
        return

    for v in verdicts:
        detail = (v.get("detail") or "").strip()
        account, node = v["account_id"], v["node_id"]

        if v["decision"] == "skip" and v["reason"] not in QUIET_SKIPS:
            label = REASON_LABEL.get(v["reason"], v["reason"])
            safety.raise_alert(
                conn, "routing_skipped", "warn",
                f"#{ticket} not copied to account {account}: {label}"
                + (f" - {detail}" if detail else ""),
                f"routing_skipped:{ticket}:{account}",
                account_id=account, node_id=node,
                detail={"master_ticket": ticket, "reason": v["reason"],
                        "why": detail})

        # **A TRADE THAT WAS SHRUNK IS NOT A TRADE THAT WAS REFUSED**, and
        # the operator has to be told the difference: the order went out, at
        # a size they did not choose, for a reason they would want to know.
        elif v["decision"] == "copy" and v.get("capped_by"):
            near = (v.get("near_fail") or "").strip()
            safety.raise_alert(
                conn, "routing_capped", "warn",
                f"#{ticket} copied to account {account} at a reduced size"
                + (f" - {detail}" if detail else "")
                + (f". {near}" if near else ""),
                f"routing_capped:{ticket}:{account}",
                account_id=account, node_id=node,
                detail={"master_ticket": ticket, "capped_by": v["capped_by"],
                        "risk_amount": v["computed_volume"], "why": detail,
                        "near_fail": near or None})

        # **IN THE LAST SLICE OF THE MAX LOSS AND STILL FULL SIZE.** The cap
        # did not bite because the trade already fitted, so the operator gets
        # no other signal -- and this is the band where the next loss can be
        # the last one. Said once per signal per account, like the rest.
        elif v["decision"] == "copy" and v.get("near_fail"):
            safety.raise_alert(
                conn, "routing_near_fail", "warn",
                f"#{ticket} copied to account {account} close to the fail "
                f"line - {v['near_fail']}",
                f"routing_near_fail:{ticket}:{account}",
                account_id=account, node_id=node,
                detail={"master_ticket": ticket, "why": v["near_fail"],
                        "risk_amount": v["computed_volume"]})

    # **AND THE ONE THAT MATTERS MOST WHEN THERE IS ONE ACCOUNT.** A fleet
    # absorbs a skip -- somebody else takes the trade. A factory running a
    # single lineage does not: if nothing copied, the master traded and the
    # system did nothing, which is the whole thing idle.
    if not [v for v in verdicts if v["decision"] == "copy"]:
        why = ", ".join(sorted({REASON_LABEL.get(v["reason"], v["reason"])
                                for v in verdicts})) or "no account evaluated"
        safety.raise_alert(
            conn, "signal_uncopied", "critical",
            f"#{ticket} was copied by NOBODY - {why}",
            f"signal_uncopied:{ticket}",
            detail={"master_ticket": ticket, "reasons": _tally(verdicts)})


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
    # The guard is exact in the ghost column in a way most of `evaluate` is not:
    # a release is at a published minute, so "these four would sit the next one
    # out for news" is arithmetic on the clock rather than a reading that could
    # have moved by the time the trade arrives.
    guard = news.guard(conn, policy)
    verdicts = evaluate(conn, seq, policy, halted, None, guard)
    copies = [v for v in verdicts if v["decision"] == "copy"]
    return {"seq": seq, "verdicts": verdicts, "copy": len(copies),
            "skip": len(verdicts) - len(copies), "reasons": _tally(verdicts),
            "halted": halted, "news": guard.describe()}


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def routed_instructions(conn: sqlite3.Connection, node_id: str) -> dict[int, dict]:
    """Master tickets this node is cleared to copy, and how to copy each one.

    `{ticket: {"risk_pct": float, "tp": float | None}}`. Two numbers rather than
    one because both are decided per ACCOUNT: the risk off `prop_account`, and
    the take profit off how much this evaluation still needs to pass. `tp` is
    None for "send the master's own", which is every funded account and every
    evaluation not yet in reach of its target.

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

    **`withdrawn_at` is the ONE exception, and it is deliberate rather than a
    filter that happens to hide a row.** The news guard takes an instruction back
    before a restricted release, which is what gets a position out of the market
    in time: the ticket leaves both lists, the slave closes at its own price
    after two confirming polls, and it never comes back for that signal. That the
    withdrawal is an explicit column set by a named actor -- rather than a
    ticket quietly failing a predicate the way the TTL used to -- is the whole
    difference between this and the bug above.
    """
    current_policy(conn)        # raises NoPolicy; an unrouted fleet does not trade
    rows = conn.execute("""
        SELECT s.master_ticket, d.computed_risk_pct, d.tp_override
          FROM routing_decision d
          JOIN signal s USING (signal_id)
         WHERE d.node_id = ? AND d.decision = 'copy' AND s.status = 'open'
           AND d.withdrawn_at IS NULL
           AND (d.delivered_at IS NOT NULL OR s.expires_at > ?)
    """, (node_id, now())).fetchall()
    return {int(r["master_ticket"]): {
                "risk_pct": float(r["computed_risk_pct"] or 0.0),
                "tp": None if r["tp_override"] is None else float(r["tp_override"])}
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
