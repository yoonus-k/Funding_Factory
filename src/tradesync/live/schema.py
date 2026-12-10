"""Schema definition and ordered migrations.

Phase 1 of docs/plans/copier/production_plan.md -- durability. Before this, the backend kept
only *currently open* positions: `/slaves/sync` deleted every row for a slave and
rewrote it from the terminal's report. When a trade closed, its row vanished. So
there was no P&L history, no fill archive, no audit trail, and therefore no live
win rate, no R multiple, no rotation calendar and no way to run the simulator's
own checks against reality.

**The split this file introduces is the whole point.**

    slave_trades   a CACHE of what is open right now. Truncated and rewritten on
                   every sync, which is correct for a cache and is what the
                   dashboard reads.
    execution      the RECORD. Append-only, never truncated, one row per order
                   this system ever placed. `/slaves/recovery` reads this.

The bug was not the truncation. The bug was using the cache as the system of
record: a sync arriving during an MT5 reconnect, with a short position list,
destroyed the ticket mapping that recovery depends on.

Versioning follows `tradesync/store/ledger.py`: `PRAGMA user_version` holds the number,
`MIGRATIONS` upgrades in order, and a gap with no migration raises rather than
writing mixed-shape rows.
"""

from __future__ import annotations

import sqlite3

# v1  Everything that existed before versioning: the six original tables, plus
#     Phase 0's `api_key` (dropped again at v9) and `risk_state`. Stamped, not
#     created -- an existing
#     database is already at v1 and must not be rebuilt under it.
# v2  Phase 1. Durable executions, closed-trade history, append-only telemetry
#     and an append-only command log.
# v3  Phase 2. Identity: firms, prop accounts, nodes and the cash ledger, plus
#     `account_id` on the Phase 1 tables. Until now the system knew `Slv_3` and
#     nothing else -- not which firm, not which login, not which rules apply.
# v4  Phase 3. The fleet manager: signals with a sequence number, versioned
#     policy, seats, occupancy and -- the point of the whole exercise --
#     `routing_decision`, one row per (signal x account) saying whether that
#     account took that trade and why not.
# v5  Phase 4. Safety: reconciliation against the broker, alerts, an audit log,
#     payout tracking, and per-account routing locks. The system stops trusting
#     its own arithmetic.
# v6  `payout_request.at_seq` -- the trade a payout lock reset the balance on.
# v7  `dispatch_mode` deleted. Routing is unconditional; there is no shadow.
# v8  `prop_account.risk_pct` -- risk is a property of the account.
# v9  `api_key` deleted. One dashboard key in the environment; see auth.py.
# v10 The master is unbound from any prop account. It is the signal source, not
#     a member of the fleet -- no seat, no rung, no phase, no drawdown limit.
# v11 `signal.seq` is nullable. A step is a TRADE, so a pending order takes its
#     step when it fills; placing and cancelling one costs the fleet nothing.
# v12 `cash_flow` carries deposits and withdrawals; `refund` -- a kind that never
#     existed -- is retired. The bankroll finally has money going in.
# v13 `prop_account.recon_baseline` -- the drift alert can be told "known".
# v14 `execution.status` gains 'cancelled'. An order that was pulled before it
#     ever filled is not a trade, and recording it as one invented duplicates.
# v15 `stoplimit` -- a STOP LIMIT order carries two prices, and the fleet could
#     not copy one at all because there was nowhere to put the second.
# v16 `routing_decision.tp_override` and `fleet_policy.target_buffer_pct`. An
#     evaluation past its target keeps nothing it wins, so its take profit is
#     trimmed to land just past the line rather than at the master's.
# v17 `fleet_policy.daily_buffer_pct`. The daily gate stopped at a fixed
#     fraction of the day's allowance and never asked whether the trade it was
#     about to send could fit in what was left.
# v18 `news_event` and `routing_decision.withdrawn_at`. The fleet copied into
#     restricted news releases because nothing on the box knew when one was.
# v54 multi-hedge routing live: one factory account per signal, the per-trade
#     gate, missed signals, dynamic K on trailing lines, per-phase line types.
SCHEMA_VERSION = 58


class SchemaVersionError(RuntimeError):
    """The file on disk was written by a schema this code cannot bridge."""


# --------------------------------------------------------------------------
# v2 -- Phase 1 tables
# --------------------------------------------------------------------------

EXECUTION_DDL = """
CREATE TABLE IF NOT EXISTS execution (
    execution_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    slave_id      TEXT    NOT NULL,
    master_ticket INTEGER NOT NULL,
    slave_ticket  INTEGER NOT NULL,
    symbol        TEXT    NOT NULL,
    order_type    INTEGER NOT NULL,
    volume        REAL    NOT NULL,
    open_price    REAL    NOT NULL,
    sl            REAL,
    tp            REAL,
    -- What 1R was worth on this account, in account currency. Null until the
    -- terminal tells us; without it `r_multiple` cannot be computed and the
    -- trade contributes to P&L but not to the R statistics.
    risk_amount   REAL,
    opened_at     TEXT    NOT NULL,
    -- Liveness, for inferring a close the terminal never reported.
    last_seen_at  TEXT    NOT NULL,
    last_profit   REAL    NOT NULL DEFAULT 0,
    missing_since TEXT,
    status        TEXT    NOT NULL CHECK (status IN ('open','closed')),
    -- Slave tickets are unique within a terminal; master tickets are not,
    -- because a master ticket can legitimately be copied again after a close.
    UNIQUE (slave_id, slave_ticket)
)
"""

EXECUTION_CLOSE_DDL = """
CREATE TABLE IF NOT EXISTS execution_close (
    execution_id INTEGER PRIMARY KEY REFERENCES execution(execution_id) ON DELETE CASCADE,
    closed_at    TEXT NOT NULL,
    close_price  REAL,
    gross_pnl    REAL NOT NULL,
    commission   REAL NOT NULL DEFAULT 0,
    swap         REAL NOT NULL DEFAULT 0,
    net_pnl      REAL NOT NULL,
    r_multiple   REAL,
    close_reason TEXT,
    -- 'reported'  the terminal sent us the deal, so the numbers are exact.
    -- 'inferred'  the position stopped appearing in telemetry and we closed it
    --             at its last known floating profit. Commission and swap are
    --             unknown and left at 0, so net_pnl is approximate.
    -- Kept as a column rather than a flag because every downstream statistic
    -- should be able to say how much of it is measured and how much is guessed.
    close_source TEXT NOT NULL CHECK (close_source IN ('reported','inferred'))
)
"""

ACCOUNT_SNAPSHOT_DDL = """
CREATE TABLE IF NOT EXISTS account_snapshot (
    snapshot_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id        TEXT NOT NULL,
    role           TEXT NOT NULL CHECK (role IN ('master','slave')),
    ts             TEXT NOT NULL,
    balance        REAL NOT NULL,
    equity         REAL NOT NULL,
    margin_level   REAL,
    floating_pnl   REAL,
    open_positions INTEGER NOT NULL DEFAULT 0
)
"""

SIGNAL_EVENT_DDL = """
CREATE TABLE IF NOT EXISTS signal_event (
    event_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    master_ticket INTEGER NOT NULL,
    kind          TEXT    NOT NULL,
    symbol        TEXT,
    order_type    INTEGER,
    price         REAL,
    sl            REAL,
    tp            REAL,
    volume        REAL,
    at_ts         TEXT    NOT NULL,
    issued_by     TEXT    NOT NULL
)
"""

