# the reference architecture — From Simulator to Trading System

> **Status: all six phases of §11 are implemented.** Phases 0–4 in `tradesync/live/`
> (schema v8); Phase 5 in `tradesync/store/live.py` + `checks/livecheck.py`; Phase 6 in
> `ops/calibrate_live.py` and the three firm rules now modelled in `tradesync/`
> (`checks/doctrine.py` §6).
>
> **What remains before real money is operational, not architectural**: get a domain so
> the API keys are not in cleartext, rehearse a backup restore, and run a full
> evaluation cycle on demo accounts. §9 and §12 are the lists.
>
> The tables in §4 are the *target* Postgres schema; what shipped is the same design on
> SQLite with narrower columns. All eighteen now exist except `execution.decision_id`,
> which stayed out because executions are matched to decisions by
> `(account_id, master_ticket)` and adding the key would have meant the EA carrying it.
>
> **Routing is UNCONDITIONAL, which supersedes §12's shadow period and §11's Phase 3
> caveat.** It shipped behind a `dispatch_mode` meta key defaulting to `shadow`, and a
> default is a decision: a fleet that never threw the switch was running §1 — the
> `copy-all` control arm `checks/doctrine.py` §5 measures as paying a losing trader
> nothing — while believing it was running the Revolving Door. The key, the endpoint,
> the CLI command and the dashboard button are gone (schema **v7** deletes the key). The
> router's decision is what the slaves receive. The one state that is not routed is *no
> policy at all*, and it fails closed and loudly: `/trades/active` answers **503** until
> `fleetctl.py policy import` has been run. Diff before you go live by rehearsing
> (`fleetctl.py rehearse`) and reading `fleetctl.py overlap`, not by trading unrouted.
>
> One deviation from §5 worth recording: slaves did **not** move to a new per-node
> instruction endpoint. `GET /trades/active` became per-node instead — the caller is
> already authenticated, so the server knows which account is asking — which delivered
> the same routing with **no EA change at all**. `/nodes/{id}/instructions` exists as a
> read-only view of the reasoning.
> **Supersedes** [platform_plan.md](platform_plan.md) §5–§7, which sketched a `live/`
> adapter before the copier existed and before the `tradesync/` package was restructured.
> Its §1–§4 and §8 are history and remain accurate.

Two working systems now exist in this repo and they share nothing:

| | what it knows | what it cannot do |
|---|---|---|
| **`tradesync/`** — the simulator | which accounts *should* be live at which moment, and why | place a trade |
| **`Master_Slave_Copy/`** — the copier | how to get one trade onto N terminals | decide which terminals |

This document is about the join between them.

---

## 1. The thesis, and it is not a small one

**The copier as built implements the simulator's control arm, not its strategy.**

