# Multi-hedge contract

The rules for hedging several prop accounts from one hedge account. The live
system must do exactly this; the simulator (`docs/plans/research/hedge_engine.js`)
is the reference, and every rule here has a test there or must get one before it
ships live. Written 6 Dec 2026. Where this and the code disagree, fix the one
that is wrong and update the other the same day.

Status of each rule: **live** = built, **sim** = in the simulator only,
**new** = in neither yet.

---

## 1. Words

| word | meaning |
|---|---|
| account | one prop challenge or funded account (a lineage, while it is hedged) |
| float | the money in the hedge account, set aside as hedge cover only |
| level | what the float is meant to hold; profit above it goes back to the bankroll |
| bankroll | everything else: fees out, payouts in |
| owed | what this account must still win back: fees, earlier hedge losses, carried debt |
| K | hedge dollars per 1% of the prop account's size |
| room | prop balance minus the fail line, in % |
| need | what the float must be able to lose on the next trade, margin included |
| line | the fail line; static, end of day (eod) or intraday |
| strike | setting K |

All prop figures are % of the account's starting size. Money is the hedge
account's currency.

---

## 2. Invariants: never break these

1. **A fee is a bankroll expense.** Never paid from the float, never refunded by a
   delete. *(live)*
2. **K = ratio × owed ÷ (room × (1 − allowance))**, and a fall to the line
   returns `owed` exactly. Ratio ≤ 1, always; above 1 failing pays. *(live)*
3. **K is never re-struck from the hedge's own result inside a stage.** On a
   static line it is struck once per stage. On a trailing line it is re-struck
   only when the LINE moves (§4.2). That is the only exception. *(live, §4.2 new)*
4. **Over-cover is the dangerous direction.** Any rounding, any doubt, any missing
   number: hedge less, refuse, or hold. Never more.
5. **Each account's K comes from its own owed**, never from the shared balance. *(live)*
6. **No trade is hedged unless its need fits the free float.** need is checked
   before the order, against the float minus every other open account's need.
   *(sim; live checks the float only on the heartbeat, see §5)*
7. **The float is only ever drawn below its level by hedge losses.** Fees,
   withdrawals and sweeps never take it under. *(sim)*
8. **A refused hedge holds the prop account** from anything new. An entry gate,
   never an exit. *(live)*
9. **The fail line used for K is the firm's line for that account and phase**, and
   the agent's death check uses the same number. *(live for static; new for
   trailing)*
10. **Every figure on a screen comes from one function.** Two places computing K,
    need or owed is how they drift.

---

## 3. What each account carries

`owed`, `k`, `allowance` (frozen at stage start), `stage`, `line`, `peak`,
`target` (funded: the tracked payout target), `made` (hedge P&L this stage),
`got` (this attempt), `drawn` (its share of the float: what it has taken out, net),
`carry` (debt walked in from the last death), `days`, `trade_days`, `status`
(trading, holding, waiting-days, blocked, graduated, dead).

The float carries: `balance`, `level`, `free_margin`, `floor`.

---

## 4. The rules

### 4.1 Stage start *(live)*
Phase start: `owed = fee + carry` (phase 1) or carried forward (later phases);
`line = −mll`; strike K. Funded start: owed includes the activation fee; the
target is the payout target (§4.7).

### 4.2 Dynamic K, for a trailing line *(new)*
- **End of day line:** at the firm's day close, if the closing balance is a new
  peak, move the line to `peak − mll` (not above 0 when the firm stops it at the
  start). If the line moved, re-strike
  `K = ratio × owed_now ÷ (room × (1 − allowance))`, with
  `owed_now = owed − made`.
- **Intraday line:** the line follows equity inside a trade, where K cannot
  change. Re-strike after each trade closes, if the line moved. A trade that runs
  far and reverses to the line keeps a piece of it; show the worst case per
  account (simulator: up to about one full win × K).
- **Open trades are not resized.** A re-strike applies to the next trade. If the
  account holds a position at the close, the re-strike waits until it is flat.
- **Each re-strike is a new mandate version**, written with the old K, new K,
  room, owed and reason, in the audit log.
- **Guards:** no re-strike when room ≤ 0 (the account is dead); none when the
  newest balance reading is older than the heartbeat limit; never a K above what
  `owed_now ÷ (room × (1 − allowance))` gives, after rounding down to the lot step.

