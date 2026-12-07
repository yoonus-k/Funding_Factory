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
| line | the fail line; static, end of day (eod), on each close (close) or intraday |
| flat | the account holds no position and no resting order |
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
- **On each close line** (the firm trails the closed BALANCE, not equity): when
  a trade closes and the account is flat, if the balance is a new peak, move the
  line to `peak − mll` (capped at 0 when it stops at the start) and re-strike.
  The line never moves while a trade is open, so this is as exact as end of
  day: a fall to the line returns `owed`, nothing is kept. It is end of day with
  the day shortened to one trade. See §4.2.1.
- **Intraday line:** the line follows equity inside a trade, where K cannot
  change. Re-strike after each trade closes, if the line moved. A trade that runs
  far and reverses to the line keeps a piece of it; show the worst case per
  account (simulator: up to about one full win × K).
- **Open trades are not resized.** A re-strike applies to the next trade. If the
  account holds a position at the close, the re-strike waits until it is flat.

#### 4.2.1 On each close, step by step *(sim; new live)*
1. The prop agent reports the close (the pair settles). The server reads the
   prop balance **from the broker's report**, not from our sum of closes.
2. If the account is not flat (another position or a resting order on it), stop
   here: the line has moved at the firm, but K waits. Mark the account
   `restrike_pending`. The gate (§4.4) refuses any new entry on it until flat.
3. Flat: `peak = max(peak, balance)`, `line = max(line, peak − mll)`, capped at 0
   when the firm stops the line at the start.
4. If the line moved: `K = ratio × owed_now ÷ ((balance − line) × (1 −
   allowance))`, rounded DOWN to the lot step, written as a new mandate version
   with old K, new K, balance, line, owed and the closing ticket.
5. The next entry uses the new mandate. The agent must have it before it hedges:
   an entry whose mandate version is older than the last close is refused, not
   hedged at the old K (old K is too BIG after a win: over-cover, invariant 4).
6. A losing close never moves the line and never re-strikes.
7. A partial close realises profit and can move the firm's line; treat it like
   step 2 (wait until flat).

Measured, FTMO 1-Step rules with each line type, 2,000 chains, defaults
(2.3% cost, 4.24% allowance):

| line | K | clean float | 1 in 100 float | not returned, 1 in 20 |
|---|---|---:|---:|---:|
| end of day | frozen | 863 | 3,275 | 673 |
| end of day | dynamic | 1,122 | 1,883 | 72 |
| on each close | frozen | 863 | 3,715 | 803 |
| **on each close** | **dynamic** | **1,243** | **1,957** | **71** |
| intraday | frozen | 863 | 5,856 | 1,111 |
| intraday | dynamic | 1,243 | 3,729 | 91 |

On each close with the dynamic K costs about what end of day does. Frozen K on
any trailing line leaves 10× more behind; never run one frozen. The clean float
is higher than end of day because K is re-struck after every winning trade
rather than once a day: many small wins compound the owed more than a few
large ones. A product with a tight line and small trades can price itself out
entirely (no payout wins it back): Firm Lab says so before it is bought.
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

### 4.5 Who trades next *(sim; new live; DECIDED 7 Dec: adaptive, tight_at 3)*
The rule is a setting, `routing`, with these values. All of them skip a blocked
account and offer the trade to the next one in their order.

| value | order |
|---|---|
| `turns` | round robin (what the simulator did first) |
| `closest` | fewest trades left to done; funded before evaluations; phase 2 before phase 1 |
| `capped` | `closest`, but after `streak` trades in a row (default 3) the same account goes last once |
| `spread` | most trades left first (keeps every account level) |
| `least-need` | smallest need first |
| `funded-first` | funded accounts first, then turns |
| `random` | shuffled each trade |
| `adaptive` | `turns` while the free float is at least `tight_at` (default 3) times the sum of every waiting account's next-trade need; `closest` below that. Recomputed before every trade |

Two more settings change the routing: `copies` (send one trade to that many
accounts at once, needs summed) and `admit` (§4.6). `fit: shrink` was measured
and does nothing useful; it stays in the simulator only.

