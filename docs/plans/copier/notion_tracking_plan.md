# Tracking the factory in Notion — plan

> **STATUS: not built.** Nothing in this document has shipped. The dashboard's
> Factory and Money tabs answer the same questions today; this exists so the
> reasoning survives if the Notion side is ever wanted.

*2026-10-12*

What this answers: where the **money** is, what each **challenge attempt** cost
and returned, and whether the hedge is **pairing** properly — on a phone, in
three taps, without typing a trade in by hand.

---

## 1. What already exists, on both sides

**Notion** — `Accounts And Trades`
(`38672f5e-5001-803e-9201-d9fae4caca10`), three data sources:

| Data source | Shape | Built for |
|---|---|---|
| الحسابات (Accounts) | Account ID, Inicial balance, Phase `P1/P2/Funded`, Trades relation, rollups: Current Balance, Total PNL, Win Rate, Average R:R, Next Risk % | one discretionary account at a time |
| الصفقات (Trades) | Trade, Account relation, Date, Assets, Direction, Entry/SL/TP, Entry Model, Bias, Status, PNL, RR%, Commission, Swap, Trader, Committed, Notes | one row per trade, typed by hand |
| Session Plan | Plan ID, Planned Direction, Session | pre-session journalling |

Views: Accounts, Trades (grouped by account), Charts (board by Status), and a
cumulative PNL line chart with a reference line at **-20,000**.

It is a good discretionary journal. It is not a portfolio ledger, and three of
its assumptions are wrong for the factory.

**The control host** already records everything the factory does:

| Table | Holds |
|---|---|
| `prop_account` | login, server, firm, phase, starting/current balance, status |
| `cash_flow` | `deposit, withdrawal, eval_fee, fee_refund, payout, chargeback, adjustment` — signed, with reference and note |
| `hedge_ledger` | `sunk_cost`, `k_per_percent`, friction allowance/accrued, stage P&L, mandate version |
| `hedge_position` | one row per prop ticket **and its mirror**: lots, `k_at_open`, both entries, `basis_points`, `exec_cost`, `realised_pnl`, detect/fill latency |
| `factory_heartbeat` | each role's last ping and facts |

And `GET /factory/preflight` plus `GET /factory/state` already serve it in one
call: `header` (the lineage's economics), `pairs` (live), `history` (every
settled lineage with fee, payout, hedge P&L and `net_result`), `roles`, `stats`.

**The sync has almost nothing to compute.** That matters for how this is built.

---

## 2. Why the hedge system cannot just use الصفقات

### 2.1 A hedged trade is ONE position in two accounts

`الصفقات` has one row per trade and one `Account ID` relation. Log a hedged
trade the obvious way and it becomes two rows — and every aggregate on the page
turns into nonsense:

* **Total PNL** adds the prop account's *paper* P&L to the hedge account's
  *real cash*. Those are not the same currency of truth: the prop number is only
  realisable if the challenge passes.
* **Win Rate** counts the hedge leg's loss as a loss. When the prop trade wins,
  the hedge is *supposed* to lose — that loss is the premium, and the system is
  working exactly as designed. A 50% "win rate" here means nothing.
* The pair's own quality metric, **`basis_points`** — how far apart the two fills
  landed — has nowhere to live, and it is the single number that says whether the
  hedge is tracking at all.

The unit of record for this system is the **pair**, not the trade.

### 2.2 Accounts have no role, and a prop login has many lives

`Phase` is `P1 / P2 / Funded`. The Exness hedge account has no phase. And the
prop login does not have *one* starting balance: it has one per **lineage** —
one per challenge attempt. You are on lineage 11 today; lineages 1-10 each had
their own fee, sunk cost, K and outcome. A single `Inicial balance` on a single
row cannot express that, which is why `hedge_ledger` is keyed per account and
re-frozen per stage.

### 2.3 Money movement is not tracked at all