`GET /trades/active` returns every open master trade, and every slave takes every one of
them ([Trade_S.mq5:288](../Master_Slave_Copy/Trade_S.mq5#L288)). Lifetime overlap is 100%
by construction. That is exactly the `copy-all` arm in `checks/doctrine.py` §5 — the arm
that pays the losing archetypes **nothing**:

| trader | copy-all median | copy-all $0 runs | **Revolving Door** median | **RD** $0 runs |
|---|---|---|---|---|
| bleeder (−12%) | $0 | 19 / 25 | **$3,225** | **11 / 25** |
| rocket (−5%) | $0 | 17 / 25 | **$9,125** | **7 / 25** |

Lot variance, delay variance and SL/TP jitter do not change this. They perturb *how much*
R each account realises on a shared outcome — which is `execution_noise_std`, and the
simulator is explicit that it "never flips the outcome". Decorrelation in this architecture
comes from **accounts not being alive together**, and nothing in the copier decides that.

So the single highest-value change is not a feature. It is moving one decision:

> **Today** each slave EA decides for itself whether to copy: *"is there a signal? yes → take it."*
> **Target** the server decides, per account, per signal, and records why:
> *"A3 is resting until signal 412 · skip"*, *"A7 is 1.2% from its funded fail line · skip"*,
> *"A1 is on duty and 4 rungs into its tenancy · copy at 0.62 lots"*.

Everything else in this plan exists to make that decision computable, auditable and safe.

---

## 2. Review — the simulator

The model is in good shape and most of it ports directly. What is missing is everything
that only matters when the numbers are real.

**Ports as-is.** `Phase` / `Status` / `Reason` / `Marker`, `Slot` / `Occupancy`,
`SeatingChart` (seats, LRU selection, `first_activation`, `rotation_offset`, `on_duty`,
`start_step_for` collision push), `Pipeline`'s stage ordering, the phase-transition and
payout-lock rules in `simulator._execute`, and the whole of `viz/`. `Source.LIVE` and the
nullable `ts` columns already exist in `store/ledger.py` — that file was written for this
day.

**Does not port.**

1. **`step` is ordinal and there is no clock.** Everything downstream — the calendar x
   axis, `on_duty`, `first_activation`, `booked_starts` — counts trades. See §4.1 for the
   fix, which is the keystone of this design.
2. **One trade per account per step.** Real positions overlap in wall-clock time, can be
   partially filled, and can be closed hours later. "Co-live overlap" has to be measured in
   time, not step count.
3. **The engine's balance is authoritative.** Live, the broker is. `AccountState.balance`
   becomes a *cache* that must be reconciled and can be wrong.
4. **`AccountState` has no identity.** No login, no server, no broker, no firm, no terminal,
   no fee receipt. `account_id` is an integer the simulator invented.
5. **Payouts are instant.** `locked_payout` lands in `bankroll` on the same step. Real
   payouts are requested, take 1–14 days, can be reduced or denied, and often carry a fee
   refund on the first one — which materially changes the recycling maths the whole strategy
   rests on.

**Firm rules the model does not have, and which kill real evaluations more often than the
overall drawdown limit does:**

| missing rule | why it matters | status |
|---|---|---|
| **daily loss limit** (typically 4–5%) | the most common single cause of a failed evaluation; the model only has a total `eval_fail_pct` | **modelled** (Phase 6) |
| **minimum trading days** (typically 3–10) | a fleet that passes P1 in two trades cannot actually collect | **modelled** (Phase 6) |
| **fee refundable on first payout** | changes the fee-recycling arithmetic the strategy rests on | **modelled** (Phase 6) |
| **consistency rule** (max % of total profit from one day) | a single outsized winner voids the payout at several firms | tracked, not modelled |
| **news / weekend / overnight restrictions** | position-level, not account-level; the copier must be able to refuse | tracked, not modelled |
| **max total contracts / lots across accounts** | a real constraint on fleet width | tracked, not modelled |

The first three are in `tradesync/config/firms/*.yaml` and the engine applies them, **off by
default** so every figure measured before they existed still reproduces. The rest stay in
the `firm` table (§4.3) only: a simulator config field the engine never reads is inert
debt, and this repository has already paid that off once.

**The finding that came out of modelling the first one:** a daily limit is only binding
when it is *reachable*. At 1% risk over 5 trades a day the worst possible day compounds
to 4.90%, so a 5% limit can never fire and a 4% one fires constantly — and at the shipped
defaults it kills half the passes the total drawdown limit leaves alone.
`checks/doctrine.py` §6 asserts both halves.

---

## 3. Review — the copier

The MQL5 side is the more mature half: ticket mapping, order/position handoff, SL/TP
propagation, auto-heal on swapped tickets, and DB-backed recovery are all real work and all
worth keeping. The **backend** is a prototype, and these are the items that block real money.

### 3.1 Blockers

**B1 — No authentication of any kind.** Every endpoint on `main.py` is open on plain HTTP
port 8080. `POST /admin/reset` truncates all six tables and needs no credential.
`POST /trades/open` will accept a fabricated signal from anyone. `API_KEY` is declared as a
Master EA input ([Trade_M.mq5:14](../Master_Slave_Copy/Trade_M.mq5#L14)), never sent, never
checked. **This is live today.**

**B2 — Root credentials in the repo.** [README.md:109](../Master_Slave_Copy/README.md#L109)
carries the VPS root password beside its IP. `Master_Slave_Copy/` is currently **untracked**,
so this can still be fixed cleanly: rotate the password, switch to key-only SSH, and delete
the line before the directory is ever committed. Once it is in a commit it is in the history.

**B3 — There is no closed-trade record.** `master_live_trades` and `slave_trades` hold only
*currently open* positions and are wiped and rewritten on every 5-second sync
([main.py:374](../Master_Slave_Copy/main.py#L374),
[421](../Master_Slave_Copy/main.py#L421)). When a trade closes, its row vanishes. There is
no P&L history, no R multiple, no fill price archive, no audit trail — and therefore no way
to compute a live win rate, draw the rotation calendar for a live fleet, or run
`checks/doctrine.py` against reality. **This is the change that unblocks everything else.**

**B4 — Recovery state lives in a table that a heartbeat truncates.** `/slaves/recovery/{id}`
reads `slave_trades`, which `/slaves/sync` just deleted and repopulated from whatever the
terminal reported. A sync that arrives during an MT5 reconnect, or with a truncated position
list, destroys the `master_ticket ↔ slave_ticket` mapping the recovery endpoint exists to
protect. Mapping must be append-only and independent of telemetry.

**B5 — Risk state is in-process.** `class RiskState` is a plain Python class attribute
([main.py:572](../Master_Slave_Copy/main.py#L572)). `Restart=always` in the systemd unit
means a crash silently resets `consecutive_losses` to 0 and `is_halted` to False. **A halt
that clears itself on a crash is worse than no halt**, because you believe you have one.
Separately: `is_halted` is never assigned True anywhere in the file — the DD guard is dead
code.

**B6 — No signal expiry, no per-node dispatch.** A slave that has been offline for an hour
comes back, polls `/trades/active`, and opens every trade still open on the master at prices
an hour stale. Signals need a TTL and a per-node acknowledgement.

### 3.2 Should fix, not blocking

- `sqlite3.connect()` per request, `check_same_thread=False`, no `timeout`, **no WAL**.
  `store/ledger.py` sets `journal_mode=WAL`; this one doesn't. Under 500 ms polling from N
  slaves plus 5 s telemetry you will see `database is locked`.
- `datetime.utcnow()` throughout — deprecated and naive, and mixed with the simulator's
  timezone-aware `datetime.now(timezone.utc)`.
- `/admin/db` interpolates row values straight into HTML with no escaping. A symbol or
  broker string is enough for stored XSS. Delete the endpoint; the DB has a client.
- `/telegram/signal` stores the computed **risk percent in the `lot_size` column**
  ([main.py:618](../Master_Slave_Copy/main.py#L618)) with a comment saying so. Two meanings
  in one column is how the wrong number reaches a live order.
- No `/health`, no structured logging, no request IDs, no backups.

---

## 4. The data model

Everything below is one schema serving both planes. Simulated runs keep writing
`simulator.db` unchanged; the live plane is a new database.

**Engine: PostgreSQL.** SQLite with WAL would carry the load, but the control plane, the
API and the reconciler are three processes writing the same rows, and SQLite's single-writer
model turns that into lock contention you debug while positions are open. The DDL below is
written to run on either; SQLite is an acceptable interim through Phase 2.

### 4.1 The keystone: `step` becomes the signal sequence number

The simulator's entire time model is an integer step counter. Rather than replace it, **give
the live system the same counter**: `signal.seq` is a monotonic integer, incremented once per
signal the master emits, and it *is* `step`.

Consequences, all good:

- `on_duty(step, offset, on, off)`, `first_activation(seat, rung)`, `booked_starts`,
  `start_step_for` and `rotation_offset` are used **unmodified**, live.
- "4 trades ON / 1 OFF" means what it says in `defaults.yaml`, live.
- The rotation calendar's x axis stays "trades" and needs no change to render a live fleet.
- Wall-clock still exists on every row (`ts`) for reconciliation, reporting and forensics —
  it just isn't what the duty cycle is denominated in.

The alternative — materialising ON/OFF windows in wall-clock time — was rejected: it forks
the duty rule into a second implementation, which is the exact failure this repo already
paid for once with the CLI's duplicate model.

### 4.2 Table map

| # | table | live twin of | grain |
|---|---|---|---|
| 1 | `firm` | `config/firms/*.yaml` | one prop firm |
| 2 | `fleet_policy` | `config/defaults.yaml` | one versioned policy |
| 3 | `node` | — (new) | one MT5 terminal + EA |
| 4 | `prop_account` | `AccountState` | one purchased account |
| 5 | `seat` | `Slot` | one row of the calendar |
| 6 | `occupancy` | `Occupancy` | one tenancy of one seat |
| 7 | `phase_transition` | `Reason.TRANSITIONS` | one pass / bin / payout |
| 8 | `signal` | `MarketTick` | one master trade intent |
| 9 | `signal_event` | — (new) | one modify/close/BE command |
| 10 | `routing_decision` | `is_on_duty` + `active()` | one (signal × account) verdict |
| 11 | `execution` | `TradeEvent` (open half) | one order actually placed |
| 12 | `execution_close` | `TradeEvent` (outcome half) | one closed position |
| 13 | `account_snapshot` | `EquityEvent` | one telemetry tick |
| 14 | `cash_flow` | `CashEvent` | one fee or payout movement |
| 15 | `payout_request` | — (new) | one payout, request → receipt |
| 16 | `reconciliation` | — (new) | one balance/position comparison |
| 17 | `alert` | `funnel.conserved` banner | one raised condition |
| 18 | `audit_log` | — (new) | one operator action |

### 4.3 Identity and configuration

```sql
CREATE TABLE firm (
  firm_id                 TEXT PRIMARY KEY,          -- 'ftmo', 'reference', ...
  label                   TEXT NOT NULL,
  eval_fee                NUMERIC NOT NULL,
  eval_fee_refundable     BOOLEAN NOT NULL DEFAULT FALSE,  -- changes the recycling maths
  eval_start_balance      NUMERIC NOT NULL,
  eval_p1_target_pct      NUMERIC NOT NULL,
  eval_p2_target_pct      NUMERIC NOT NULL,
  eval_fail_pct           NUMERIC NOT NULL,
  funded_start_balance    NUMERIC NOT NULL,
  funded_lock_pct         NUMERIC NOT NULL,
  funded_fail_pct         NUMERIC NOT NULL,
  funded_profit_split_pct NUMERIC NOT NULL,
  -- rules the simulator does not model yet; see section 2
  daily_loss_pct          NUMERIC,
  drawdown_is_trailing    BOOLEAN NOT NULL DEFAULT FALSE,
  min_trading_days        INTEGER,
  consistency_max_day_pct NUMERIC,
  news_blackout_minutes   INTEGER,
  weekend_holding_allowed BOOLEAN NOT NULL DEFAULT TRUE,
  payout_cycle_days       INTEGER,
  -- account terms; see section 11
  copy_trading_allowed    BOOLEAN,
  max_funded_accounts     INTEGER,
  terms_url               TEXT,
  terms_reviewed_at       TIMESTAMPTZ,
  notes                   TEXT
);

-- Every policy change is a new row. Changing the duty cycle mid-flight without
-- versioning makes the calendar lie about its own history.
CREATE TABLE fleet_policy (
  policy_id     BIGSERIAL PRIMARY KEY,
  effective_from TIMESTAMPTZ NOT NULL,
  effective_to   TIMESTAMPTZ,
  -- flattened exactly as SimulationConfig stores them: <phase>_<name>
  eval1_seats INTEGER, eval1_stagger_trades INTEGER,
  eval1_rotation_on_trades INTEGER, eval1_rotation_off_trades INTEGER,
  eval2_seats INTEGER, eval2_stagger_trades INTEGER,
  eval2_rotation_on_trades INTEGER, eval2_rotation_off_trades INTEGER,
  funded_seats INTEGER, funded_stagger_trades INTEGER,
  funded_rotation_on_trades INTEGER, funded_rotation_off_trades INTEGER,
  eval_p1_risk_pct NUMERIC, eval_p2_risk_pct NUMERIC, funded_risk_pct NUMERIC,
  loss_risk_multiplier NUMERIC, max_risk_pct NUMERIC,
  max_fleet_risk_pct NUMERIC,       -- new: cap on simultaneous exposure
  signal_ttl_seconds INTEGER NOT NULL DEFAULT 120,
  created_by TEXT NOT NULL, note TEXT
);

CREATE TABLE node (
  node_id       TEXT PRIMARY KEY,          -- 'Master_01', 'Slv_3'
  role          TEXT NOT NULL CHECK (role IN ('master','slave')),
  account_id    BIGINT REFERENCES prop_account(account_id),
  api_key_hash  TEXT NOT NULL,             -- argon2/bcrypt; never the key itself
  api_key_rotated_at TIMESTAMPTZ,
  ea_version    TEXT,
  terminal_build INTEGER,
  host_label    TEXT,
  last_ping     TIMESTAMPTZ,
  status        TEXT NOT NULL CHECK (status IN ('online','stale','offline','disabled'))
);
```

### 4.4 The fleet

```sql
CREATE TABLE prop_account (
  account_id       BIGSERIAL PRIMARY KEY,
  firm_id          TEXT NOT NULL REFERENCES firm(firm_id),
  external_ref     TEXT,                   -- the firm's own account number
  broker_login     TEXT NOT NULL,
  broker_server    TEXT NOT NULL,
  currency         TEXT NOT NULL DEFAULT 'USD',
  -- the AccountState fields, unchanged in meaning
  phase            TEXT NOT NULL CHECK (phase IN ('eval1','eval2','funded')),
  status           TEXT NOT NULL,          -- Status.* verbatim
  seat_id          BIGINT REFERENCES seat(seat_id),
  rotation_offset  INTEGER NOT NULL DEFAULT 0,
  balance          NUMERIC NOT NULL,       -- CACHE. reconciliation decides truth.
  broker_balance   NUMERIC,                -- last value the broker reported
  starting_balance NUMERIC NOT NULL,
  peak_balance     NUMERIC NOT NULL,
  trough_balance   NUMERIC NOT NULL,
  daily_start_balance NUMERIC,             -- resets at the firm's daily rollover
  max_drawdown_pct NUMERIC NOT NULL DEFAULT 0,
  trade_count      INTEGER NOT NULL DEFAULT 0,
  wins             INTEGER NOT NULL DEFAULT 0,
  losses           INTEGER NOT NULL DEFAULT 0,
  trading_days     INTEGER NOT NULL DEFAULT 0,   -- for min_trading_days
  locked_payout    NUMERIC NOT NULL DEFAULT 0,
  -- identity in time
  purchased_at     TIMESTAMPTZ NOT NULL,
  purchased_seq    BIGINT,                 -- signal.seq at purchase = purchased_step
  start_seq        BIGINT,                 -- ladder: first signal it may take
  activated_at     TIMESTAMPTZ,
  closed_at        TIMESTAMPTZ,
  close_reason     TEXT,                   -- Reason.* verbatim
  UNIQUE (firm_id, broker_login, broker_server)
);

CREATE TABLE seat (
  seat_id     BIGSERIAL PRIMARY KEY,
  phase       TEXT NOT NULL,
  seat_index  INTEGER NOT NULL,
  occupant_id BIGINT REFERENCES prop_account(account_id),
  vacated_seq BIGINT,                      -- drives LRU selection, as in Slot
  UNIQUE (phase, seat_index)
);

-- Occupancy is STORED, never re-derived. Same reason as the simulator's ledger:
-- a seat's history across levels cannot be recovered from the trade log.
CREATE TABLE occupancy (
  occupancy_id BIGSERIAL PRIMARY KEY,
  account_id   BIGINT NOT NULL REFERENCES prop_account(account_id),
  phase        TEXT NOT NULL,
  seat_index   INTEGER NOT NULL,
  from_seq     BIGINT NOT NULL,            -- seat taken
  start_seq    BIGINT NOT NULL,            -- ladder: first signal it may take
  to_seq       BIGINT,                     -- last signal it held the seat (inclusive)
  from_ts      TIMESTAMPTZ NOT NULL,
  to_ts        TIMESTAMPTZ,
  exit_reason  TEXT
);

-- A pass is a FIRM decision that arrives by email, not something we compute.
-- Recorded with evidence so a disputed payout has a paper trail.
CREATE TABLE phase_transition (
  transition_id BIGSERIAL PRIMARY KEY,
  account_id  BIGINT NOT NULL REFERENCES prop_account(account_id),
  from_phase  TEXT, to_phase TEXT,
  reason      TEXT NOT NULL,               -- Reason.* verbatim
  at_seq      BIGINT, at_ts TIMESTAMPTZ NOT NULL,
  balance_at  NUMERIC,
  confirmed_by TEXT,                       -- 'system' | operator id
  evidence_ref TEXT                        -- email id, statement file, screenshot
);
```

### 4.5 The execution plane

```sql
-- ONE table for market and pending. The current split into active_trades /
-- pending_orders duplicates eight columns and every endpoint that touches them.
CREATE TABLE signal (
  signal_id     BIGSERIAL PRIMARY KEY,
  seq           BIGINT NOT NULL UNIQUE,    -- === the simulator's `step`
  origin        TEXT NOT NULL CHECK (origin IN ('master_ea','telegram','manual')),
  master_node   TEXT REFERENCES node(node_id),
  master_ticket BIGINT,
  kind          TEXT NOT NULL CHECK (kind IN ('market','pending')),
  symbol        TEXT NOT NULL,
  order_type    INTEGER NOT NULL,          -- MT5 ENUM_ORDER_TYPE
  master_volume NUMERIC,
  risk_pct      NUMERIC,                   -- risk, in its OWN column. never lot_size.
  price         NUMERIC NOT NULL,
  sl NUMERIC, tp NUMERIC,
  emitted_at    TIMESTAMPTZ NOT NULL,
  received_at   TIMESTAMPTZ NOT NULL,
  expires_at    TIMESTAMPTZ NOT NULL,      -- fleet_policy.signal_ttl_seconds
  status        TEXT NOT NULL CHECK (status IN ('open','closed','cancelled','expired')),
  idempotency_key TEXT UNIQUE              -- master retries must not double-fire
);

-- Append-only. The current design UPDATEs in place and loses the history of
-- what was moved when -- which is exactly what a disputed fill needs.
CREATE TABLE signal_event (
  event_id  BIGSERIAL PRIMARY KEY,
  signal_id BIGINT NOT NULL REFERENCES signal(signal_id) ON DELETE CASCADE,
  kind      TEXT NOT NULL CHECK (kind IN ('modify','close','breakeven','trigger','cancel')),
  sl NUMERIC, tp NUMERIC, price NUMERIC, volume NUMERIC,
  at_ts     TIMESTAMPTZ NOT NULL,
  issued_by TEXT NOT NULL
);

-- THE TABLE THIS WHOLE PLAN IS FOR.
-- One row per (signal, seated account), written BEFORE dispatch. It is the live
-- equivalent of the calendar cell: it says what each account did with each
-- trade, including the ones it sat out and why.
CREATE TABLE routing_decision (
  decision_id BIGSERIAL PRIMARY KEY,
  signal_id   BIGINT NOT NULL REFERENCES signal(signal_id) ON DELETE CASCADE,
  account_id  BIGINT NOT NULL REFERENCES prop_account(account_id),
  decision    TEXT NOT NULL CHECK (decision IN ('copy','skip')),
  reason      TEXT NOT NULL,   -- 'on_duty' | 'resting' | 'pending_ladder'
                               -- | 'not_seated' | 'daily_loss_lock'
                               -- | 'near_fail_line' | 'fleet_risk_cap'
                               -- | 'halted' | 'node_stale' | 'signal_expired'
                               -- | 'firm_news_blackout' | 'target_met'
  computed_volume   NUMERIC,
  computed_risk_pct NUMERIC,
  policy_id   BIGINT NOT NULL REFERENCES fleet_policy(policy_id),
  decided_at  TIMESTAMPTZ NOT NULL,
  UNIQUE (signal_id, account_id)
);

CREATE TABLE execution (
  execution_id     BIGSERIAL PRIMARY KEY,
  decision_id      BIGINT NOT NULL REFERENCES routing_decision(decision_id),
  signal_id        BIGINT NOT NULL REFERENCES signal(signal_id),
  account_id       BIGINT NOT NULL REFERENCES prop_account(account_id),
  node_id          TEXT NOT NULL REFERENCES node(node_id),
  slave_ticket     BIGINT,
  slave_position_id BIGINT,
  requested_volume NUMERIC NOT NULL, filled_volume NUMERIC,
  requested_price  NUMERIC NOT NULL, fill_price NUMERIC,
  slippage_points  NUMERIC,
  sl NUMERIC, tp NUMERIC,
  dispatched_at TIMESTAMPTZ NOT NULL,
  opened_at     TIMESTAMPTZ,
  status        TEXT NOT NULL CHECK (status IN
                  ('dispatched','open','closed','rejected','expired','orphaned')),
  retcode       INTEGER, error_text TEXT, retry_count INTEGER NOT NULL DEFAULT 0,
  UNIQUE (account_id, slave_ticket)        -- the durable recovery mapping
);
CREATE INDEX ix_execution_open ON execution(account_id, status)
  WHERE status IN ('dispatched','open');

-- The live TradeEvent. Without this there is no win rate, no R, no calendar,
-- and no way to run checks/doctrine.py against reality.
CREATE TABLE execution_close (
  execution_id BIGINT PRIMARY KEY REFERENCES execution(execution_id),
  closed_at    TIMESTAMPTZ NOT NULL,
  close_price  NUMERIC NOT NULL,
  close_reason TEXT NOT NULL CHECK (close_reason IN
                 ('tp','sl','master_close','manual','breakeven','stopout','expired')),
  gross_pnl NUMERIC NOT NULL, commission NUMERIC NOT NULL DEFAULT 0,
  swap NUMERIC NOT NULL DEFAULT 0, net_pnl NUMERIC NOT NULL,
  risk_amount NUMERIC,                      -- what 1R was worth on this account
  r_multiple  NUMERIC,                      -- net_pnl / risk_amount -- the model's `rr`
  balance_after NUMERIC NOT NULL
);
```

### 4.6 Telemetry, money, safety

```sql
-- APPEND-ONLY time series. The current INSERT OR REPLACE overwrites history, so
-- a drawdown breach that lasted ninety seconds and recovered leaves no trace.
CREATE TABLE account_snapshot (
  account_id BIGINT NOT NULL REFERENCES prop_account(account_id),
  ts         TIMESTAMPTZ NOT NULL,
  balance NUMERIC NOT NULL, equity NUMERIC NOT NULL,
  margin_level NUMERIC, floating_pnl NUMERIC,
  open_positions INTEGER NOT NULL,
  day_pnl_pct NUMERIC, drawdown_pct NUMERIC,
  PRIMARY KEY (account_id, ts)
);
-- Retention: 5s raw for 7 days, 1min rollup for 90, daily thereafter.

-- The bankroll. This does NOT come from MT5 -- it is card and bank movement,
-- entered or imported, and it is the denominator of the entire strategy's ROI.
CREATE TABLE cash_flow (
  flow_id   BIGSERIAL PRIMARY KEY,
  account_id BIGINT REFERENCES prop_account(account_id),
  firm_id   TEXT REFERENCES firm(firm_id),
  kind      TEXT NOT NULL CHECK (kind IN
              ('eval_fee','fee_refund','payout','chargeback','adjustment')),
  amount    NUMERIC NOT NULL,               -- signed
  currency  TEXT NOT NULL DEFAULT 'USD',
  at_ts     TIMESTAMPTZ NOT NULL,
  reference TEXT, entered_by TEXT NOT NULL
);

-- The simulator locks profit instantly. Reality has a request, a wait, a fee,
-- and the possibility of denial.
CREATE TABLE payout_request (
  payout_id  BIGSERIAL PRIMARY KEY,
  account_id BIGINT NOT NULL REFERENCES prop_account(account_id),
  requested_at TIMESTAMPTZ NOT NULL, requested_amount NUMERIC NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('requested','approved','paid','denied','partial')),
  received_at TIMESTAMPTZ, received_amount NUMERIC,
  firm_fee NUMERIC, denial_reason TEXT
);

-- The system must not trust its own arithmetic. Runs per account, per cycle.
CREATE TABLE reconciliation (
  recon_id   BIGSERIAL PRIMARY KEY,
  account_id BIGINT NOT NULL REFERENCES prop_account(account_id),
  at_ts      TIMESTAMPTZ NOT NULL,
  our_balance NUMERIC, broker_balance NUMERIC, balance_delta NUMERIC,
  our_open_count INTEGER, broker_open_count INTEGER,
  our_open_volume NUMERIC, broker_open_volume NUMERIC,
  verdict TEXT NOT NULL CHECK (verdict IN ('match','drift','breach')),
  resolved_at TIMESTAMPTZ, resolution TEXT
);

CREATE TABLE alert (
  alert_id  BIGSERIAL PRIMARY KEY,
  kind      TEXT NOT NULL,   -- 'orphan_position' | 'node_stale' | 'dd_proximity'
                             -- | 'daily_loss_breach' | 'recon_drift'
                             -- | 'dispatch_failed' | 'funnel_unconserved'
  severity  TEXT NOT NULL CHECK (severity IN ('info','warn','critical')),
  account_id BIGINT REFERENCES prop_account(account_id),
  node_id   TEXT REFERENCES node(node_id),
  raised_at TIMESTAMPTZ NOT NULL, cleared_at TIMESTAMPTZ,
  detail    JSONB NOT NULL
);

-- Every manual override. Halt, unhalt, force entry, seat reassignment,
-- policy change, key rotation.
CREATE TABLE audit_log (
  audit_id BIGSERIAL PRIMARY KEY,
  actor    TEXT NOT NULL, action TEXT NOT NULL,
  subject_type TEXT, subject_id TEXT,
  before_json JSONB, after_json JSONB,
  at_ts    TIMESTAMPTZ NOT NULL, source_ip INET
);
```

### 4.7 Views the dashboard reads

> **Implemented in Python, not SQL.** `tradesync/store/live.py` builds the model's own
> dataclasses straight from the copier's tables, because the dashboard already had the
> mapping layer it needed — `RunView` — and a SQL view would have been a *second* place
> the schema is interpreted. The shapes below are still what the code produces; only the
> mechanism differs. See `CLAUDE.md` § "The live fleet".

Three views make `tradesync/engine/views.py` work against live data with no second
implementation — which is the same trick `RunView` already plays on stored runs:

```sql
-- Maps live rows onto the shape DerivedViews._trade_frame() expects.
CREATE VIEW v_trade_event AS
SELECT s.seq AS step, e.account_id, a.phase AS phase_at_trade,
       (rd.decision = 'copy') AS was_trade_taken,
       (ec.net_pnl > 0) AS win, ec.r_multiple AS rr, ec.net_pnl AS pnl,
       ec.balance_after AS raw_balance_after, rd.reason, e.dispatched_at AS ts
FROM routing_decision rd
JOIN signal s USING (signal_id)
LEFT JOIN execution e ON e.decision_id = rd.decision_id
LEFT JOIN execution_close ec USING (execution_id)
JOIN prop_account a ON a.account_id = rd.account_id;

CREATE VIEW v_occupancy AS ...;   -- -> get_calendar / get_seating
CREATE VIEW v_equity    AS ...;   -- -> the equity curve, from account_snapshot
```

---

## 5. The control plane — the Fleet Manager

A new service, `tradesync/live/`, that is the simulator's `Pipeline` + `SeatingChart` pointed at
reality. It is the only writer of `seat`, `occupancy` and `routing_decision`.

**Loop A — on each signal** (the hot path; budget < 200 ms end to end):

1. Assign `seq`, persist `signal`, set `expires_at`.
2. For each seated account, evaluate in this order and stop at the first `skip`:
   global halt → node stale → account not seated → `seq < occupancy.start_seq` (the ladder)
   → `not on_duty(seq, rotation_offset, on, off)` (the duty cycle) → daily-loss lock →
   fail-line proximity → fleet risk cap → firm blackout.
3. Size the survivors: `computed_risk_pct` from **the account's own `prop_account.risk_pct`**
   (default 1%), clipped by `max_risk_pct`, plus `computed_volume` as that risk in account
   currency. As built this reads the account, not the firm and not the phase: two accounts
   at one level are different amounts of money and different amounts of nerve. **The percent
   is then sent to the slave on `/trades/active`** and the terminal turns it into lots,
   because the contract specs are only there. The first cut computed the figure and shipped
   nothing, so the EA sized off a hand-typed account-size ratio and none of this mattered.
4. Write every verdict, `copy` and `skip` alike, to `routing_decision` in one transaction.
5. Publish per-node instruction queues.

**Loop B — every 5 s:** ingest telemetry, append `account_snapshot`, evaluate proximity
alerts, detect orphans (a broker position with no `execution` row).

**Loop C — every 60 s:** reconcile (§6), expire stale signals, mark stale nodes, roll the
trading day at the firm's rollover hour, refresh `daily_start_balance`.

**Loop D — on transition:** on a pass/bin/payout, `stand()` the seat, record
`phase_transition`, `sit()` the next entrant with `start_step_for` — the collision push
included, so two accounts promoted together still do not enter together.

**Reuse, don't reimplement.** `tradesync/engine/seating.py` is already pure: it takes a config and
integers and returns integers. The fleet manager imports it. The moment a duty rule exists
in two places, this system has the bug `checks/parity.py` was written to prevent.

---

## 6. Reconciliation — the broker is truth

Once a minute, per account: pull balance, equity and open positions from the terminal;
compare to `prop_account` and to open `execution` rows.

| finding | action |
|---|---|
| balance delta < 0.01 | `verdict='match'`, nothing |
| balance delta ≥ 0.01 | `verdict='drift'`, alert, **adopt the broker's number**, log the correction |
| broker has a position we don't | `execution.status='orphaned'`, critical alert, **do not auto-close** |
| we have a position the broker doesn't | close our row from history, alert |
| broker equity crosses a firm limit | halt routing to that account immediately |

**Implemented as described, with one refinement worth recording.** A limit breach locks
*that account* (`prop_account.routing_locked`) rather than halting the fleet: binning a
loser is what this architecture does on purpose, so a global halt on one dead evaluation
would be the system fighting the strategy. Only genuinely systemic conditions halt
everything — an **unrouted** orphan, meaning the router is being disobeyed, or three
accounts breaching within thirty minutes.

**Never auto-close an orphan.** A manual trade and a failed reconciliation look identical
from here, and closing the wrong one is unrecoverable. Alert and let a human decide — that
is what the existing dashboard's "rogue trade" banner is already doing, and it is right.

---

## 7. Risk, halts and kill switches

All persisted, all server-side, all surviving a restart — the opposite of today's
in-process `RiskState`.

| control | trips on | effect |
|---|---|---|
| **global halt** | operator, or any critical alert | every decision returns `skip/halted` |
| **account daily-loss lock** | `day_pnl_pct ≤ −firm.daily_loss_pct × 0.8` | that account only, until rollover |
| **fail-line proximity** | equity within 20% of the fail threshold | stop routing; the seat is spent, bin it deliberately |
| **fleet risk cap** | sum of open risk > `max_fleet_risk_pct` | skip the lowest-priority accounts |
| **stale-node fence** | no ping in 30 s | no routing; **and no backfill when it returns** |
| **signal TTL** | `now > expires_at` | slaves refuse it locally *and* the server stops offering it |

Two rules that only exist because a restart is normal:

- **A restart never re-opens.** On boot the manager reconciles first and dispatches nothing
  until reconciliation returns `match` for every account.
- **A halt is a database row.** Clearing it is an `audit_log` entry with an actor.

---

## 8. Security

Ordered by how much damage the gap allows today.

1. **Rotate the VPS root password now** and remove it from
   [README.md:109](../Master_Slave_Copy/README.md#L109). Move to key-only SSH
   (`PasswordAuthentication no`), and do it before `Master_Slave_Copy/` is committed.
2. **Per-node API key** in an `Authorization` header, stored hashed, compared with
   `hmac.compare_digest`, rotatable per node. FastAPI dependency on every route.
3. **TLS.** Caddy or nginx in front, Let's Encrypt, port 8080 closed to the world and bound
   to localhost. MT5's `WebRequest` handles `https://` — the allow-list entry changes and
   nothing else does.
4. **Delete `/admin/reset` and `/admin/db`.** The first is a one-request wipe of a live
   fleet; the second is unescaped HTML interpolation of user-controlled strings. Neither
   belongs in a production process; use a DB client over SSH.
5. **Separate admin auth** — a distinct token plus an IP allow-list for anything that
   mutates policy, halts, or seats.
6. **Rate limits** per node, and a hard cap on `signal` inserts per minute — a looping
   master EA should not be able to fill the disk.
7. **Backups**: `pg_dump` (or Litestream for SQLite) to off-box object storage every 15
   minutes, and **a restore rehearsed on a spare VPS before go-live**. An untested backup
   is not a backup.
8. **Secrets out of source.** No IPs, passwords or keys in `.mq5` inputs committed to git;
   `.env` on the host, `chmod 600`, `EnvironmentFile=` in the unit.

---

## 9. Deployment and operations

```
                     ┌────────────────────────────────┐
   MT5 Master ──────►│  Caddy (TLS, :443)             │
   (1 terminal)      │    ├── api        FastAPI      │
                     │    ├── manager    fleet loops  │
   MT5 Slaves  ◄────►│    └── streamlit  dashboard    │
   (N terminals)     │  PostgreSQL 16 + WAL archiving │
                     └────────────────────────────────┘
                                    │
                              off-box backups
```

- **Three systemd units**, not one: `tradesync-api`, `tradesync-manager`, `tradesync-dashboard`. They fail
  independently and the manager is the one that must never be restarted casually.
  `Restart=on-failure` with a `StartLimitBurst` — **not** today's bare `Restart=always`,
  which turns a crash loop into a silent state reset.
- **`/health`** returning DB reachability, last signal seq, node freshness and halt state.
  Hook an external uptime monitor to it; a dashboard that shows "offline" only helps if
  someone is looking at it.
- **Alerts to Telegram.** The integration surface already exists in `main.py`; point it at
  `alert` rows of severity `warn` and above.
- **Structured JSON logs** with a request id and `signal.seq` on every line, to disk, rotated.
  `journalctl` alone will not answer "what happened to signal 4,112" three weeks later.
- **Environments.** `dev` (local, synthetic master), `demo` (real terminals, demo accounts),
  `prod`. **A full evaluation cycle runs on demo before one dollar of fees is paid.**
- **Runbooks**, written before they are needed: VPS dies mid-trade; slave desyncs; firm
  changes a rule; reconciliation reports drift; a payout is denied. Note the saving grace —
  if the VPS dies, positions stay open at the broker with their SL and TP intact. The danger
  is not the outage, it is the restart.

---

## 10. Compliance and account terms

Copy trading between funded accounts, and holding several funded accounts under one
beneficial owner, are restricted or prohibited by a number of prop firms, and the terms
differ per firm and change over time. That is why `firm` carries `copy_trading_allowed`,
`max_funded_accounts`, `terms_url` and `terms_reviewed_at` — a system managing fifteen
accounts across several firms needs to record which firm permits what, and when that was
last checked.

I have left the EA variance parameters exactly as they are and have not designed around
detection. The design goal in this document is the opposite one: **make every decision
recorded and explainable**, because that is what you need when a firm asks how an account
was traded, and it is also what you need to know whether the strategy works.

---

## 11. Phased rollout

Each phase ships and is useful on its own.

| # | phase | scope | why now | est. |
|---|---|---|---|---|
| ~~**0**~~ | ~~**Stop the bleeding**~~ **DONE** | ~~rotate credentials, API-key auth, TLS, delete `/admin/*`, WAL, persist `RiskState`~~ — plus a real kill switch, backups, `/health` | the system was live and unauthenticated | 2–3 d |
| ~~**1**~~ | ~~**Durability**~~ **DONE** | ~~`execution` / `execution_close` / `account_snapshot`; stop truncating recovery state; append-only `signal_event`~~ — plus versioned migrations and `/stats` | without a closed-trade log nothing downstream is possible | 1 w |
| ~~**2**~~ | ~~**Identity**~~ **DONE** | ~~`firm`, `prop_account`, `node`; bind `slave_id` → account → firm; `cash_flow`~~ — plus self-registering nodes, firm import from the simulator's YAML, and derived headroom | you cannot route to accounts you cannot name | 3–4 d |
| ~~**3**~~ | ~~**The Fleet Manager**~~ **DONE** | ~~`seat`, `occupancy`, `routing_decision`, `fleet_policy`~~ — `/trades/active` became per-node instead of a new endpoint, so no EA change was needed; routing is unconditional, the shadow switch is deleted | **the phase that makes it the strategy instead of the control arm** | 2–3 w |
| ~~**4**~~ | ~~**Safety**~~ **DONE** | ~~reconciliation, halts, daily-loss locks, proximity alerts, orphan detection, Telegram alerting~~ — plus per-account locks, a boot guard, an audit log and payout tracking | required before scaling past a handful of accounts | 1–2 w |
| ~~**5**~~ | ~~**One dashboard**~~ **DONE** | `tradesync/store/live.py` — `LiveView(RunView)` maps the copier's schema onto the model in Python rather than in SQL views; the Run Library gains a **📡 Live fleet** loader | the calendar becomes an operations screen, not a report | 1 w |
| ~~**6**~~ | ~~**Close the loop**~~ **DONE** | `ops/calibrate_live.py` solves a profile from the master's own record; `daily_loss_pct`, `min_trading_days` and `eval_fee_refundable` are now modelled, off by default | the simulator stops being illustrative and starts being predictive | 1 w |

Phase 3 is the one that matters and phases 0–2 exist to make it safe. Phase 6 is the payoff:
once live outcomes are in the same schema, the profile the simulator runs is a *measurement
of the operator*, not one of five archetypes from the field guide.

---

## 12. Tests

`checks/` extends rather than being replaced. Same style: assert the invariant, print the
number, exit non-zero.

- **`checks/parity.py`** grows a live arm: the fleet manager and the simulator, given the
  same seats, policy and signal sequence, must produce **identical routing decisions**. This
  is the same assertion that keeps the CLI and the dashboard honest, and it is the one that
  prevents the duty rule existing twice.
- **`checks/live_grid.py`** — the §1/§2b/§3b invariants against `routing_decision` and
  `occupancy`: every rest inside its seat's off phase, no seat holding two accounts, no two
  entrants sharing a start seq, nothing trading before its rung.
- **`checks/recon.py`** — replay a day of `execution_close` and assert the computed balance
  matches `account_snapshot` at every step.
- **Chaos drills, scripted and run on demo:** kill the manager mid-dispatch; drop a slave
  for ten minutes and confirm it does *not* backfill; restart with an open position and
  confirm no re-entry; send a duplicate signal and confirm the idempotency key holds.
- ~~**Shadow mode.**~~ **Withdrawn.** This prescribed two weeks of recording decisions
  without applying them, and what shipped was a `dispatch_mode` key defaulting to
  `shadow` — so the proof step became the default state, and a fleet nobody flipped
  traded `copy-all` indefinitely. The evidence it wanted comes from the rehearsal
  (`fleetctl.py rehearse`, which drives real signals through the real router against a
  throwaway database) and from `fleetctl.py overlap` on a demo cycle. Neither requires
  putting real money on the arm the architecture exists to avoid.

---

## 13. What not to do

- **Do not let the model exist twice.** This repo has already paid for that once: the CLI
  carried a second copy that drew an independent outcome per account and manufactured the
  diversification the simulator exists to measure. A live path that reimplements `on_duty`
  or `risk_for` is the same mistake with money attached.
- **Do not widen the fleet to raise the median.** `CLAUDE.md` is explicit and measured:
  extra concurrent accounts are correlated, so they buy median with tail risk. Adding seats
  because the infrastructure now supports them is the failure mode this whole architecture
  exists to avoid.
- **Do not auto-close anything** on a reconciliation mismatch.
- **Do not let the dashboard write.** Streamlit reruns its whole script on every interaction;
  a button that places orders will eventually place them twice. The dashboard reads and
  raises intents; the manager acts on them.
- **Do not port the simulator's instant payout.** Model the request, the wait and the denial,
  or the bankroll curve will be optimistic in exactly the place it matters.
