# The attempt journey — plan

*2026-10-12*

> **SHIPPED 2026-10-12, all five phases.** `sync.trading2030.online` is on
> schema **v23** with `hedge_stage` live; the backfill seeded attempt 12's
> running stage (eval1, K 66.67, 0.0667 lots per prop lot, 9 pairs, 20 refusals,
> hedge −165.57, basis 13.9 pts) and `/factory/journey` serves it. Pre-migration
> backup: `/var/backups/tradesync/pre-v23-20261012-1811.db` (v22, integrity ok).
> Rehearsed on a `VACUUM INTO` copy of the live database before deploying.
> Checks: factorycheck (18 groups), hedgeparity, controlcheck 342/342, agent
> suite 172.
>
> **Implementation found two more bugs in the same function than §2.5 did** —
> see §2.5a. Both are fixed and pinned by checks.
>
> The Factory tab is now four sub-tabs (**Now · Journey · Economics · Agents**)
> with the lifecycle buttons above them; see §4.6.

One question the Factory tab cannot answer today: **what happened on attempt 9,
stage by stage, and what did the hedge do about it?** Everything needed to
answer it is already being written — in four places, one of which is overwritten
on every stage change and one of which is the audit log.

This plan makes the journey first-class: a row per attempt, a row per stage
inside it, and every pair attributed to the stage it was actually taken in.
No manual entry anywhere.

Evidence below is from the live database (`/opt/tradesync/tradesync.db`,
read-only snapshot, 2026-10-12 16:50 UTC), not from reading the code alone.

---

## 1. What the Factory tab already draws

Nine panels, all from one `GET /factory/state` plus `GET /factory/preflight`:

| Panel | Source | Scope |
|---|---|---|
| Readiness | `state.readiness` | fleet-wide |
| Lineage header | `state.lineage` | **current stage of the live attempt** |
| Preflight | `/factory/preflight` | now |
| Refusals | `factory_event` where kind=`HEDGE_REFUSED` | last 12 |
| Live pairs | `hedge_position` where state in live | now |
| Ledger + friction | `hedge_ledger` | **current stage only** |
| Agents | `factory_heartbeat` | now |
| Effectiveness + verdict | `hedger.effectiveness` | all settled attempts |
| Retired lineages | `prop_account` ⋈ `hedge_ledger` where `closed_at` not null | one row per attempt |

Read the scope column: **eight of the nine panels describe the present**, and
the ninth describes attempts as single aggregate rows. There is no stage-level
anything, and nothing describes an attempt that is still running.

---

## 2. What the data can and cannot answer

### 2.1 The stage ledger is one row, and `advance` overwrites it

`hedge_ledger` is `PRIMARY KEY (account_id)` — one row per attempt, holding
whatever stage it is on now. `hedger.start_stage` writes it with

```sql
ON CONFLICT(account_id) DO UPDATE SET
    stage=excluded.stage, sunk_cost=excluded.sunk_cost,
    k_per_percent=excluded.k_per_percent,
    friction_accrued=0, stage_hedge_pnl=0, stage_trades=0, ...
```

So the moment you press ▲ (passed), the stage you just finished loses its K, its
realised hedge P&L, its trade count and its accrued friction. They are not moved
anywhere — they are zeroed.

**This is correct for the ledger** (K must be frozen from a clean base, and
`close_stage` deliberately reads `stage_hedge_pnl` *before* the reset) and it is
exactly why a separate history table is needed rather than a different UPDATE.

What survives is `audit_log.after_json`. Attempt 9's entire journey exists today
only there:

| audit_id | action | after_json |
|---|---|---|
| 2571 | `factory.open_lineage` | `fee 600, k_per_percent 75.0, risk_pct 2.667, rr 3.0` |
| 2604 | `factory.advance` | `eval1→eval2, sunk_cost 1200, booked_pass_cost 600, k 150.0` |
| 2610 | `factory.advance` | `eval2→funded, sunk_cost 1950, booked_pass_cost 750, k 195.0` |

That is the journey the user wants on screen — K doubling 75 → 150 → 195 as the
sunk cost compounds 600 → 1200 → 1950 — and it is reachable only by
`json_extract` over a forensic table that no view reads.

### 2.2 A pair knows its attempt, badly, and its stage not at all

`hedge_position` has no `stage` column. Worse, `factory._apply_event` stamps the
attempt like this:

```python
account_id = _active_id(conn)     # whatever lineage is active AT INGEST
```

