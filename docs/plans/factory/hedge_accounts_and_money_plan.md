# Hedge accounts, the money, and a Factory tab that stops hiding things

> **STATUS 2026-10-18: implemented.** The three-pot ledger of §2 is live
> (schema v25): `available`, `in_hedge_accounts`, and prop balances
> deliberately uncounted. One later correction: a challenge fee is a bankroll
> expense and *only* that — the "pay it from the float" path of §3 was removed
> outright (`c9cf72d`), because the operator pays a prop firm by card and
> nothing happens at the hedge broker. Current state:
> [`funding_factory_reference.md`](../../guide/funding_factory_reference.md) §2.

Plan for review. Six requirements, one of which is a real design decision
rather than a feature, so it gets answered here before any code.

Live evidence in this document was read off `sync.trading2030.online` on
2026-10-14 (schema v24, attempts 13 and 14 settled/settling).

---

## 0. The one-paragraph version

Five of the six are layout and plumbing. The sixth — *where does the money
live* — is the one that matters, because **the system currently cannot answer
it at all**. There is no record that a hedge account exists, no record of the
$3,000 that capitalises it, and no record of the $1,201.87 it has earned. The
Money tab therefore reports the operator **$536.24 in the hole with a −100%
ROI**, when the factory's own two attempts have in fact netted **+$1.87**.

Everything else in this plan exists to make that one number true and keep it
true.

---

## 1. What is there now

### 1.1 The Factory tab

Six sub-tabs, in this order, since the redesign:

| sub-tab | what is in it | verdict |
|---|---|---|
| **Now** | the live attempt, the open pairs, the lifecycle buttons | keep |
| **Preflight** | *will the next prop trade be hedged* — readiness rows | merge |
| **Refusals** | a prop trade that got no hedge | merge |
| **Journey** | attempts → stages → money, **plus the hedge account card, the equity chart and the reconciliation** | split |
| **Economics** | the ledger, friction, and the is-it-worth-it verdict | keep |
| **Agents** | process health vs terminal health | keep |

`showFactorySub` persists the choice in `localStorage` (`tradesync_factory_sub`).
Preflight and Refusals carry badges so a one-click-away panel is still
visible; `/factory/state` is polled every 4s, `/factory/journey` on sub-tab
open and every 20s while open.

### 1.2 The hedge account has no record anywhere

There is no `hedge_account` table. The "hedge account" on screen is *inferred*,
every time, from two places:

* `factory_heartbeat.facts` — the latest hedge ping's `broker_login`,
  `balance`, `equity`, `margin_free`, `currency`
* `agent_equity` — the balance/equity series, filtered `role='hedge'` and (as
  of this morning) the login the latest ping reports

That inference breaks in four ways, all of them observed today:

1. **No identity.** `hedge_account()` answers "what is the hedge account" with
   whatever the last heartbeat said. Two accounts have been used; the live DB
   holds series for logins `474741214` (2,997.69 → 3,627.89) and `474724154`
   (3,000.00 → 3,573.98), and nothing says they are two accounts rather than
   one account that jumped.
2. **No starting balance.** `started_at_balance` was the first reading *ever*,
   so the new account's chart was drawn against the old account's opening
   figure. Fixed this morning by pinning to the login — but the first *reading*
   is still a proxy for the first *deposit*, and the two differed by $32.83 on
   account `474724154` because the first reading landed mid-churn.
3. **No link from an attempt to the account that hedged it.**
   `hedge_position` has `account_id` (the *prop* lineage) and no hedge-account
   column. Working out which account carried attempt 14 took a timestamp
   comparison by hand.
4. **No money movements.** A deposit, a profit withdrawal and a transfer
   between accounts are all invisible, so `reconcile()` can only compare a
   *delta since the lineage opened* and must report any real movement as drift.

### 1.3 The money model, and why it reports nonsense

`cash_flow` is the **ladder's** bankroll, and the factory has been sharing it:

```
flow_id  account_id  firm_id          kind      amount    when
1                                     deposit   3500.00   2026-08-14   <- the ladder
2        3           fundednext-100k  eval_fee  -609.99   2026-08-16   <- the ladder
4..7     4,5,1,2     ftmo-100k        eval_fee  -2226.25  2026-08-16   <- the ladder
14       13          FTMO-100k-Hedge  eval_fee   -600.00  2026-10-12   <- the factory
15       14          FTMO-100k-Hedge  eval_fee   -600.00  2026-10-14   <- the factory
```

`GET /bankroll` on this, right now:

```json
{"net": -4036.24, "available": -536.24, "deposited": 3500.00,
 "fees_paid": 4036.24, "received": 0, "roi_pct": -100.0, "fee_count": 7}
```

Three separate problems in one number:

* **the factory's capital is missing** — the $3,000 that funds the hedge
  account was never recorded as going anywhere;
* **the factory's earnings are missing** — attempt 13 returned +627.89 and
  attempt 14 +573.98, a total of **+1,201.87**, none of it in `cash_flow`;
* **two experiments are mixed** — five August fees and a $3,500 deposit that
  the hedge system neither spent nor earned.

What the factory's books actually say, from `hedge_position` and `hedge_stage`:

| attempt | fee | hedge net | result |
|---|---|---|---|
| 13 | −600.00 | +627.89 | **+27.89** |
| 14 | −600.00 | +573.98 | **−26.02** |
| | −1,200.00 | +1,201.87 | **+1.87** |

Two blown attempts, and the strategy is up $1.87 — which is exactly what the
model promises (*a FAIL returns the sunk cost*). The dashboard says −100% ROI.

---

## 2. The design decision: where does the money live

The requirement asks it directly: *"we will buy another account, so the new
account cost it will be detected from where? the hedge account? or the
bankroll?"*

### 2.1 Two accounts, and transfers between them

**Decision: the bankroll owns the capital. A hedge account is a float the
bankroll funds. Evaluation fees are paid from the bankroll.**

This matches what physically happens. The fee is paid by card to the prop firm.
The hedge account is a separate pot of the operator's own money sitting at
Exness. They are two balances, and money moves between them.

The rejected alternative — pay the fee straight out of the hedge account — is
rejected on the model's own numbers: a full journey pays **2,355.56** in hedge
premiums, **79% of a $3,000 float**, and all of it before the payout arrives.
Taking fees out of the same pot would starve the thing that has to stay
capitalised. (See `docs/guide/factory_operating_guide.md`.)

### 2.2 The scenario in the requirement, recorded

> *"the account 14 in factory blown right, and the balance is now 3,573.98, i
> will now take the profit and reset the account back to 3000"*

| step | record | hedge account book | broker | bankroll |
|---|---|---|---|---|
| fund the account | `hedge_funding −3,000` | 3,000.00 | 3,000.00 | −3,000.00 |
| attempt 14 blows | 4 settled pairs, +573.98 | 3,573.98 | 3,573.98 | — |
| take the profit | `hedge_withdrawal +573.98` | 3,000.00 | 3,000.00 | +573.98 |
| buy attempt 15 | `eval_fee −600.00` | 3,000.00 | 3,000.00 | −600.00 |

Net effect on the bankroll for that attempt: `+573.98 − 600 = −26.02` — **the
attempt's own net result**. The two ledgers agree by construction, and that is
the invariant to assert in `factorycheck`:

> the bankroll's movement across a settled attempt equals that attempt's
> `net_result`.

### 2.3 Withdrawing is optional; recording is not