**Routing cannot create trades.** The trader takes a fixed number a day; every
rule spends the same trades. What a rule changes is which account finishes
first and whether the float locks up. So `closest` is close to trading one
account at a time: a win makes it nearer, and it gets the next trade again.
That gives the first graduation soonest and the last one latest, and the days
per graduation barely move. **Only `copies` makes the fleet faster**, and it
needs more float.

Measured 6 Dec, 5 accounts, 2 trades a day, 300 fleets a row:

| rule | FN 1-Step $4,000: deadlocked / first / all five / days per grad | FN 2-Step $4,000 | FTMO $6,000 | FundingPips 2-Step $12,000 |
|---|---|---|---|---|
| turns | 44.0% / 38 / 144 / 37 | 4.3% / 39 / 116 / 26 | 0% / 37 / 131 / 28 | 0% / 47 / 177 / 40 |
| closest | 5.0% / 24 / 166 / 38 | 2.0% / 34 / 126 / 27 | 0% / 24 / 128 / 29 | 0.3% / 40 / 233 / 51 |
| capped (3) | 6.7% / 24 / 149 / 35 | 2.0% / 34 / 120 / 26 | 0% / 25 / 128 / 28 | 1.0% / 38 / 197 / 44 |
| spread | 35.3% / 41 / 178 / 43 | 16.0% / 46 / 134 / 30 | 0% / 42 / 132 / 29 | 0% / 48 / 233 / 51 |
| least-need | 18.0% / 39 / 174 / 40 | 9.3% / 44 / 125 / 29 | 0% / 38 / 132 / 29 | 0.3% / 48 / 226 / 51 |
| **funded-first** | **7.3% / 26 / 145 / 32** | **1.7% / 38 / 118 / 26** | **0% / 31 / 126 / 28** | **0.7% / 44 / 186 / 41** |
| random | 39.3% / 42 / 159 / 40 | 7.3% / 40 / 119 / 26 | 0% / 37 / 126 / 28 | 0.7% / 50 / 191 / 43 |
| **adaptive (2)** | **4.0% / 25 / 144 / 32** | **1.3% / 37 / 118 / 26** | **0.3% / 37 / 130 / 28** | **0% / 46 / 178 / 40** |
| closest, 2 copies | 82.7% / 18 / 89 / 40 | 26.3% / 33 / 101 / 23 | 0% / 26 / 79 / 19 | 0.3% / 40 / 135 / 32 |

Days are fleet days; "all five" counts only fleets where all five graduated.
Reading it: turns and spread deadlock a tight float; closest and capped fix that;
**funded-first fixes it almost as well and keeps the fleet's pace** (fewest days
per graduation on all four). Two copies is the fastest when the float is big
enough (FTMO all five in 79 days against 126) and the worst when it is not.

**adaptive is the strongest candidate** (measured 6 Dec, added after the table
above). It finishes at turns' pace and avoids the deadlock that turns hits: the
lowest or near-lowest deadlock on every product, without closest's slow last
graduation. Why it works: when the float is tight, the money comes back only
when a challenge finishes, so the trade goes to the account nearest the
finish. When the float is comfortable, sharing the trades evenly finishes the
whole fleet sooner. The threshold was tried at 1, 1.5 and 2, and 2 measured
best. On the operator's FN 1-Step settings (risk 2%, RR 3, $4,000, 5
accounts, 600 fleets), deadlocked / first / all five / days per graduation /
result:
turns 8.0% / 18 / 80 / 18 / $2,073; closest 0% / 14 / 103 / 23 / $2,775;
capped 0% / 14 / 92 / 21 / $2,795; funded-first 1.2% / 17 / 85 / 19 / $2,680;
**adaptive 0% / 14 / 88 / 19 / $2,800**.

Live, `tight` is computed from the same reservation the gate uses (§4.3): free
float = hedge equity less the floor less open reservations; need = Σ the next
trade's reservation of every account that is live, not waiting and not
blocked by its own daily limit.

**Sweep, 7 Dec: the recommendation.** 45 scenarios, each 300 fleets: five
products (FTMO 1-Step, FN 1-Step, FN 1-Step at risk 2 / RR 3, FN 2-Step,
FundingPips 2-Step) × 3, 5 and 10 accounts × three floats (0.8, 1.0 and 1.3
times the typical float that fleet draws with no limit). Every rule was ranked
in every scenario by deadlock, then days per graduation.