Not from the event's own `lineage_id`, which every event carries — the agent
sends `"lineage_id": "12"` in each payload and the server throws it away.
Delivery is at-least-once and retried from the agent's outbox, so an event that
arrives after an advance, or after the next attempt is opened, is filed under the
wrong attempt. The live rows show both failure shapes:

* one `refused` row with **`account_id` NULL** — ingested while no lineage was
  active (2026-10-09 17:18);
* **20 refusals stamped on attempt 12** at 18:48:22–18:48:24, nine minutes after
  attempt 11 was deleted (18:39) and eight after 12 was opened (18:40). Whatever
  those refusals belonged to, they are counted against 12 now.

So "the relative hedge results per phase" is not merely undrawn — it is
**not derivable** from the current schema.

### 2.3 The journey table is empty, and not because nothing happened

`state.history` only selects attempts with `closed_at` not null.

```
phase_transition:            0 rows
prop_account WHERE closed_at IS NOT NULL:   0 rows
```

Attempts 6, 7, 8, 9, 10 and 11 were all **deleted**, not settled — `delete_lineage`
is the right call for a rehearsal and its guards are sound, so this is not a bug.
But the consequence is that the one panel describing attempts has nothing in it,
while attempt 12 is live and invisible to it. The journey view has to include the
**running** attempt or it will be empty for most of the life of this system.

### 2.4 `exec_cost` is always null, so friction never engages

Every `HEDGE_CLOSED` payload on the box:

```json
{"prop_ticket": 2552118890, "profit": -59.27, "exec_cost": null, ...}
```

Stored as `0.0`. Consequences, in order of severity:

1. `Friction.observe_cost` is fed zero on every trade, so `lambda_exec` stays 0,
   `friction_allowance` stays **0.0 after 9 trades**, and `K = ratio × sunk /
   MLL%` with **no gross-up for the spread and commission the hedge actually
   pays**. The entire cost-aware denominator — the thing that makes a FAIL
   return the sunk cost *net* — is measuring nothing. `cost_aware_sizing` is on
   (policy v7) and inert.
2. For tracking: the hedge's cost cannot be split from its result.
   `realised_pnl -165.57` over 9 pairs is premium **and** friction mixed, so
   "what did the insurance cost this stage" has no answer.

### 2.5 `effectiveness()` reads a cash kind that does not exist

```python
(SELECT COALESCE(SUM(amount),0) FROM cash_flow
  WHERE c.account_id = a.account_id AND c.kind='fee') AS fees,
```

`cash_flow.kind` is `CHECK (kind IN ('deposit','withdrawal','eval_fee',
'fee_refund','payout','chargeback','adjustment'))`. There is no `'fee'`. The
live table holds only `deposit`, `eval_fee` and `payout`. So `fees` is **always
zero**, and therefore:

* `b0 = mean(-abs(fees))` → the unhedged counterfactual of a blown attempt reads
  **$0** instead of −$600;
* `net_unhedged` counts payouts with no fees subtracted;
* `p_star`, the break-even pass rate, is solved from that wrong `b0`;
* the verdict string — *"hedge costs X of profit; it only pays below a Y% pass
  rate"* — is **systematically biased against hedging**.

`_lineage_net` and `state.history` use `kind='eval_fee'` correctly in the same
file family, which is what makes this a typo rather than a design.

### 2.5a Worse: no settled attempt was counted at all

Found while writing the check for §2.5, which is the only reason it was found —
the fee fix alone would have gone in and the panel would still have read zero.

```python
WHERE a.status IN ('blown','graduated','closed')
```

`control.account_close` writes `status = 'failed'` for a blow-up and
`'completed'` for everything else, with the outcome in `close_reason`. **None of
those three values is ever written to that column.** The query returned no rows
whatever had happened, so:

* `settled`, `blown`, `graduated` and `pass_rate` were all permanently 0;
* the verdict read *"not enough settled lineages to judge"* for ever;
* and `state.readiness`, whose third condition is `settled >= 1`, could never
  be satisfied — **leaving shadow mode was gated on a number that could not
  move.**

Fixed to key off `closed_at` and `close_reason`, which is what
`state.history` already did. The check now asserts a blown attempt counts as
settled *and* that readiness can see it.

### 2.5b And NET did not subtract what the hedging cost