META_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
)
"""

INDEXES = [
    # Recovery and the close sweep both ask "what is still open for this slave".
    "CREATE INDEX IF NOT EXISTS ix_execution_slave_status ON execution(slave_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_execution_master ON execution(master_ticket)",
    "CREATE INDEX IF NOT EXISTS ix_execution_opened ON execution(opened_at)",
    "CREATE INDEX IF NOT EXISTS ix_close_at ON execution_close(closed_at)",
    # NO `(node_id, ts)` INDEX. It was dropped in V37 -- see there. Every
    # `node_id` lookup is served by `ix_snapshot_latest (node_id,
    # snapshot_id DESC)`, which is created further down.
    "CREATE INDEX IF NOT EXISTS ix_snapshot_ts ON account_snapshot(ts)",
    "CREATE INDEX IF NOT EXISTS ix_signal_event_ticket ON signal_event(master_ticket, at_ts)",
]

V2 = [EXECUTION_DDL, EXECUTION_CLOSE_DDL, ACCOUNT_SNAPSHOT_DDL, SIGNAL_EVENT_DDL,
      META_DDL] + INDEXES + [
    # Seed `execution` from whatever is open right now, so the upgrade does not
    # lose the live ticket mapping. Without this, every slave would come back
    # from `/slaves/recovery` with nothing and re-copy its open positions.
    """INSERT OR IGNORE INTO execution
         (slave_id, master_ticket, slave_ticket, symbol, order_type, volume,
          open_price, sl, tp, opened_at, last_seen_at, last_profit, status)
       SELECT slave_id, master_ticket, slave_ticket, symbol, type, volume,
              open_price, sl, tp, updated_at, updated_at, profit, 'open'
         FROM slave_trades""",
]

# --------------------------------------------------------------------------
# v3 -- Phase 2 tables
# --------------------------------------------------------------------------

# The live twin of `tradesync/config/firms/*.yaml`, plus the terms the simulator does
# not model. `fleet.py firm import` seeds the shared columns straight from that
# YAML so the two cannot drift; the live-only ones below it are DB-first,
# because adding them to the YAML would break `presets._build`, which raises on
# any key the model has no field for. Phase 6 is where the simulator grows them.
FIRM_DDL = """
CREATE TABLE IF NOT EXISTS firm (
    firm_id                 TEXT PRIMARY KEY,
    label                   TEXT NOT NULL,
    eval_fee                REAL NOT NULL,
    eval_start_balance      REAL NOT NULL,
    eval_p1_target_pct      REAL NOT NULL,
    -- **0 MEANS A ONE-STEP FIRM**, and that is the whole of the phase
    -- count: an evaluation you can clear without making a dollar is not
    -- an evaluation, so 0 and NULL both say "there is no second one"
    -- and `hedger.firm_phase_next` sends eval1 straight to funded.
    --
    -- It stays NOT NULL rather than being rebuilt nullable. Dropping a
    -- NOT NULL in SQLite means retyping all 29 of this table's columns
    -- in a migration, and the first attempt at that silently dropped
    -- `max_funded_capital` -- a far worse outcome than a sentinel that
    -- the one reader already understands.
    eval_p2_target_pct      REAL NOT NULL DEFAULT 0,
    -- The drawdown that ends each evaluation phase. `eval_fail_pct` is phase
    -- 1's and, when `eval2_fail_pct` is NULL, phase 2's as well -- which is
    -- what the two shared while there was one column. Most firms publish one
    -- number for the whole evaluation; the ones that do not now have
    -- somewhere to put the second. `fleet.fail_pct` is the only reader.
    eval_fail_pct           REAL NOT NULL,
    eval2_fail_pct          REAL,
    funded_start_balance    REAL NOT NULL,
    funded_lock_pct         REAL NOT NULL,
    funded_fail_pct         REAL NOT NULL,
    funded_profit_split_pct REAL NOT NULL DEFAULT 100.0,
    -- The rules that actually kill evaluations, none of which the simulator has.
    -- A daily loss limit fails more accounts than the total drawdown does.
    daily_loss_pct          REAL,
    drawdown_is_trailing    INTEGER NOT NULL DEFAULT 0,
    min_trading_days        INTEGER,
    consistency_max_day_pct REAL,
    news_blackout_minutes   INTEGER,
    weekend_holding_allowed INTEGER NOT NULL DEFAULT 1,
    payout_cycle_days       INTEGER,
    -- Many firms refund the evaluation fee with the first payout, which changes
    -- the fee-recycling arithmetic the whole strategy rests on.
    eval_fee_refundable     INTEGER NOT NULL DEFAULT 0,
    -- Account terms. Recorded, not enforced: which firm permits what, and when
    -- that was last checked.
    copy_trading_allowed    INTEGER,
    max_funded_accounts     INTEGER,
    -- The firm's total funded allocation for ONE trader, in account currency.
    -- v45. NULL means the firm has not been told its number, which is "no
    -- ceiling and no warning" -- never 0, which would read as "you may hold
    -- nothing". `fleet.allocation` measures against it and WARNS; nothing
    -- refuses a purchase on it, because the firm's own allocation page is the
    -- authority and this column is a copy.
    max_funded_capital      REAL,
    terms_url               TEXT,
    terms_reviewed_at       TEXT,
    notes                   TEXT,
    imported_from           TEXT,
    updated_at              TEXT NOT NULL
)
"""

# The live twin of `AccountState`. What the simulator's version has no room for
# is identity: a login, a server, a firm, a fee receipt. `account_id` there is an
# integer the simulator invented; here it names a real thing you paid for.
# **THE PHASE VOCABULARY, AND THE ONE PLACE IT IS WRITTEN DOWN.**
#
# It lives beside the CHECK constraint that enforces it rather than in
# `hedger` or `factory`, because `schema` is the one module every other
# one can import without a cycle -- `copier/control.py` must not import
# `hedge/`, since `hedge/factory.py` imports `control`.
#
# **This is the vocabulary, NOT the phase count.** Adding a fourth word
# here does not give you a three-step firm: the targets and fail lines
# are COLUMNS on `firm` (`eval_p1_target_pct`, `eval_p2_target_pct`,
# `eval_fail_pct`, `eval2_fail_pct`, `funded_lock_pct`,
# `funded_fail_pct`), not rows, and `hedger.stage_params` maps a phase
# to its columns with an if/elif. A firm with one evaluation step, or
# with three, is a schema change and not a configuration. See
# `docs/plans/multi-hedge/phase_count_audit.md` for what it would cost
# and why faking a one-step firm with a zero target is worse than not
# supporting one.
PHASES = ("eval1", "eval2", "funded")

#: What a pass moves an account on to. The last phase has no successor --
#: a funded account takes a payout instead, which is a different act.
PHASE_NEXT = {a: b for a, b in zip(PHASES, PHASES[1:])}

#: The CHECK clause, built from the tuple so the constraint and the
#: vocabulary cannot disagree. Interpolated rather than parameterised
#: because DDL has no placeholders; the values are this module's own
#: literals and never reach here from outside.
PHASE_CHECK_SQL = "CHECK (phase IN (%s))" % ", ".join(
    "'%s'" % p for p in PHASES)


PROP_ACCOUNT_DDL = """
CREATE TABLE IF NOT EXISTS prop_account (
    account_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    firm_id          TEXT    NOT NULL REFERENCES firm(firm_id),
    label            TEXT,
    external_ref     TEXT,
    broker_login     TEXT    NOT NULL,
    broker_server    TEXT    NOT NULL,
    currency         TEXT    NOT NULL DEFAULT 'USD',
    phase            TEXT    NOT NULL """ + PHASE_CHECK_SQL + """,
    status           TEXT    NOT NULL,
    -- CACHE of the broker's number, refreshed from telemetry. Reconciliation
    -- (Phase 4) is what decides truth; until then `broker_balance` is simply
    -- the last thing the terminal said.
    balance          REAL,
    broker_balance   REAL,
    equity           REAL,
    starting_balance REAL    NOT NULL,
    peak_balance     REAL,
    trough_balance   REAL,
    -- THE DAILY LOSS LIMIT, which is measured from the day's opening figure and
    -- not from `starting_balance`. Rolled by `fleet.touch_account` at the FIRM's
    -- own hour (`firm.daily_reset_hour_utc`) -- 21:00 UTC is midnight in Riyadh.
    -- The two lows are the worst the day ever got, kept because `balance` and
    -- `equity` are only the last tick and the limit is breached by the worst
    -- one: an account can be 8% down at noon and square by the evening, and the
    -- firm will have failed it regardless.
    daily_start_balance REAL,
    day_rollover_date   TEXT,
    day_low_balance     REAL,
    day_low_equity      REAL,
    max_drawdown_pct REAL    NOT NULL DEFAULT 0,
    -- What ONE trade on this account may lose, as a percent of its balance.
    -- Per account and not per phase: two accounts can sit at the same level on
    -- different firms, different sizes and different amounts of the operator's
    -- nerve, and the number that sizes a real order belongs to the thing that
    -- gets blown up. Clipped by `fleet_policy.max_risk_pct` at routing time.
    risk_pct         REAL    NOT NULL DEFAULT 1.0,
    purchased_at     TEXT,
    activated_at     TEXT,
    closed_at        TEXT,
    close_reason     TEXT,
    note             TEXT,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    UNIQUE (firm_id, broker_login, broker_server)
)
"""

# A node is a terminal running an EA; an account is a thing you bought. They are
# 1:1 in practice and different in kind -- the account outlives a reinstall, and
# moving a terminal to another VPS changes the node and not the account.
# `account_id` is nullable because a node registers itself the first time it
# syncs, before anyone has told the system what it is.
NODE_DDL = """
CREATE TABLE IF NOT EXISTS node (
    node_id        TEXT PRIMARY KEY,
    role           TEXT NOT NULL CHECK (role IN ('master','slave')),
    account_id     INTEGER REFERENCES prop_account(account_id),
    broker         TEXT,
    ea_version     TEXT,
    terminal_build INTEGER,
    first_seen     TEXT NOT NULL,
    last_ping      TEXT,
    note           TEXT
)
"""

# The bankroll, and it does not come from MT5. Card and bank movement, entered
# by hand or imported -- and the denominator of the whole strategy's ROI.
CASH_FLOW_DDL = """
CREATE TABLE IF NOT EXISTS cash_flow (
    flow_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER REFERENCES prop_account(account_id),
    firm_id    TEXT REFERENCES firm(firm_id),
    -- `deposit`/`withdrawal` are YOUR capital moving in and out; the rest are the
    -- strategy's own flows. Keeping them in one table and telling them apart by
    -- kind is what lets `bankroll()` report the budget and the result separately
    -- without a second ledger to keep in step. See V12.
    kind       TEXT NOT NULL CHECK (kind IN
                 ('deposit','withdrawal','eval_fee','fee_refund','payout',
                  'chargeback','adjustment')),
    amount     REAL NOT NULL,
    currency   TEXT NOT NULL DEFAULT 'USD',
    at_ts      TEXT NOT NULL,
    reference  TEXT,
    entered_by TEXT NOT NULL,
    note       TEXT
)
"""

V3 = [FIRM_DDL, PROP_ACCOUNT_DDL, NODE_DDL, CASH_FLOW_DDL,
      # Resolved at write time from slave_id -> node -> account. Nullable, since
      # an unbound node still trades and its rows must still be recorded;
      # `fleet.py node bind` backfills them.
      "ALTER TABLE execution ADD COLUMN account_id INTEGER REFERENCES prop_account(account_id)",
      "ALTER TABLE account_snapshot ADD COLUMN account_id INTEGER REFERENCES prop_account(account_id)",
      "CREATE INDEX IF NOT EXISTS ix_account_firm ON prop_account(firm_id, status)",
      "CREATE INDEX IF NOT EXISTS ix_node_account ON node(account_id)",
      "CREATE INDEX IF NOT EXISTS ix_execution_account ON execution(account_id, status)",
      "CREATE INDEX IF NOT EXISTS ix_snapshot_account ON account_snapshot(account_id, ts)",
      "CREATE INDEX IF NOT EXISTS ix_cash_account ON cash_flow(account_id, at_ts)",
      # Every slave that has ever synced is already known by name, so register
      # them as unbound nodes rather than making the operator type them in.
      """INSERT OR IGNORE INTO node (node_id, role, broker, first_seen, last_ping)
           SELECT slave_id, 'slave', broker, connected_at, last_ping FROM slave_accounts""",
      """INSERT OR IGNORE INTO node (node_id, role, broker, first_seen, last_ping)
           SELECT master_id, 'master', broker, connected_at, last_ping FROM master_accounts""",
      ]

# --------------------------------------------------------------------------
# v4 -- Phase 3 tables
# --------------------------------------------------------------------------

# `seq` IS the simulator's `step`. That is the keystone of this design: it means
# `on_duty(seq, offset, on, off)`, `first_activation(seat, rung)` and
# `start_step_for` are used LIVE AND UNMODIFIED, straight out of
# `tradesync/engine/seating.py`. Wall-clock still exists on every row for forensics --
# it just is not what the duty cycle is denominated in.
#
# **AND A STEP IS A TRADE, so `seq` IS NULLABLE: a pending order takes its step
# when it FILLS, not when it is placed.** It was NOT NULL, so placing a stop
# order consumed a step and advanced every account's duty phase; cancelling it
# without a single slave ever opening a position left that step consumed for
# good. Observed live: two sell-stops placed and cancelled at seq 7 and 8 moved
# the whole rotation two trades on, for two things that never happened.
SIGNAL_DDL = """
CREATE TABLE IF NOT EXISTS signal (
    signal_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    seq           INTEGER UNIQUE,
    origin        TEXT    NOT NULL,
    master_node   TEXT,
    master_ticket INTEGER,
    kind          TEXT    NOT NULL CHECK (kind IN ('market','pending')),
    symbol        TEXT    NOT NULL,
    order_type    INTEGER NOT NULL,
    master_volume REAL,
    risk_pct      REAL,
    price         REAL    NOT NULL,
    sl            REAL,
    tp            REAL,
    received_at   TIMESTAMP_TEXT,
    expires_at    TEXT,
    status        TEXT    NOT NULL CHECK (status IN ('open','closed','cancelled','expired'))
)
"""

# Versioned, because changing the duty cycle mid-flight without recording it
# makes every past routing decision unexplainable. `policy_id` is stamped on
# every decision, so "why did A3 rest on trade 412" stays answerable after the
# policy has moved on.
FLEET_POLICY_DDL = """
CREATE TABLE IF NOT EXISTS fleet_policy (
    policy_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    effective_from TEXT NOT NULL,
    effective_to   TEXT,
    eval1_seats INTEGER, eval1_stagger_trades INTEGER,
    eval1_rotation_on_trades INTEGER, eval1_rotation_off_trades INTEGER,
    eval2_seats INTEGER, eval2_stagger_trades INTEGER,
    eval2_rotation_on_trades INTEGER, eval2_rotation_off_trades INTEGER,
    funded_seats INTEGER, funded_stagger_trades INTEGER,
    funded_rotation_on_trades INTEGER, funded_rotation_off_trades INTEGER,
    eval_p1_risk_pct REAL, eval_p2_risk_pct REAL, funded_risk_pct REAL,
    loss_risk_multiplier REAL, max_risk_pct REAL,
    -- Stop routing to an account whose remaining room is under this share of
    -- its limit. The seat is spent; bin it deliberately rather than by accident.
    fail_proximity_pct  REAL NOT NULL DEFAULT 20.0,
    daily_proximity_pct REAL NOT NULL DEFAULT 20.0,
    -- How far PAST the profit target to aim an evaluation's trimmed take
    -- profit, as a percent of its starting balance. 0.2 is $200 on a $100k
    -- account: enough to cover commission, swap and the slippage between the
    -- price we compute from and the fill. 0 disables the trim entirely.
    target_buffer_pct   REAL NOT NULL DEFAULT 0.2,
    -- How much MORE than one full loss must be left in the day's allowance
    -- before a trade is routed, as a percent of the account base. The gate
    -- above it, `daily_proximity_pct`, is a floor that knows nothing about the
    -- size of the trade being sent; this is the half that does.
    daily_buffer_pct    REAL NOT NULL DEFAULT 0.2,
    -- The same cushion on the FAIL line, where a trade is CAPPED rather than
    -- refused: the stop is sized to land this far short of the max-loss line
    -- instead of exactly on it, so commission, swap and slippage cannot carry
    -- the account through the line before the stop fills. 0 aims at the line
    -- itself -- the hedge pays out at the very price the account dies, which
    -- is the exact cover, with no margin for the costs of getting there.
    fail_buffer_pct     REAL NOT NULL DEFAULT 0.2,
    signal_ttl_seconds  INTEGER NOT NULL DEFAULT 120,
    node_stale_seconds  INTEGER NOT NULL DEFAULT 30,
    created_by TEXT NOT NULL, note TEXT, imported_from TEXT
)
"""

# One row per calendar row. `SeatingChart` owns the selection rule (longest-empty
# first, never lowest-index) and this is where its state is kept between
# requests.
SEAT_DDL = """
CREATE TABLE IF NOT EXISTS seat (
    seat_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    phase       TEXT NOT NULL,
    seat_index  INTEGER NOT NULL,
    occupant_id INTEGER REFERENCES prop_account(account_id),
    vacated_seq INTEGER,
    UNIQUE (phase, seat_index)
)
"""

# Stored, never re-derived -- exactly as in `tradesync/store/ledger.py`. A seat's
# history across levels cannot be recovered from the trade log, and the rotation
# calendar draws one row per seat.
OCCUPANCY_DDL = """
CREATE TABLE IF NOT EXISTS occupancy (
    occupancy_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   INTEGER NOT NULL REFERENCES prop_account(account_id),
    phase        TEXT    NOT NULL,
    seat_index   INTEGER NOT NULL,
    from_seq     INTEGER NOT NULL,
    -- THE LADDER. One rung past the seat's opening date, pushed on again if
    -- another entrant already claimed that trade.
    start_seq    INTEGER NOT NULL,
    to_seq       INTEGER,
    from_ts      TEXT    NOT NULL,
    to_ts        TEXT,
    exit_reason  TEXT
)
"""

# THE TABLE THIS WHOLE PLAN IS FOR. One row per (signal, seated account), written
# BEFORE dispatch, for skips as well as copies. It is the live equivalent of a
# calendar cell: it says what each account did with each trade, and why not.
ROUTING_DECISION_DDL = """
CREATE TABLE IF NOT EXISTS routing_decision (
    decision_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id         INTEGER NOT NULL REFERENCES signal(signal_id) ON DELETE CASCADE,
    seq               INTEGER NOT NULL,
    account_id        INTEGER NOT NULL REFERENCES prop_account(account_id),
    node_id           TEXT,
    decision          TEXT    NOT NULL CHECK (decision IN ('copy','skip')),
    reason            TEXT    NOT NULL,
    phase             TEXT,
    seat_index        INTEGER,
    rotation_offset   INTEGER,
    computed_volume   REAL,
    computed_risk_pct REAL,
    -- The take profit THIS account was sent, when it differs from the master's.
    -- An evaluation that needs 3% more to pass gains nothing from a 5R winner:
    -- the balance resets on promotion, so everything past the line is deleted,
    -- while the trade can still reverse and cost the pass already earned. NULL
    -- means the master's own TP travelled unchanged, which is the funded case
    -- and the ordinary evaluation case.
    tp_override       REAL,
    policy_id         INTEGER REFERENCES fleet_policy(policy_id),
    decided_at        TEXT    NOT NULL,
    -- Set when a node has actually collected the instruction. A decision that
    -- was never collected did not happen, however confidently it was recorded.
    delivered_at      TEXT,
    UNIQUE (signal_id, account_id)
)
"""

# A pass is a FIRM decision that arrives by email, not something we compute.
PHASE_TRANSITION_DDL = """
CREATE TABLE IF NOT EXISTS phase_transition (
    transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    INTEGER NOT NULL REFERENCES prop_account(account_id),
    from_phase    TEXT,
    to_phase      TEXT,
    reason        TEXT NOT NULL,
    at_seq        INTEGER,
    at_ts         TEXT NOT NULL,
    balance_at    REAL,
    confirmed_by  TEXT,
    evidence_ref  TEXT
)
"""

V4 = [SIGNAL_DDL.replace("TIMESTAMP_TEXT", "TEXT"), FLEET_POLICY_DDL, SEAT_DDL,
      OCCUPANCY_DDL, ROUTING_DECISION_DDL, PHASE_TRANSITION_DDL,
      "ALTER TABLE signal_event ADD COLUMN signal_id INTEGER REFERENCES signal(signal_id)",
      "CREATE INDEX IF NOT EXISTS ix_signal_status ON signal(status, seq)",
      "CREATE INDEX IF NOT EXISTS ix_signal_ticket ON signal(master_ticket)",
      "CREATE INDEX IF NOT EXISTS ix_decision_account ON routing_decision(account_id, seq)",
      "CREATE INDEX IF NOT EXISTS ix_decision_node ON routing_decision(node_id, decision, delivered_at)",
      "CREATE INDEX IF NOT EXISTS ix_occupancy_phase ON occupancy(phase, seat_index, from_seq)",
      "CREATE INDEX IF NOT EXISTS ix_occupancy_account ON occupancy(account_id)",
      ]

# --------------------------------------------------------------------------
# v5 -- Phase 4 tables
# --------------------------------------------------------------------------

# **The broker is truth.** Every telemetry post is a chance to ask whether what
# we believe about an account matches what the account actually says, and the
# answer is recorded rather than assumed.
#
# `balance_delta` is not only a fault detector. Our expected balance is built
# from the trade record, and closes we only INFERRED carry no commission and no
# swap -- so a persistent drift is a measure of how much of the record is
# approximate. It is a quality metric with a fault detector attached.
RECONCILIATION_DDL = """
CREATE TABLE IF NOT EXISTS reconciliation (
    recon_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id        INTEGER NOT NULL REFERENCES prop_account(account_id),
    at_ts             TEXT NOT NULL,
    our_balance       REAL,
    broker_balance    REAL,
    balance_delta     REAL,
    our_open_count    INTEGER,
    broker_open_count INTEGER,
    orphan_count      INTEGER NOT NULL DEFAULT 0,
    verdict           TEXT NOT NULL CHECK (verdict IN ('match','drift','breach')),
    detail            TEXT
)
"""

# Raised conditions, with a lifecycle. `cleared_at` matters as much as
# `raised_at`: an alert that cannot clear itself becomes noise, and noise is how
# a real one gets missed.
ALERT_DDL = """
CREATE TABLE IF NOT EXISTS alert (
    alert_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    severity   TEXT NOT NULL CHECK (severity IN ('info','warn','critical')),
    account_id INTEGER REFERENCES prop_account(account_id),
    node_id    TEXT,
    -- One live alert per (kind, subject). Re-raising bumps `last_seen` and the
    -- count instead of adding a row, so a condition that persists for an hour
    -- is one alert seen 720 times, not 720 alerts.
    dedupe_key TEXT NOT NULL,
    raised_at  TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    cleared_at TEXT,
    notified_at TEXT,
    detail     TEXT
)
"""

# Every manual override: halt, unhalt, lock, unlock, force entry, seat change,
# policy change, key rotation. Who, what, when, and what it looked like before.
AUDIT_LOG_DDL = """
CREATE TABLE IF NOT EXISTS audit_log (
    audit_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    actor        TEXT NOT NULL,
    action       TEXT NOT NULL,
    subject_type TEXT,
    subject_id   TEXT,
    before_json  TEXT,
    after_json   TEXT,
    at_ts        TEXT NOT NULL,
    source       TEXT
)
"""

# The simulator locks profit instantly and adds it to the bankroll on the same
# step. Reality has a request, a wait of days, a fee, and the possibility of
# denial -- and the bankroll must not count money that has not arrived.
PAYOUT_REQUEST_DDL = """
CREATE TABLE IF NOT EXISTS payout_request (
    payout_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id       INTEGER NOT NULL REFERENCES prop_account(account_id),
    requested_at     TEXT NOT NULL,
    requested_amount REAL NOT NULL,
    status           TEXT NOT NULL CHECK (status IN
                       ('requested','approved','paid','denied','partial')),
    received_at      TEXT,
    received_amount  REAL,
    firm_fee         REAL,
    denial_reason    TEXT,
    reference        TEXT,
    note             TEXT,
    -- The signal the lock was earned ON, inclusive. A funded account resets to
    -- its starting balance when it locks, exactly as in the model, and without
    -- this the balance curve compounds straight through the lock and the
    -- calendar has no trade to draw the diamond over.
    at_seq           INTEGER
)
"""

V5 = [RECONCILIATION_DDL, ALERT_DDL, AUDIT_LOG_DDL, PAYOUT_REQUEST_DDL,
      # Stop routing to ONE account without stopping the fleet. A blown account
      # is normal in this architecture -- "bin losers, no recovery attempts" --
      # so a fail-line breach must not halt everything else.
      "ALTER TABLE prop_account ADD COLUMN routing_locked INTEGER NOT NULL DEFAULT 0",
      "ALTER TABLE prop_account ADD COLUMN routing_lock_reason TEXT",
      "ALTER TABLE prop_account ADD COLUMN routing_locked_at TEXT",
      # The daily loss limit is measured from the FIRM's rollover hour, not from
      # midnight UTC. Phase 2 approximated and said so; this is the real thing.
      "ALTER TABLE firm ADD COLUMN daily_reset_hour_utc INTEGER NOT NULL DEFAULT 0",
      # Simultaneous exposure across the whole fleet, as a percent of the sum of
      # account balances. Widening seats without this just moves the risk.
      "ALTER TABLE fleet_policy ADD COLUMN max_fleet_risk_pct REAL NOT NULL DEFAULT 100.0",
      "ALTER TABLE fleet_policy ADD COLUMN recon_tolerance_abs REAL NOT NULL DEFAULT 5.0",
      "ALTER TABLE fleet_policy ADD COLUMN recon_tolerance_pct REAL NOT NULL DEFAULT 0.5",
      "CREATE UNIQUE INDEX IF NOT EXISTS ix_alert_live ON alert(dedupe_key) WHERE cleared_at IS NULL",
      "CREATE INDEX IF NOT EXISTS ix_alert_open ON alert(cleared_at, severity, raised_at)",
      "CREATE INDEX IF NOT EXISTS ix_recon_account ON reconciliation(account_id, at_ts)",
      "CREATE INDEX IF NOT EXISTS ix_audit_at ON audit_log(at_ts)",
      "CREATE INDEX IF NOT EXISTS ix_payout_account ON payout_request(account_id, status)",
      ]

# A payout lock is a balance reset, and a reset has to happen ON a trade or the
# curve runs straight through it. `at_seq` is that trade. Nullable, because a
# payout entered by hand months after the fact genuinely has no signal number --
# the calendar simply draws no diamond for it.
V6 = ["ALTER TABLE payout_request ADD COLUMN at_seq INTEGER"]

# Routing stopped being a mode. `dispatch_mode` was seeded to 'shadow' in v4 and
# every fleet that never threw the switch was running `copy-all` -- the arm
# `checks/doctrine.py` §5 measures as paying a losing trader nothing. The router's
# decision is now what the slaves receive, always, so the key is deleted rather
# than left in `meta` for something to read one day and act on.
V7 = ["DELETE FROM meta WHERE key = 'dispatch_mode'"]

# Risk became a property of the ACCOUNT. It was read off the policy by phase
# (`eval_p1_risk_pct` and friends), which sized every account at a level
# identically and could not be changed for one of them -- and, worse, was never
# sent to the terminal, so the slave sized off a hand-typed account-size ratio
# and the policy's risk numbers decided nothing at all. 1.0 is the default the
# column carries and what every existing account inherits.
V8 = ["ALTER TABLE prop_account ADD COLUMN risk_pct REAL NOT NULL DEFAULT 1.0"]

# v9. `api_key` deleted. The terminals and the API share a box and talk over
# loopback, so a per-node key authenticated a call to itself -- six secrets to
# mint, paste into five terminals and re-issue on every rebuild, guarding a path
# that never left the machine. The one credential that guards something
# reachable is the browser's, and it is a single value in the environment
# (`TRADESYNC_DASHBOARD_KEY`), not a table. See `auth.py`.
#
# Dropping rather than leaving it empty is deliberate: a key table still sitting
# there is an invitation to write to it, and `/admin/status` would go on
# reporting a "keys" list that means nothing.
V9 = ["DROP TABLE IF EXISTS api_key"]

# v10. The master is the SIGNAL SOURCE, not a member of the fleet. It is where
# the trader places trades -- a demo, most likely, and now off this VPS -- so it
# holds no seat, takes no ladder rung, has no phase to pass and no drawdown
# limit to breach. Its lot sizes are not copied; the slaves size from their own
# `prop_account.risk_pct` and the master's entry/SL/TP.
#
# `node.account_id` was nullable and bindable for any role, so a master could be
# pointed at a prop account -- after which `/master/sync` wrote a demo balance
# over that evaluation's cached state and the fleet page computed headroom
# against it. `fleet.bind_node` now refuses; this unbinds whatever got through
# before it did. The rows themselves stay: a master is still a node, still
# pings, and the fleet page still has to say whether it is alive.
V10 = ["UPDATE node SET account_id = NULL WHERE role = 'master'"]

# v11. A STEP IS A TRADE. `signal.seq` was NOT NULL, so a pending order consumed
# a step the moment it was PLACED -- and a step is what every account's duty
# phase is counted in. Place a stop order and cancel it and the whole fleet
# rotated one trade on for something that never happened; two of them cost two.
# The step now belongs to the FILL: a pending signal is recorded with seq NULL
# and `api._promote_pending` stamps it the first time we learn it traded.
#
# The table has to be rebuilt, because SQLite cannot drop a NOT NULL. Foreign
# keys are OFF around it for the reason the SQLite docs give: `routing_decision`
# references `signal(signal_id) ON DELETE CASCADE`, and with them on, DROP TABLE
# runs an implicit DELETE that would take every routing decision ever made with
# it. The restore at the end is belt and braces -- it lands inside the migration's
# transaction and so does nothing -- but every request opens its own connection
# and `db.get_db` sets the pragma there, which is what actually enforces it.
V11 = [
    "PRAGMA foreign_keys=off",
    """CREATE TABLE signal_v11 (
        signal_id     INTEGER PRIMARY KEY AUTOINCREMENT,
        seq           INTEGER UNIQUE,
        origin        TEXT    NOT NULL,
        master_node   TEXT,
        master_ticket INTEGER,
        kind          TEXT    NOT NULL CHECK (kind IN ('market','pending')),
        symbol        TEXT    NOT NULL,
        order_type    INTEGER NOT NULL,
        master_volume REAL,
        risk_pct      REAL,
        price         REAL    NOT NULL,
        sl            REAL,
        tp            REAL,
        received_at   TEXT,
        expires_at    TEXT,
        status        TEXT    NOT NULL CHECK (status IN ('open','closed','cancelled','expired'))
    )""",
    """INSERT INTO signal_v11 (signal_id, seq, origin, master_node, master_ticket,
                               kind, symbol, order_type, master_volume, risk_pct,
                               price, sl, tp, received_at, expires_at, status)
       SELECT signal_id, seq, origin, master_node, master_ticket, kind, symbol,
              order_type, master_volume, risk_pct, price, sl, tp, received_at,
              expires_at, status FROM signal""",
    # A pending order that was cancelled or expired without ever filling did not
    # happen, so it gives its step back. Only those two -- a 'closed' pending
    # signal DID fill, and its step is the trade it became.
    """UPDATE signal_v11 SET seq = NULL
        WHERE kind = 'pending' AND status IN ('cancelled','expired')""",
    "DROP TABLE signal",
    "ALTER TABLE signal_v11 RENAME TO signal",
    "CREATE INDEX IF NOT EXISTS ix_signal_status ON signal(status, seq)",
    "CREATE INDEX IF NOT EXISTS ix_signal_ticket ON signal(master_ticket)",
    "PRAGMA foreign_keys=on",
]

# v12. THE BANKROLL HAD NO MONEY GOING IN. `cash_flow` recorded fees leaving and
# payouts arriving and nothing else, so the one number an operator actually
# budgets against -- what is left to buy the next evaluation with -- could not be
# computed at all: the page could say $412 of fees paid but never "and you have
# $1,588 left". `deposit` and `withdrawal` are the trader's own capital moving in
# and out, which is a different thing from the strategy's result and is why
# `bankroll()` now reports both `net` (the strategy) and `available` (the budget)
# rather than one figure doing two jobs.
#
# It also retires `refund`, which never existed. `control.CASH_KINDS` accepted the
# word and the CHECK constraint spelled it `fee_refund`, so booking one passed
# every validation this system has and died on the INSERT.
#
# The table is rebuilt because SQLite cannot alter a CHECK. Foreign keys go off
# for the same reason V11 turns them off: `cash_flow.account_id` references
# `prop_account`, and the DROP would otherwise run an implicit delete pass.
V12 = [
    "PRAGMA foreign_keys=off",
    """CREATE TABLE cash_flow_v12 (
        flow_id    INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id INTEGER REFERENCES prop_account(account_id),
        firm_id    TEXT REFERENCES firm(firm_id),
        kind       TEXT NOT NULL CHECK (kind IN
                     ('deposit','withdrawal','eval_fee','fee_refund','payout',
                      'chargeback','adjustment')),
        amount     REAL NOT NULL,
        currency   TEXT NOT NULL DEFAULT 'USD',
        at_ts      TEXT NOT NULL,
        reference  TEXT,
        entered_by TEXT NOT NULL,
        note       TEXT
    )""",
    """INSERT INTO cash_flow_v12 (flow_id, account_id, firm_id, kind, amount,
                                  currency, at_ts, reference, entered_by, note)
       SELECT flow_id, account_id, firm_id, kind, amount, currency, at_ts,
              reference, entered_by, note FROM cash_flow""",
    "DROP TABLE cash_flow",
    "ALTER TABLE cash_flow_v12 RENAME TO cash_flow",
    "CREATE INDEX IF NOT EXISTS ix_cash_account ON cash_flow(account_id, at_ts)",
    "CREATE INDEX IF NOT EXISTS ix_cash_kind ON cash_flow(kind, at_ts)",
    "PRAGMA foreign_keys=on",
]

# A KNOWN drift has to be expressible, or the alert is unclearable and therefore
# ignored. `expected_balance` is `starting_balance + every close we recorded`, so
# the moment the record is emptied -- a reset, a migration, an import that only
# went back so far -- our number is provably too low by exactly the profit whose
# rows went with it, and nothing in the system can ever bring the two back
# together. Measured on the live fleet: four accounts drifting $1.5k-$3.4k, one
# alert seen 2,033 times, all of it a reset from three hours earlier.
#
# So the offset is stored and named. It is deliberately NOT `starting_balance`:
# that number is what `fleet.headroom` measures the profit target and the fail
# line from, and moving it to silence an alert would move the two lines the firm
# actually judges the account on. This one is read by `safety.expected_balance`
# and by nothing else.
V13 = [
    "ALTER TABLE prop_account ADD COLUMN recon_baseline REAL NOT NULL DEFAULT 0",
]

# AN ORDER THAT NEVER FILLED IS NOT A TRADE, and calling it one manufactured a
# duplicate entry out of correct behaviour. `execution` had two statuses, so a
# pending order that vanished from telemetry could only be recorded as CLOSED --
# a $0 trade, joined to the same (account, master_ticket) as the position that
# actually opened, which the trade record then drew as one account entering one
# signal twice.
#
# Measured: master `#152486532185`, XAUUSD BUY LIMIT @ 4374.69 on 2026-08-14.
# Slave_03 placed its own limit at 4374.67 -- two cents lower, which is the
# anti-detection jitter -- so when the master's order triggered, ours had not
# filled. The EA did the right thing: pulled the unfilled limit and entered at
# market (4374.96, ticket 57995247977). Twenty seconds later -- exactly
# CLOSE_GRACE_SECONDS -- the pulled order was swept up as an inferred close at
# $0, and a1 was flagged for entering twice. IT NEVER HELD TWO POSITIONS.
#
# The false alarm is the damage. A duplicate-entry banner that cries wolf is
# worse than none, because a REAL double entry had already happened on this
# fleet, and the two are indistinguishable on the page.
#
# Rebuilt rather than ALTERed: the status vocabulary is a CHECK constraint, and
# SQLite cannot widen one in place.
V14 = [
    "PRAGMA foreign_keys=off",
    """CREATE TABLE execution_v14 (
        execution_id  INTEGER PRIMARY KEY AUTOINCREMENT,
        slave_id      TEXT    NOT NULL,
        account_id    INTEGER REFERENCES prop_account(account_id),
        master_ticket INTEGER NOT NULL,
        slave_ticket  INTEGER NOT NULL,
        symbol        TEXT    NOT NULL,
        order_type    INTEGER NOT NULL,
        volume        REAL    NOT NULL,
        open_price    REAL    NOT NULL,
        sl            REAL,
        tp            REAL,
        risk_amount   REAL,
        opened_at     TEXT    NOT NULL,
        last_seen_at  TEXT    NOT NULL,
        last_profit   REAL    NOT NULL DEFAULT 0,
        missing_since TEXT,
        -- 'cancelled' is an order that was pulled or expired without ever
        -- entering the market. It is kept, because placing it was a real act
        -- the operator may need to account for, but it is not an entry: it has
        -- no close row, no P&L, no R, and no leg in the trade record.
        status        TEXT    NOT NULL CHECK (status IN ('open','closed','cancelled')),
        UNIQUE (slave_id, slave_ticket)
    )""",
    """INSERT INTO execution_v14 (execution_id, slave_id, account_id, master_ticket,
                                  slave_ticket, symbol, order_type, volume, open_price,
                                  sl, tp, risk_amount, opened_at, last_seen_at,
                                  last_profit, missing_since, status)
       SELECT execution_id, slave_id, account_id, master_ticket, slave_ticket, symbol,
              order_type, volume, open_price, sl, tp, risk_amount, opened_at,
              last_seen_at, last_profit, missing_since, status FROM execution""",
    # The rows this bug already wrote. An execution whose `order_type` is still a
    # PENDING type never had `observe` correct it to 0/1, which is the one thing
    # that only happens on a fill -- so it never entered the market. Scoped to
    # inferred closes: a REPORTED close carries a real deal from the terminal's
    # own history, so that one filled whatever its recorded type says.
    """UPDATE execution_v14 SET status='cancelled'
        WHERE order_type > 1 AND execution_id IN (
            SELECT execution_id FROM execution_close
             WHERE close_source='inferred' AND close_reason='vanished_from_telemetry')""",
    """DELETE FROM execution_close WHERE execution_id IN (
           SELECT execution_id FROM execution_v14 WHERE status='cancelled')""",
    "DROP TABLE execution",
    "ALTER TABLE execution_v14 RENAME TO execution",
    "CREATE INDEX IF NOT EXISTS ix_execution_slave_status ON execution(slave_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_execution_master ON execution(master_ticket)",
    "CREATE INDEX IF NOT EXISTS ix_execution_opened ON execution(opened_at)",
    "CREATE INDEX IF NOT EXISTS ix_execution_account ON execution(account_id, status)",
    "PRAGMA foreign_keys=on",
]

# A STOP LIMIT ORDER HAS TWO PRICES AND EVERY TABLE HERE HAD ONE.
#
# `BUY STOP LIMIT` (MQL5 type 6) and `SELL STOP LIMIT` (7) are placed at a STOP
# price which, when touched, places a LIMIT order at a second price. MT5 keeps
# them in `ORDER_PRICE_OPEN` and `ORDER_PRICE_STOPLIMIT`; we had a column for the
# first and none for the second, and the master EA's scan was written
# `type >= ORDER_TYPE_BUY_LIMIT && type <= ORDER_TYPE_SELL_STOP` -- types 2..5 --
# so a stop limit was never even looked at. Measured: master `#152486709903`,
# placed 2026-08-14 22:56, reached the server as NOTHING. No signal row, no
# event, no alert, and five slaves that copied it perfectly by copying nothing.
#
# `stoplimit` is 0 for every other order type, which is also what MT5 reports,
# so the column is unambiguous without being nullable: a stop limit ALWAYS has
# one and nothing else ever does.
#
# **The limit price is the entry, and that is the load-bearing half of this.**
# Risk sizing measures from where the position actually opens to the stop loss,
# and for these two types that is `stoplimit`, not `price`. Sizing off the
# trigger would be sizing off a number the trade never touches -- on the order
# that prompted this, a stop at 5727.17 against a limit at 4375.82, it would
# have been wrong by a factor of four.
V15 = [
    "ALTER TABLE signal ADD COLUMN stoplimit REAL NOT NULL DEFAULT 0",
    "ALTER TABLE pending_orders ADD COLUMN stoplimit REAL NOT NULL DEFAULT 0",
]

# An evaluation that has already cleared its target gains NOTHING from the rest
# of a winning trade -- the balance resets on promotion, so every dollar past
# the line is deleted -- while the trade can still reverse and cost the pass it
# had already earned. So the router trims that account's take profit to land
# just past the line. `tp_override` is what it sent; `target_buffer_pct` is how
# far past. Funded accounts are exempt: their threshold is claimed repeatedly
# and the surplus there is real money.
V16 = [
    "ALTER TABLE routing_decision ADD COLUMN tp_override REAL",
    "ALTER TABLE fleet_policy ADD COLUMN target_buffer_pct REAL NOT NULL DEFAULT 0.2",
]

# THE DAILY GATE DID NOT KNOW HOW BIG THE TRADE WAS. `daily_proximity_pct`
# stops routing at a fixed fraction of the day's allowance -- 20% of a 5% limit
# is "stop at 4% down" -- which is a sound floor and says nothing at all about
# whether the trade being sent RIGHT NOW can fit in what is left. At 0.95% risk
# and a $1,000 floor it held by $50, a margin between two unrelated settings;
# at the policy's own 4.5% ceiling the gate would have waved through a trade
# risking $4,500 against $1,000 of room. `daily_buffer_pct` is the cushion on
# top of one full loss, in percent of the account base -- the same unit and the
# same reason as `target_buffer_pct`, since commission and slippage make a "1R"
# loss cost slightly more than 1R.
V17 = [
    "ALTER TABLE fleet_policy ADD COLUMN daily_buffer_pct REAL NOT NULL DEFAULT 0.2",
]

# THE FLEET COPIED INTO NEWS RELEASES BECAUSE NOTHING ON THE BOX KNEW WHEN ONE
# WAS. Every firm here forbids trading a restricted release, and the one symbol
# this fleet actually trades -- XAUUSD -- sits under the most violent tag on the
# calendar.
#
# Three notes on the shape, each of which is a way to get it wrong:
#
# * **The natural key is `(source, at_utc, title, instrument)` and it needs all
#   four.** The feed publishes no id. `(title, date)` is NOT unique -- CAD and
#   USD both publish "Trade Balance" at 15:30 -- and `(date, title, instrument)`
#   is, measured across 619 events. A rescheduled event therefore arrives as a
#   NEW row while the old one is marked withdrawn, which is loud and is the
#   honest reading; the operator's `ignored` flag not surviving that fails in the
#   safe direction, because the window applies.
#
# * **`ignored` and `ignore_note` are the operator's hand and a refresh never
#   touches them.** Everything else in the row belongs to the feed and is
#   overwritten every half hour -- `actual` fills in after a release, `forecast`
#   gets revised.
#
# * **A manual blackout is a row with `source='manual'`, not a second table.** It
#   then reuses the filter, the window merge, the display and the audit trail for
#   nothing.
NEWS_EVENT_DDL = """
CREATE TABLE IF NOT EXISTS news_event (
    news_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source       TEXT    NOT NULL,
    at_utc       TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    instrument   TEXT    NOT NULL,
    -- The currency that moves the event, split out of the tag above: the feed
    -- writes either a bare currency ("CAD") or a basket whose first token is
    -- the one that matters ("USD + US Indices + XAUUSD + DXY"). It is a
    -- SPLIT, not a new fact, which is why v46 could backfill it exactly -- and
    -- it is the column FundedNext's own `country` field maps straight onto.
    currency     TEXT    NOT NULL DEFAULT '',
    impact       TEXT    NOT NULL,
    restriction  INTEGER NOT NULL DEFAULT 0,
    event_type   TEXT    NOT NULL DEFAULT 'normal',
    forecast     TEXT,
    previous     TEXT,
    actual       TEXT,
    article_url  TEXT,
    -- A manual blackout names its own end; a feed event's window is computed
    -- from the policy either side of `at_utc`.
    until_utc    TEXT,
    ignored      INTEGER NOT NULL DEFAULT 0,
    ignore_note  TEXT,
    first_seen   TEXT    NOT NULL,
    last_seen    TEXT    NOT NULL,
    withdrawn_at TEXT,
    UNIQUE (source, at_utc, title, instrument)
)
"""

# `withdrawn_at` is how a position gets OUT of a trade before a release, and it
# needed no EA change: the slave already closes a position whose master ticket is
# absent from both lists twice running, and already deletes a pending order that
# has left `/orders/pending`. Dropping the decision out of `routed_instructions`
# is the whole mechanism.
#
# It is deliberately a column on the decision rather than a status on the signal.
# The signal is the master's -- it is still open, and the trader still holds it.
# What ended is OUR copy of it, on this node, for a reason worth recording.
V18 = [
    NEWS_EVENT_DDL,
    "CREATE INDEX IF NOT EXISTS ix_news_at ON news_event(at_utc)",
    "ALTER TABLE routing_decision ADD COLUMN withdrawn_at TEXT",
    "ALTER TABLE routing_decision ADD COLUMN withdrawn_reason TEXT",
    "ALTER TABLE fleet_policy ADD COLUMN news_guard_enabled INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE fleet_policy ADD COLUMN news_flatten_enabled INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE fleet_policy ADD COLUMN news_block_lead_minutes INTEGER NOT NULL DEFAULT 15",
    "ALTER TABLE fleet_policy ADD COLUMN news_block_tail_minutes INTEGER NOT NULL DEFAULT 10",
    "ALTER TABLE fleet_policy ADD COLUMN news_flatten_lead_minutes INTEGER NOT NULL DEFAULT 10",
    "ALTER TABLE fleet_policy ADD COLUMN news_restricted_only INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE fleet_policy ADD COLUMN news_instruments TEXT NOT NULL "
    """DEFAULT '["USD + US Indices + XAUUSD + DXY"]'""",
    "ALTER TABLE fleet_policy ADD COLUMN news_calendar_max_age_minutes INTEGER NOT NULL DEFAULT 180",
]

# THE ALERT WAS RAISED AND THERE WAS NOWHERE FOR IT TO GO. On 26 August
# `orphan_unmapped` fired at 00:20:05, five seconds after the first bad fill,
# and was re-raised 27 times over 96 minutes before the stop-out. `notify.py`
# pushed it once, on a daemon thread, and then never again -- so the channel
# could only ever say that things had got worse, never that they had stayed
# that way or stopped.
#
# The outbox is the record of what was PUSHED, which is not the same as what
# HAPPENED -- `alert`, `execution` and `audit_log` are still the record.
# Three columns carry the whole design:
#
# * **`dedupe_key` is UNIQUE**, so a hook that fires twice, or a process that
#   restarts mid-send, cannot double-post. `signal:412` is one message for the
#   life of that trade.
# * **`message_id`** is what makes an edit possible at all. Without it every
#   update would be a new message, and the feed would be the thing it exists to
#   avoid.
# * **`queued_at` is the coalescing clock, and it is NOT `created_at`.** It
#   moves every time the body is rewritten, so the window is measured on the
#   current TEXT rather than on the row -- which is what turns five fills
#   arriving over two seconds into one edit instead of one edit per fill.
#
# `pin` is here because the halt message is pinned and the resume unpins it, and
# a message that behaves differently on the wire has to say so somewhere the
# worker can read.
NOTIFICATION_DDL = """
CREATE TABLE IF NOT EXISTS notification (
    notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- signal | close | alert | acct | halt | news | digest | spill | test
    kind        TEXT    NOT NULL,
    dedupe_key  TEXT    NOT NULL UNIQUE,
    topic       TEXT    NOT NULL CHECK (topic IN ('activity','alerts')),
    severity    TEXT    NOT NULL CHECK (severity IN ('info','warn','critical')),
    -- Rendered HTML, ready for the wire.
    body        TEXT    NOT NULL,
    -- Telegram's, once sent. NULL means never delivered.
    message_id  INTEGER,
    -- Threads a close under its open, and an escalation under its alert.
    -- **The KEY is what is stored and the id is resolved at SEND time**: the
    -- parent is usually still queued when the child is written -- a halt and
    -- its resume, an alert and its escalation -- so resolving the id up front
    -- left every thread flat.
    reply_to_key TEXT,
    reply_to    INTEGER,
    state       TEXT    NOT NULL CHECK (state IN
                    ('queued','sent','edited','failed','dropped')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL,
    queued_at   TEXT    NOT NULL,
    sent_at     TEXT,
    edited_at   TEXT,
    -- Criticals only, and NULL once the condition clears.
    escalate_at TEXT,
    pin         INTEGER NOT NULL DEFAULT 0,
    error       TEXT
)
"""

# **They are NOT in `defaults.yaml`**: the simulator has no Telegram, no clock
# and no channel, and a config field the engine never reads is the
# inert-parameter debt this repo has already paid off once. Same argument the
# news settings went in on, and `checks/parity.py` asserts the same thing about
# both.
#
# `notify_digest_hour_utc` is -1 for "follow `firm.daily_reset_hour_utc`" rather
# than NULL, because `control._carry_live_columns` reads "what was asked, else
# what is in force, else the documented default" -- a NULL in force falls
# through to the default on every supersede, so the setting could never be held.
V19 = [
    NOTIFICATION_DDL,
    "CREATE INDEX IF NOT EXISTS ix_notification_pending "
    "ON notification(state, queued_at)",
    "CREATE INDEX IF NOT EXISTS ix_notification_escalate "
    "ON notification(escalate_at) WHERE escalate_at IS NOT NULL",
    "ALTER TABLE fleet_policy ADD COLUMN notify_activity_enabled INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE fleet_policy ADD COLUMN notify_min_severity TEXT NOT NULL DEFAULT 'info'",
    "ALTER TABLE fleet_policy ADD COLUMN notify_coalesce_seconds INTEGER NOT NULL DEFAULT 3",
    "ALTER TABLE fleet_policy ADD COLUMN notify_escalate_minutes TEXT NOT NULL "
    """DEFAULT '[15,60,240]'""",
    "ALTER TABLE fleet_policy ADD COLUMN notify_digest_hour_utc INTEGER NOT NULL DEFAULT -1",
    "ALTER TABLE fleet_policy ADD COLUMN notify_rate_per_minute INTEGER NOT NULL DEFAULT 15",
]


# ---------------------------------------------------------------------------
# v20 -- the Funding Factory. Sequential hedged challenges upstream of the
# ladder: one account at a time, hedged so a failure costs ~$0, graduating to a
# funded seat on its first payout. See Prop_Hedge/docs/plans/factory/funding_factory_plan.md.
# ---------------------------------------------------------------------------

# One row per lineage. `sunk_cost` and `k_per_percent` are the model; everything
# else is either measurement or the frozen-per-stage bookkeeping that keeps K from
# being recomputed mid-stage.
HEDGE_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS hedge_ledger (
    account_id         INTEGER PRIMARY KEY REFERENCES prop_account(account_id),
    stage              TEXT    NOT NULL,
    -- Everything sunk into this lineage: fee + carried_in + each passed
    -- stage's REALISED hedge cost - payouts credited. Floors at zero, at which
    -- point K is 0 and the hedge correctly stops trading.
    sunk_cost          REAL    NOT NULL DEFAULT 0,
    -- **THE PART OF THE STAKE THAT HAPPENED SOMEWHERE ELSE.** Hedge losses
    -- this account took in phases it played before it entered the factory.
    -- Real money, already out of the float, with no `hedge_position` row and
    -- no `cash_flow` row on this account -- so it is the one component of
    -- `sunk_cost` that nothing else could reconstruct. Zero for every
    -- lineage bought fresh at Phase 1. See `hedger.CARRIED_IN_SQL`.
    carried_in         REAL    NOT NULL DEFAULT 0,
    -- Hedge/% = sunk / (MLL% - friction_allowance). FROZEN for the stage: it is
    -- written by hedger.start_stage and by nothing else.
    k_per_percent      REAL    NOT NULL DEFAULT 0,
    friction_allowance REAL    NOT NULL DEFAULT 0,
    friction_accrued   REAL    NOT NULL DEFAULT 0,
    lambda_exec        REAL    NOT NULL DEFAULT 0,
    lambda_basis       REAL    NOT NULL DEFAULT 0,
    -- EMA counters for the estimator, as JSON. Here rather than in columns
    -- because the shape is the estimator's business and migrating it should not
    -- need a migration.
    friction_state     TEXT,
    stage_hedge_pnl    REAL    NOT NULL DEFAULT 0,
    stage_trades       INTEGER NOT NULL DEFAULT 0,
    hedge_ratio        REAL    NOT NULL DEFAULT 1.0,
    -- Bumped on every start_stage. The agent ignores an older version, so an
    -- out-of-order reply on a flaky link cannot walk K back a stage.
    mandate_version    INTEGER NOT NULL DEFAULT 0,
    revoked            INTEGER NOT NULL DEFAULT 0,
    note               TEXT,
    updated_at         TEXT    NOT NULL
)
"""

# One row per prop trade, and its mirror. `basis_points` is the number that says
# whether the hedge is working at all.
HEDGE_POSITION_DDL = """
CREATE TABLE IF NOT EXISTS hedge_position (
    -- **COMPOSITE, AND THAT IS THE WHOLE POINT (multi-hedge Phase 0, 3.1).**
    -- `prop_ticket` was the primary key on its own, which is correct for
    -- exactly as long as one prop account is hedged at a time. Two firms'
    -- brokers hand out ticket numbers from their own counters and they
    -- WILL collide; under the old key the second pair silently replaced
    -- the first, and the symptom is a funded account reading as covered
    -- while it is naked. Nothing on any screen would have said so.
    prop_ticket   INTEGER NOT NULL,
    -- **NULLABLE, AND THAT IS NOT AN OVERSIGHT.** `delete_lineage` sets
    -- this to NULL to keep a pair when the attempt it belonged to is
    -- erased: the position was real, the money it made is in the float,
    -- and `effectiveness` counts it. SQLite permits repeated NULLs in a
    -- PRIMARY KEY, so two DETACHED pairs could share a ticket -- archival
    -- rows read only in aggregate, and no worse than before the key was
    -- composite. Every LIVE pair has an owner and is keyed on it, which
    -- is the collision that matters.
    account_id    INTEGER REFERENCES prop_account(account_id),
    hedge_ticket  INTEGER,
    symbol        TEXT,
    prop_side     TEXT,
    hedge_side    TEXT,
    order_type    TEXT,
    entry_mode    TEXT,
    lots          REAL,
    k_at_open     REAL,
    prop_entry    REAL,
    hedge_entry   REAL,
    basis_points  REAL,
    prop_sl REAL, prop_tp REAL, hedge_sl REAL, hedge_tp REAL,
    prop_exit REAL, hedge_exit REAL,
    exec_cost     REAL DEFAULT 0,
    realised_pnl  REAL DEFAULT 0,
    state         TEXT NOT NULL,
    note          TEXT,
    opened_at     TEXT,
    closed_at     TEXT,
    detect_latency_ms REAL,
    fill_latency_ms   REAL,
    PRIMARY KEY (account_id, prop_ticket)
)
"""

# **THE DAILY VERDICT, STORED, BECAUSE THE GATE IS A COUNT OF DAYS.**
#
# Multi-hedge Phase 0 item 4: a daily job that recomputes sunk, K and the
# committed figures from the pair rows and compares them with the ledger.
# Its own words: "it must run clean for two weeks before Phase 1."
#
# That sentence is only checkable if the verdicts are kept. An alert is
# not enough -- an alert says what is wrong NOW, and this gate is a
# question about a fortnight. One row per day, so the streak is a SELECT
# and not somebody's memory of whether anything went red last Tuesday.
FACTORY_RECON_DDL = """
CREATE TABLE IF NOT EXISTS factory_recon (
    day         TEXT PRIMARY KEY,       -- the firm's trading day
    at_ts       TEXT NOT NULL,
    verdict     TEXT NOT NULL,          -- 'clean' | 'drift' | 'skipped'
    checks      INTEGER NOT NULL DEFAULT 0,
    failures    INTEGER NOT NULL DEFAULT 0,
    worst       REAL,                   -- the largest absolute drift found
    detail      TEXT                    -- JSON: every check, pass or fail
)
"""

# **WHAT THE ALLOCATOR DECIDED, KEPT** (multi-hedge Phase 1).
#
# The phase's whole purpose is that nothing acts on these numbers and
# they are compared against what the system actually did. A number that
# is computed and thrown away cannot be compared with anything, so the
# shadow run is written down.
#
# CHANGE-GATED, like `reconciliation` and `account_snapshot` before it:
# the heartbeat arrives every few seconds and a row per heartbeat is the
# 86,400-a-day mistake this repository has already paid for once. A row
# when a figure moves, and a heartbeat row every `ALLOC_HEARTBEAT_SECONDS`
# so a flat stretch is still evidence the allocator was running.
HEDGE_ALLOCATION_DDL = """
CREATE TABLE IF NOT EXISTS hedge_allocation (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ts         TEXT NOT NULL,
    account_id    INTEGER REFERENCES prop_account(account_id),
    stage         TEXT,
    -- The reservation and the three figures it is built from, so a row
    -- can be argued with rather than merely believed.
    k_per_percent REAL,
    span_pct      REAL,     -- the EXCURSION it is reserved against
    friction      REAL,
    reservation   REAL,
    -- Fleet-wide, repeated on each row of the same instant: one SELECT
    -- answers "was the float over-committed at 14:03" without a join.
    committed     REAL,
    usable_equity REAL,
    headroom      REAL,
    verdict       TEXT,     -- 'ok' | 'tight' | 'over'
    note          TEXT
)
"""

# Versioned, append-only. Edited from the dashboard, audited on change, and never
# a Python literal anywhere else.
FACTORY_POLICY_DDL = """
CREATE TABLE IF NOT EXISTS factory_policy (
    version                 INTEGER PRIMARY KEY AUTOINCREMENT,
    hedge_ratio             REAL,
    cost_aware_sizing       INTEGER,
    include_basis_in_lambda INTEGER,
    friction_alpha          REAL,
    max_friction_share      REAL,
    mandate_ttl_seconds     REAL,
    mandate_refresh_seconds REAL,
    basis_alert_points      REAL,
    max_hedge_lots          REAL,
    deadman_seconds         REAL,
    mirror_brackets         INTEGER,
    require_confirm         INTEGER,
    execute                 INTEGER,
    on_basis_blowout        TEXT,
    symbol_map              TEXT,
    -- `n_eval1`, `n_eval2` and `n_funded` were here: a trades-to-fail divisor
    -- per stage, from which risk% = MLL%/N. The trader sizes each trade on
    -- its own merits, so the divisor described a plan nobody was following
    -- and everything derived from it was wrong by whatever the real trade
    -- size was. Dropped in v29 rather than left to rot: this table is
    -- append-only history, and a column still sitting in it reads as a
    -- setting somebody could go back to.
    note                    TEXT,
    created_by              TEXT,
    -- The hedge gate's own settings; see V30 for why the news
    -- window here is a different question from news_* above.
    hedge_news_guard_enabled INTEGER DEFAULT 1,
    hedge_news_lead_minutes  INTEGER DEFAULT 20,
    hedge_news_tail_minutes  INTEGER DEFAULT 10,
    hedge_min_leverage       INTEGER DEFAULT 2000,
    hedge_margin_level_warn  REAL    DEFAULT 300.0,
    hedge_margin_level_bad   REAL    DEFAULT 150.0,
    hedge_news_cap_leverage  INTEGER DEFAULT 200,
    -- **WHAT THE FLOAT CAN CARRY, AS OPPOSED TO WHAT POLICY PERMITS.** See
    -- V32: `max_hedge_lots` above is a number somebody typed, and nothing
    -- anywhere compared it with the hedge account's equity.
    hedge_float_target           REAL DEFAULT 3000.0,
    lineage_dead_margin_pct      REAL DEFAULT 0.25,
    hedge_capacity_excursion     REAL DEFAULT 15.0,
    hedge_capacity_equity_share  REAL DEFAULT 0.80,
    hedge_capacity_action        TEXT DEFAULT 'warn',
    -- **THE PHASE 0 EXIT GATE'S OWN THRESHOLD.** See V33: it used to read
    -- `basis_alert_points`, and one number cannot answer both questions.
    basis_ready_points           REAL DEFAULT 300.0,
    -- Multi-hedge. See V49: how many lineages may be open, whether the
    -- allocator refuses or merely watches, and the EXCURSION half of the
    -- reservation (the friction half is charged per lineage inside it).
    max_lineages                 INTEGER DEFAULT 30,
    allocator_enforce            INTEGER DEFAULT 1,
    reservation_excursion        REAL DEFAULT 1.0,
    -- V42. **THE HEDGE'S BRACKETS ARE A BACKSTOP, NOT THE EXIT.** Mirrored at
    -- the prop's own prices they fire on the OPPOSITE SIDE OF THE SPREAD: a
    -- prop long closes at the bid, its mirror short closes at the ask, so the
    -- hedge's stop is reached one whole spread earlier -- every time, by
    -- construction. Measured 18 Nov 2026: the hedge stopped out at 3789.41
    -- and the prop reached the same number two minutes later. Push each
    -- bracket this far BEYOND the prop's and the broker can no longer close
    -- the hedge before the agent does. Percent of price.
    mirror_bracket_buffer_pct    REAL DEFAULT 0.01,
    -- V43. How far above break-even a payout is aimed, in points of the
    -- starting balance. See the v43 note: one point is worth the lineage's
    -- own edge per point, not a fixed sum.
    payout_buffer_pct            REAL DEFAULT 1.0,
    -- V42. 0 means the hedge is left on its own brackets when the prop leg
    -- closes, rather than being closed at market with it. The operator's
    -- call: a mirror that is not unwound can still reach its take-profit if
    -- price turns back. See `hedge_position.runon_pnl` -- what it earns or
    -- loses after the mirror is over is booked apart from the stage, because
    -- the stage's arithmetic only describes the part that mirrored something.
    hedge_closes_with_prop       INTEGER DEFAULT 0,
    -- V42. A prop trade at or below this is a DAY-COUNT trade: placed to
    -- satisfy a firm's minimum-trading-days rule, far too small to hedge
    -- (0.01 prop lots asks for 0.0006 hedge lots against a 0.01 minimum) and
    -- far too small to matter -- one ounce of gold against a 10% max loss.
    -- Recorded and tagged, never hedged, and never alerted. The threshold is
    -- on the PROP side on purpose: "the hedge came out below the broker
    -- minimum" would also be true of a large trade if K ever fell far enough,
    -- and that is real exposure, not a token.
    token_trade_max_lots         REAL DEFAULT 0.02,
    -- V42. Which calendar rows the HEDGE window treats as a leverage risk.
    -- Both were hard-coded: every high and medium event, on every instrument,
    -- which on 18 Nov 2026 meant eight windows in a day where one was about
    -- gold. JSON lists so the dashboard can offer them as checkboxes -- AUD
    -- belongs on the list the day an AUD release starts moving gold.
    hedge_news_impacts           TEXT DEFAULT '["high"]',
    hedge_news_instruments       TEXT DEFAULT '["USD + US Indices + XAUUSD + DXY"]',
    created_at              TEXT NOT NULL
)
"""

# The factory's own append-only event log. `signal_event` could not be reused:
# its `master_ticket` is NOT NULL and a PROP_SNAPSHOT has no ticket, and it has no
# payload column to carry the agent's event shape.
FACTORY_EVENT_DDL = """
CREATE TABLE IF NOT EXISTS factory_event (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    -- The agent's Event.key. UNIQUE is the whole idempotency guarantee: delivery
    -- is at-least-once, so a replayed fill must not be able to open a second
    -- hedge. Snapshots carry a unique counter in their key because they describe
    -- STATE and every one must be applied.
    key         TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL,
    prop_ticket INTEGER,
    payload     TEXT NOT NULL,
    source_node TEXT,
    at_ts       TEXT,
    received_at TEXT NOT NULL
)
"""

# The friction estimator's running state. Its OWN table rather than a key in
# `meta`: `meta` is "keep" in the reset plan and this is measurement derived from
# trades, so it belongs wherever those trades go. One row.
FACTORY_FRICTION_DDL = """
CREATE TABLE IF NOT EXISTS factory_friction (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    -- lambda = execCost / (K x risk%) = costPerLot / (stop_points x point_value).
    -- A property of the BROKER AND THE STRATEGY, not of any one account, which is
    -- why it is fleet-wide: keyed per account it reset on every new lineage and
    -- cost-aware sizing never engaged at all.
    state       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
)
"""

FACTORY_HEARTBEAT_DDL = """
CREATE TABLE IF NOT EXISTS factory_heartbeat (
    node_id       TEXT PRIMARY KEY,
    role          TEXT NOT NULL,
    lineage_id    TEXT,
    -- Process health and TERMINAL health are different failures: a role
    -- heartbeating through a dead MT5 link looks perfectly healthy while hedging
    -- nothing, so both are stored and the dashboard shows both.
    session_alive INTEGER NOT NULL DEFAULT 0,
    execute       INTEGER NOT NULL DEFAULT 0,
    poll_interval_ms INTEGER,
    outbox_unsent INTEGER,
    last_ping     TEXT NOT NULL,
    note          TEXT
)
"""

# `node.role` carries a CHECK, and SQLite cannot widen one in place -- the table
# has to be rebuilt. Done explicitly here rather than by dropping the constraint,
# because the constraint is what stops a typo becoming a node nobody routes to.
V20 = [
    HEDGE_LEDGER_DDL,
    HEDGE_POSITION_DDL,
    HEDGE_ALLOCATION_DDL,
    FACTORY_RECON_DDL,
    FACTORY_POLICY_DDL,
    FACTORY_EVENT_DDL,
    FACTORY_FRICTION_DDL,
    FACTORY_HEARTBEAT_DDL,
    "CREATE INDEX IF NOT EXISTS factory_event_kind "
    "ON factory_event (kind, event_id)",
    "CREATE INDEX IF NOT EXISTS hedge_position_state ON hedge_position (state)",
    "CREATE INDEX IF NOT EXISTS hedge_position_account "
    "ON hedge_position (account_id)",
    """CREATE TABLE node_v20 (
        node_id        TEXT PRIMARY KEY,
        role           TEXT NOT NULL CHECK (role IN
                           ('master','slave','prop','hedge')),
        account_id     INTEGER REFERENCES prop_account(account_id),
        broker         TEXT,
        ea_version     TEXT,
        terminal_build INTEGER,
        first_seen     TEXT NOT NULL,
        last_ping      TEXT,
        note           TEXT
    )""",
    "INSERT INTO node_v20 (node_id, role, account_id, broker, ea_version, "
    "terminal_build, first_seen, last_ping, note) "
    "SELECT node_id, role, account_id, broker, ea_version, terminal_build, "
    "first_seen, last_ping, note FROM node",
    "DROP TABLE node",
    "ALTER TABLE node_v20 RENAME TO node",
]


# v21 Two covering indexes for the "latest row for this key" lookups on the
#     hot path, which the obvious index does not serve: ordering by `at_ts`
#     when the query orders by the autoincrement id makes SQLite collect every
#     row for the key and sort it in a temp B-tree to take one. At 72k
#     reconciliation rows across six accounts that was ~12k rows sorted on
#     EVERY master sync -- 10% of a CPU on a 2-vCPU box, enough for the host to
#     throttle the whole machine.
#
#     They live here and NOT in `INDEXES`, which is spliced into v2: at v2
#     `reconciliation` does not exist yet, so a fresh install would die
#     creating an index on a missing table. A fresh file runs every migration,
#     so it still ends up with both.
V21 = [
    "CREATE INDEX IF NOT EXISTS ix_recon_latest ON reconciliation(account_id, recon_id DESC)",
    "CREATE INDEX IF NOT EXISTS ix_snapshot_latest ON account_snapshot(node_id, snapshot_id DESC)",
]

# v22 The heartbeat's own facts, as JSON. One column rather than twenty typed
#     ones: the readiness panel asks "will the next trade be hedged", the list
#     of things that can answer no grows with every failure we find, and a
#     migration per question is how that list stops growing. The typed columns
#     above stay -- they are what `fleet.node_status` and the roles table read.
V22 = ["ALTER TABLE factory_heartbeat ADD COLUMN facts TEXT"]

# One row per attempt x stage, written when the stage STARTS and stamped when it
# ends. Append-only.
#
# `hedge_ledger` cannot be this table. It is PRIMARY KEY (account_id) -- one row
# per attempt, holding whatever stage it is on now -- and `start_stage` resets
# `stage_hedge_pnl`, `stage_trades` and `friction_accrued` to zero through its
# ON CONFLICT clause. That reset is CORRECT: K must freeze from a clean base, and
# `close_stage` deliberately reads the accumulators immediately before it. But it
# means the stage you just finished loses its K, its realised hedge P&L and its
# trade count the instant you record the pass. Attempt 9's journey -- K 75 -> 150
# -> 195 as sunk compounded 600 -> 1200 -> 1950 -- survives today ONLY inside
# `audit_log.after_json`, which no view reads.
#
# So the numbers are copied here as they are decided, by the one function that
# decides them. Nothing in this table is ever read back into sizing: it is a
# record, and a second copy of the sizing authority is what over-hedged 2.9x.
HEDGE_STAGE_DDL = """
CREATE TABLE IF NOT EXISTS hedge_stage (
    stage_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id         INTEGER NOT NULL REFERENCES prop_account(account_id),
    stage              TEXT    NOT NULL,
    -- 1, 2, 3 within the attempt. Ordering by stage NAME would be wrong the day
    -- a firm adds a third evaluation, and ordering by stage_id breaks if two
    -- attempts interleave.
    seq                INTEGER NOT NULL,
    -- Frozen at entry: what start_stage computed, copied from what it wrote.
    sunk_at_entry      REAL    NOT NULL DEFAULT 0,
    k_per_percent      REAL    NOT NULL DEFAULT 0,
    hedge_ratio        REAL    NOT NULL DEFAULT 1,
    friction_allowance REAL    NOT NULL DEFAULT 0,
    lots_per_prop_lot  REAL,
    -- Measured across the stage.
    hedge_pnl          REAL    NOT NULL DEFAULT 0,
    exec_cost          REAL    NOT NULL DEFAULT 0,
    pairs              INTEGER NOT NULL DEFAULT 0,
    refusals           INTEGER NOT NULL DEFAULT 0,
    prop_balance_in    REAL,
    prop_balance_out   REAL,
    -- Settlement. 'running' until the stage ends.
    outcome            TEXT    NOT NULL DEFAULT 'running',
    booked_pass_cost   REAL,
    sunk_at_exit       REAL,
    opened_at          TEXT    NOT NULL,
    closed_at          TEXT,
    UNIQUE (account_id, seq)
)
"""

# v23 `hedge_stage`, plus the stage a pair was taken in.
#
#     The two columns on `hedge_position` are what make "the hedge result for
#     eval1" a query rather than a guess: a pair could be attributed to its
#     ACCOUNT but never to its STAGE, so after an advance every new pair joined
#     the previous stage's bucket silently.
V23 = [
    HEDGE_STAGE_DDL,
    "CREATE INDEX IF NOT EXISTS hedge_stage_account ON hedge_stage (account_id, seq)",
    "ALTER TABLE hedge_position ADD COLUMN stage TEXT",
    "ALTER TABLE hedge_position ADD COLUMN stage_id INTEGER",
    # Seed the stage that is running RIGHT NOW from the ledger, so the journey is
    # consistent from the first request after deploy instead of starting with a
    # hole. Only live lineages: a settled one has already lost its accumulators
    # and inventing a row for it would be fiction. `seq` is 1 because an attempt
    # mid-journey cannot be reconstructed either -- `_backfill_note` on the view
    # says so rather than the table pretending.
    """INSERT INTO hedge_stage (account_id, stage, seq, sunk_at_entry,
           k_per_percent, hedge_ratio, friction_allowance, lots_per_prop_lot,
           hedge_pnl, exec_cost, pairs, refusals, prop_balance_in, outcome,
           opened_at)
       SELECT l.account_id, l.stage, 1, l.sunk_cost, l.k_per_percent,
              l.hedge_ratio, l.friction_allowance,
              -- The number the agent actually applies. Derived the same way
              -- `hedger.mandate` derives it, because a stage row showing
              -- 0.0000 lots per prop lot reads as "not hedging".
              CASE WHEN COALESCE(a.starting_balance,0) > 0
                   THEN l.k_per_percent * 100.0 / a.starting_balance ELSE 0 END,
              l.stage_hedge_pnl, l.friction_accrued, l.stage_trades,
              -- Refusals already recorded for this lineage. They are counted
              -- from the pair rows because nothing counted them before: the
              -- column is incremented per event from here on, and a stage that
              -- reported 0 refused while the Now panel listed twenty would be
              -- the page arguing with itself.
              (SELECT COUNT(*) FROM hedge_position h
                WHERE h.account_id = a.account_id AND h.state = 'refused'),
              a.starting_balance, 'running',
              -- When this stage BEGAN, not when its ledger row was last
              -- touched: `updated_at` moves on every trade, so it read as
              -- though the stage had started minutes ago. `activated_at` is
              -- null for a factory lineage -- it is never seated -- so the fee
              -- is the earliest honest evidence the attempt existed.
              COALESCE(a.activated_at,
                       (SELECT MIN(at_ts) FROM cash_flow c
                         WHERE c.account_id = a.account_id
                           AND c.kind = 'eval_fee'),
                       a.created_at, l.updated_at)
         FROM hedge_ledger l JOIN prop_account a USING (account_id)
        WHERE a.closed_at IS NULL AND l.revoked = 0""",
    # And attribute the pairs already recorded for that lineage to it.
    """UPDATE hedge_position SET
           stage = (SELECT s.stage FROM hedge_stage s
                     WHERE s.account_id = hedge_position.account_id
                       AND s.closed_at IS NULL),
           stage_id = (SELECT s.stage_id FROM hedge_stage s
                        WHERE s.account_id = hedge_position.account_id
                          AND s.closed_at IS NULL)
       WHERE stage_id IS NULL AND account_id IN
             (SELECT account_id FROM hedge_stage WHERE closed_at IS NULL)""",
]

# Where the hedge account's money actually is, over time.
#
# The factory's bankroll is NOT `cash_flow`. That table is the ladder's: one
# deposit and five evaluation fees from August, none of which the hedge system
# spent or earned. Drawing it under "the bankroll" on the Factory tab put a
# $3,500 line on screen belonging to a different experiment.
#
# The number that matters here is the personal account the hedges are placed on,
# and the hedge agent already reports it -- balance, equity, margin_free,
# broker_login, currency -- in the facts on EVERY heartbeat, five seconds apart.
# All of it was going into `factory_heartbeat.facts`, where each ping overwrites
# the last, so only the present was ever knowable. Nothing in this table is
# typed in by anyone.
AGENT_EQUITY_DDL = """
CREATE TABLE IF NOT EXISTS agent_equity (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id       TEXT NOT NULL,
    role          TEXT NOT NULL,
    broker_login  TEXT,
    balance       REAL,
    equity        REAL,
    margin_free   REAL,
    currency      TEXT,
    at_ts         TEXT NOT NULL
)
"""

# v24 `agent_equity`. BOTH roles: the prop account's equity over time is its
#     drawdown against the max loss, which is the other half of the same
#     picture and costs nothing extra to keep.
V24 = [
    AGENT_EQUITY_DDL,
    "CREATE INDEX IF NOT EXISTS agent_equity_role ON agent_equity (role, at_ts)",
]

# Where the hedging money actually lives, as a record rather than an inference.
#
# Before v25 there was no such record. `hedge_account()` answered "what is the
# hedge account" with whatever the newest heartbeat happened to say, so:
#
#   * two accounts used in sequence (474741214, then 474724154) were
#     indistinguishable from one account that jumped 627.89 and then 3,627.89
#     -> 3,000.00;
#   * the chart's start line was the first balance ever REPORTED, which on
#     474724154 was a reading taken mid-churn and 32.83 off the real opening;
#   * no attempt could be traced to the account that carried its hedges -- the
#     two had to be told apart by comparing timestamps by hand;
#   * and a deposit, a withdrawal or a transfer was invisible, so
#     `reconcile()` could only ever compare a DELTA since a lineage opened and
#     had to report every real movement as drift.
#
# `funded` is a cache of this account's funding rows in `cash_flow`, kept here
# for the same reason `prop_account` caches `balance`: every view needs it.
# `balance`/`equity` are the broker's own numbers, refreshed from the hedge
# agent's heartbeat and never typed -- a new login is DISCOVERED (see
# `factory._discover_hedge_account`), not entered.
HEDGE_ACCOUNT_DDL = """
CREATE TABLE IF NOT EXISTS hedge_account (
    hedge_account_id INTEGER PRIMARY KEY AUTOINCREMENT,
    label            TEXT,
    broker           TEXT,
    broker_login     TEXT NOT NULL,
    broker_server    TEXT,
    currency         TEXT NOT NULL DEFAULT 'USD',
    funded           REAL NOT NULL DEFAULT 0,
    balance          REAL,
    equity           REAL,
    margin_free      REAL,
    -- The first balance this account was ever seen holding. A PROXY for the
    -- opening deposit, not the deposit itself: it is whatever the agent read
    -- first, which can land mid-trade. It seeds the funding prompt and is
    -- never used as the baseline once a funding row exists.
    first_balance    REAL,
    first_seen       TEXT NOT NULL,
    last_seen        TEXT,
    -- discovered: seen on the wire, nobody has said where its money came from
    -- active:     the account hedges are placed on now
    -- retired:    kept for its history; no longer trading
    status           TEXT NOT NULL DEFAULT 'discovered'
                     CHECK (status IN ('discovered','active','retired')),
    closed_at        TEXT,
    closing_balance  REAL,
    node_id          TEXT,
    note             TEXT,
    UNIQUE (broker_login, broker_server)
)
"""

# v25. The hedge account registry, its money in `cash_flow`, and the link from
#      a pair to the account that carried it.
#
# `cash_flow` is rebuilt rather than extended because SQLite cannot widen a
# CHECK, exactly as V12 did for the same table and the same reason. Two kinds
# join it:
#
#   hedge_funding     capital INTO a hedge account. Negative: it leaves the
#                     bankroll. Spendable money becomes float at a broker.
#   hedge_withdrawal  money OUT of a hedge account. Positive: it returns to
#                     the bankroll, which is how a profit-take is recorded.
#
# And `hedge_account_id` makes one existing kind answer a question it could
# not: an `eval_fee` with it set was PAID OUT OF THE HEDGE ACCOUNT, so it
# leaves the float and never touches `available`. With it NULL the fee came
# from the bankroll, which is the default and what a card payment is.
V25 = [
    HEDGE_ACCOUNT_DDL,
    "CREATE INDEX IF NOT EXISTS hedge_account_login "
    "ON hedge_account (broker_login)",
    "PRAGMA foreign_keys=off",
    """CREATE TABLE cash_flow_v25 (
        flow_id    INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id INTEGER REFERENCES prop_account(account_id),
        hedge_account_id INTEGER REFERENCES hedge_account(hedge_account_id),
        firm_id    TEXT REFERENCES firm(firm_id),
        kind       TEXT NOT NULL CHECK (kind IN
                     ('deposit','withdrawal','eval_fee','fee_refund','payout',
                      'chargeback','adjustment','hedge_funding',
                      'hedge_withdrawal')),
        amount     REAL NOT NULL,
        currency   TEXT NOT NULL DEFAULT 'USD',
        at_ts      TEXT NOT NULL,
        reference  TEXT,
        entered_by TEXT NOT NULL,
        note       TEXT
    )""",
    """INSERT INTO cash_flow_v25 (flow_id, account_id, firm_id, kind, amount,
                                  currency, at_ts, reference, entered_by, note)
       SELECT flow_id, account_id, firm_id, kind, amount, currency, at_ts,
              reference, entered_by, note FROM cash_flow""",
    "DROP TABLE cash_flow",
    "ALTER TABLE cash_flow_v25 RENAME TO cash_flow",
    "CREATE INDEX IF NOT EXISTS ix_cash_account ON cash_flow(account_id, at_ts)",
    "CREATE INDEX IF NOT EXISTS ix_cash_kind ON cash_flow(kind, at_ts)",
    "CREATE INDEX IF NOT EXISTS ix_cash_hedge "
    "ON cash_flow(hedge_account_id, at_ts)",
    "PRAGMA foreign_keys=on",
    "ALTER TABLE hedge_position ADD COLUMN hedge_account_id INTEGER "
    "REFERENCES hedge_account(hedge_account_id)",
    "ALTER TABLE hedge_stage ADD COLUMN hedge_account_id INTEGER "
    "REFERENCES hedge_account(hedge_account_id)",
    # SEED THE REGISTRY FROM WHAT THE AGENTS ALREADY SAID. Every hedge login
    # that has ever reported a balance becomes a row, with its first and last
    # readings. This is the same walk `factory._discover_hedge_account` does
    # from here on; doing it once in the migration means the Hedge tab is
    # populated on the first request after deploy rather than after the next
    # heartbeat.
    """INSERT INTO hedge_account (broker_login, currency, first_balance,
                                  balance, equity, first_seen, last_seen,
                                  status, note)
         SELECT e.broker_login,
                COALESCE(MAX(e.currency), 'USD'),
                (SELECT balance FROM agent_equity x WHERE x.role='hedge'
                  AND x.broker_login = e.broker_login ORDER BY x.id LIMIT 1),
                (SELECT balance FROM agent_equity x WHERE x.role='hedge'
                  AND x.broker_login = e.broker_login ORDER BY x.id DESC LIMIT 1),
                (SELECT equity FROM agent_equity x WHERE x.role='hedge'
                  AND x.broker_login = e.broker_login ORDER BY x.id DESC LIMIT 1),
                MIN(e.at_ts), MAX(e.at_ts),
                'discovered',
                'discovered from the agent equity series at v25'
           FROM agent_equity e
          WHERE e.role='hedge' AND e.broker_login IS NOT NULL
          GROUP BY e.broker_login""",
    # The newest one is the one in use. Everything older is history.
    """UPDATE hedge_account SET status='active'
        WHERE hedge_account_id = (SELECT hedge_account_id FROM hedge_account
                                   ORDER BY last_seen DESC LIMIT 1)""",
    """UPDATE hedge_account SET status='retired', closed_at=last_seen,
                                closing_balance=balance
        WHERE status='discovered'""",
    # Tie the pairs already on record to the account that carried them, by the
    # window in which that account was the one reporting. This is exactly the
    # timestamp comparison that had to be done by hand to work out that the
    # +244.20 of 14 Oct belonged to an account attempt 14 never traded.
    """UPDATE hedge_position SET hedge_account_id = (
           SELECT h.hedge_account_id FROM hedge_account h
            WHERE hedge_position.opened_at >= h.first_seen
              AND (h.closed_at IS NULL OR hedge_position.opened_at <= h.closed_at)
            ORDER BY h.first_seen DESC LIMIT 1)
        WHERE opened_at IS NOT NULL""",
    """UPDATE hedge_stage SET hedge_account_id = (
           SELECT hp.hedge_account_id FROM hedge_position hp
            WHERE hp.stage_id = hedge_stage.stage_id
              AND hp.hedge_account_id IS NOT NULL LIMIT 1)""",
]

# The day's low water mark, and the two lines that colour it.
#
# A DAILY LOSS LIMIT IS THE ONE LINE THAT COULD KILL AN ATTEMPT UNSEEN. The
# distance to it was computable all along -- `firm.daily_loss_pct`,
# `prop_account.daily_start_balance` and `fleet.headroom` have carried it since
# v4 -- but nothing on the Factory tab asked, and `safety.check_limits` only
# runs on the copier's sync path, never on the factory's heartbeat. On 15 Oct
# attempt 15's equity reached 91,741 against a day that opened at 100,000: a
# 5% allowance spent nearly twice over, with the page showing "2.98% to max
# loss" as though the only line that mattered were the 9% one.
#
# `balance` and `equity` on `prop_account` are the LAST tick, so by the time
# anyone looks the worst point of the day is gone -- and it is the worst point,
# not the current one, that says whether the line has already been crossed. The
# chart series in `agent_equity` is thinned at 0.25% of balance (EQUITY_MIN_MOVE)
# precisely so it does not grow a row every five seconds, which makes it the
# wrong place to read a limit from: on a $100k account that is a $250 blind
# spot on a $5,000 allowance. So the extreme is folded into the account row on
# every snapshot, beside the anchor it is measured against, and rolled by the
# same code at the same hour -- one definition of when the day turns over.
#
# The two shares are POLICY, not firm data, and they are shares rather than
# percentages on purpose: the amber and red lines are 50% and 70% OF THE FIRM'S
# OWN ALLOWANCE, so a firm with a 4% daily rule warns at 2.0/2.8 and one with
# 6% warns at 3.0/4.2 without anyone editing anything. A hardcoded "3.5%" is
# only ever right for one firm.
V26 = [
    "ALTER TABLE prop_account ADD COLUMN day_low_balance REAL",
    "ALTER TABLE prop_account ADD COLUMN day_low_equity  REAL",
    "ALTER TABLE factory_policy ADD COLUMN daily_warn_share   REAL",
    "ALTER TABLE factory_policy ADD COLUMN daily_danger_share REAL",
]

# WHEN THESE BOOKS WERE SET, AND WHY THAT HAS TO BE WRITTEN DOWN.
#
# A freshly-bought challenge is at its starting balance. That is not a guess,
# it is what "starting balance" means -- and the corollary is that a balance
# CANNOT move away from it without a trade. The prop agent does not know any of
# this: it reports whatever terminal it is attached to, every five seconds, and
# for the minutes between buying a challenge and resetting the demo (or logging
# into the new account) what it is attached to is the PREVIOUS account.
#
# 16 Oct 2026, three times in one day. A new eval was opened while the terminal
# still held the blown attempt's 91,058, `fleet.touch_account` anchored the new
# day there, the operator then reset Exness to 100,000 -- and the card read
# "TODAY'S GAIN +8,942.00, today's limit is 14.82%". The same sequence after a
# phase pass anchored at 110,188 and then read a 9.25% loss, which raised a
# critical saying the firm had failed a stage that had never placed a trade.
#
# `books_opened_at` is the moment the books were last stated. Until this account
# trades after it, a snapshot that contradicts them is not about this account,
# and `touch_account` ignores it rather than averaging two different accounts
# into one row. See `fleet.open_a_fresh_day` and `fleet.books_are_unproven`.
V27 = [
    "ALTER TABLE prop_account ADD COLUMN books_opened_at TEXT",
]

# WHAT THE TERMINAL IS SAYING WHILE WE ARE NOT LISTENING.
#
# v27 made `touch_account` ignore a snapshot that contradicts freshly-stated
# books, which is right -- and silent, which is not. A freeze nobody can see is
# indistinguishable from an account that is simply fine, so a misconfigured
# agent pointed at the wrong terminal would sit behind a healthy-looking card
# for ever.
#
# This is the last reading that was ignored, so the operator is told the one
# thing they can act on: "the terminal is showing 91,058.00 -- that is the
# previous account". Null means nothing is being ignored, which is the ordinary
# case: a terminal that has already been switched over agrees with the books
# and its ticks land normally.
V28 = [
    "ALTER TABLE prop_account ADD COLUMN unproven_reading REAL",
]

V29 = [
    "ALTER TABLE firm ADD COLUMN eval2_fail_pct REAL",
    # Seeded rather than left NULL. NULL already means "the same line as phase
    # 1" and `fleet.fail_pct` honours that, but a Firms table showing a dash
    # under P2 fail reads as "no rule on file" -- which is the one thing it
    # does not mean. Writing it makes every row say out loud what it has
    # always done.
    "UPDATE firm SET eval2_fail_pct = eval_fail_pct WHERE eval2_fail_pct IS NULL",
    # N IS GONE, and so is the per-stage risk it implied. The column held
    # `MLL / trades-to-fail` frozen at the moment a stage opened -- a plan the
    # trader was not following, since each trade is sized on its own merits.
    # Nothing reads it and K never did: see `hedger.StageParams`.
    "ALTER TABLE hedge_stage DROP COLUMN risk_pct_points",
    "ALTER TABLE factory_policy DROP COLUMN n_eval1",
    "ALTER TABLE factory_policy DROP COLUMN n_eval2",
    "ALTER TABLE factory_policy DROP COLUMN n_funded",
]

V30 = [
    # THE HEDGE GATE. Three settings for the window the HEDGE BROKER imposes,
    # which is a different question from the one `news_*` already answers.
    #
    # `news_block_lead_minutes` and friends are the PROP FIRM's rule -- may
    # this account trade through the release -- filtered on `restriction`, the
    # flag the feed sets for FundedNext's restricted list. Exness does not read
    # that flag. It caps new XAU/XAG positions at 1:200 around any high-impact
    # release, and this calendar carries 54 high-impact events with
    # restriction = 0 that the fleet guard cannot see.
    #
    # Defaults are WIDER than Exness publishes (15 before, 5 after). Their own
    # page says 5 minutes after and two third-party write-ups say 90 seconds,
    # so the rulebook is not something to be precise about from here -- and the
    # cost of being wrong is not symmetric. Five unnecessary minutes of a
    # blocked light cost nothing: the trader is not stopped and the prop
    # account is not touched. One unguarded minute inside a real window is a
    # hedge the broker refuses on margin, which is a prop position running
    # uncovered.
    "ALTER TABLE factory_policy ADD COLUMN hedge_news_guard_enabled INTEGER",
    "ALTER TABLE factory_policy ADD COLUMN hedge_news_lead_minutes INTEGER",
    "ALTER TABLE factory_policy ADD COLUMN hedge_news_tail_minutes INTEGER",
    # The account's nominal tier, below which the gate says so. Not the
    # blocking check -- the broker's own `order_check` is, see V31 -- but a
    # broker-side change to the account itself has no other way of being seen.
    "ALTER TABLE factory_policy ADD COLUMN hedge_min_leverage INTEGER",
    # Margin level (equity/margin) floors. The number the broker liquidates on.
    "ALTER TABLE factory_policy ADD COLUMN hedge_margin_level_warn REAL",
    "ALTER TABLE factory_policy ADD COLUMN hedge_margin_level_bad REAL",
    """UPDATE factory_policy
          SET hedge_news_guard_enabled = COALESCE(hedge_news_guard_enabled, 1),
              hedge_news_lead_minutes  = COALESCE(hedge_news_lead_minutes, 20),
              hedge_news_tail_minutes  = COALESCE(hedge_news_tail_minutes, 10),
              hedge_min_leverage       = COALESCE(hedge_min_leverage, 2000),
              hedge_margin_level_warn  = COALESCE(hedge_margin_level_warn, 300.0),
              hedge_margin_level_bad   = COALESCE(hedge_margin_level_bad, 150.0)""",
]

V31 = [
    # **THE CAP THE BROKER APPLIES, WHICH THE TERMINAL CANNOT BE ASKED FOR.**
    #
    # V30's comment above said the blocking check was `order_calc_margin`,
    # "because Exness restricts by raising margin and leaves `leverage`
    # reporting 2000 throughout". The second half is right and the first half
    # was not. `order_calc_margin` is a LOCAL formula: the terminal reads the
    # symbol spec and the account leverage and divides for itself. Measured on
    # the live float at 17:59 UTC on 28 Oct 2026, one minute before an FOMC
    # release: `margin_initial` 0.0, and a flat 1:2000 at every size from 0.01
    # to 5 lots. It returns the account tier for ever and cannot show a
    # restriction at all.
    #
    # The agent asks `order_check` now -- the same call the terminal makes to
    # decide whether to grey out the Buy button, which returns the margin that
    # order would hold AND the broker's verdict on it. So a restriction
    # arrives as a measurement and this column does NOT price anything.
    #
    # It is the cap Exness PUBLISHES for new XAU/XAG around high-impact news,
    # named in the gate's news row so the operator knows what to watch for. A
    # column rather than a constant because it is the broker's rule, not ours.
    # It was briefly used to price the float and that was wrong: on 28 Oct the
    # hedge for a 5-lot prop trade opened at 18:27:39 UTC, inside the window,
    # and the server took 70.63 on 141,268 notional. 1:2000. The cap did not
    # apply, and a published rule is not a reading.
    "ALTER TABLE factory_policy ADD COLUMN hedge_news_cap_leverage INTEGER",
    """UPDATE factory_policy
          SET hedge_news_cap_leverage = COALESCE(hedge_news_cap_leverage, 200)""",
]

V32 = [
    # **THE HEDGE FLOAT COULD NOT CARRY THE HEDGES IT WAS BEING TOLD TO
    # PLACE, AND NOTHING ANYWHERE WAS LOOKING.**
    #
    # 27 Oct 2026, the live numbers: hedge equity $1,362.48, margin free
    # $1,159.64, one open lot of XAUUSDr, `max_hedge_lots` 6.0,
    # `lots_per_prop_lot` 0.2020.
    #
    # One lot of gold is 100 oz: $100 of P&L per $1.00 of gold. Against
    # $1,362 of equity that is **$13.62 of adverse movement to zero**, and
    # that session's own prop entries spanned 4002.49 -> 4057.03 -- $54.54 in
    # one session. At the policy ceiling it is far worse: 6 lots is $600 per
    # dollar, so the number the system treats as its SAFETY LIMIT permitted a
    # position that $2.27 of gold liquidates.
    #
    # `size_hedge` capped on `min(spec.max_lot, max_hedge_lots)` -- a broker
    # limit and a typed-in number. `margin_free` and `equity` were reported
    # by the agent, stored here, and read by nothing: there was no capacity
    # check anywhere in the control plane. And the preflight row literally
    # called "can the hedge account carry it" printed the equity and the
    # factor side by side and passed UNCONDITIONALLY, which is precisely what
    # `preflight`'s own docstring warns about.
    #
    # Why it is the worst of the fourteen: the hedge loses money exactly when
    # the prop account WINS, so the float is drained by a prop winning streak
    # -- the scenario nobody is watching for trouble in. And when the broker
    # liquidates, every hedge closes at once, `PairGuard` branch 2 fires for
    # every pair together, the float is gone, and the sunk-cost recovery that
    # K promises goes with it.
    #
    # So: a ceiling DERIVED from the float's own equity rather than typed.
    # `hedge_capacity_excursion` is the adverse move in dollars of the
    # instrument the float must survive; `hedge_capacity_equity_share` is how
    # much of equity that move may consume. 15.0 and 0.80 say "survive a $15
    # move against the whole book on four fifths of equity", which is a
    # little over a quarter of that session's range -- deliberately modest,
    # because the honest answer on this float is that it is thin and the
    # number should say so rather than be tuned until it stops.
    #
    # `hedge_capacity_action` is `warn`, NOT `refuse`. A refusal converts a
    # thin float into no insurance at all, and an uncovered prop trade is the
    # exposure this whole system exists to remove. Which of the two is worse
    # depends on the float and on how the account is traded, and that is the
    # operator's judgement -- so the number is measured, shipped on the
    # mandate, drawn on the gate and alerted on, and the switch to a hard no
    # is one field on the policy form.
    "ALTER TABLE factory_policy ADD COLUMN hedge_capacity_excursion REAL",
    "ALTER TABLE factory_policy ADD COLUMN hedge_capacity_equity_share REAL",
    "ALTER TABLE factory_policy ADD COLUMN hedge_capacity_action TEXT",
    """UPDATE factory_policy
          SET hedge_capacity_excursion    = COALESCE(hedge_capacity_excursion,
                                                     15.0),
              hedge_capacity_equity_share = COALESCE(
                                                hedge_capacity_equity_share,
                                                0.80),
              hedge_capacity_action       = COALESCE(hedge_capacity_action,
                                                     'warn')""",

    # **AND THE BASIS ALARM, WHICH HAS BEEN SET TEN TIMES TOO HIGH TO FIRE.**
    #
    # `_recompute_basis` stored the figure 10x too small -- the agent's
    # correctly-measured 160 points was written as 16, because the only call
    # that has both prices did not pass `reported` and fell through to a
    # hardcoded x100. That is fixed in the same change as this.
    #
    # With the stored number correct, 400.0 is still a threshold nothing can
    # reach: the observed basis is 160 points, so the alarm would stay silent
    # on a hedge twice as loose as anything yet measured. 300 points is
    # $0.30 of gold, which is the same slippage budget the agent's own
    # `_deviation` now spends and about a tenth of a median stop -- loose
    # enough not to fire on an ordinary fill, tight enough to mean something.
    #
    # It is an ALERT and nothing else: `on_basis_blowout` stays `alert`, so
    # this cannot close a leg. Only the lower bound of what gets said out
    # loud moves.
    """UPDATE factory_policy
          SET basis_alert_points = 300.0
        WHERE basis_alert_points >= 400.0""",
]

V33 = [
    # **THE PHASE 0 EXIT GATE WAS READING THE ALARM'S THRESHOLD, AND THE TWO
    # ANSWER DIFFERENT QUESTIONS.**
    #
    # `factory.state`'s readiness block computes
    #
    #     ready = n_basis >= 20 and median_basis <= threshold and settled >= 1
    #
    # with `threshold = pol["basis_alert_points"]`. That is the ALERT level --
    # "how loose before we shout" -- and the live value has been 400. The
    # plan's exit condition is "median basis <= 30 pts": a statement about
    # whether the model's economics are ACHIEVABLE at the fills we are
    # getting. Sharing one number means the gate has been satisfied by
    # anything at all.
    #
    # With the basis finally stored in the right unit (see the V32 note and
    # `_recompute_basis`), the two cannot be reconciled by picking a middle
    # value. The measured basis on this account is around 160-180 points:
    #
    #   * an ALARM at 30 would fire on every single fill, which is how an
    #     alarm stops being read;
    #   * a GATE at 300 passes a basis six times looser than the number the
    #     model's returns were computed against.
    #
    # So they are two columns now. `basis_alert_points` stays the alarm.
    # `basis_ready_points` is the gate.
    #
    # **IT SHIPPED AT 30 AND 30 WAS A UNIT ERROR**, corrected in V38 below
    # and recorded here rather than quietly overwritten, because this
    # migration is the history of what was believed at the time. The plan's
    # own economic statement is 10% of a median $3.15 stop = $0.315 = 315
    # points on a 3-decimal symbol; the literal "30 pts" in its prose is
    # $0.03, which is the hardcoded-x100 mistake one layer up. The default
    # is 300 -- that bound, rounded, slightly stricter -- in the column
    # DDL, in `hedger.POLICY_DEFAULTS` and in `factorycheck`.
    "ALTER TABLE factory_policy ADD COLUMN basis_ready_points REAL",
    """UPDATE factory_policy
          SET basis_ready_points = COALESCE(basis_ready_points, 30.0)""",
]

V36 = [
    # **THE HOUSE RULE THE DATA HAS AND THE CODE DID NOT.**
    #
    # Fourteen of the fifteen withdrawals in this ledger take the float's
    # book to exactly 3,000.00. That is a decision somebody makes every
    # cycle, and because it was written down nowhere, every dialog about
    # moving money had to be read without it -- including the one on 4 Nov
    # that funded 571.14 into a float already above the line, through the
    # wrong button, at the right amount.
    #
    # It is NOT a limit. Nothing refuses on it and no number is derived from
    # it. It buys one sentence -- "you keep 3,000.00 in this float" -- next
    # to the figure being typed, and gives `transfer_offer` something to
    # check a measured suggestion against.
    "ALTER TABLE factory_policy ADD COLUMN hedge_float_target REAL",
    """UPDATE factory_policy
          SET hedge_float_target = COALESCE(hedge_float_target, 3000.0)""",

    # **AND HOW CLOSE TO THE FAIL LINE COUNTS AS DEAD.** The Factory card
    # turns red and the BLOWN button lights at `max_loss% - this`. A lineage
    # does not recover the last quarter point, and waiting for the exact
    # figure means the card never fires -- account 35 sat at 0.013% from the
    # line for seven hours. It is a POINTER and not an action: nothing
    # closes, and the operator still presses the button.
    "ALTER TABLE factory_policy ADD COLUMN lineage_dead_margin_pct REAL",
    """UPDATE factory_policy
          SET lineage_dead_margin_pct = COALESCE(lineage_dead_margin_pct,
                                                 0.25)""",
]

V35 = [
    # **SIX ALERTS THAT COULD NEVER CLEAR, ABOUT SIX PAIRS THAT ARE CLOSED.**
    #
    # `_recompute_basis` raised `basis_unmeasured:<ticket>` whenever a pair
    # had both entry prices and no measurement from the agent. The condition
    # is real -- this host cannot derive the basis, because the divisor is
    # the HEDGE broker's point and only the agent can read it -- but the KEY
    # was wrong, and keyed per ticket the alert outlived its condition by
    # construction: the pair closes, no further event ever reaches that
    # function, and the row stands for ever against a measurement that is
    # now impossible rather than merely missing.
    #
    # The live window was 2 Nov 12:30 to 3 Nov 16:49: after the host stopped
    # guessing the unit (V32, and see `_recompute_basis`) and before the
    # agent that reports it was restarted. Five pairs fell in it, plus one
    # older row from the PROP_MODIFIED fault. Every 4 Nov pair is measured,
    # so the condition has been false for a day and the alerts were still
    # ringing.
    #
    # The alert is now ONE standing key about the AGENT, cleared by the next
    # pair that arrives with the agent's own figure. These are its orphans.
    # Cleared with a plain UPDATE rather than `safety.clear_alert` on
    # purpose: that function posts a resolution line, and there is nothing to
    # announce -- nobody acted on these, the shape was wrong.
    """UPDATE alert
          SET cleared_at = COALESCE(cleared_at, datetime('now'))
        WHERE kind = 'basis_unmeasured'
          AND cleared_at IS NULL
          AND dedupe_key LIKE 'basis_unmeasured:%'""",
]

V34 = [
    # **BOTH BASIS THRESHOLDS WERE STILL EXPRESSING A UNIT ERROR, INCLUDING
    # THE ONE V33 ADDED TO FIX THE UNIT ERROR.**
    #
    # V33 gave the Phase 0 gate its own column and set it to 30, because the
    # plan says "median basis <= 30 pts". But that 30 is itself in the broken
    # unit -- the same family as the hardcoded x100. The plan's REQUIREMENT is
    # economic and the dashboard spelled it out: "30 pts = $0.30 on gold = 10%
    # of a median $3.15 stop". The arithmetic only closes if a point is $0.01.
    # On the 3-decimal symbol actually hedged, a point is $0.001, so:
    #
    #     10% of a $3.15 stop  =  $0.315  =  315 points
    #     the literal "30 pts" =  $0.03   =  under 1% of the stop
    #
    # And the measured median is 160 points = $0.16 = 5.1% of the median stop
    # -- HALF the plan's requirement. The gate was failing a system that meets
    # its own documented economic bound with two times the headroom.
    #
    # Confirmed independently, which is why this is a correction and not a
    # threshold moved to turn a light green: `hedger.effectiveness` over 17
    # settled lineages reports a 0.12 pass rate against a 0.18 break-even, a
    # mean blown settlement of -$24.72 against -$600.00 unhedged, and
    # "HEDGE IS EARNING ITS KEEP". A gate reading NOT READY beside that
    # measurement is an incoherent system, and the incoherence was the gate.
    #
    # 300 rather than 315: a round number on a form, and slightly stricter
    # than the stated bound.
    "UPDATE factory_policy SET basis_ready_points = 300.0 "
    " WHERE basis_ready_points IS NULL OR basis_ready_points <= 30.0",

    # **AND THE ALARM MOVES OFF THE BODY OF THE DISTRIBUTION.**
    #
    # Measured over 88 pairs, now that the figures mean something:
    #
    #     median 160   p75 160   p90 325   max 693
    #     13 of 88 over 300 (15%)      3 of 88 over 500 (3.4%)
    #
    # An alarm at 300 fires on one fill in seven, on an account whose hedge is
    # demonstrably earning its keep. That is not an outlier alarm, it is
    # background noise, and background noise is how the one alert that matters
    # gets muted -- the same argument as `FAILED_WINDOW_HOURS` and the naked
    # grace period.
    #
    # 500 points is $0.50, about a sixth of a median stop, and fires on the
    # top 3%. THAT is a fill worth a sentence.
    #
    # So the two columns differ in what they measure as well as in value: the
    # gate tests the MEDIAN against an economic bound, the alarm tests EACH
    # FILL against the shape of the distribution.
    "UPDATE factory_policy SET basis_alert_points = 500.0 "
    " WHERE basis_alert_points IS NULL OR basis_alert_points <= 300.0",
]

V37 = [
    # **FOUR INDEXES ON THE HOTTEST TABLE IN THE DATABASE, AND TWO OF THEM
    # ANSWERED THE SAME QUESTION.**
    #
    # `account_snapshot` takes ~65,000 rows a day while positions are open --
    # telemetry is written on change, and with a floating position "on change"
    # is every five-second tick. Measured on the live database 8 Nov 2026:
    #
    #     table data                     21.0 MB
    #     ix_snapshot_node_ts            12.2 MB    <- this one
    #     ix_snapshot_account            10.1 MB
    #     ix_snapshot_latest              9.9 MB
    #     ix_snapshot_ts                  9.9 MB
    #
    # More index than table, and every insert paid for all four.
    #
    # `ix_snapshot_node_ts (node_id, ts)` and `ix_snapshot_latest (node_id,
    # snapshot_id DESC)` both answer "the newest row for this node". Only one
    # query in the codebase preferred the first -- `fleet.node_bind`'s seed
    # read -- and it has been changed to order by `snapshot_id`, which is a
    # better question anyway: see the comment there.
    #
    # Verified on a restored copy before this was written. EXPLAIN QUERY PLAN
    # is UNCHANGED for every other query against this table once the index is
    # gone: the node-cache delete and `executions.last_snapshot` were already
    # choosing `ix_snapshot_latest`, and the pruner's `ts < ?` scan was
    # already a covering scan of `ix_snapshot_ts`.
    #
    # NOT VACUUMED HERE. Dropping an index frees pages to the freelist; the
    # file keeps its high-water mark until something rewrites it. A VACUUM of
    # a 100 MB database inside a migration would hold a write lock on the
    # control host at startup, which is a worse trade than 12 MB of freelist
    # that the next week of inserts will use up anyway.
    "DROP INDEX IF EXISTS ix_snapshot_node_ts",
]

V38 = [
    # **THE TWO SPANS K IS FROZEN AGAINST, written down rather than assumed.**
    #
    # K is `sunk / (the fall still available - friction)`, and until now "the
    # fall still available" was read off the firm as its max-loss percentage.
    # That is correct for every lineage that has ever run here, because
    # `advance` resets the books to the stage's starting balance before
    # freezing K and `open_lineage` creates the account at it -- so the stage
    # always opened exactly where the firm measures from.
    #
    # It stops being correct the moment a lineage opens part-way up, and it
    # fails in the one direction that matters: a stage opened at 101,500
    # against a 90,000 line has 11.5 points of fall, and K sized on 10 pays
    # 672.90 on a blow-up against 550 sunk. Failing the challenge becomes the
    # profitable outcome.
    #
    # So both spans are stored with the K they produced:
    #     cover_points  entry -> the fail line    what a blow-up must return
    #     climb_points  entry -> the target       what a pass will cost
    #
    # NULL on every existing row, deliberately. `close_stage` and the readers
    # fall back to the firm's own figures when the column is NULL, which is
    # precisely what those rows have always meant -- so nothing is restated
    # and no historical K moves.
    "ALTER TABLE hedge_ledger ADD COLUMN cover_points REAL",
    "ALTER TABLE hedge_ledger ADD COLUMN climb_points REAL",
    "ALTER TABLE hedge_stage  ADD COLUMN cover_points REAL",
    "ALTER TABLE hedge_stage  ADD COLUMN climb_points REAL",
    # ...and where the stage actually opened. `prop_balance_in` already holds
    # it going forward -- this is the same figure under a name that says what
    # it is, and it is backfilled from that column because on every row
    # written so far the two are the same thing.
    "ALTER TABLE hedge_stage  ADD COLUMN entry_balance REAL",
    "UPDATE hedge_stage SET entry_balance = prop_balance_in "
    " WHERE entry_balance IS NULL",
]

V39 = [
    # **`closed_at` WAS DOING TWO JOBS.**
    #
    # "This account is finished" and "the factory is done with it" were the
    # same column, and they are the same thing for a blown lineage and not
    # for a graduated one. `factory.graduate`'s own docstring says the row
    # CHANGES HANDS rather than being recreated and that
    # `close_reason='paid_out'` is what the ladder picks up -- and then it
    # called `account_close`, which sets `closed_at`, which `evaluate` skips
    # on. `UNIQUE (firm_id, broker_login, broker_server)` binds closed rows
    # too, so no replacement row could be made either. The handover the
    # docstring describes has never once been reachable.
    #
    # So the factory's claim gets its own column. The ledger ROW survives
    # retirement -- it is the record of what the hedge paid, and every
    # history query that joins it goes on working -- but
    # `FACTORY_OWNED_IDS`, `active_lineage` and the mandate lookup all read
    # `retired_at IS NULL`, which is the question they were actually asking.
    #
    # Backfilled from `closed_at`, because on every row written so far a
    # settled lineage IS a closed account. Nothing on the box reads
    # differently after this than before it.
    "ALTER TABLE hedge_ledger ADD COLUMN retired_at TEXT",
    "UPDATE hedge_ledger SET retired_at = ("
    "  SELECT a.closed_at FROM prop_account a"
    "   WHERE a.account_id = hedge_ledger.account_id)"
    " WHERE retired_at IS NULL",
]

V40 = [
    # **THE STAKE HAD A COMPONENT NOTHING RECORDED.**
    #
    # `sunk_cost` is what the hedge must win back, and for a lineage that
    # entered at Phase 2 or funded part of it is hedge losses taken before the
    # factory ever saw the account. Those have no `hedge_position` row and no
    # `cash_flow` row here, so every report that asked "what did this attempt
    # cost" answered with the fee alone. Account 37 blew owing 1,800, the
    # hedge returned 1,867.13, and the journey said +1,260.55 instead of
    # +60.55.
    #
    # It WAS derivable -- first stage `sunk_at_entry` less the fee -- and that
    # is how this backfills. Derivation is not good enough to keep, because
    # `factory.edit_lineage` moves `sunk_at_entry` by the fee delta when a
    # price is corrected: correct a native lineage's fee DOWNWARD at Phase 2
    # and the first stage's frozen 600 against a new 400 fee would invent 200
    # of carried-in out of nothing. A stake component that cannot be
    # reconstructed from anything else is a column.
    "ALTER TABLE hedge_ledger ADD COLUMN carried_in REAL NOT NULL DEFAULT 0",
    "UPDATE hedge_ledger SET carried_in = MAX(0, COALESCE("
    "    (SELECT s.sunk_at_entry FROM hedge_stage s"
    "      WHERE s.account_id = hedge_ledger.account_id"
    "      ORDER BY s.seq LIMIT 1), hedge_ledger.sunk_cost, 0)"
    "  - (SELECT COALESCE(SUM(ABS(c.amount)),0) FROM cash_flow c"
    "      WHERE c.account_id = hedge_ledger.account_id"
    "        AND c.kind='eval_fee'))",
]

# **THE ROUTER WAS APPLYING A NUMBER THE DASHBOARD COULD NOT SHOW.** When the
# fail line stopped refusing trades and started capping them, the cap took a
# cushion -- `router.cap_to_room` sizes the stop to land `fail_buffer_pct` of
# the base SHORT of the max-loss line, so the costs of the trade cannot carry
# the account through before the stop fills. That setting was read through
# `_policy_get`, which answers with its default when the column is missing, so
# it worked perfectly and was invisible: 0.2 was applied to every capped trade
# with nowhere to see it and no way to change it.
#
# `target_buffer_pct` and `daily_buffer_pct` are the same idea on the other two
# lines and both are columns. This is the third, and it is the one that decides
# how exact the hedge is: at 0 the stop sits ON the fail line, so the account
# dies at the same price the mirror takes profit.
V41 = [
    "ALTER TABLE fleet_policy ADD COLUMN fail_buffer_pct REAL NOT NULL DEFAULT 0.2",
]

# **THREE FAULTS FOUND BY RUNNING IT, AND ONE SETTING THAT SHOULD NEVER HAVE
# BEEN A CONSTANT.**
#
# 1. `mirror_bracket_buffer_pct`. `mirrored_brackets` returned the prop's own
#    SL and TP and its docstring claimed both legs "close at the same price at
#    the same moment". They cannot. A prop LONG takes profit by selling at the
#    BID; its mirror SHORT stops out by buying at the ASK, so the hedge's stop
#    is reached a full spread earlier -- plus whatever the two brokers' quotes
#    differ by. 18 Nov 2026, pair 294839030/396893456: both brackets at
#    3789.41, the hedge stopped out first and the prop took profit two minutes
#    later. The dangerous version of the same race is the one that did not
#    happen yet: the hedge stops out, the prop never reaches its target, price
#    reverses and the prop stops out too. On that pair it would have been
#    -313.87 on the hedge AND -3,393 on the prop, with the cover already gone.
#
# 2. `hedge_closes_with_prop`. See the column.
#
# 3. `token_trade_max_lots`. See the column.
#
# 4. `hedge_news_impacts` / `hedge_news_instruments`. See the columns.
#
# `hedge_position.mirror_exit` and `runon_pnl` are what keep (2) from
# corrupting the model: K's arithmetic describes the mirror, so the mirror's
# P&L is measured at the moment the prop leg closed and whatever the position
# does afterwards is booked beside it, not inside it.
V42 = [
    "ALTER TABLE factory_policy ADD COLUMN mirror_bracket_buffer_pct REAL",
    "ALTER TABLE factory_policy ADD COLUMN hedge_closes_with_prop INTEGER",
    "ALTER TABLE factory_policy ADD COLUMN token_trade_max_lots REAL",
    "ALTER TABLE factory_policy ADD COLUMN hedge_news_impacts TEXT",
    "ALTER TABLE factory_policy ADD COLUMN hedge_news_instruments TEXT",
    """UPDATE factory_policy
          SET mirror_bracket_buffer_pct = COALESCE(mirror_bracket_buffer_pct, 0.02),
              hedge_closes_with_prop    = COALESCE(hedge_closes_with_prop, 0),
              token_trade_max_lots      = COALESCE(token_trade_max_lots, 0.02),
              hedge_news_impacts        = COALESCE(hedge_news_impacts, '["high"]'),
              hedge_news_instruments    = COALESCE(hedge_news_instruments,
                                  '["USD + US Indices + XAUUSD + DXY"]')""",
    # The hedge price at the moment the prop leg closed, and everything the
    # position made or lost after that. NULL mirror_exit means the pair never
    # ran on -- the overwhelming majority, and the old rows besides.
    "ALTER TABLE hedge_position ADD COLUMN mirror_exit REAL",
    "ALTER TABLE hedge_position ADD COLUMN runon_pnl REAL NOT NULL DEFAULT 0",
    # Counted apart from `refusals`, which is the point: a refusal makes a
    # stage inadmissible as a friction sample because real exposure went
    # uncovered. A day-count trade covers one ounce and must not.
    "ALTER TABLE hedge_stage ADD COLUMN token_trades INTEGER NOT NULL DEFAULT 0",
]

# **THE FUNDED TARGET IS A DECISION, NOT A RULE, AND IT WAS A CONSTANT.**
#
# `firm.funded_lock_pct` is the operator's own answer to "how much profit do I
# accumulate before taking a payout" -- the schema says so and the dialog's
# hint says so -- but it lived on the FIRM, so every lineage got the same
# number regardless of what it had cost to get there. A lineage that entered
# at Phase 2 carries far less sunk cost into funded than one bought at Phase 1
# and climbed the whole way, so the payout that merely breaks even is nearly
# half as large:
#
#     entered at P2      sunk 913.87 into funded   break-even 1.305%
#     bought at P1       sunk 1,589.01             break-even 2.534%
#
# `payout_target_pct` is that decision, per account. NULL means "use the
# firm's figure", which is every account that has not been given one.
#
# **AND THE SPLIT HURTS TWICE.** Per 1% the account climbs you receive 800 of
# the 1,000 it gained, and the hedge takes 99.58 out of YOUR float in full --
# so the 80% split pushes break-even up 29% against a 100% one. Nothing in the
# system said this anywhere; `funded_profit_split_pct` was read in exactly one
# place, at graduation, to convert a gross payout into a net one.
#
# `payout_buffer_pct` is how far above break-even to aim, in points of the
# starting balance. It buys net profit at the edge rate -- one point is about
# 700 in the bank on a P2 lineage and 627 on a P1 one, which is the same
# buffer being worth less on the costlier lineage, correctly.
V43 = [
    "ALTER TABLE factory_policy ADD COLUMN payout_buffer_pct REAL",
    "UPDATE factory_policy SET payout_buffer_pct = "
    "  COALESCE(payout_buffer_pct, 1.0)",
    "ALTER TABLE prop_account ADD COLUMN payout_target_pct REAL",
]

# **A TARGET THAT IS WRITTEN ONCE STOPS BEING TRUE.** v43 computed the
# payout target at the moment a lineage became funded and froze it there. The
# reasoning was that a figure moving under the operator cannot be steered to --
# but everything it is derived from keeps moving: the sunk cost grows every
# time the hedge bleeds on the way up, friction is re-measured on every settled
# stage, and K is re-frozen with it. A target fixed on Monday is answering
# Monday's question on Friday.
#
# So it TRACKS by default and is fixed only when somebody says so.
# `payout_target_auto` is which of those two it is: 1 and the snapshot path
# rewrites `payout_target_pct` from the live suggestion, 0 and the operator's
# number stands untouched. Editing it sets 0; clearing it sets 1.
#
# It is still a stored column rather than resolved on read, because
# `fleet.headroom` is pure arithmetic over two rows -- it holds no connection
# and cannot derive a suggestion -- and the alternative is the "to target"
# column disagreeing with the card beside it.
V44 = [
    "ALTER TABLE prop_account ADD COLUMN payout_target_auto INTEGER",
    "UPDATE prop_account SET payout_target_auto = "
    "  COALESCE(payout_target_auto, 1)",
]

# v45. **THE FIRM'S CAPITAL CEILING, WHICH NOTHING HELD.**
#
# `max_funded_accounts` has been here since v3 and the comment above it says
# "Account terms. Recorded, not enforced" -- but the limit the firms actually
# publish is a DOLLAR figure, not a count. FundedNext caps one trader at
# $400,000 of funded allocation however many accounts that is, so the system
# could not say "$300k of $400k allocated, room for one more $100k" and could
# not notice the purchase that crossed it.
#
# That gap had a cost worth recording: the obvious way past a ceiling you
# cannot see is to stop being one trader, and the route that suggests --
# accounts opened in somebody else's name but traded as your own -- is the one
# docs/plans/scaling/profile_layer_plan.md section 2.1 rejects. A ceiling that is
# visible is managed; one that is invisible gets evaded.
#
# **NULL MEANS NO CEILING AND THEREFORE NO WARNING.** Not 0, which would read
# as "you may hold nothing" on every firm that has not been told its number --
# the same reason the eight `REQUIRED_FIRM_FIELDS` have no defaults. And it
# WARNS rather than refuses: a firm's own allocation page is the authority,
# this column is a copy of it, and a copy must not be able to block a purchase
# the firm has already approved.
V45 = [
    "ALTER TABLE firm ADD COLUMN max_funded_capital REAL",
]

V46 = [
    # **A FIRM'S RESTRICTION FLAG IS NOT EVERY FIRM'S RULE.**
    #
    # The calendar comes from FTMO, and `restriction` is FTMO's own judgement:
    # applied by TIME, so it sweeps up the small releases sharing a minute with
    # a big one. That is why there has never been an impact floor here -- a
    # floor would throw exactly those away.
    #
    # FundedNext draws the line somewhere else. For gold it treats HIGH impact
    # USD, AUD and CAD as restricted whether or not FTMO flagged the minute,
    # and an account held to that rule on a calendar filtered to FTMO's is
    # trading a release its own firm forbids.
    #
    # So this is ADDITIVE, never a floor: an event blacks out if the firm
    # flagged it (unchanged) OR its impact and currency are both selected.
    # Both default empty, which is exactly today's behaviour, so no existing
    # fleet changes until somebody chooses.
    "ALTER TABLE fleet_policy ADD COLUMN news_impacts TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE fleet_policy ADD COLUMN news_impact_currencies TEXT NOT NULL "
    "DEFAULT '[]'",

    # **THE CURRENCY WAS ALWAYS THERE, FOLDED INTO THE INSTRUMENT TAG.** The
    # feed writes either a bare currency ("CAD") or a basket whose first token
    # is the currency that moves it ("USD + US Indices + XAUUSD + DXY"). So
    # this is a split, not a new fact, and it backfills exactly -- which also
    # makes it the column FundedNext's own `country` field maps onto if that
    # feed is ever ingested beside this one.
    "ALTER TABLE news_event ADD COLUMN currency TEXT NOT NULL DEFAULT ''",
    """UPDATE news_event
          SET currency = TRIM(
                CASE WHEN INSTR(instrument, ' + ') > 0
                     THEN SUBSTR(instrument, 1, INSTR(instrument, ' + ') - 1)
                     ELSE instrument END)
        WHERE currency = ''""",
    "CREATE INDEX IF NOT EXISTS news_event_currency "
    "ON news_event (currency, impact)",
]


V47 = [
    # **THE KEY THAT IS CORRECT ONLY WHILE ONE ACCOUNT IS HEDGED.**
    # multi-hedge Phase 0, plan section 3.1. `hedge_position.prop_ticket`
    # was a global PRIMARY KEY, so two pairs could never share a ticket --
    # across every account, every firm and every broker. That is a fact
    # about the single-lineage system and not about tickets: a prop firm's
    # broker numbers its tickets from its own counter, and the day a second
    # lineage is hedged at a second firm the two counters can meet.
    #
    # The failure is the quiet kind. The second INSERT would carry the
    # first pair's ticket, land on its row, and overwrite the hedge ticket,
    # the lots and the entry of a position that is still open at the
    # broker. From then on one real hedge has no row and one row describes
    # a hedge that is not there -- and `_check_naked` reads the row, so a
    # funded account running naked reports as covered on every screen.
    #
    # Rebuilt rather than altered because SQLite cannot add a primary key
    # in place; the same shape `cash_flow` was rebuilt for v12 and v25.
    #
    # **The owner stays nullable and every row is carried over.**
    # `delete_lineage` sets it to NULL to keep a pair whose attempt was
    # erased, and those rows are not inert -- `effectiveness` and the
    # bankroll both count a settled pair with no account. Making the
    # column NOT NULL would have taken that money out of the result,
    # which is a behaviour change, and Phase 0 changes no behaviour.
    # The cost is that two DETACHED pairs could share a ticket, since
    # SQLite permits repeated NULLs in a PRIMARY KEY. They are archival
    # rows read only in aggregate, and they could not be told apart
    # before this either. Every live pair has an owner.
    # Measured on the live box 1 Dec 2026: 30 rows, 0 of them NULL.

    """CREATE TABLE hedge_position_v47 (
        prop_ticket   INTEGER NOT NULL,
        account_id    INTEGER REFERENCES prop_account(account_id),
        hedge_ticket  INTEGER,
        symbol        TEXT,
        prop_side     TEXT,
        hedge_side    TEXT,
        order_type    TEXT,
        entry_mode    TEXT,
        lots          REAL,
        k_at_open     REAL,
        prop_entry    REAL,
        hedge_entry   REAL,
        basis_points  REAL,
        prop_sl REAL, prop_tp REAL, hedge_sl REAL, hedge_tp REAL,
        prop_exit REAL, hedge_exit REAL,
        exec_cost     REAL DEFAULT 0,
        realised_pnl  REAL DEFAULT 0,
        state         TEXT NOT NULL,
        note          TEXT,
        opened_at     TEXT,
        closed_at     TEXT,
        detect_latency_ms REAL,
        fill_latency_ms   REAL,
        stage TEXT,
        stage_id INTEGER,
        hedge_account_id INTEGER REFERENCES hedge_account(hedge_account_id),
        mirror_exit REAL,
        runon_pnl REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (account_id, prop_ticket)
    )""",
    """INSERT INTO hedge_position_v47 (
         prop_ticket, account_id, hedge_ticket, symbol, prop_side, hedge_side,
         order_type, entry_mode, lots, k_at_open, prop_entry, hedge_entry,
         basis_points, prop_sl, prop_tp, hedge_sl, hedge_tp, prop_exit,
         hedge_exit, exec_cost, realised_pnl, state, note, opened_at,
         closed_at, detect_latency_ms, fill_latency_ms, stage, stage_id,
         hedge_account_id, mirror_exit, runon_pnl)
       SELECT
         prop_ticket, account_id, hedge_ticket, symbol, prop_side, hedge_side,
         order_type, entry_mode, lots, k_at_open, prop_entry, hedge_entry,
         basis_points, prop_sl, prop_tp, hedge_sl, hedge_tp, prop_exit,
         hedge_exit, exec_cost, realised_pnl, state, note, opened_at,
         closed_at, detect_latency_ms, fill_latency_ms, stage, stage_id,
         hedge_account_id, mirror_exit, COALESCE(runon_pnl, 0)
       FROM hedge_position""",
    "DROP TABLE hedge_position",
    "ALTER TABLE hedge_position_v47 RENAME TO hedge_position",
    "CREATE INDEX IF NOT EXISTS hedge_position_state "
    "ON hedge_position (state)",
    "CREATE INDEX IF NOT EXISTS hedge_position_account "
    "ON hedge_position (account_id)",
    # The ticket on its own is no longer unique, so it needs an index of its
    # own: `_pair_account` resolves a bare ticket to its lineage and is the
    # one path allowed to, and without this it is a table scan per event.
    "CREATE INDEX IF NOT EXISTS hedge_position_ticket "
    "ON hedge_position (prop_ticket)",
]


V48 = [
    # Phase 0 item 4's record. See `FACTORY_RECON_DDL` -- the gate in front
    # of Phase 1 is "clean for two weeks", and a fortnight is not a thing
    # an alert can answer.
    FACTORY_RECON_DDL,
]


V49 = [
    # **MULTI-HEDGE PHASE 1 AND 2, AS THREE SETTINGS AND A TABLE.**
    HEDGE_ALLOCATION_DDL,
    "CREATE INDEX IF NOT EXISTS hedge_allocation_at "
    "ON hedge_allocation (at_ts)",
    "CREATE INDEX IF NOT EXISTS hedge_allocation_account "
    "ON hedge_allocation (account_id, at_ts)",

    # **HOW MANY LINEAGES MAY BE OPEN AT ONCE, AS A NUMBER RATHER THAN A
    # HARDCODED REFUSAL.** `open_lineage` said "the factory runs one
    # challenge at a time" in an `if`, which is correct today and is the
    # thing Phase 2 lifts. A setting makes lifting it an act with an
    # audit entry instead of a deploy, and makes the safe value the
    # DEFAULT rather than the only value. 1 until the gates are passed.
    "ALTER TABLE factory_policy ADD COLUMN max_lineages INTEGER",
    "UPDATE factory_policy SET max_lineages = COALESCE(max_lineages, 1)",

    # **AND WHETHER THE ALLOCATOR REFUSES OR MERELY WATCHES.** Phase 1 is
    # shadow, Phase 2 throws this switch. It ships OFF, and that is the
    # lesson `dispatch_mode` taught this repository the hard way: a
    # default is a decision. The difference is that THIS default is the
    # conservative one -- off means the system behaves exactly as it does
    # today, with one lineage and no allocator in the path -- where
    # `dispatch_mode`'s default was copy-all dressed as a rehearsal.
    "ALTER TABLE factory_policy ADD COLUMN allocator_enforce INTEGER",
    "UPDATE factory_policy SET allocator_enforce = "
    "       COALESCE(allocator_enforce, 0)",

    # **I10: THE MULTIPLIER THAT WAS DOING TWO JOBS, SPLIT.** The build
    # plan is explicit -- "that is one multiplier doing two unrelated
    # jobs: covering the excursion and covering the friction. Size them
    # separately, or a safety factor tuned for one silently absorbs the
    # other." The friction half is charged inside the reservation as
    # `(1 + friction)`, measured per lineage; this is the EXCURSION half,
    # and it is a multiplier on the span rather than on the whole figure.
    #
    # 1.5 by measurement, not by taste: the prop side's own record over
    # 11 Nov - 1 Dec 2026 gives a mean daily adverse excursion of 1.45%
    # against a worst day of 3.47%, so a lineage 1% from its target can
    # be 1.5% offside on the way there without the reservation being
    # wrong. See `docs/plans/multi-hedge/multi_hedge_findings.md`.
    "ALTER TABLE factory_policy ADD COLUMN reservation_excursion REAL",
    "UPDATE factory_policy SET reservation_excursion = "
    "       COALESCE(reservation_excursion, 1.5)",

    # **BLOCKED IS NOT REVOKED, AND THE DIFFERENCE IS K.** `hedger.revoke`
    # sets `revoked=1` AND `k_per_percent=0`: it is for a lineage that is
    # finished -- graduated, blown, locked -- and it is one-way, because
    # putting K back would be re-striking it mid-stage, which is the
    # -$76,717 bug I5 exists to forbid.
    #
    # The allocator's refusal is the opposite kind of thing: the float
    # cannot carry this lineage AT THIS MOMENT, and the moment passes.
    # It needs a flag that can be taken off without touching K, so it
    # gets its own column and leaves the ledger's arithmetic alone.
    "ALTER TABLE hedge_ledger ADD COLUMN blocked_at TEXT",
    "ALTER TABLE hedge_ledger ADD COLUMN blocked_reason TEXT",
]


V50 = [
    # **1.5 WAS DOUBLE-COUNTING AND IT REFUSED A LINEAGE THE DESIGN
    # DEPENDS ON.** `span` is the whole climb left and the hedge bleeds
    # across it, so `K x span` is already the most a lineage can cost the
    # float -- reached at the target, where the payout is taken and the
    # climb stops. Multiplying it again reserved a journey the account
    # cannot make, for every lineage at once, which is exactly the
    # correlation a shared float exists to avoid paying for.
    #
    # Measured against the operator's simulator: three accounts on a
    # $4,000 shared float is $1,333 each; `K x span` is $1,200. At 1.5
    # the allocator wanted $5,400 and refused the third.
    #
    # Only 1.5 is moved, and only because nobody chose it -- it was the
    # default I shipped the same day. A value an operator has actually
    # set to something else is theirs and is left alone.
    "UPDATE factory_policy SET reservation_excursion = 1.0 "
    " WHERE reservation_excursion = 1.5",
]


V51 = [
    # **WHAT THE OPERATOR ASKED TO HAVE RESERVED.** NULL or 'full' is the
    # whole climb left to the target. 'trade' is `reserve_pct` points of
    # climb from the last CLOSED balance -- one trade's target -- and the
    # risk and RR it was typed as are kept so the page can say so.
    "ALTER TABLE hedge_ledger ADD COLUMN reserve_mode TEXT",
    "ALTER TABLE hedge_ledger ADD COLUMN reserve_pct REAL",
    "ALTER TABLE hedge_ledger ADD COLUMN reserve_risk_pct REAL",
    "ALTER TABLE hedge_ledger ADD COLUMN reserve_rr REAL",
]


V52 = [
    # **A PRODUCT BEING JUDGED IS NOT A FIRM.** `firm` is what real accounts
    # are measured against; this is a page of somebody's published rules, kept
    # while deciding whether to buy one. The whole profile is one document
    # because nothing here is ever joined on it.
    """CREATE TABLE IF NOT EXISTS firm_profile (
        profile_id INTEGER PRIMARY KEY AUTOINCREMENT,
        name       TEXT NOT NULL,
        body       TEXT NOT NULL,
        updated_at TEXT NOT NULL)""",
]


V53 = [
    # Firm Lab counts the clean run only. A product saved with a friction was
    # saved with the page's own default, so it moves with it.
    "UPDATE firm_profile SET body = json_set(body, '$.friction', 0.0)",
]


V54 = [
    # **MULTI-HEDGE ROUTING, LIVE.** See
    # `docs/plans/multi-hedge/live_implementation_plan.md` and
    # `hedge/fleetrules.py`. Before this the copier gave EVERY eligible
    # factory account a `copy` verdict, so a second lineage made it
    # copy-all -- the simulator's "copies = N", its worst case for the float.
    #
    # The routing rule and its settings. `factory_route_mode` is off (the old
    # copy-all), shadow (compute and record, change nothing) or on.
    "ALTER TABLE factory_policy ADD COLUMN factory_route_mode TEXT",
    "ALTER TABLE factory_policy ADD COLUMN routing TEXT",
    "ALTER TABLE factory_policy ADD COLUMN tight_at REAL",
    "ALTER TABLE factory_policy ADD COLUMN route_streak INTEGER",
    "ALTER TABLE factory_policy ADD COLUMN route_fanout INTEGER",
    # The float is never gated below this.
    "ALTER TABLE factory_policy ADD COLUMN float_floor REAL",
    # Spread, slippage and commission per trade, % of the stop, until measured.
    "ALTER TABLE factory_policy ADD COLUMN gate_cost_pct REAL",
    # An older float reading approves nothing.
    "ALTER TABLE factory_policy ADD COLUMN gate_stale_seconds REAL",
    "ALTER TABLE factory_policy ADD COLUMN gate_leverage REAL",
    "ALTER TABLE factory_policy ADD COLUMN max_open_per_symbol INTEGER",
    # The RR a next trade is assumed to aim for when nobody has typed one.
    "ALTER TABLE factory_policy ADD COLUMN plan_default_rr REAL",
    # Dynamic K on a trailing line: off / shadow / on.
    "ALTER TABLE factory_policy ADD COLUMN restrike_mode TEXT",
    # Contract size per symbol, "XAUUSD:100,EURUSD:100000". Unlisted = 100.
    "ALTER TABLE factory_policy ADD COLUMN symbol_contracts TEXT",
    # Each signal goes to exactly ONE account, and these remember who had the
    # last one: the turns pointer and the capped rule's streak. One row.
    """CREATE TABLE IF NOT EXISTS factory_route_state (
        id            INTEGER PRIMARY KEY CHECK (id = 1),
        last_account  INTEGER,
        run           INTEGER NOT NULL DEFAULT 0,
        -- The operator's pick for the NEXT signal only; still gated.
        override_account INTEGER,
        updated_at    TEXT)""",
    # A signal no factory account could take, and why. The simulator counts
    # these; live never recorded them.
    """CREATE TABLE IF NOT EXISTS factory_missed (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_id  INTEGER,
        at_ts      TEXT NOT NULL,
        reason     TEXT NOT NULL,
        free       REAL,
        min_need   REAL,
        detail     TEXT)""",
    "CREATE INDEX IF NOT EXISTS factory_missed_at ON factory_missed (at_ts)",
    # What the gate decided, on the decision itself.
    "ALTER TABLE routing_decision ADD COLUMN factory_need REAL",
    "ALTER TABLE routing_decision ADD COLUMN factory_free REAL",
    "ALTER TABLE routing_decision ADD COLUMN factory_rule TEXT",
    "ALTER TABLE routing_decision ADD COLUMN factory_shadow INTEGER",
    # **THE LINE TYPE IS PER PHASE.** `drawdown_is_trailing` was one flag for
    # every phase and said nothing about HOW it trails, which decides how K
    # must move (contract 4.2). static / eod / close / intraday; NULL falls
    # back to the flag (trailing with no kind reads as intraday, the dearest).
    "ALTER TABLE firm ADD COLUMN eval1_dd_kind TEXT",
    "ALTER TABLE firm ADD COLUMN eval2_dd_kind TEXT",
    "ALTER TABLE firm ADD COLUMN funded_dd_kind TEXT",
    # The firm stops the trailing line at the starting balance.
    "ALTER TABLE firm ADD COLUMN dd_stops_at_start INTEGER",
    # Where the trailing line stands for this stage, and whether a re-strike
    # is waiting for the account to be flat.
    "ALTER TABLE hedge_ledger ADD COLUMN dd_kind TEXT",
    "ALTER TABLE hedge_ledger ADD COLUMN dd_peak REAL",
    "ALTER TABLE hedge_ledger ADD COLUMN dd_line REAL",
    "ALTER TABLE hedge_ledger ADD COLUMN restrike_pending INTEGER",
    "ALTER TABLE hedge_ledger ADD COLUMN restrikes INTEGER",
    "ALTER TABLE hedge_ledger ADD COLUMN last_eod_day TEXT",
    "ALTER TABLE hedge_ledger ADD COLUMN last_restrike_at TEXT",
    # Every re-strike, applied or shadow, with what it was computed from.
    """CREATE TABLE IF NOT EXISTS hedge_restrike (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id  INTEGER NOT NULL,
        stage       TEXT,
        at_ts       TEXT NOT NULL,
        kind        TEXT,
        old_k       REAL,
        new_k       REAL,
        balance     REAL,
        line        REAL,
        peak        REAL,
        owed        REAL,
        applied     INTEGER NOT NULL DEFAULT 0,
        reason      TEXT)""",
    "CREATE INDEX IF NOT EXISTS hedge_restrike_account "
    "ON hedge_restrike (account_id, at_ts)",
    # **A PAYOUT THAT DOES NOT CLEAR WHAT IS OWED DOES NOT GRADUATE.** The
    # operator's rule, 7 Dec: an account graduates once its losses, fees and
    # the buffer are back. Counted so the card can say which payout this is.
    "ALTER TABLE hedge_ledger ADD COLUMN payouts_taken INTEGER",
]


V55 = [
    # **THE RULES THAT FAIL ACCOUNTS, PER PHASE** (v55). The firm table had
    # one consistency number, one minimum-days number and nothing at all for
    # the time limit, the firm's own cap on risk per trade, the day cap or
    # the payout terms -- so none of them could be shown against an
    # account's own record, and the dashboard could not say "this account
    # is at 62% consistency against a 40% rule". Firm Lab has had all of
    # them; these are the same rules on the firm real accounts are held to.
    #
    # Consistency is the most ONE unit may be of the stage's total profit,
    # and the unit is the firm's: a trading DAY (most firms) or a single
    # closed TRADE. NULL phase figures fall back to
    # `consistency_max_day_pct`, which is what the one column meant.
    "ALTER TABLE firm ADD COLUMN eval_consistency_pct REAL",
    "ALTER TABLE firm ADD COLUMN funded_consistency_pct REAL",
    "ALTER TABLE firm ADD COLUMN consistency_basis TEXT",
    "ALTER TABLE firm ADD COLUMN funded_min_trading_days INTEGER",
    # Calendar days an evaluation may run before the firm ends it.
    "ALTER TABLE firm ADD COLUMN eval_max_days INTEGER",
    # The firm's own cap on what ONE trade may risk, % of the account.
    "ALTER TABLE firm ADD COLUMN eval_max_risk_pct REAL",
    "ALTER TABLE firm ADD COLUMN funded_max_risk_pct REAL",
    # The most one day may make, % of the target.
    "ALTER TABLE firm ADD COLUMN day_cap_pct REAL",
    # Payout terms: days for the money to land, the smallest and largest
    # payout (% of the account), the profit the firm keeps in the account.
    "ALTER TABLE firm ADD COLUMN payout_lag_days INTEGER",
    "ALTER TABLE firm ADD COLUMN min_payout_pct REAL",
    "ALTER TABLE firm ADD COLUMN max_payout_pct REAL",
    "ALTER TABLE firm ADD COLUMN payout_keep_pct REAL",
    "ALTER TABLE firm ADD COLUMN activation_fee REAL",
    # Buy the next challenge only when the float carries its first trade on
    # top of every open one (contract 4.6). Off: the simulator measured it
    # changes nothing under adaptive routing, so it is a guard to switch on,
    # not a default.
    "ALTER TABLE factory_policy ADD COLUMN admit_next_trade INTEGER",
    # `on` became `auto`: it only ever re-strikes where the firm's line
    # trails, which `on` did not say.
    "UPDATE factory_policy SET restrike_mode='auto' WHERE restrike_mode='on'",
]


V56 = [
    # **THE MIRROR'S RESULT IN MONEY** (v56). The run-on split turned
    # `mirror_exit` into money with a contract size of 100 and no currency
    # conversion, which is gold. On GBPJPY it booked a 736 USD mirror as
    # 119.04 and called the other 617 "run-on". The agent now reports the
    # open position's own profit at the moment the prop leg closed -- the
    # broker's figure, in the account currency, for any symbol.
    "ALTER TABLE hedge_position ADD COLUMN mirror_pnl REAL",
    # **THE PUSH IS MEASURED IN SPREADS, PER SYMBOL** (v56). A percent of
    # price suits gold and nothing else: 0.01% is 0.38 on gold (two spreads)
    # and 2 pips on GBPJPY (about one), which is no push at all. The race it
    # prevents is a spread wide plus the two brokers' quote gap, so the agent
    # now pushes this many of the hedge symbol's OWN live spreads, and the
    # percent survives only as a floor.
    "ALTER TABLE factory_policy ADD COLUMN mirror_bracket_spreads REAL",
]


V57 = [
    # **TIGHT MEANS ONE ROUND, NOT THREE** (v57, 10 Dec). At tight_at 3 the
    # float had to cover every account's next trade three times over before
    # adaptive would take turns, so on a 3.5k float carrying 4.3k of next
    # trades it was "closest" for good. The operator set 1 and made it the
    # default; a policy still on the old default follows it, a typed value
    # other than 3 is kept.
    "UPDATE factory_policy SET tight_at=1.0 "
    " WHERE version=(SELECT MAX(version) FROM factory_policy) "
    "   AND (tight_at IS NULL OR tight_at=3.0)",
]


V58 = [
    # **THE CAPACITY CEILING IN MONEY, NOT GOLD LOTS** (v58). The excursion was
    # dollars of gold and the ceiling lots of gold, so 25 USTEC lots read as
    # 13x over a 1.9-lot ceiling; set to `refuse`, every Nasdaq hedge would
    # have been refused and left naked. A percent move against notional means
    # the same on every instrument. NULL reads the default (0.4%).
    "ALTER TABLE factory_policy ADD COLUMN hedge_capacity_excursion_pct REAL",
]


MIGRATIONS: dict[int, list[str]] = {
    2: V2,
    3: V3,
    4: V4,
    5: V5,
    6: V6,
    7: V7,
    8: V8,
    9: V9,
    10: V10,
    11: V11,
    12: V12,
    13: V13,
    14: V14,
    15: V15,
    16: V16,
    17: V17,
    18: V18,
    19: V19,
    20: V20,
    21: V21,
    22: V22,
    23: V23,
    24: V24,
    25: V25,
    26: V26,
    27: V27,
    28: V28,
    29: V29,
    30: V30,
    31: V31,
    32: V32,
    33: V33,
    34: V34,
    35: V35,
    36: V36,
    37: V37,
    38: V38,
    39: V39,
    40: V40,
    41: V41,
    42: V42,
    43: V43,
    44: V44,
    45: V45,
    46: V46,
    47: V47,
    48: V48,
    49: V49,
    50: V50,
    51: V51,
    52: V52,
    53: V53,
    54: V54,
    55: V55,
    56: V56,
    57: V57,
    58: V58,
}


# The original copier tables -- schema "v1", from before any of this was
# versioned. They live here rather than in `api.py` because `migrate()` builds
# on them (the v2 migration seeds `execution` from `slave_trades`), and the CLI
# has to be able to create a database from nothing. When only the API created
# them, `python -m tradesync.live.fleetctl firm import` against a fresh file died with
# `no such table: slave_trades` -- setup step one, on a box where the EAs had
# not connected yet.
V1_TABLES = [
    """CREATE TABLE IF NOT EXISTS active_trades (
        master_ticket INTEGER PRIMARY KEY, symbol TEXT NOT NULL,
        order_type INTEGER NOT NULL, lot_size REAL NOT NULL, open_price REAL NOT NULL,
        sl REAL NOT NULL, tp REAL NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS pending_orders (
        master_ticket INTEGER PRIMARY KEY, symbol TEXT NOT NULL,
        order_type INTEGER NOT NULL, lot_size REAL NOT NULL, price REAL NOT NULL,
        sl REAL NOT NULL, tp REAL NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    # The telemetry tables. `connected_at` is the first time a terminal ever
    # reported and is preserved across re-syncs; `last_ping` is what
    # `fleet.node_status` reads to call a node online. Both are required by the
    # v3 migration, which seeds `node` from these two tables.
    """CREATE TABLE IF NOT EXISTS master_accounts (
        master_id TEXT PRIMARY KEY, connected_at TEXT, last_ping TEXT,
        broker TEXT NOT NULL DEFAULT 'Unknown', initial_balance REAL,
        balance REAL NOT NULL DEFAULT 0, equity REAL NOT NULL DEFAULT 0,
        margin_level REAL NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS slave_accounts (
        slave_id TEXT PRIMARY KEY, connected_at TEXT, last_ping TEXT,
        broker TEXT NOT NULL DEFAULT 'Unknown', initial_balance REAL,
        balance REAL NOT NULL DEFAULT 0, equity REAL NOT NULL DEFAULT 0,
        margin_level REAL NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS master_live_trades (
        master_id TEXT NOT NULL, ticket INTEGER NOT NULL, symbol TEXT NOT NULL,
        type INTEGER NOT NULL, volume REAL NOT NULL, open_price REAL NOT NULL,
        sl REAL NOT NULL, tp REAL NOT NULL, profit REAL NOT NULL,
        updated_at TEXT NOT NULL, PRIMARY KEY (master_id, ticket))""",
    """CREATE TABLE IF NOT EXISTS slave_trades (
        slave_id TEXT NOT NULL, master_ticket INTEGER NOT NULL,
        slave_ticket INTEGER NOT NULL, symbol TEXT NOT NULL, type INTEGER NOT NULL,
        volume REAL NOT NULL, open_price REAL NOT NULL, sl REAL NOT NULL,
        tp REAL NOT NULL, profit REAL NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY (slave_id, master_ticket))""",
]

# Columns added to the v1 tables before versioning existed. Guarded by a
# table_info check rather than try/except so an unrelated OperationalError still
# surfaces.
V1_ADDITIONS = {
    "master_accounts": [("initial_balance", "REAL"),
                        ("broker", "TEXT NOT NULL DEFAULT 'Unknown'")],
    "slave_accounts": [("initial_balance", "REAL"),
                       ("broker", "TEXT NOT NULL DEFAULT 'Unknown'")],
}


def create_base_tables(conn: sqlite3.Connection) -> None:
    """Create the v1 tables if they are not there. Safe to call every start."""
    for statement in V1_TABLES:
        conn.execute(statement)
    for table, columns in V1_ADDITIONS.items():
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.execute("UPDATE master_accounts SET initial_balance = balance "
                 "WHERE initial_balance IS NULL")


def ensure(conn: sqlite3.Connection) -> int:
    """Base tables, then every migration. The one call a fresh database needs."""
    create_base_tables(conn)
    return migrate(conn)


def _fresh_install(conn: sqlite3.Connection) -> bool:
    """True when the file has no tables at all.

    An existing database predates versioning and reads as user_version 0, which
    is indistinguishable from empty by the pragma alone. Asking whether any of
    the original tables exist is what tells them apart -- and getting this wrong
    would run the v2 migration against a database that never had a v1.
    """
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('active_trades','slave_trades','master_accounts')"
    ).fetchone()
    return row[0] == 0


def migrate(conn: sqlite3.Connection) -> int:
    """Bring the file up to SCHEMA_VERSION. Returns the version it started at.

    Callers create the v1 tables first (`main.init_db`), so this only ever has
    to apply v2 and later. Every statement is written to be re-runnable --
    IF NOT EXISTS, INSERT OR IGNORE -- with one exception SQLite gives no such
    spelling for: `ALTER TABLE ... ADD COLUMN` raises if the column is already
    there. That is swallowed below, so a migration interrupted between
    statements re-runs cleanly instead of wedging the database on restart.
    """
    version = conn.execute("PRAGMA user_version;").fetchone()[0]
    started_at = version

    if version == 0:
        # Either brand new or a pre-versioning database. Both are structurally
        # v1 by the time this runs, because init_db has already created the
        # original tables with CREATE TABLE IF NOT EXISTS.
        _fresh_install(conn)     # kept for readability; both paths stamp v1
        version = 1
        conn.execute("PRAGMA user_version=1;")

    while version < SCHEMA_VERSION:
        target = version + 1
        if target not in MIGRATIONS:
            raise SchemaVersionError(
                f"database is schema v{version} and no migration to v{target} exists.")
        for statement in MIGRATIONS[target]:
            try:
                conn.execute(statement)
            except sqlite3.OperationalError as error:
                # A FRESH INSTALL RUNS EVERY MIGRATION over tables that were
                # just created in their CURRENT shape, so each one has to be a
                # no-op against the DDL above rather than an error.
                #
                #   "duplicate column name"  an ADD COLUMN the DDL already has
                #   "no such column"         a DROP COLUMN the DDL never made
                #
                # Those two are the same fact seen from both sides, and
                # tolerating only the first is why adding `DROP COLUMN
                # risk_pct_points` broke `schema.ensure` on an empty file.
                # Anything else still raises.
                text = str(error)
                if ("duplicate column name" not in text
                        and "no such column" not in text):
                    raise
        version = target
        conn.execute(f"PRAGMA user_version={version};")
        conn.commit()
        print(f"[schema] migrated to v{version}", flush=True)

    if version != SCHEMA_VERSION:
        raise SchemaVersionError(
            f"database is schema v{version}, this code writes v{SCHEMA_VERSION}. "
            "Add a migration rather than writing mixed-shape rows into it.")

    return started_at