| rule | deadlocked, mean | worst scenario | mean rank | result vs best | days per grad vs best |
|---|---:|---:|---:|---:|---:|
| **adaptive, tight_at 3** | **3.3%** | **22%** | **2.5** | **−$28** | +3.1% |
| adaptive, tight_at 2 | 4.0% | 30% | 2.8 | −$64 | +2.0% |
| adaptive, tight_at 1.5 | 4.8% | 41% | 3.2 | −$112 | +1.6% |
| funded-first | 6.1% | 36% | 4.4 | −$297 | +2.4% |
| capped | 4.8% | 42% | 4.5 | −$144 | +7.5% |
| closest | 4.0% | 27% | 4.6 | −$111 | +16.1% |
| turns | 19.2% | 65% | 7.6 | −$1,854 | +6.0% |
| least-need | 14.4% | 46% | 7.8 | −$1,332 | +22.0% |
| random | 18.7% | 65% | 8.1 | −$1,778 | +10.1% |
| spread | 22.1% | 64% | 9.4 | −$2,305 | +26.0% |

tight_at 4 and 5 were then tried on the same 45: a little safer on a tight
float (7.3% and 7.1% against 7.7%) and a little slower everywhere (all
accounts done on day 169 and 173 against 167 on a tight float). 3 is the
balance: almost all of the safety, almost none of the delay.

By float, mean deadlocked for adaptive 3 / closest / turns:
tight 7.7% / 9.2% / 39.7%, medium 1.9% / 2.2% / 15.6%, ample 0.3% / 0.5% / 2.4%.
**The float matters more than the rule.** Size it from the simulator's
"Float vs accounts" tab first (deadlock under 1 in 100 at the account count
planned); the rule then removes most of what is left.

**DECIDED, 7 Dec 2026, by the operator: `routing = adaptive`, `tight_at = 3`.**
Live implements this rule and no other; `tight_at` is a policy setting with 3
as its default. The other values stay in the simulator for comparison only.
The simulator's own default stays `turns` so older figures still reproduce.

Earlier measurement, closest against turns, 300 fleets a row:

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

### 4.5.1 A signal while a trade is still open *(sim as `overlap` / `whileOpen`; new live; DECIDED 7 Dec: another account)*
"Trades a day" in the simulator counts SIGNALS. Up to 7 Dec it assumed each
trade closed before the next signal came; live, an Asia trade can still be open
at the New York signal. The procedure:

1. **One position per prop account, always.** A second signal never goes to an
   account that holds a position or a resting order; stacking changes that
   account's risk and its firm's rules.
2. **The signal goes to another account**, chosen by the routing rule (§4.5)
   among the accounts that are flat. Accounts holding a position are skipped
   like blocked ones.
3. **It is gated against everything open.** Free float = hedge equity − floor −
   the reservations of EVERY open pair (§4.3), not only of the account being
   considered. Two open hedges can both lose at once, so their reservations add.
4. **No flat account can afford it: the signal is skipped** and recorded as
   missed, with the reason (all busy, or float short).
5. "Tight" for adaptive routing counts the open reservations as used float.

Measured 7 Dec, 5 accounts, adaptive routing, 400 fleets, deadlocked / day
all five graduated / missed signals per fleet:

| case | FN 1-Step 2%/RR 3, $5,000 | FTMO, $6,000 | FN 2-Step, $4,000 | FundingPips 2-Step, $12,000 |
|---|---|---|---|---|
| one after another (old assumption) | 0% / 82 / 0 | 0% / 127 / 0 | 1.5% / 118 / 0 | 0.8% / 182 / 0 |
| half still open, **another account** | 0% / 85 / 13 | 0% / 129 / 17 | 1.0% / 119 / 13 | 0.5% / 191 / 24 |
| always open, **another account** | 0% / 85 / 29 | 0% / 134 / 41 | 0.8% / 126 / 34 | 0.5% / 201 / 60 |
| half still open, skip the signal | 0% / 104 / 53 | 0% / 161 / 81 | 1.0% / 141 / 60 | 0.5% / 241 / 125 |
| always open, skip the signal | 0% / 138 / 145 | 0% / 230 / 235 | 0.3% / 186 / 173 | 0.5% / 334 / 355 |