`_lineage_net` was `hedge_pnl + payout − fee`. But `realised_pnl` is the
broker's position profit, which excludes commission and swap, and the model's
own statement of the invariant — in `checks/factorycheck.py` — is
`gross − friction == sunk`. The whole purpose of the cost-aware K denominator is
to gross K up so that identity holds, so a net that ignored friction was
measuring a different claim from the one the sizing makes. With `exec_cost`
always null (§2.4) the error was exactly zero, which is why it was invisible;
fixing §2.4 would have made it real. Both now subtract it, in
`_lineage_net`, `state.history`, `journey` and `effectiveness`.

### 2.6 Nothing reads `phase_transition`

`factory.advance` writes a row per promotion (`from_phase`, `to_phase`, `reason`,
`at_ts`, `balance_at`, `confirmed_by`). No view, endpoint or panel selects from
it. It is already the spine of the journey — written and unread.

---

## 3. What "the journey" is, as data

Three levels, and the dashboard needs all three because the money question is
different at each:

```
ATTEMPT   (= prop_account row, "lineage")      did this challenge pay for itself?
  └ STAGE (= eval1 / eval2 / funded)           what did passing this stage cost?
      └ PAIR (= prop ticket + its mirror)      is the hedge tracking?
```

| Level | Money question | Exists today |
|---|---|---|
| Attempt | fee out, payouts in, hedge P&L, **NET** | yes, closed attempts only |
| **Stage** | K frozen at, sunk at entry, hedge P&L, trades, friction, outcome | **no — overwritten** |
| Pair | lots, basis, exec cost, realised | yes, but unattributed to stage |

---

## 4. The plan

### 4.1 Schema v23 — one new table, two new columns

```sql
-- One row per attempt x stage, written when the stage ENDS. Append-only.
CREATE TABLE IF NOT EXISTS hedge_stage (
    stage_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id      INTEGER NOT NULL REFERENCES prop_account(account_id),
    stage           TEXT    NOT NULL,          -- eval1 | eval2 | funded
    seq             INTEGER NOT NULL,          -- 1,2,3 within the attempt
    -- frozen at entry, copied from the ledger start_stage wrote
    sunk_at_entry   REAL NOT NULL,
    k_per_percent   REAL NOT NULL,
    hedge_ratio     REAL NOT NULL,
    friction_allowance REAL NOT NULL,
    risk_pct_points REAL,
    -- measured over the stage
    hedge_pnl       REAL NOT NULL DEFAULT 0,
    exec_cost       REAL NOT NULL DEFAULT 0,
    pairs           INTEGER NOT NULL DEFAULT 0,
    refusals        INTEGER NOT NULL DEFAULT 0,
    prop_balance_in  REAL,
    prop_balance_out REAL,
    -- settlement
    outcome         TEXT,                      -- passed | blown | paid_out | running
    booked_pass_cost REAL,
    sunk_at_exit    REAL,
    opened_at       TEXT NOT NULL,
    closed_at       TEXT,
    UNIQUE (account_id, stage, seq)
);
CREATE INDEX IF NOT EXISTS hedge_stage_account ON hedge_stage (account_id, seq);

ALTER TABLE hedge_position ADD COLUMN stage TEXT;      -- the stage it was taken in
ALTER TABLE hedge_position ADD COLUMN stage_id INTEGER;-- resolved at ingest
```

Write points, all existing functions:

* `hedger.start_stage` — insert the `running` row with the frozen numbers it has
  just computed. It is already the one place K is decided, so it is the one place
  that knows them.
* `hedger.observe_trade` — increment `pairs`, `hedge_pnl`, `exec_cost` on the open
  stage row alongside the ledger update it already does.
* `hedger.close_stage` — stamp `outcome`, `booked_pass_cost`, `sunk_at_exit`,
  `closed_at`. It already reads `stage_hedge_pnl` before the reset; this is the
  same read, persisted.
* `factory.advance` / `graduate` — already call both; nothing new.

**Migration must not disturb the live attempt.** v23 creates the table and
back-fills attempt 12's current stage from `hedge_ledger` as `running`, so the
live row is consistent from the first request. Nothing recomputes K.

Backfill of settled history is a one-shot script over `audit_log` +
`phase_transition` (`checks/` is the right home, run once, output diffed by
hand). Attempts 6-11 are deleted and unrecoverable; say so in the view rather
than leaving a gap that looks like a loading failure.

### 4.2 Attribute events to the attempt they name, not the one that is open