### 4.3 What a trade costs, and the need *(sim; new live)*
For a trade risking `stake` % to make `take` %:

    win costs      K × (take + cost × stake)
    loss returns   K × (stake − cost × stake)
    need           K × (take + cost × stake) + margin

`cost` is spread, slippage and commission as a share of the stop (2.3% default
until measured, §8). `margin = hedge lots × 100 oz × price ÷ leverage`, at the
lowest leverage the broker may apply around news. On "everything still to climb"
mode, take is replaced by the climb left; the default is the next trade.

### 4.4 The gate *(sim; new live)*
Before a trade on account A: `free = float − floor − Σ need of other accounts with
an open trade`. If `need(A) < free`, it may trade. If not, A is **blocked**: the
trade goes to the next account in the order (§4.5); A is not held, it waits. If no
account can trade, nothing trades (§4.9). Copied trades open together, so their
needs are summed before any of them goes.

### 4.5 Who trades next *(new; measured 6 Dec)*
**Closest to done first.** Rank every account that can trade now by
`(remaining climb ÷ this trade's take)`, funded accounts before evaluations; ties
go to the oldest. Skip a blocked one and offer the trade to the next.

Measured, 300 fleets a row, no edge:

| product, accounts, float | turns (today) | closest to done |
|---|---|---|
| FN 1-Step, 5, $4,000 | 44% deadlocked, 3.1 of 5 | **3.7%, 4.9** |
| FN 1-Step, 10, $5,000 | 40%, 6.7 of 10 | **1.7%, 10.0** |
| FN 2-Step, 5, $3,500 | 14%, 4.3 | **1.3%, 4.9** |
| FundingPips 2-Step, 5, $5,000 | 52%, 2.9 | **5.3%, 4.9** |
| FTMO 1-Step, 5, $2,500 | 25%, 3.9 | **0.0%, 5.0** |

Why: an account that finishes releases its float (a payout refills what it drew,
a death returns what it was owed). Spreading the float across everyone keeps
every account half-way up its climb at once, which is the deadlock. Rejected,
measured: *least need first* is worse than turns (56% on the first row: it feeds
the accounts furthest from finishing); *shrink the trade to fit* changes nothing.

In live trading this is a recommendation: the dashboard shows **"Trade next: #3"**
and the ranked list. The trader may override; the gate still applies.

### 4.6 Buying the next challenge *(new)*
Only when `free ≥ clean-run float of that product` (Firm Lab). Otherwise the
purchase form says how much is short. Measured: cuts deadlock by about a third on
its own; with §4.5 it adds little, so it is a guard, not the main fix.

### 4.7 Funded target and payout *(live; graduation live)*
Target = break-even climb + cushion, tracked off owed. A payout lands after the
firm's lag. It first refills what this account drew from the float (`drawn`), the
rest goes to the bankroll. **The first payout graduates the account** and retires
its hedge; whatever is still owed is recorded and carried into the next lineage.

### 4.8 Death *(live)*
The hedge returns K × fall. Short = `base − got`, carried into the next challenge
of that lineage. If the account's `drawn` is positive (its hedge is up), sweep back
to the bankroll what stands above the float's level, never more.

### 4.9 Deadlock *(sim; new live)*
Every live account blocked, no payout due, nobody waiting days: deadlocked. Do not
trade unhedged to break it. Say it: **"Float short: add $X"**, where X is the
smallest need among the blocked accounts minus free float. Alert critical.

### 4.10 Refusals and gaps *(live refusals; gaps new)*
A refused hedge holds the account (invariant 8). Count refusals per week: at 5%
refused, the 1-in-100 float for FN 2-Step goes from 2,183 to 5,460 in the
simulator, so it is the first thing to watch.

---

## 5. Float sizing

The float for N accounts is not N × one account, because one trader takes a fixed
number of trades a day in total; more accounts slice the trading, they do not add
to it. Measured, 1% deadlock, 99% graduating, 2 trades a day, turns (not §4.5):

| accounts | FN 2-Step float | per account | days | FN 1-Step float |
|---|---:|---:|---:|---:|
| 1 | 2,221 | 2,221 | 46 | 5,486 |
| 3 | 4,087 | 1,362 | 85 | 5,875 |
| 5 | 4,709 | 942 | 121 | 6,263 |
| 10 | 5,253 | 525 | 211 | 9,606 |
| 20 | 7,196 | 360 | 366 | 11,627 |

