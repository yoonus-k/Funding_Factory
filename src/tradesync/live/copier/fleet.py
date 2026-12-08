"""Firms, accounts and nodes: who is who.

Phase 2 of docs/plans/copier/production_plan.md. Until now the system knew `Slv_3` and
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
from datetime import datetime, time as dtime, timedelta, timezone

from tradesync.live.guards import safety
from tradesync.live.db import now

# Shared with `tradesync/config/firms/*.yaml` -- these are the columns `firm import`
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
    # Phase 2's own fail line. Live-only because `FirmRules` in the simulator
    # has one evaluation drawdown and `presets._build` raises on a key it has
    # no field for, so it cannot ride in the YAML -- and because the whole
    # reason it exists is that the two phases are not always the same number.
    "eval2_fail_pct",
    "daily_loss_pct", "drawdown_is_trailing", "min_trading_days",
    "consistency_max_day_pct", "news_blackout_minutes", "weekend_holding_allowed",
    "payout_cycle_days", "eval_fee_refundable", "copy_trading_allowed",
    "max_funded_accounts", "max_funded_capital",
    "terms_url", "terms_reviewed_at", "notes",
)

# ---------------------------------------------------------------------------
# WHO OWNS AN ACCOUNT
#
# `prop_account` is SHARED. The ladder's evaluations and the Funding Factory's
# hedged lineages are rows in one table, because `factory.open_lineage` buys its
# challenge through `control.account_add` -- the same call the ladder uses, and
# deliberately so: an account is an account, and a second table would be a
# second set of headroom arithmetic free to disagree with this one.
#
# What differs is WHO DRIVES IT. A factory lineage is driven by the prop agent
# and mirrored by the hedge agent; the copier must never send it a trade, never
# seat it, and never change its phase behind the factory's back -- the pass is
# what re-freezes K, and a phase changed anywhere else leaves the hedge sized
# for a stage the account has already left.
#
# `factory.active_lineage` has always known the discriminator and says so in its
# own docstring: **a factory lineage is an account with a hedge ledger.** That
# rule was written for the factory's direction of travel and was never mirrored
# in the other one, so until v26 the ONLY thing standing between the copier and
# a hedged prop account was `role = 'slave'` in one LEFT JOIN -- the prop agent
# registers as `prop`, so the account came back unbound and was skipped. It
# worked. It is not where a rule like this belongs.
#
# It lives HERE because `router`, `control` and `factory` all import this module
# and it imports none of them. Putting it in `factory` would make
# router -> factory -> control -> router, and this repository has already paid
# once for a cycle broken by a deferred import.
# ---------------------------------------------------------------------------

#: A SQL fragment, for the queries that must exclude these rows wholesale.
#: Correlate it against whatever the surrounding query calls the account, e.g.
#: ``f"WHERE a.account_id NOT IN ({FACTORY_OWNED_IDS})"``.
#: **WHILE the factory is running it, not for ever.** A graduated account
#: goes back to the ladder -- that is the whole shape of the system, and the
#: ledger row it leaves behind is a record rather than a claim. See V39.
FACTORY_OWNED_IDS = ("SELECT account_id FROM hedge_ledger "
                     " WHERE retired_at IS NULL")


def is_factory_account(conn: sqlite3.Connection, account_id: int) -> bool:
    """Is this account a Funding Factory lineage rather than a ladder seat?

    True for a lineage at any point in its life -- running, blown or graduated.
    A SETTLED lineage must answer True too: its hedge ledger is the record of
    what the hedge paid, and the account is retired, not available for seating.
    """
    return conn.execute(
        f"SELECT 1 FROM ({FACTORY_OWNED_IDS}) WHERE account_id=?",
        (account_id,)).fetchone() is not None


def factory_account_ids(conn: sqlite3.Connection) -> set[int]:
    """Every account the factory owns, for a caller annotating a whole list."""
    return {int(r[0]) for r in conn.execute(FACTORY_OWNED_IDS)}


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

    # **AND A FACTORY LINEAGE CANNOT BE BOUND EITHER, for the sharper version of
    # the same reason.** The master refusal above stops a signal SOURCE being
    # mistaken for a destination. This one stops a destination the copier must
    # never reach being handed to it: a factory lineage is driven by the prop
    # agent, which registers as role `prop`, and `evaluate`'s LEFT JOIN wants
    # `slave`. Bind a slave here and that join matches -- seat it, and the
    # copier trades the hedged prop account. The hedge agent is not watching
    # those trades and will not mirror them, so they are naked prop exposure
    # moving the very drawdown arithmetic the hedge is sized against.
    #
    # Here rather than only in `control.node_bind`, because the rule belongs
    # next to the write it protects: `rehearse` reaches this function directly.
    # **BINDING A SLAVE TO A FACTORY ACCOUNT IS NOW HOW YOU TURN COPYING ON,
    # and it used to raise.**
    #
    # The refusal was right while the hedge agent could not see slave-EA
    # fills: a copied trade was naked prop exposure moving the very drawdown
    # the hedge is sized against. With the prop agent on that terminal it
    # sees them -- `roles/prop.py` diffs the whole position set every tick and
    # does not care who opened a position.
    #
    # So the binding IS the switch, and there is no new flag for it: bind a
    # slave and the factory account copies, leave it unbound and
    # `SKIP_NODE_UNBOUND` already means it receives nothing and you trade the
    # terminal by hand. Both modes, one control, and the control is a thing
    # that physically exists.
    #
    # The guard survives as a condition. Binding a slave to an account the
    # prop agent is NOT watching would recreate the original fault exactly,
    # so that is still refused -- and refused here rather than only at
    # routing time, because an operator who has just bound a terminal should
    # be told now, not by a skip row later.
    if is_factory_account(conn, account_id):
        from tradesync.live.hedge import factory          # see `router.evaluate` on the ring
        watching, why = factory.prop_is_watching(conn, account_id)
        if not watching:
            raise ValueError(
                f"account {account_id} belongs to the Funding Factory, and "
                f"{why}. Binding a slave to it now would let the copier trade "
                "an account whose fills nothing is mirroring. Point the prop "
                "agent at this account's terminal first.")

    # **ONE ACCOUNT, ONE TERMINAL -- AND A FORCED BIND HAS TO *MOVE* THE
    # BINDING, NOT ADD A SECOND ONE.** `control.node_bind` refuses a second
    # terminal unless forced, on the grounds that two terminals on one
    # account double every trade. Forcing skipped that check and then called
    # this, which only ever wrote the NEW row -- so the escape hatch produced
    # exactly the state the guard exists to prevent, silently, and the fleet
    # table showed one account bound twice.
    #
    # Measured on 29 Nov 2026: a passed account was re-bound to its new
    # terminal with `force`, and both the live node and the dead one it
    # replaced came back holding account 2.
    #
    # The clear belongs HERE rather than in the caller because this is the
    # one function every path reaches -- the API, the CLI, the rehearsal and
    # the wiring all come through it, and a rule kept beside the write cannot
    # be walked around by a caller that forgot it.
    conn.execute("UPDATE node SET account_id=NULL "
                 "WHERE account_id=? AND node_id<>?", (account_id, node_id))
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
    # **BY `snapshot_id`, NOT BY `ts`.** Two reasons, and the second is the
    # one that matters.
    #
    # `snapshot_id` is AUTOINCREMENT, so it is the order the rows ARRIVED.
    # `ts` comes off the agent's own payload and is only as good as that
    # machine's clock -- both agents currently report a clock skew of about
    # -1,850 ms against this host. "The newest telemetry we have" is a
    # question about arrival, so arrival is what it should be ordered by.
    #
    # And it lets `ix_snapshot_node_ts (node_id, ts)` go. That index existed
    # for this one query; every other `node_id` lookup in the codebase --
    # `executions.last_snapshot`, the node-cache deletes -- already uses
    # `ix_snapshot_latest (node_id, snapshot_id DESC)`, which serves this one
    # identically. Measured on the live database, 8 Nov 2026: 12.16 MB of
    # index, four index writes per row on a table taking 65,000 rows a day,
    # and EXPLAIN QUERY PLAN unchanged for every other query once it is gone.
    latest = conn.execute(
        "SELECT balance, equity, ts FROM account_snapshot WHERE node_id=? "
        "ORDER BY snapshot_id DESC LIMIT 1", (node_id,)).fetchone()
    if latest:
        # AND BINDING IS THE PROOF THE FREEZE WAS WAITING FOR. `touch_account`
        # ignores a snapshot that contradicts freshly-stated books until the
        # account trades, because on the factory's path that snapshot is the
        # previous account's. Here the operator has just said, in as many
        # words, that this terminal IS this account -- so its telemetry is
        # about this account, whatever it reads, and the seed below must land.
        conn.execute("UPDATE prop_account SET books_opened_at=NULL "
                     "WHERE account_id=?", (account_id,))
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

def trading_day(stamp: str, reset_hour_utc: int | None = 0) -> str:
    """Which trading day a timestamp falls in, given the firm's rollover hour.

    A day that starts at hour *H* UTC contains the timestamps from *H* on its
    own date through *H* on the next, so the label is `(t - H hours).date()`.
    At `H = 0` that is the identity and every existing row keeps its meaning,
    which is why this could be switched on without a migration.

    A stamp this cannot parse falls back to its date part rather than raising:
    the daily limit is a guard, and a guard that throws on a malformed clock
    reading stops the fleet for the wrong reason.
    """
    hour = int(reset_hour_utc or 0)
    if not hour:
        return stamp[:10]
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp[:10]
    return (moment - timedelta(hours=hour)).date().isoformat()


def day_window_start(stamp: str, reset_hour_utc: int | None = 0) -> str:
    """When the trading day containing `stamp` began. The mirror of `trading_day`."""
    hour = int(reset_hour_utc or 0)
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp[:10] + "T00:00:00"
    start = (moment - timedelta(hours=hour)).date()
    return (datetime.combine(start, dtime()) + timedelta(hours=hour)).isoformat()


def rekey_the_day(conn: sqlite3.Connection, account_id: int,
                  *, stamp: str | None = None) -> str:
    """Re-label the open day after the firm's rollover HOUR moved, losing nothing.

    **MOVING THE HOUR RE-KEYS THE DAY, AND A RE-KEY IS NOT A RESET.**
    `prop_account.day_rollover_date` is the key `trading_day` computes from
    the hour; change the hour and every live account is suddenly carrying a
    key for a day that no longer exists. The next snapshot sees a rolled day
    and `touch_account` re-anchors `daily_start_balance` to whatever the
    balance is at that instant -- which hands back every loss already taken,
    on the one line that fails an account in a single session.

    `open_a_fresh_day` is not the answer either: it anchors at the balance
    NOW and clears the day's lows, which is the same forgiveness done
    deliberately. It is right for reset books and wrong for this.

    So the window is compared with the account's own history:

      * **the whole day is already inside the new window** -- the books were
        opened after it began, so nothing happened before the new start and
        the anchor and lows describe exactly the right stretch of time. Only
        the label is wrong. Re-key it and keep every figure. EXACT.
      * **the day is flat or ahead** -- nothing has been lost, so there is
        nothing a fresh anchor could forgive. Open it again at the balance.
      * **anything else** -- the day has lost ground that began before the
        new window, and no record here says what the balance was when that
        window opened. Left alone, and the caller is told, because guessing
        is how a breach gets erased. The next natural rollover fixes it.

    Returns "unchanged", "rekeyed", "reopened" or "left".
    """
    stamp = stamp or now()
    row = conn.execute(
        "SELECT a.balance, a.daily_start_balance, a.day_rollover_date, "
        "       a.day_low_balance, a.day_low_equity, a.books_opened_at, "
        "       f.daily_reset_hour_utc "
        "  FROM prop_account a JOIN firm f USING (firm_id) "
        " WHERE a.account_id=?", (account_id,)).fetchone()
    if row is None:
        return "left"
    key = trading_day(stamp, row["daily_reset_hour_utc"])
    if row["day_rollover_date"] == key:
        return "unchanged"

    start = day_window_start(stamp, row["daily_reset_hour_utc"])
    if row["books_opened_at"] and str(row["books_opened_at"]) >= start:
        conn.execute("UPDATE prop_account SET day_rollover_date=?, updated_at=? "
                     " WHERE account_id=?", (key, stamp, account_id))
        return "rekeyed"

    anchor = row["daily_start_balance"]
    lows = [float(v) for v in (row["day_low_balance"], row["day_low_equity"])
            if v is not None]
    worst = min(lows) if lows else None
    flat = (anchor is None or worst is None
            or worst >= float(anchor) - 0.005)
    if flat and row["balance"] is not None:
        open_a_fresh_day(conn, account_id, float(row["balance"]), stamp=stamp)
        return "reopened"
    return "left"


def the_mark(balance, equity) -> float:
    """The figure every failing line is measured on: the WORSE of the two.

    **ONE MARK, OR THE SAME ACCOUNT IS TWO DISTANCES FROM THE SAME LINE.**
    The daily leg has used this since the floating-loss bug; the fail leg used
    `balance` and the Factory tab's lineage card used `equity`, and on 22 Oct
    2026 account 24 sat 3.973% down on balance and 2.216% down on equity -- so
    the fleet table said 5.03% of room to the -9% line and the lineage card
    said 6.78%. A 1.75-point disagreement, which at K 71.70 is 125.76 of
    recovery, about the one number the whole design is checked against.

    The worse of the two is what the firms word their rules on, and it is the
    safe direction in both cases: an open position 3% down has already spent
    that room whatever the balance says, and realised losses do not come back
    because an open trade happens to be in profit.

    A non-positive equity is a MISSING reading, not a real state -- a
    half-built payload would otherwise read as a total wipeout.
    """
    if not equity or float(equity) <= 0:
        return float(balance)
    return min(float(balance), float(equity))


def fail_pct(firm, phase: str) -> float | None:
    """The drawdown, in whole points, that ends THIS phase at THIS firm.

    **ONE DEFINITION, because there were five readers and they have to agree.**
    `fleet.headroom` draws the fleet table's "to fail", `hedger.stage_params`
    sizes K against it, `router` gates on it, `rehearse` simulates it and the
    Firms table shows it. A phase whose fail line is read off a different
    column in any one of those is an account that looks alive in one place and
    dead in another -- which is exactly what happened on 14 Oct when the
    agent's local copy said 10% and the firm row said 9%.

    `eval2_fail_pct` is NULL on every row written before it existed, and NULL
    means "the same line as phase 1" -- which is what the two phases shared
    when there was only one column. So an untouched firm behaves exactly as it
    did, and a firm that publishes different drawdowns for the two phases can
    now say so.
    """
    if phase == "funded":
        return _firm_col(firm, "funded_fail_pct")
    if phase == "eval2":
        own = _firm_col(firm, "eval2_fail_pct")
        if own is not None:
            return own
    return _firm_col(firm, "eval_fail_pct")


# ---------------------------------------------------------------------------
# HOW MUCH OF A FIRM'S ALLOCATION IS IN USE
# ---------------------------------------------------------------------------

def allocation(conn, firm_id: str | None = None) -> list[dict]:
    """Funded capital held at each firm, against that firm's ceiling.

    **THE CEILING IS A DOLLAR FIGURE AND THE SYSTEM ONLY HELD A COUNT.**
    `firm.max_funded_accounts` has been here since v3; what the firms publish
    is a total allocation per trader -- FundedNext at $400,000 -- so nothing
    could answer "how much room is left", which is the question that decides
    whether to buy another evaluation.

    **ONLY FUNDED ACCOUNTS COUNT.** An evaluation is not allocation: the firm
    has committed no capital to it and it is not in the figure the firm caps.
    Counting evaluations would report a ceiling breach on a pipeline of
    challenges that might all fail, which is the ordinary state of this
    architecture.

    **AND `starting_balance`, NOT `balance`.** The allocation is the size of
    the account the firm issued; a funded account up 4% has not been allocated
    4% more capital, and one down 4% has not given any back.

    `over` is the warning and it is only ever that -- see `room` below. A firm
    with no ceiling recorded yields `ceiling: None`, `room: None` and
    `over: False`, because an unstated limit must not read as a breached one.
    """
    sql = """
        SELECT f.firm_id, f.label, f.max_funded_capital AS ceiling,
               f.max_funded_accounts AS max_accounts,
               COALESCE(SUM(CASE WHEN a.phase = 'funded'
                                  AND a.closed_at IS NULL
                                 THEN a.starting_balance ELSE 0 END), 0) AS held,
               COALESCE(SUM(CASE WHEN a.phase = 'funded'
                                  AND a.closed_at IS NULL
                                 THEN 1 ELSE 0 END), 0) AS accounts
          FROM firm f
          LEFT JOIN prop_account a ON a.firm_id = f.firm_id
    """
    args: tuple = ()
    if firm_id is not None:
        sql += " WHERE f.firm_id = ?"
        args = (firm_id,)
    sql += " GROUP BY f.firm_id ORDER BY f.firm_id"

    out = []
    for row in conn.execute(sql, args):
        ceiling = row["ceiling"]
        ceiling = None if ceiling is None else float(ceiling)
        held = float(row["held"] or 0.0)
        out.append({
            "firm_id": row["firm_id"], "label": row["label"],
            "held": held, "accounts": int(row["accounts"] or 0),
            "ceiling": ceiling,
            "max_accounts": row["max_accounts"],
            "room": None if ceiling is None else ceiling - held,
            "pct": None if not ceiling else round(held / ceiling * 100.0, 1),
            "over": bool(ceiling is not None and held > ceiling),
        })
    return out


def allocation_warning(conn, firm_id: str, adding: float = 0.0) -> str | None:
    """One line about this firm's ceiling, or None when there is nothing to say.

    **IT WARNS AND NEVER REFUSES, and that is a decision rather than a
    shortcut.** The firm's own allocation page is the authority;
    `max_funded_capital` is a copy of it typed by hand, and a copy that can
    block a purchase the firm has already approved is worse than no copy. The
    same reasoning `firm.daily_loss_pct` follows against
    `policy.daily_proximity_pct`: record the firm's rule faithfully, act on
    your own margin, and never let the record overrule the firm.

    `adding` is for a caller asking BEFORE it writes the row -- a form
    previewing the purchase. **A caller that has already inserted must leave it
    at 0**, or the new account is counted twice and the warning fires one
    account early: `control.account_add` passed `start` here and a fourth
    $100k account on a $400k ceiling announced $500,000.
    """
    rows = allocation(conn, firm_id)
    if not rows:
        return None
    row = rows[0]
    if row["ceiling"] is None:
        return None
    after = row["held"] + max(0.0, float(adding or 0.0))
    if after <= row["ceiling"]:
        return None
    return (f"{row['firm_id']} allows {row['ceiling']:,.0f} of funded "
            f"allocation per trader; this would make {after:,.0f}. "
            f"Recorded, not refused -- check the firm's own allocation page.")


def _firm_col(firm, name: str):
    """A column that may not exist on this row object, let alone be set."""
    try:
        return firm[name]
    except (IndexError, KeyError, TypeError):
        return None


def touch_account(conn: sqlite3.Connection, account_id: int, balance: float,
                  equity: float, stamp: str) -> None:
    """Fold a telemetry tick into the account's cached state.

    Also rolls `daily_start_balance` at the firm's own rollover hour, which is
    what its daily loss limit is measured against. `firm.daily_reset_hour_utc`
    was a column nothing read -- the roll happened at midnight UTC, and around
    the boundary the day was wrong in both directions: a loss taken at 23:00 UTC
    counted against yesterday's allowance for a firm whose day had already
    started, and the fresh allowance arrived hours late.

    THE ANCHOR IS THE WORSE CASE FOR THE TRADER, which is the higher of balance
    and equity at the roll. A position carried across the boundary makes those
    two differ, and the firms word the rule on the figure that gives the trader
    the LEAST room: FundedNext measures the day from balance or equity,
    whichever is higher. Anchoring on balance alone while equity sat above it
    quietly handed back the floating profit as extra daily allowance -- room the
    firm never granted, on the one line that fails an account in a single
    session.

    AND IT KEEPS THE DAY'S LOW WATER MARK. `balance` and `equity` are the last
    tick; the daily limit is breached by the WORST tick, and once that has
    passed nothing else on the row remembers it. The pair below is rolled by
    this same code at this same hour, so there is exactly one definition of when
    the day turns over.
    """
    row = conn.execute(
        "SELECT a.starting_balance, a.peak_balance, a.trough_balance, "
        "       a.daily_start_balance, a.day_rollover_date, a.max_drawdown_pct, "
        "       a.day_low_balance, a.day_low_equity, a.balance AS books, "
        "       a.books_opened_at, "
        "       f.daily_reset_hour_utc "
        "  FROM prop_account a JOIN firm f USING (firm_id) WHERE a.account_id=?",
        (account_id,)).fetchone()
    if row is None:
        return

    # **A BALANCE CANNOT MOVE WITHOUT A TRADE.** A snapshot that disagrees with
    # books nothing could have changed is not about this account -- it is the
    # terminal still showing the previous one, in the minutes between buying a
    # challenge and resetting the demo. Folding it in is how a new eval1 got
    # its day anchored at the blown attempt's 91,058 and then read "TODAY'S
    # GAIN +8,942.00, today's limit 14.82%" once the demo came back to 100,000.
    #
    # Ignored ENTIRELY, not just for the anchor: the peak and the day's low are
    # MAX/MIN accumulators, so one tick from the wrong account is permanent.
    # The heartbeat is a separate row, so an ignored snapshot does not make the
    # agent look dead; `factory.daily_room` reports `awaiting_broker` so the
    # operator can see that the figures on screen are the opening books rather
    # than a reading.
    if (row["books_opened_at"] and row["books"] is not None
            and abs(balance - float(row["books"])) > 0.005
            and books_are_unproven(conn, account_id, row["books_opened_at"])):
        # SAY WHAT IS BEING IGNORED. A freeze nobody can see is indistinguish-
        # able from an account that is simply fine, and an agent pointed at the
        # wrong terminal would sit behind a healthy-looking card for ever. This
        # is the one fact the operator can act on.
        conn.execute("UPDATE prop_account SET unproven_reading=?, updated_at=? "
                     "WHERE account_id=?", (balance, stamp, account_id))
        return

    # A NON-POSITIVE EQUITY IS A MISSING READING, not a real state -- the same
    # rule `headroom` applies. The column is nullable, telemetry fills it, and a
    # zero arriving from a half-built payload would otherwise set a low of 0 and
    # read as a total wipeout for the rest of the day.
    mark = balance if not equity or equity <= 0 else equity

    today = trading_day(stamp, row["daily_reset_hour_utc"])
    rolled = row["day_rollover_date"] != today
    daily_start = row["daily_start_balance"]
    low_bal, low_eq = row["day_low_balance"], row["day_low_equity"]
    if rolled or daily_start is None:
        daily_start = max(balance, mark)
        low_bal, low_eq = None, None        # a new day has no low yet

    low_bal = balance if low_bal is None else min(low_bal, balance)
    low_eq = mark if low_eq is None else min(low_eq, mark)

    peak = max(row["peak_balance"] or balance, balance)
    trough = min(row["trough_balance"] or balance, balance)
    drawdown = (peak - balance) / peak if peak else 0.0

    conn.execute("""
        UPDATE prop_account
           SET balance=?, broker_balance=?, equity=?, peak_balance=?, trough_balance=?,
               daily_start_balance=?, day_rollover_date=?,
               day_low_balance=?, day_low_equity=?, unproven_reading=NULL,
               max_drawdown_pct=MAX(max_drawdown_pct, ?), updated_at=?
         WHERE account_id=?
    """, (balance, balance, equity, peak, trough, daily_start, today,
          low_bal, low_eq, max(0.0, drawdown), stamp, account_id))


def open_a_fresh_day(conn: sqlite3.Connection, account_id: int,
                     balance: float, *, stamp: str | None = None) -> None:
    """Start the daily window again at `balance`. For reset books, not a new day.

    **A PHASE RESET IS NOT A LOSS, and it was being reported as one.** When a
    lineage passes a stage, `factory.advance` writes the next stage's starting
    balance over the books and the daily anchor with it -- then set
    `day_rollover_date = NULL` to have `touch_account` re-anchor on the next
    snapshot. The trouble is WHOSE snapshot that is: the broker account has not
    been reset yet, so the first tick after the advance carries the OLD stage's
    closing balance, and `touch_account` dutifully anchored the fresh stage's
    day to it.

    16 Oct 2026, account 16: eval1 passed at 110,188 and was advanced at
    13:43:24. The next tick anchored the day at 110,188; the operator then put
    the demo back to 100,000 for eval2; and the guard read 10,188 gone, 9.25% of
    the day, past a 5% line -- a critical, on a brand-new stage that had not
    placed a trade. `/health` went to `degraded` on it.

    So the caller that KNOWS the figure states it, rather than nulling the date
    and hoping the next tick agrees. `day_low_*` go with it: they are the day's
    worst point, `touch_account` only resets them when the date rolls, and a low
    carried over from the stage before is a loss attributed to an account that
    has not traded. The day's key comes from the firm's own rollover hour --
    there is one definition of when a day starts and this is not a second one.
    """
    stamp = stamp or now()
    row = conn.execute(
        "SELECT f.daily_reset_hour_utc FROM prop_account a JOIN firm f "
        "USING (firm_id) WHERE a.account_id=?", (account_id,)).fetchone()
    if row is None:
        return
    # `books_opened_at` is what makes the next snapshot answerable: see
    # `books_are_unproven`. Stating the books and then believing the first tick
    # that contradicts them is how all three of the bugs above happened.
    conn.execute(
        "UPDATE prop_account SET daily_start_balance=?, day_rollover_date=?, "
        "day_low_balance=?, day_low_equity=?, books_opened_at=?, "
        "unproven_reading=NULL, updated_at=? WHERE account_id=?",
        (balance, trading_day(stamp, row["daily_reset_hour_utc"]),
         balance, balance, stamp, stamp, account_id))


def books_are_unproven(conn: sqlite3.Connection, account_id: int,
                       books_opened_at: str | None) -> bool:
    """True while nothing has happened that could have moved these books.

    A trade is the only thing that moves a balance, so a trade is what makes a
    reported balance believable. `opened_at > books_opened_at` and not simply
    "has this account ever traded", because `factory.advance` reopens the books
    on an account that has a whole stage of pairs behind it.

    Both tables, because the factory and the ladder record a fill in different
    places: the factory writes a `hedge_position` for every prop fill it sees
    (pending, held and refused included -- any of them means an order reached
    the market), and the copier writes an `execution`.
    """
    if not books_opened_at:
        return False
    for table in ("hedge_position", "execution"):
        try:
            hit = conn.execute(
                f"SELECT 1 FROM {table} WHERE account_id=? AND opened_at > ? "
                f"LIMIT 1", (account_id, books_opened_at)).fetchone()
        except sqlite3.OperationalError:        # a build without that table
            continue
        if hit:
            return False
    return True


# A prop_account row with the peak its hedge tracks, for `fail_line`.
ACCOUNT_WITH_LINE = ("SELECT a.*, hl.dd_peak FROM prop_account a LEFT JOIN hedge_ledger hl ON hl.account_id = a.account_id AND hl.retired_at IS NULL AND hl.stage = a.phase")

_DD_KIND_COLUMN = {"eval1": "eval1_dd_kind", "eval2": "eval2_dd_kind",
                   "funded": "funded_dd_kind"}


def dd_kind(firm, phase: str) -> str:
    """static / eod / close / intraday for THIS phase. The per-phase column
    first; phase 2 falls back to phase 1's; a firm that only has the old
    "trailing" flag reads as intraday. `hedger.dd_kind` is this function."""
    v = column(firm, _DD_KIND_COLUMN.get(phase, ""))
    if v is None and phase == "eval2":
        v = column(firm, "eval1_dd_kind")
    v = str(v or "").strip().lower()
    if v in ("static", "eod", "close", "intraday"):
        return v
    return "intraday" if column(firm, "drawdown_is_trailing") else "static"


def fail_line(account, firm, phase: str, pct: float | None = None
              ) -> tuple[float, bool]:
    """**THE FAIL LINE, as a balance, and whether it trails.** One definition.

    Nothing stores the line; it is worked out from the firm's CURRENT rule
    every time, so editing the firm moves it at once. Static: start x
    (1 - pct). Trailing: the peak less the firm's fixed amount (start x pct),
    stopping at the starting balance when the firm says it does
    (`dd_stops_at_start`, the default), never below the static line. The
    peak is the one the firm trails: for a factory account the hedge
    ledger's `dd_peak` (end of day, each close or intraday, moved by
    `hedger.restrike_check`), carried on the row; else the balance peak.
    """
    base = float(column(account, "starting_balance") or 0.0)
    pct = fail_pct(firm, phase) if pct is None else pct
    pct = float(pct or 0.0)
    static = base * (1 - pct / 100.0)
    trailing = dd_kind(firm, phase) != "static"
    if not trailing:
        return static, False
    peak = float(column(account, "dd_peak") or column(account, "peak_balance")
                 or base)
    line = peak - base * pct / 100.0
    stops = column(firm, "dd_stops_at_start")
    if stops is None or int(stops):
        line = min(line, base)
    return max(line, static), True


def headroom(account: sqlite3.Row, firm: sqlite3.Row) -> dict:
    """How far this account is from each line that matters, from the firm's numbers.

    Every figure is a *distance in account currency*, positive meaning room left.
    `None` means the firm has not declared that rule, which is different from
    "no room" and must not be rendered as zero.
    """
    balance = account["balance"]
    if balance is None:
        # EVERY KEY, or a caller reading headroom()["target_pct"] raises on
        # exactly the account this branch exists for -- one that has never
        # reported. A missing key and a null are not the same absence.
        return {"target": None, "fail": None, "daily": None, "daily_basis": None,
                "target_pct": None, "fail_pct": None, "daily_pct": None,
                "target_rule_pct": None, "fail_rule_pct": None,
                "daily_rule_pct": None, "balance_pct": None}

    phase = account["phase"]
    base = account["starting_balance"]
    if phase == "eval1":
        target_pct = firm["eval_p1_target_pct"]
    elif phase == "eval2":
        target_pct = firm["eval_p2_target_pct"]
    else:
        # **ONLY THE FUNDED TARGET IS THE OPERATOR'S TO CHOOSE.** An
        # evaluation's target is the firm's rule -- you do not decide when you
        # pass -- so an override there would be a number with no authority
        # behind it. A payout is the opposite: `funded_lock_pct` is the
        # operator's own answer to "how much before I withdraw", and what it
        # has to cover is THIS lineage's sunk cost. See `hedger.payout_plan`.
        #
        # NULL means the firm's figure, which is every account that has not
        # been given one, so this resolves to the old behaviour untouched.
        chosen = (account["payout_target_pct"]
                  if "payout_target_pct" in account.keys() else None)
        target_pct = firm["funded_lock_pct"] if chosen is None else chosen
    # Each phase's OWN line -- see `fail_pct`. The local name shadows the
    # function deliberately nowhere else in this file.
    phase_fail_pct = fail_pct(firm, phase)

    # **ONE FAIL LINE.** `fail_line` is the only place it is worked out, and
    # the factory card reads it too. It was computed twice: here from a single
    # "trails?" flag (set when ANY stage trails, so a static evaluation on a
    # firm whose funded stage trails was measured from its peak) as
    # peak x (1 - pct), and in the factory as peak - start x pct.
    line, trailing = fail_line(account, firm, phase, phase_fail_pct)
    # The share is still taken against the peak on a trailing line.
    fail_from = (column(account, "peak_balance") or base) if trailing else base

    # THE DAILY LEG IS MEASURED ON THE WORSE OF BALANCE AND EQUITY, and used to
    # be measured on balance alone. Every firm that publishes a daily loss rule
    # counts floating P&L against it -- an open position 3% down has already
    # spent 3% of the day's allowance, whatever the balance still says. On
    # balance alone our figure read healthier than the firm's for exactly as
    # long as a position stayed open, which is the whole window in which the
    # decision to send another one gets made. The other two lines stay on
    # THE FAIL LEG IS MEASURED THE SAME WAY -- see `the_mark`. It used to be
    # balance alone, which reads healthier than the firm does for exactly as
    # long as a losing position stays open: the window in which the decision
    # to send another one gets made. Only the TARGET stays on balance, because
    # a target is claimed on a close and floating profit claims nothing.
    #
    # AND IT IS A DISTANCE TO A FIXED PRICE. The floor is set when the day
    # opens and does not move, so an account that has banked a closed gain
    # today is further from it than the firm's percentage -- 4% banked against
    # a 5% rule is 9% of room, and `daily_pct` will read 9 beside a
    # `daily_rule_pct` of 5. That is not a bug in the share; it is the room the
    # day earned. `factory.daily_room` computes the same floor and reports the
    # same figure, which it did not always: it reported `allowance - lost`, and
    # the two halves of the page disagreed.
    daily = None
    if firm["daily_loss_pct"] is not None and account["daily_start_balance"]:
        # The allowance is a percent of the INITIAL balance; the day's opening
        # balance is the level it is measured down from. See `daily_allowance`.
        daily_floor = account["daily_start_balance"] - (daily_allowance(
            column(account, "starting_balance"), firm["daily_loss_pct"]) or 0.0)
        # **THE DAILY LINE IS MEASURED ON EQUITY, NOT ON `the_mark`.**
        #
        # `touch_account` anchors the day at the HIGHER of balance and equity
        # -- deliberately, because that is how the firms word it and it is
        # the reading that gives the trader least room. This then measured
        # the current point with `the_mark`, which is the LOWER of the two.
        # Anchor on the max, measure on the min, and an account that merely
        # carries an open WINNER across the rollover is instantly reported as
        # having lost exactly its floating profit -- with no trade, at the
        # second of the roll.
        #
        # 4 Nov 22:00:02, the moment the day turned. Four ladder accounts
        # holding profitable positions whose master had already closed:
        #
        #   acct 1  anchor 100,779.32 (= its equity)   balance 92,685.82
        #           floor  95,779.32   mark 92,685.82  ->  -3,093.50  LOCKED
        #   acct 3  anchor 102,447.14                  balance 94,544.95
        #           floor  97,447.14   mark 94,544.95  ->  -2,902.19  LOCKED
        #
        # Both were UP on the day in the only terms the rule is written in.
        # Every firm that publishes a daily loss limit measures it on the sum
        # of closed trades AND the floating P&L of open ones -- that is
        # equity -- and the anchor above already assumes it. Measuring the
        # two ends of one subtraction on different bases is the whole bug.
        #
        # `the_mark` is still right for the FAIL line below: overall
        # drawdown is a high-water-mark rule and a realised loss does not
        # come back because an open trade happens to be in profit. The daily
        # rule is a difference between two points in one day, and both points
        # have to be the same kind of number.
        #
        # A non-positive equity is a MISSING reading, not a real state -- the
        # column is nullable, only telemetry fills it, and a zero from a
        # half-built payload would read as a wipeout and lock a healthy
        # account through `safety.check_limits`. Balance is the fallback.
        equity_now = column(account, "equity")
        day_mark = (balance if not equity_now or float(equity_now) <= 0
                    else float(equity_now))
        daily = day_mark - daily_floor

    target = base * (1 + target_pct / 100.0) - balance
    fail = the_mark(balance, column(account, "equity")) - line

    # **A DISTANCE IN DOLLARS DOES NOT SAY HOW MUCH ROOM IS LEFT, and every one
    # of these rules is published by the firm as a percentage.** $5,795 is a
    # comfortable margin on a $250k account and nearly dead on a $25k one, and
    # the fleet table had no column that could tell those two rows apart.
    #
    # So each distance is also expressed against the base ITS OWN rule is
    # measured from -- three different denominators, which is the whole reason
    # this is computed here and not in the browser:
    #
    #   target  from `starting_balance`, because the firm states the target
    #           as a percent of it.
    #   fail    from `fail_from` -- the PEAK on a trailing firm, the starting
    #           balance on a static one. Dividing a trailing account's room by
    #           its starting balance overstates it by exactly the profit it has
    #           made, on the one line you least want to be wrong about.
    #   daily   from `daily_start_balance`, the day's own opening figure. That
    #           is neither the starting balance nor last night's close once a
    #           phase reset has landed in between.
    #
    # The firm's own published number rides along beside each share, so a cell
    # can say "5.8% of 10%" instead of leaving the reader to remember the rule.
    # `None` still means the firm has not declared it, which is not zero.
    def share(distance, of):
        return None if distance is None or not of else round(distance / of * 100.0, 2)

    return {
        "target": target,
        "fail": fail,
        "daily": daily,
        "target_pct": share(target, base),
        "fail_pct": share(fail, fail_from),
        "daily_pct": share(daily, column(account, "daily_start_balance")),
        "target_rule_pct": target_pct,
        "fail_rule_pct": phase_fail_pct,
        "daily_rule_pct": column(firm, "daily_loss_pct"),
        # Where the account IS, rather than how far it has to fall. The one
        # figure here that is not a distance to a line.
        "balance_pct": share(balance - base, base),
        # When the day rolls, spelled out, because the firm's hour and midnight
        # UTC are different windows and an unlabelled approximation is a lie.
        "daily_basis": None if daily is None else _daily_basis(firm),
    }


def column(row, name: str, default=None):
    """Read a column that a given query may or may not have selected.

    Public, because `factory.daily_room` is handed the same rows from the same
    four places and needs the same answer.

    `headroom` is called with rows from four different SELECTs -- `fleet_view`,
    the router's join, `safety.check_limits` and the account list -- and a
    `sqlite3.Row` raises IndexError on a name it does not carry rather than
    returning None. A missing column means "this caller did not ask for it",
    which is not the same as "it is null", but for every optional field here the
    safe reading is the same: fall back to the rule that ignores it.
    """
    try:
        value = row[name]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def _daily_basis(firm) -> str:
    hour = int(column(firm, "daily_reset_hour_utc", 0) or 0)
    return "utc_midnight" if hour == 0 else f"utc_{hour:02d}00"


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

def daily_allowance(starting_balance: float | None,
                    pct: float | None) -> float | None:
    """What a day may lose, in money. **A PERCENT OF THE INITIAL BALANCE.**

    Not of the day's opening balance, which is what this used to compute in
    three separate places. The two agree whenever a day opens exactly at the
    starting balance -- which is every day the live fleet has had so far, and
    is why it went unnoticed -- and they diverge the moment one does not:

        a funded account whose day opens at 110,000
          ours, before:  110,000 x 5%  =  5,500
          FTMO's:        100,000 x 5%  =  5,000

    500 of room reported that the firm does not grant, on the one line that
    can kill an account inside a single session. The firm publishes it as a
    percent of the initial balance with the day's opening balance as the
    reference LEVEL only, and the level is `floor = day_open - allowance`,
    which is unchanged.

    Here, and not in each caller, because it was in three callers and a fourth
    in the simulator, and three of them would have been fixed.
    """
    if not starting_balance or pct is None:
        return None
    return float(starting_balance) * float(pct) / 100.0


def bankroll(conn: sqlite3.Connection, firm_ids: tuple[str, ...] | None = None,
             ) -> dict:
    """Fees out, payouts in, capital in, and what is left to spend.

    **`net` and `available` are two different questions and this used to answer
    only half of one of them.** `net` is the STRATEGY's result -- what the whole
    thing earned less what it cost -- and says nothing about whether you can
    afford the next evaluation. `available` is the BUDGET: the capital you put
    in, less what you took back out, plus what the strategy returned. An
    operator deciding whether to buy another $100K account is asking the second
    question, and before v12 there was no deposit to ask it against.

    THREE BALANCES, NOT ONE (v25). Money in this system sits in one of three
    places and the old two-number answer could not tell them apart:

      * `available`         -- cash you can spend, in the bank or on a card
      * `in_hedge_accounts` -- capital sitting at the hedge broker as float
      * the prop accounts   -- NOT HERE. That money is the firm's until a
                               payout clears; counting it would report a
                               fortune on evaluations that could all fail.

    Before this, the factory's half of the ledger did not exist: the $3,000 that
    capitalises a hedge account had never been recorded as going anywhere and
    the $1,201.87 it earned was in `hedge_position` and nowhere else. This
    endpoint reported **-536.24 available on a -100% ROI** while the factory's
    two attempts had in fact netted +1.87.

    So:

        available         = deposits - withdrawals + payouts + refunds
                            + hedge withdrawals - fees paid from the bankroll
                            - hedge funding + adjustments
        in_hedge_accounts = hedge funding - hedge withdrawals
                            - fees paid out of a hedge account
                            + realised hedge P&L
        net               = payouts + refunds + hedge P&L - every fee

    `in_hedge_accounts` is the one figure here that reads a table other than
    `cash_flow`, because a hedge account's balance is funding plus what it
    earned -- and what it earned is in `hedge_position`. It should equal the
    sum of the brokers' own balances; `factory.reconcile` is what says whether
    it does.

    `firm_ids` scopes the whole answer to one experiment. The ladder and the
    hedge factory have always shared this table -- five August fees and a
    $3,500 deposit the hedge system never spent or earned -- so the Factory tab
    asks for its own firms and the Money tab asks for everything.

    Deliberately not `net_equity`: the simulator's headline number double-counts
    each payout (it lands in the bankroll AND in the locked total) and is not a
    cash figure. These are.
    """
    where, args = "", []
    if firm_ids:
        marks = ",".join("?" * len(firm_ids))
        # A row is this experiment's if its firm says so, OR if it names a
        # hedge account -- hedge accounts exist only for the factory, so a
        # funding or a withdrawal needs no firm to be placed.
        #
        # It used to keep every capital row that carried no firm, on the
        # grounds that a deposit is not FOR anything. That pulled the ladder's
        # August deposit into the factory's view, which is the opposite of what
        # scoping it was for. Capital meant for one experiment is TAGGED with
        # its firm; capital that is not tagged is nobody's in particular and
        # shows only in the unscoped total.
        where = (f" WHERE (firm_id IN ({marks}) OR hedge_account_id IS NOT NULL)")
        args = list(firm_ids)
    rows = conn.execute(
        "SELECT kind, SUM(amount) AS total, COUNT(*) AS n, "
        "       SUM(CASE WHEN hedge_account_id IS NOT NULL THEN amount ELSE 0 END)"
        "         AS from_hedge "
        f"FROM cash_flow{where} GROUP BY kind", args).fetchall()
    by_kind = {r["kind"]: {"total": round(r["total"], 2), "count": r["n"]}
               for r in rows}
    hedge_side = {r["kind"]: round(r["from_hedge"] or 0.0, 2) for r in rows}

    def total_of(*kinds: str) -> float:
        return sum(v["total"] for k, v in by_kind.items() if k in kinds)

    deposited = total_of("deposit")
    withdrawn = -total_of("withdrawal")
    # A chargeback is money taken back off you, so it spends like a fee.
    fees = -total_of("eval_fee", "chargeback")
    # ...but a fee CHARGED TO A HEDGE ACCOUNT was paid out of the float, not out
    # of the bankroll. It is still a fee -- it still counts against `net` -- and
    # it must not be subtracted from `available` as well, or paying for an
    # evaluation out of Exness would show up as money leaving twice.
    fees_from_hedge = -(hedge_side.get("eval_fee", 0.0)
                        + hedge_side.get("chargeback", 0.0)) or 0.0
    fees_from_bankroll = round(fees - fees_from_hedge, 2)
    payouts = total_of("payout", "fee_refund")
    adjustments = total_of("adjustment")
    hedge_funded = -total_of("hedge_funding")
    hedge_withdrawn = total_of("hedge_withdrawal")

    pnl_where, pnl_args = "", []
    if firm_ids:
        marks = ",".join("?" * len(firm_ids))
        pnl_where = (" WHERE account_id IN (SELECT account_id FROM prop_account "
                     f"WHERE firm_id IN ({marks}))")
        pnl_args = list(firm_ids)
    # **ONLY A SETTLED PAIR HAS A RESULT.** This summed every row in the
    # table, whatever state it was in -- and a REFUSED pair is a hedge that
    # was never placed. The live box has one carrying +5.28 under the note
    # "send failed: AutoTrading disabled by client (retcode 10027)": an order
    # the broker rejected cannot have made five dollars, so that figure was
    # never money. It was nevertheless being counted into `net` and into
    # `total`, which is the page's answer to "where is everything".
    #
    # ATTRIBUTABLE AND NOT. `in_hedge_accounts` is money sitting at a named
    # broker account, so it can only count pairs that know which account
    # carried them. A settled pair from before the account registry existed
    # does not, and it is reported on its own rather than added to a float it
    # cannot be in.
    settled = "state = 'closed'"
    pnl = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN hedge_account_id IS NOT NULL "
        "            THEN realised_pnl - exec_cost END), 0) known, "
        "       COALESCE(SUM(CASE WHEN hedge_account_id IS NULL "
        "            THEN realised_pnl - exec_cost END), 0) unknown "
        f"FROM hedge_position{pnl_where}"
        f"{' AND ' if pnl_where else ' WHERE '}{settled}", pnl_args).fetchone()
    hedge_pnl = round(float(pnl["known"]), 2)
    hedge_pnl_unattributed = round(float(pnl["unknown"]), 2)

    # WHAT IS STILL IN FLIGHT. A fee is paid the day a challenge is bought and
    # the hedge earns it back over the weeks that follow, so `net` on its own
    # reads as a loss for the whole of every attempt: with 13 and 14 settled at
    # +1.87 between them and 15 just purchased, it says -598.13 and -33% -- a
    # true figure that describes nothing anybody did.
    #
    # So the fees sunk into attempts that have NOT settled are reported
    # separately, and `net_settled` is the question people mean by "is this
    # working": what the finished attempts came to.
    open_where = " WHERE a.closed_at IS NULL"
    open_args: list = []
    if firm_ids:
        marks = ",".join("?" * len(firm_ids))
        open_where += f" AND a.firm_id IN ({marks})"
        open_args = list(firm_ids)
    running = conn.execute(f"""
        SELECT COALESCE(SUM(-c.amount), 0) fees,
               COUNT(DISTINCT a.account_id) n
          FROM prop_account a
          JOIN hedge_ledger l USING (account_id)
          LEFT JOIN cash_flow c ON c.account_id = a.account_id
                               AND c.kind IN ('eval_fee','chargeback')
        {open_where}""", open_args).fetchone()
    committed = round(float(running["fees"]), 2)

    available = (deposited - withdrawn + payouts + hedge_withdrawn
                 - fees_from_bankroll - hedge_funded + adjustments)
    in_hedge = hedge_funded - hedge_withdrawn - fees_from_hedge + hedge_pnl
    net = payouts + hedge_pnl + hedge_pnl_unattributed - fees
    # The finished attempts only. An attempt that is still running has had its
    # fee paid and has returned nothing yet, by construction.
    net_settled = round(net + committed, 2)
    return {
        "net": round(net, 2),
        "available": round(available, 2),
        "in_hedge_accounts": round(in_hedge, 2),
        # What the operator is worth inside this system: spendable plus float.
        # Prop balances are excluded for the reason in the docstring.
        "total": round(available + in_hedge + hedge_pnl_unattributed, 2),
        "deposited": round(deposited, 2),
        "withdrawn": round(withdrawn, 2),
        "fees_paid": round(fees, 2),
        "fees_from_bankroll": fees_from_bankroll,
        "fees_from_hedge": round(fees_from_hedge, 2),
        "received": round(payouts, 2),
        "hedge_funded": round(hedge_funded, 2),
        "hedge_withdrawn": round(hedge_withdrawn, 2),
        "hedge_pnl": hedge_pnl,
        "hedge_pnl_unattributed": hedge_pnl_unattributed,
        "net_settled": net_settled,
        "committed": committed,
        "attempts_running": int(running["n"] or 0),
        "adjustments": round(adjustments, 2),
        "fee_count": by_kind.get("eval_fee", {}).get("count", 0),
        # ON THE SETTLED ATTEMPTS, both halves of it. Dividing a net that
        # carries an unfinished attempt's fee by a fee total that also carries
        # it gave -33% for a system whose two finished attempts came to +0.16%.
        "roi_pct": (round(net_settled / (fees - committed) * 100.0, 2)
                    if fees - committed > 0 else None),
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
        SELECT c.flow_id, c.account_id, c.hedge_account_id, c.firm_id, c.kind,
               c.amount, c.currency, c.at_ts, c.reference, c.entered_by, c.note,
               a.label AS account_label,
               COALESCE(h.label, h.broker_login) AS hedge_label
          FROM cash_flow c
          LEFT JOIN prop_account a USING (account_id)
          LEFT JOIN hedge_account h USING (hedge_account_id)
         ORDER BY c.at_ts DESC, c.flow_id DESC
         LIMIT ?
    """, (limit,)).fetchall()
    running = bankroll(conn)["available"]
    out = []
    for row in rows:
        entry = dict(row)
        entry["running"] = round(running, 2)
        # A FEE PAID OUT OF A HEDGE ACCOUNT NEVER TOUCHED `available`, so
        # walking it back would leave every older row in this list wrong by the
        # fee. The running figure answers "what could I spend after this", and
        # money that left a broker's float was never in that number.
        paid_from_float = (row["hedge_account_id"] is not None
                           and row["kind"] in ("eval_fee", "chargeback"))
        entry["paid_from_hedge"] = paid_from_float
        if not paid_from_float:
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
               f.eval2_fail_pct,
               f.funded_lock_pct, f.funded_fail_pct, f.min_trading_days, f.eval_fee,
               f.daily_reset_hour_utc,
               f.eval1_dd_kind, f.eval2_dd_kind, f.funded_dd_kind, f.dd_stops_at_start, hl.dd_peak,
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
          -- The peak a factory account's hedge trails from: `fail_line`.
          LEFT JOIN hedge_ledger hl ON hl.account_id = a.account_id AND hl.retired_at IS NULL AND hl.stage = a.phase
          {where}
         ORDER BY a.firm_id, a.account_id
    """).fetchall()

    # The signal a rung is measured against. Spelt out rather than calling
    # `router.current_seq`, because `router` imports THIS module and the cycle
    # would be the cure being worse: one line of SQL against one column beats a
    # deferred import to reach a one-line function.
    next_seq = int(conn.execute(
        "SELECT COALESCE(MAX(seq), -1) + 1 FROM signal").fetchone()[0])

    # ONE QUERY, NOT ONE PER ROW. The page needs to know which of these the
    # ladder may operate and which belong to the factory, because the answer
    # changes the row's actions -- and a per-row `is_factory_account` would be
    # N queries to learn a fact that is one small set.
    owned = factory_account_ids(conn)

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
            # SEATED IS NOT THE SAME AS TRADING, and the table could not say so.
            # An account whose rung has not come up is bound, online, showing a
            # seat, and copying nothing -- which read as a fault in the copier
            # rather than as the ladder doing its job. Derived here for the same
            # reason `awaiting_pass` is: the browser should not be re-deriving a
            # routing rule from two numbers.
            "awaiting_rung": (row["seat_index"] is not None
                              and row["start_seq"] is not None
                              and int(row["start_seq"]) > next_seq),
            # Phase 4. A locked account keeps its seat and its history; it just
            # stops being offered trades. Not the same as closed.
            "routing_locked": bool(row["routing_locked"]),
            "routing_lock_reason": row["routing_lock_reason"],
            # A lock that is GOOD NEWS, and the page must not draw it in the
            # same red as a fail-line breach. Derived here rather than by
            # matching the reason string in the browser, so the one place that
            # knows what a target lock looks like is `safety`.
            "awaiting_pass": row["routing_lock_reason"] == safety.TARGET_LOCK_REASON,
            # WHOSE ACCOUNT IS THIS. The row stays on the fleet table -- it IS a
            # prop account with a target and a fail line, and hiding it would
            # make the one account carrying a hedge the one account you cannot
            # see -- but the ladder's verbs do not apply to it. The page reads
            # this to mark the row and to drop seat, bind, promote, close and
            # delete from its menu; the server refuses all five regardless, so
            # this flag is for clarity, never for safety.
            "factory": row["account_id"] in owned,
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