```python
# factory._apply_event
claimed = str(ev.get("lineage_id") or "")
account_id = _resolve_lineage(conn, claimed)   # claimed if it is a real open
                                               # lineage, else active, and log
                                               # the substitution
stage, stage_id = _open_stage(conn, account_id)
```

Two notes that matter:

* The claim is **untrusted** — it comes off the wire from the agent. Validate it
  against `prop_account ⋈ hedge_ledger WHERE closed_at IS NULL`, fall back to
  active, and record the substitution. That keeps a stale pin from re-filing
  history while still never losing an event.
* This makes a stale `lineage_id` in the agent YAML newly significant, so it
  pairs with setting `lineage_id: auto` on the hosts (see §6).

### 4.3 Make the agent report what the hedge actually cost

`exec_cost` null is an agent-side gap: `prop_hedge/roles/hedge.py` has the deal
details on close and sends none of them. Report `commission + swap` (both
available from the MT5 deal) on `HEDGE_CLOSED`. Then:

* the friction estimator starts measuring, and the cost-aware denominator
  engages for the first time;
* `hedge_stage.exec_cost` separates premium from friction, which is what makes a
  per-stage "insurance cost" figure honest.

This is the one item here that touches the trading agent, and it is additive:
a null stays null-safe on the server.

### 4.4 Fix the fee typo in `effectiveness()`

`kind='fee'` → `kind='eval_fee'`, and add a check to `checks/factorycheck.py`
that asserts a blown attempt's unhedged counterfactual equals minus its fee. The
verdict and the break-even pass rate have been wrong since the function was
written; every number quoted from that panel needs re-reading afterwards.

### 4.5 `GET /factory/journey`

One endpoint, `DASHBOARD` guard, shaped like the thing it draws:

```json
{ "attempts": [
    { "account_id": 12, "firm_id": "FTMO-100k-Hedge", "label": "factory",
      "starting_balance": 100000, "opened_at": "...", "closed_at": null,
      "outcome": "running", "fee": 600.0, "payout": 0.0,
      "hedge_pnl": -165.57, "exec_cost": 0.0, "net_result": -765.57,
      "stages": [
        { "stage": "eval1", "seq": 1, "outcome": "running",
          "k_per_percent": 66.67, "sunk_at_entry": 600.0,
          "hedge_lots_per_prop_lot": 0.0667, "hedge_ratio": 1.0,
          "pairs": 9, "refusals": 20, "hedge_pnl": -165.57, "exec_cost": 0.0,
          "avg_basis": 13.9, "prop_balance_in": 100000, "prop_balance_out": null,
          "booked_pass_cost": null, "sunk_at_exit": null,
          "opened_at": "...", "closed_at": null } ] } ],
  "totals": { "attempts": 1, "settled": 0, "fee": 600.0, "payout": 0.0,
              "hedge_pnl": -165.57, "net": -765.57, "deleted_attempts": 6 },
  "curve": [ { "at": "...", "event": "fee", "amount": -600.0, "cumulative": -600.0 } ] }
```

`curve` is the bankroll walk — fees, payouts and realised hedge P&L in time
order with a running total. It is the portfolio-level answer and it comes from
`cash_flow` ∪ `hedge_position.closed_at`, both already indexed by time.

### 4.6 The dashboard: one new section, three parts

Inserted between **Ledger** and **Retired lineages** in `panel-factory`, which
is where the eye already goes after reading the live numbers.

**(a) The journey list.** One collapsible block per attempt, newest first, the
live one open by default:

```
▾ #12  FTMO-100k-Hedge · factory          opened 11 Oct    RUNNING    net −765.57
   ├ eval1   K 66.67   sunk 600 → —      9 pairs  20 refused   hedge −165.57   basis 13.9
   │                                                           running since 11 Oct 18:40
   └ fee −600.00                                               11 Oct 18:40

▸ #9   FTMO-100k · (deleted 9 Oct)        3 stages   K 75 → 150 → 195   record erased
```

Each stage row reads as a sentence: K it was sized at, sunk cost in and out, what
the hedge did, how tight the pairing was, how it ended. A `blown` attempt shows
its **NET beside $0**, because that is the claim the model makes.

**(b) Per-stage table.** The same rows flat and sortable, for comparing stage 1
of every attempt — the view that answers "is eval1 where we keep dying, and what
does the hedge cost there".