K does not depend on the hedge account's balance (`K = sunk / (MLL% −
friction)`), so leaving the profit in is harmless to sizing — it just means the
float can carry more. What is **not** optional is the record: an unrecorded
withdrawal is indistinguishable from the ledger losing a pair's P&L, which is
precisely the failure that cost attempt 13 its accuracy. With movements
recorded, `reconcile()` stops guessing:

```
broker balance  ==  Σ funding − Σ withdrawals + Σ (realised_pnl − exec_cost)
```

over the account's whole life, instead of a delta since an arbitrary start.
Anything left over is genuine drift.

---

## 3. The six requirements

### R1 · The hedge account leaves the Journey tab

Remove `#journey-account`, `#journey-curve` and the reconciliation card from
`fsub-journey`. Journey becomes attempts and stages only: totals, the blocks,
and *Every stage, flat*.

### R2 · The chart becomes interactive

`_equity_spec` builds a five-layer Vega-Lite spec with a fixed time domain.
Add drag-to-pan and wheel-to-zoom on the x axis:

```json
"params": [{"name": "span", "select": {"type": "interval", "encodings": ["x"]},
            "bind": "scales"}]
```

Two things to get right, both known traps:

* **a scale-bound interval param must sit on a unit spec, not on a `layer`
  root.** It goes on the line layer, and the other layers inherit the scale
  through the shared `encoding.x`. If that proves awkward in Vega-Lite 5, the
  fallback is the standard overview+detail `vconcat`: a small always-full-range
  strip underneath with a brush that drives the main chart's domain.
* **point density interacts with zoom.** `_chart_points` caps at 400 so the
  payload stays near 80KB inside the 4s poll. Zooming into a cap of 400 shows
  interpolated nothing. Raising the cap is only affordable once the chart is no
  longer on the polled endpoint — which R3/R4 do anyway (see §4.2).

Keep the rule that a **balance change is never thinned away**: those are the
settled trades and the green dots.

### R3 · Preflight + Refusals become one tab, last

One sub-tab, **`Log`**, holding three stacked panels:

1. **Preflight** — unchanged, the readiness rows
2. **Refusals** — unchanged, the unhedged-prop-trade table
3. **Alerts** *(new)* — the factory's own alert feed

The third is worth adding while the panel is being built: `hedge_foreign_close`,
`hedge_unmeasured`, `hedge_ledger_drift` and `factory_event_failed` are all
raised by code shipped in the last two days and **none of them has a home on
the Factory tab**. They are only visible on the Safety tab, mixed with the
ladder's.

Badges: the merged tab takes **one** badge — the worse of the two conditions,
red if a preflight row is failing or a refusal has an open prop leg, amber
otherwise, hidden at zero. The existing `setBadge` already does severity.

### R4 · Tab order

```
⚡ Now · 🩺 Agents · 💰 Hedge · 🧭 Journey · 📊 Economics · 📋 Log
```

`localStorage` holds the last sub-tab by name; `preflight` and `refusals` are
now dead names, so `showFactorySub` needs a fallback to `now` for an unknown
value rather than leaving every panel hidden.

### R5 · Hedge accounts become records

New table, schema **v25**:

```sql
CREATE TABLE hedge_account (
    hedge_account_id INTEGER PRIMARY KEY AUTOINCREMENT,
    label            TEXT,              -- "Exness raw 3k"
    broker           TEXT,
    broker_login     TEXT NOT NULL,
    broker_server    TEXT,
    currency         TEXT NOT NULL DEFAULT 'USD',
    -- What the operator PUT IN, as a sum of its funding rows. Cached here for
    -- the same reason prop_account caches balance: every view needs it.
    funded           REAL NOT NULL DEFAULT 0,
    -- The broker's own numbers, refreshed from the agent's heartbeat. Never
    -- typed: see the auto-detection rule below.
    balance          REAL,
    equity           REAL,
    first_seen       TEXT NOT NULL,
    last_seen        TEXT,
    status           TEXT NOT NULL DEFAULT 'discovered',
                     -- discovered | active | retired
    closed_at        TEXT,
    note             TEXT,
    UNIQUE (broker_login, broker_server)
)
```

**Auto-detection, because the operator asked for everything to be automatic.**
When a hedge heartbeat reports a `broker_login` the registry does not hold:

* insert it with `status='discovered'`, currency and first balance from the
  ping;