Which is the thing you actually asked for. Fee paid, payout received, deposit,
withdrawal — all of it lives only in `cash_flow` on the VPS, reachable by
`fleetctl cash ledger` over SSH. That is the gap worth closing.

### 2.4 Typing it in would not survive contact

The agent already writes every pair automatically, with latencies and basis
points no human would transcribe. The only data a human genuinely owns here is
**cash movements** and **judgement notes**. Everything else should arrive by
itself or not at all.

---

## 3. The shape: Notion owns money and lifecycle, the DB owns trades

```
  control host (truth for trades)          Notion (truth for cash, and the view)
  ────────────────────────────────         ──────────────────────────────────────
  hedge_position  ──┐                   ┌─ Pairs      read-only, synced
  hedge_ledger    ──┼── /factory/state ─┼─ Lineages   read-only, synced
  prop_account    ──┘                   ├─ Accounts   hand-made once
  cash_flow       ◄───── write-back ────┴─ Cash       YOU type here
```

One rule, and it is the one that keeps this safe: **Notion never feeds sizing.**
K and sunk cost are displayed, never read back. The 2.9x over-hedge happened
because a second copy of the sizing authority was allowed to win; this plan does
not create a third.

### 3.1 Four data sources

A **new** database, `Hedge Portfolio`, rather than bending `الحسابات` — the
discretionary journal keeps working, and nothing here can break its rollups.

**Accounts** — the registry. Five rows, hand-made once, then left alone.

| Property | Type | Note |
|---|---|---|
| Account | title | the login, e.g. `474724154` |
| Role | select | `Prop` / `Hedge` / `Personal` |
| Broker | select | FundedNext, FTMO, Exness |
| Server, Currency | text / select | `Exness-MT5Trial15`, USD |
| Starting balance | number $ | |
| Status | status | Active / Settled / Blown / Closed |
| Lineages, Cash | relation | |
| Net result, Fees paid, Payouts | rollup | sums from Lineages and Cash |

**Lineages** — one row per challenge attempt. **This is the row the money is
made or lost on**, and the table that does not exist anywhere today in a form
you can look at.

| Property | Type | Source |
|---|---|---|
| Lineage | title | `L11 · FTMO 100k eval1` |
| Account | relation | |
| Stage | select | `eval1 / eval2 / funded` |
| Opened, Settled | date | |
| Outcome | status | Running / Passed / Failed / Reset |
| Fee paid | number $ | `cash_flow` where kind=`eval_fee` |
| Sunk cost | number $ | `hedge_ledger.sunk_cost` |
| K per % | number $ | `k_per_percent` — hedge dollars per 1% of prop drawdown |
| Hedge lots per prop lot | number | `K x 100 / starting_balance` |
| Hedge P&L, Exec cost | number $ | summed from Pairs |
| Payouts | number $ | `cash_flow` kind=`payout` |
| **Net result** | formula | `Hedge P&L + Payouts - Fee paid` |
| **Net if it fails now** | number $ | `state.header.net_if_it_fails_now` |

That last row is the invariant on screen: a full max-loss should return about
what the attempt cost, so it should read **≈ 0**. Far positive means
over-hedged — failing the challenge becomes profitable, which is the dangerous
direction. Far negative means under-hedged and the fee is exposed.

**Cash** — money movements. The one table where **you** are the author.

| Property | Type | Note |
|---|---|---|
| Entry | title | short description |
| Date | date | |
| Kind | select | exactly `cash_flow.kind` — deposit, withdrawal, eval_fee, fee_refund, payout, chargeback, adjustment. **No new vocabulary**, or the two ledgers stop reconciling |
| Amount | number $ | signed: out is negative |
| Account, Lineage | relation | |
| Reference, Note | text | wire ref, invoice |
| Synced | checkbox | set by the pusher once it reaches `cash_flow` |

**Pairs** — one row per prop trade and its mirror. Written by the sync, read-only
to you except for a Notes column.