The float a fleet draws with no limit moved by under 3% at two signals a day:
two hedges open at once is two trades' reservation, small beside the drift of
a whole climb. **Another account costs 0–10% in time; skipping costs 25–85%.**
**DECIDED, 7 Dec 2026, by the operator: another account (steps 1–5).** Live
never stacks a second position on an account and never skips a signal that a
flat, affordable account could take.

### 4.5.2 Several trades at once, on different instruments *(sim as `session`; PROPOSED, not decided)*
With many accounts, one session can carry k signals on k different
instruments (gold on A1, GBPJPY on A2, ...), each on its own flat account,
open together, each with its own outcome. Routing cannot create trades
(§4.5); this does. Measured 7 Dec, FN 1-Step 2%/RR 3, 10 accounts, two
sessions a day, adaptive routing, 200 fleets, outcomes assumed independent:

| per session | float | deadlocked | all ten graduated, day | days per graduation |
|---:|---:|---:|---:|---:|
| 1 (today) | $4,000 | 0% | 180 | 19 |
| 3 | $4,000 | 0.5% | 84 | 9 |
| 3 | $6,000 | 0% | 79 | 8 |
| 5 | $6,000 | 0% | 67 | 7 |
| 5 | $8,000 | 0% | 64 | 7 |

Smallest float for deadlock under 1 in 100 at k = 1 / 2 / 3 / 5, 10 accounts:
FN 1-Step $4k / $4k / $4k / $5k; FTMO $3k / $4k / $4k / $4k; FN 2-Step
$5k / $6k / $7k / $8k. `session_sweep.js` reproduces it.

**About 2.3 times faster at 3 per session, 2.7 times at 5, for a float about
50% larger.** The gain flattens past 3: the minimum days, the payout cycle and
accounts that have already graduated set a floor on the days per graduation.
The float stays modest because the gate (§4.5.1 step 3) only opens what the
float can carry, so the fleet slows itself rather than overdrawing.

What the simulator does NOT know, and live must answer before this is decided:
1. **Correlation.** Independent outcomes are the best case. Gold, GBPJPY and
   indices share risk-on/risk-off moves; correlated trades make the hedges lose
   together. The gate stays safe (it sums every open reservation), but the speed
   gain shrinks and the float is drawn harder. Proposed guard: at most one open
   trade per instrument, and a cap per correlated group.
2. **A firm forbids hedging between its own accounts.** Two accounts at the
   same firm must never hold opposite positions on the same instrument.
3. **The hedge per instrument.** Each prop trade needs its mirror on the same
   symbol at the hedge broker. Sizing is instrument-free (K per 1% of the
   account, turned into lots by the stop distance), but the symbol's contract
   size, minimum lot, margin and news windows must be known, and the friction
   allowance is measured on gold only: each new symbol needs its own.
4. **Real setups.** The simulator assumes no edge, so it cannot see a trader
   forcing extra trades to fill slots. k is the number of genuine setups a
   session offers, not a quota.
5. **Live work.** The master places several orders a session; routing gives
   each to a different flat account (already the §4.5.1 rule); the agent hedges
   more than one symbol. Today it hedges gold only.

Proposed path: keep gold only until the decided rules (§4.5, §4.5.1) run clean
live; then add one low-correlation instrument, measure its friction, and raise k
to 2; then 3.

### 4.6 Buying the next challenge *(sim as `admit`; new live)*
Only when the free float carries the new challenge's first trade on top of the
next trade of every account already on it. Otherwise the purchase form says how
much is short. Measured: cuts deadlock by about a third with `turns`; with
`closest` or `capped` it changes nothing (5.0% → 7.3% on FN 1-Step, noise), so
it is a guard, not the fix.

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

The full audit and the build order (7 Dec 2026) are in
[live_implementation_plan.md](live_implementation_plan.md). The most urgent
finding there is that the copier sends a signal to every eligible factory
account; with two lineages that is "copies = N", not this contract.