* raise an `info` alert — *"new hedge account 474724154 seen, holding
  3,000.00"*;
* the Hedge tab shows it with one action: **"funded with $X"**, prefilled from
  the first balance reading, which writes the `hedge_funding` row.

The only thing a human asserts is *where the money came from*, because no API
can know that. Everything else is read.

This also turns today's silent failure into an event: a login change used to
shift every baseline quietly (§1.2), and it now announces itself.

**Linking attempts to accounts.** Add `hedge_position.hedge_account_id`,
stamped at `HEDGE_PLACED` from the registry row matching the reporting agent's
login. Backfill by time window, which is how the two accounts were told apart
by hand today. `hedge_stage` gets one too, so an attempt's journey names the
account that carried it.

**Multiple accounts: sequential now, concurrent later.** The registry supports
many accounts with one `active`, which is what is happening today (two used in
sequence). Several accounts hedging *simultaneously* needs several hedge agents
and mandate routing per account, and runs into the same wall that keeps
lineages sequential — two concurrent attempts need $4,711 of float. Out of
scope here, but nothing in this schema forbids it: `hedge_account_id` is on the
*position*, not a global setting.

### R6 · The money, recorded

Extend `cash_flow` rather than adding a second ledger — one table is what lets
`cash_ledger()`'s running balance stay correct, and V12 already rebuilt this
table once to widen the same CHECK, so the migration has precedent:

```sql
ALTER TABLE cash_flow ADD COLUMN hedge_account_id INTEGER
      REFERENCES hedge_account(hedge_account_id);
-- and, by table rebuild, two new kinds:
--   'hedge_funding'     capital INTO a hedge account   (negative, leaves the bankroll)
--   'hedge_withdrawal'  money OUT of a hedge account   (positive, returns to the bankroll)
```

`fleet.bankroll()` gains both terms:

```python
available = (deposited − withdrawn + payouts + hedge_withdrawn
             − fees − hedge_funded + adjustments)
```

and reports `in_hedge_accounts` — capital currently sitting at the hedge broker
— as its own figure, because it is neither spent nor available.

**Separating the two experiments.** `cash_flow.firm_id` already distinguishes
them (`FTMO-100k-Hedge` vs `ftmo-100k`/`fundednext-100k`). Add a
`scope` argument to `bankroll()`/`cash_ledger()` so the Factory tab can ask for
the factory's own money and the Money tab can keep showing everything. No data
migration — the rows already carry what is needed.

---

## 4. The new Hedge sub-tab

### 4.1 What is on it

1. **The accounts table** — label, login, status, funded, broker balance,
   equity, book-vs-broker drift, first seen. Actions: `＋ add`, `✎ edit`,
   `💰 record a movement`, `▼ retire`.
2. **The active account's card row** — funded, broker balance, profit since
   funding, hedge P&L booked, drift, free margin.
3. **The equity chart** — moved from Journey, now interactive (R2), and
   scoped to the selected account.
4. **The reconciliation card** — moved from Journey, now reading
   `funding − withdrawals + hedge P&L  vs  broker balance` over the account's
   whole life.
5. **That account's movements** — the `cash_flow` rows carrying its
   `hedge_account_id`, with a running balance.

### 4.2 A new endpoint

`GET /factory/hedge` (DASHBOARD), fetched when the sub-tab opens and every 20s
while it is open — the same pattern as `/factory/journey`, and the reason the
chart can afford more points than the 4s poll allows.

`GET /factory/journey` drops `hedge_account`, `curve`, `curve_spec` and
`reconciliation`, which is most of its 81KB.

New writes, all `ACTOR`-guarded like the rest of the factory lifecycle:

| endpoint | does |
|---|---|
| `POST /factory/hedge/account` | create or edit a registry row (label, broker, server, status) |
| `POST /factory/hedge/funding` | record `hedge_funding` / `hedge_withdrawal` |
| `POST /factory/hedge/retire` | mark an account retired, with the closing balance |