| Property | Source |
|---|---|
| Pair (title) | `prop_ticket` |
| Lineage, Symbol, Prop side, Hedge side | |
| Prop lots, Hedge lots, K at open | |
| Prop entry, Hedge entry, **Basis points** | the pairing quality number |
| Exec cost, Realised P&L | |
| State, Opened, Closed | |
| Detect ms, Fill ms | the local-mode improvement, visible |

### 3.2 Five views — the simple part

| View | Type | Answers |
|---|---|---|
| **Portfolio** | Accounts, table | "check the accounts": role, broker, balance, net result, one row each |
| **Money** | Cash, table grouped by Kind, newest first, sum on Amount | "where did the money go" — and the group sums are the bankroll breakdown |
| **Challenges** | Lineages, board by Outcome | running / passed / failed, each card showing fee, sunk, net result |
| **Open hedges** | Pairs, filter `State = open` | what is live right now, and its basis points |
| **Is it working?** | Lineages, line chart, cumulative Net result | the factory's actual scoreboard, at the unit that matters — the equivalent of your existing PNL chart but per attempt, not per trade |

Optional sixth: **Pair quality**, average `basis_points` per lineage. It is the
early warning that execution is degrading, and it cannot be seen any other way.

---

## 4. The sync — because typing it twice is how it dies

`tradesync/live/notion.py`, driven by `fleetctl notion push`, on the VPS.

* **Reads** `/factory/state` and `fleet.cash_ledger()`. No new server code: the
  endpoint already returns `header`, `pairs`, `history` and `roles`.
* **Upserts on a stable key** in a hidden Notion text property, `sync_key`:
  `account:<login>`, `lineage:<account_id>`, `pair:<prop_ticket>`,
  `cash:<flow_id>`. Idempotent — re-running never double-writes, and a half-
  finished push is safe to repeat.
* **Direction is per table.** DB -> Notion for Accounts, Lineages, Pairs.
  Notion -> DB for new Cash rows only, via `control.cash_add`, stamping the
  Notion page id into `cash_flow.reference` so the same row cannot be booked
  twice. Then tick `Synced`.
* **Schedule:** cron every 5 minutes, plus a push on any `factory_event` of kind
  close/settle so a settled challenge appears immediately.
* **Credentials:** a Notion internal integration token in the VPS environment as
  `NOTION_TOKEN`, same rule as `PH_MASTER_KEY` — never in YAML, never in git.
* **Volume:** Notion slows past roughly 10k rows. Sync closed pairs only, and
  only for the last N lineages; `hedge_position` stays the archive.

---

## 5. Phasing

| Phase | Work | You get |
|---|---|---|
| **0** | Create the 4 data sources + 5 views; hand-enter the 2 accounts, lineage 11 and its fee | a working portfolio page today, no code, ~20 minutes |
| **1** | `fleetctl notion push` one-way: Accounts, Lineages, Cash | the typing stops; every settled attempt appears with its net result |
| **2** | Pairs sync + the two charts | pair quality and open-hedge visibility |
| **3** | Notion -> `cash_flow` write-back for payouts and fees | record a payout from your phone and the bankroll is right |

Phase 0 is worth doing even if 1-3 never happen: the Lineages table is the
first place the factory's actual P&L per attempt is visible at all.

---

## 6. Open decisions

1. **New database vs extending `الحسابات`.** Recommend new. The journal's
   rollups assume one row per trade and would be wrong the moment pairs arrive.
   Pairs can relate to `الصفقات` later if you want the discretionary notes
   attached.
2. **Property language.** The existing data sources are titled in Arabic.
   Recommend English property names in the new one — the sync addresses
   properties by name, so they become code.
3. **How far back to backfill.** Lineages 1-10 are in `prop_account` /
   `hedge_ledger` and can be pushed historically. Worth it for the chart; it is
   the only record of what the first ten attempts actually cost.