**Built 8 Dec 2026, live schema v54.** Each signal goes to exactly one
factory account; the operator's answers to D1-D7 are in
[live_implementation_plan.md](live_implementation_plan.md) section 0.

| piece | where | status |
|---|---|---|
| K, stage freeze, mandate versions | `hedger.start_stage`, `mandate` | live |
| allocator, reservations | `factory.allocation`, `_check_alloc` | live, as the ALARM for what is open; with routing on it no longer holds an account (the gate decides per signal) |
| need per trade with cost and margin | `fleetrules.need`, `fleetroute.signal_need` | **live** (v54): `K x (take + cost x stake) + margin` from the signal's own entry, stop and take profit |
| gate before each copier trade | `router.evaluate` -> `fleetroute.route_signal` | **live** (v54): need < free float less every open trade's need; a stale float reading approves nothing |
| routing order (§4.5), all eight rules | `fleetrules.rank`, policy `routing` | **live** (v54), parity-tested against the simulator (`test_fleet_parity.py`); adaptive / tight_at 3 by default; the operator's override for the next signal, still gated |
| one position per account (§4.5.1) | `fleetroute.open_trades` | **live** (v54): pairs, copier executions and in-flight decisions |
| several instruments a session (§4.5.2) | `fleetroute._route` | **live** (v54): one open trade per symbol (`max_open_per_symbol`), never the opposite side at the same firm; contract sizes per symbol in `symbol_contracts` |
| missed signals, deadlock (§4.9) | `factory_missed`, alerts `factory_missed`, `factory_deadlock` | **live** (v54): "Float short: add $X" |
| dynamic K (§4.2, §4.2.1) | `hedger.restrike_check`, agent re-fetch after a close | **live** (v54) for eod, close and intraday (intraday on the snapshot's equity); `restrike_mode` on / shadow / off; every re-strike in `hedge_restrike` |
| firm line type per phase | `firm.eval1_dd_kind`, `eval2_dd_kind`, `funded_dd_kind`, `dd_stops_at_start` | **live** (v54); the firm form sets them, and the old flag follows |
| graduation (§4.7) | `factory.graduate` | **live** (v54): a payout that has not won back the losses and fees keeps the hedge and starts a new funded cycle on what is owed |
| purchase admission (§4.6) | `open_lineage` | the allocator's climb check, unchanged; the next-trade admit is not built (the simulator measured it changes nothing under adaptive) |
| payout refill and sweep (§4.7, §4.8) | `transfer_offer`, steps | live as prompts; amounts should come from `drawn` |
| hand-placed trades | the agent hedges them as always | never refused; the account card shows the next trade's need beforehand |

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
21. On each close, a close report arrives late (telemetry gap): the account is
    `restrike_pending` until it lands; no entry is hedged at the old K.
22. On each close, two positions on one account: the line may move at the firm
    when the first closes; K waits until both are closed (§4.2.1 step 2).
23. On each close, our balance and the broker's differ: use the broker's, and
    raise the reconciliation alert; never strike off our own sum.
24. A firm that says "trailing" without saying which: treat it as intraday (the
    dearest) until its rules or its dashboard prove otherwise.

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
   above are on the page. Routing rules and the on-close line are done (6 Dec);
   choose the routing value (§4.5).
2. Live, shadow: need per trade, `GET /factory/next`, dynamic K computed and
   logged but not applied.
3. Live, compare a week of shadow against what happened.
4. Live, on: gate per trade, routing card, dynamic K on eod AND on-close lines
   (equally exact; on-close needs §4.2.1's mandate-version check).
5. Intraday lines last.

## 10. Tests that must exist before each step ships

- K, need and owed from one function, compared with the simulator on fixed
  inputs (Firm Lab already does this for the arithmetic).
- At zero friction a death returns everything, static and dynamic.
- A re-strike never raises K above the exact figure; never happens on own P&L.
- The gate never lets the float go below its floor, with copied trades.
- Routing order matches the simulator's on a fixed snapshot of accounts, for
  every `routing` value.
- On each close: the line moves only on a flat, winning close; an entry with a
  mandate older than the last close is refused; a death returns everything at
  zero friction (simulator and Firm Lab both hold this).
- Deadlock alert fires with the right amount.