---

## 5. Phases

| # | what | touches |
|---|---|---|
| **1** | `hedge_account` table, auto-detection from the heartbeat, `hedge_position.hedge_account_id` + backfill, registry in `ACCOUNT_TABLES`/`RESET_TABLES` | `schema.py` v25, `factory.py`, `control.py` |
| **2** | `cash_flow.hedge_account_id` + the two new kinds, `bankroll()` terms and `scope`, the per-account book | `schema.py`, `fleet.py`, `control.py` |
| **3** | `reconcile()` rewritten against the account's whole life rather than a delta | `factory.py` |
| **4** | `/factory/hedge` read endpoint + the three writes | `factory.py`, `factory_api.py` |
| **5** | the tab surgery: new Hedge panel, Journey stripped, Log merged, order and badge changes, `localStorage` fallback | `dashboard.html` |
| **6** | the interactive chart | `factory.py::_equity_spec`, `dashboard.html` |

Phases 1–3 are the substance; 4–6 are the surface. 1 and 2 are the only ones
with a migration, and they should ship together so there is never a state where
accounts exist but their money cannot be recorded.

### 5.1 The registries that bite

Both lists in `control.py` must gain the new table in the *same* change, not
the one after — this has been learned twice, at v20 and v23:

* **`ACCOUNT_TABLES`** — `hedge_account` is **not** per-prop-account and must
  **not** be deleted with a lineage. It outlives attempts. (`cash_flow` is
  already in the list keyed on `account_id`; rows carrying only
  `hedge_account_id` have a NULL `account_id` and are correctly untouched.)
* **`RESET_TABLES`** — `hedge_account` is **`money`**, not `moving`: a system
  reset must leave it exactly as `cash_flow` is left. `controlcheck` asserts
  every table has a place in the plan, and asserts the money bucket survives a
  reset that says nothing about money.

---

## 6. Checks to write

In `checks/factorycheck.py`:

1. **a new login creates a registry row and nothing else** — detection does not
   invent funding
2. **the bankroll's movement across a settled attempt equals its `net_result`**
   — the §2.2 invariant, walked over a blown attempt and a passed one
3. **a recorded withdrawal is not drift** — reconcile agrees across a
   profit-take that resets the account to its funded figure
4. **an UNrecorded withdrawal still is drift** — the check must not be
   weakened into always agreeing
5. **capital in a hedge account is neither spent nor available** — `available`
   excludes it, `in_hedge_accounts` reports it, and the three figures add up
6. **a reset leaves every hedge account and every funding row** — the money
   bucket
7. **deleting a lineage leaves the hedge account alone** — and still deletes
   its pairs
8. **scoped bankroll separates the two experiments** — the factory's own
   figures exclude the five August fees

In `checks/controlcheck.py`: the reset-plan classification, which the existing
"every table has a place" assertion will demand anyway.

---

## 7. Deliberately not in this plan

* **Concurrent hedge accounts.** §R5 — needs mandate routing per account, and
  the float maths says one at a time.
* **Multi-currency.** `currency` is stored and displayed; no conversion. Every
  account in play is USD.
* **Importing broker statements.** Funding rows are entered once per account,
  which is a handful of rows a year. Reconciliation against the broker's own
  balance already catches a mistake.
* **Touching the ladder's Money tab layout.** It keeps showing everything; the
  factory gets its own scoped view. Changing what the Money tab means is a
  separate decision.

---

## 8. One question for you

**Should the $600 fee be paid from the bankroll (this plan) or straight out of
the hedge account?** §2.1 argues the bankroll, on the grounds that the float
has to survive a 79% premium drawdown and that the fee really is paid by card.
If you actually withdraw from Exness to pay for the next challenge, say so and
the model becomes a single account with `eval_fee` carrying a
`hedge_account_id` — a smaller change than this plan, but it makes the float's
low-water mark the thing to watch, and §R6's `available` stops meaning anything.