It grows roughly with the logarithm of N: `F(N) ≈ F(1) × (1 + 0.75 ln N)` for
FN 2-Step, more steeply for FN 1-Step. Time grows with N. **More accounts on the
same trades per day is slower, not cheaper per graduation.** The simulator will
compute this curve for any product (plan item 1); never quote the fit for a
product it was not measured on.

---

## 6. Live: what exists, what is missing

| piece | where | status |
|---|---|---|
| K, stage freeze, mandate versions | `hedger.start_stage`, `mandate` | live |
| allocator, reservations, float short hold | `factory.allocation`, `_check_alloc` | live, reserves the whole climb, not the next trade |
| need per trade with cost and margin | — | new: replace the climb reservation as the default |
| gate before each prop trade | — | new: the prop agent asks `POST /factory/may-trade` with account, stake, take; answer yes / blocked with free and need |
| routing order (§4.5) | — | new: `GET /factory/next`, a card on Now and in the window |
| purchase admission (§4.6) | `open_lineage` | new check |
| dynamic K (§4.2) | `hedger`, agent | new; shadow first: compute and log, do not apply |
| firm line type per phase | `firm` table | new columns: `dd_kind` per phase (static / eod / intraday), `dd_lock` |
| deadlock alert (§4.9) | `notify` | new |
| payout refill and sweep (§4.7, §4.8) | `transfer_offer`, steps | live as prompts; amounts should come from `drawn` |

---

## 7. Edge cases

1. A payout in flight: its owed is already gone; the cash is not. K uses owed.
2. Two accounts at the same firm with the same ticket numbers: keys carry the
   account (live since v47).
3. An account dies while blocked: its hedge pays out; recompute everyone's gate.
4. The hedge account's free margin drops through news leverage while trades are
   open: block new trades; never close open hedges for it.
5. A trailing line moves while a trade is open: line moves, K waits (§4.2).
6. The line stops at the start: once it is at 0, room grows with the balance and
   K stops compounding.
7. Daily limit reached: the account rests for the day; it is not blocked.
8. Minimum days or payout cycle not met: the account waits; it holds no need.
9. A gap past the stop: whichever leg it stops out loses the extra; record it.
10. Lot rounding: round to the step, carry the remainder, never above the exact K.
11. A reading older than the heartbeat limit: no re-strike, no gate approval.
12. The operator overrides §4.5: allowed; the gate still decides.
13. Float topped up or withdrawn: level changes; refills and sweeps use the new one.
14. A lineage deleted: its fee stays a bankroll expense; its drawn returns to free.
15. Copied trade to several accounts: gate their summed need, all or the ones that
    fit in §4.5 order.
16. Instant-funded product: no phase; owed starts at the fee plus activation.
17. Three-step product: the factory runs up to two; refuse to open a third phase.
18. Payout cap below owed: the first payout graduates owing; say so before buying.
19. Account reconnects with a different login: identity is the login (live).
20. Clock: the firm's day close, not UTC midnight, for eod lines and daily limits.

---

## 8. Numbers still to measure live

- **cost per trade**: the hedge's spread, slippage and commission per trade over
  its stop. Record per closed pair.
- **refusal rate** per week.
- **gap size** on stops (prop and hedge fill against the stop price).
- **payout lag** per firm.
These four decide the float more than anything else. Until measured, the
simulator's defaults stand and are labelled as defaults.

---

## 9. Order of work

1. Simulator: the three plan items (curve, day detail, routing), so the numbers
   above are on the page.
2. Live, shadow: need per trade, `GET /factory/next`, dynamic K computed and
   logged but not applied.
3. Live, compare a week of shadow against what happened.
4. Live, on: gate per trade, routing card, dynamic K on eod lines.
5. Intraday lines last.

## 10. Tests that must exist before each step ships

- K, need and owed from one function, compared with the simulator on fixed
  inputs (Firm Lab already does this for the arithmetic).
- At zero friction a death returns everything, static and dynamic.
- A re-strike never raises K above the exact figure; never happens on own P&L.
- The gate never lets the float go below its floor, with copied trades.
- Routing order matches the simulator's on a fixed snapshot of accounts.
- Deadlock alert fires with the right amount.