**(c) The curve.** Cumulative bankroll against time, with a marker per lifecycle
event. **Served as a Vega-Lite spec from the server**, not drawn in JavaScript:
`vega`, `vega-lite` and `vega-embed` are already loaded in `dashboard.html`
(lines 2876-2878) and `views.py` already serves a cached spec for the rotation
calendar with a cheap `version()` guard. That module's own docstring is the
argument — a bespoke JS chart would be "less code today and a guaranteed
divergence by the second change". Follow it.

---

## 5. Phasing

| Phase | Work | Shippable result |
|---|---|---|
| **1** | §4.4 fee typo + `checks/` assertion | the effectiveness verdict stops lying; smallest change, highest value per line |
| **2** | §4.1 `hedge_stage` + write points + v23 migration | the journey starts being recorded from attempt 12's next stage onward |
| **3** | §4.2 attribution + `hedge_position.stage` | pairs land on the right attempt and stage; per-stage hedge results become real |
| **4** | §4.5 endpoint + §4.6 panel (a) and (b) | the journey on screen |
| **5** | §4.3 agent `exec_cost` + §4.6 panel (c) | friction engages, premium separates from cost, the curve |

Phase 1 and 2 are independent of each other and of the UI. Phase 4 can ship
against whatever Phase 2 has recorded, showing `running` attempts immediately —
that is the point of including the live attempt.

---

## 5a. What the build added to the plan

Three things the plan did not anticipate, each caught by a guard the repo
already had rather than by reading:

1. **`hedge_stage` had to be added to `control.ACCOUNT_TABLES`**, or
   `delete_lineage` raises `IntegrityError` on the foreign key and a lineage
   becomes undeletable. The v20 comment in that list warns about exactly this
   for `hedge_position`/`hedge_ledger`; the new table fails louder than they
   did, because it has a real FK. Caught by `factorycheck` test 10.
2. **And to `control.RESET_TABLES`**, bucket `moving`. A stage row left standing
   through a reset points at an `account_id` that has been renumbered, so the
   journey would draw one attempt's stages under another's name. Caught by
   `controlcheck`'s "every table the schema creates has a place in the reset
   plan".
3. **The v23 backfill needed three more columns than planned.** Rehearsing it on
   a copy of the live database showed `lots_per_prop_lot` reading 0.0000 — which
   on screen says "not hedging" — `opened_at` taken from `ledger.updated_at`,
   which moves on every trade and made a day-old stage look minutes old, and
   `refusals` at 0 while the Now panel listed twenty. All three are seeded from
   rows that already existed.

Worth recording: none of these were visible in the plan or in a unit test. The
first two came from check suites written after earlier mistakes of the same
shape, and the third only from running the migration against real rows.

## 6. Invariants this must not break

1. **The journey is a reader, never a writer of sizing.** `hedge_stage` copies K;
   nothing reads it back into `start_stage`. The 2.9× over-hedge came from a
   second copy of the sizing authority winning an argument with the first.
2. **`start_stage` stays the only place K is computed.** The new insert goes
   *inside* it, from numbers it already has, not in a wrapper that recomputes.
3. **`close_stage` must still read `stage_hedge_pnl` before the reset.** The
   ordering comment in `factory.advance` exists because getting this backwards
   silently books a zero pass cost.
4. **Delete stays as it is.** A rehearsal is not a loss and must not enter the
   pass rate. The journey view labels deleted attempts as *record erased* rather
   than pretending to reconstruct them.
5. **The prop side stays read-only.** Nothing here sends anything to a prop
   account; the journey is built from events the prop role already reports.

---

## 7. Open questions

1. **`lineage_id: auto` on the hosts.** Both agent YAMLs currently pin `11`,
   while the running processes report `12` — they fell back and rewrote their own
   in-memory config (`mandate.refresh`, which logs the substitution at WARNING).
   Harmless today because the server ignores the claim; after §4.2 it is the
   value history is filed under. `auto` is the right setting then.
2. **Does `funded` belong in the same table?** A funded stage ends in a payout,
   not a pass, and `graduate` nets the payout against the premium in one step.
   Modelled here as `outcome='paid_out'` with `booked_pass_cost` set — worth
   confirming against the workbook before Phase 2 freezes the shape.
3. **Backfilling attempt 9 from the audit log.** The three K steps are
   recoverable; its 11 pairs are not. A stage row with pairs=0 and a real K may
   be more misleading than no row at all.
4. **Retention of `PROP_SNAPSHOT`.** 896 rows in a day, pruned by
   `_prune_snapshots`. The curve wants balance over time, and snapshots are the
   only source of it — so the prune window and the journey's resolution are the
   same decision.
