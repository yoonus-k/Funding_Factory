# What the fleet simulator measured

> ⚠️ **Superseded 4 Dec 2026.** Every figure below came from a simulator with 23 wrong numbers in it (`docs/audits/hedge_simulator_audit_2026-12-04.md`). The current ones are in `docs/plans/research/hedge_results.md`, written by the engine.

Built per [multi_hedge_simulator.md](multi_hedge_simulator.md). Every figure
below is reproducible in the simulator's **Fleet** panel — the settings that
produced each one are named, and the page recomputes them on any change.

Product throughout: **FN Stellar 1-Step, $100k, fee $600, MLL 6%, split 80%**,
3 accounts, round-robin, block-and-wait, 5-day payout lag, and **2 trades a
day across the whole fleet** — the trader has one screen, not three.
**"Float" below always means hedge cover alone**; evaluation fees are a
bankroll line and never debit it.

---

## CORRECTED 30 Nov, second pass — the hedge was charged too little, twice

**Every number in this document moved again, and this time the direction is
the opposite one: the fleet needs MORE float than it used to say — about
double.** The previous correction took money OUT of the float that was never
cover; this one puts cost back IN that the hedge was never charged. Both were
real and they are independent.

Four faults, and the first two are the ones that matter:

1. **K was re-struck after every close, which is the one thing the live
   system forbids.** `hedger.py` is explicit — K "must NEVER be re-derived
   from the hedge's own realised P&L mid-stage: doing that makes the hedge
   re-size upward to chase losses it just took, which compounded ~1.31x per
   cycle in the first build and produced a -$76,717 insurance cost" — and
   this build plan carries it as **invariant I5**. The simulator's headline
   arm did exactly that, so the recommended float, the recommended target
   and this whole document were measured on a policy the live box will not
   run. `Hedge re-sized` is now a setting and **`At a stage boundary (live
   rule)` is the default**; the old behaviour is kept as the second option
   so the difference can be seen rather than described.

   The consequence is not subtle. Under the ratchet the hedge returns the
   sunk **to the cent** at the fail line, which is why this page used to say
   a blown challenge is free. Under the live rule K was struck on the sunk at
   the *start* of the stage, so a challenge that CLIMBED before it died
   recovers that and the climb's bleed is simply gone:

   | product | unrecovered sunk, mean per death |
   |---|---|
   | FN Stellar 1-Step | **$44.66** |
   | FN Stellar 2-Step | $37.89 |
   | FundingPips 2-Step | $44.63 |
   | **FTMO 1-Step (trailing)** | **$324.67** |

   FTMO is seven times the others because its fail line trails: room does not
   grow as the account climbs, so a frozen K goes stale much faster. At ~2.9
   deaths per graduating lineage that is roughly **$950 of real money per
   FTMO lineage that the old model reported as exactly zero**.

2. **The bleed paid no friction.** `hedger.payout_plan` states the three
   terms per 1% the account climbs: you receive `base/100 x split`, and
   **"the hedge costs you K x (1 + friction) <- 100%, it is your float"**.
   The simulator applied friction only to the RECOVERY leg, so every dollar
   of the mandatory climb — the dominant cost in the whole model — was
   charged at the gross rate. On FN Stellar 1-Step this one line moved the
   p99 float from $2,888 to $3,628.

3. **A rebuy forgave whatever the last challenge did not pay back.**
   `A.sunk = fee` was true while the ratchet guaranteed a full refund. Once K
   freezes it is not, so the next challenge's K was struck against money
   still genuinely owed. This is `hedge_ledger.carried_in` live, and it is
   why that column exists.

4. **The float's low-water mark was a day-end sample of an intra-day
   series.** Over 400 fleets the true low was below the reported one in 122
   of them, by a mean of $268 and a worst of $593.

5. **"A day" meant two different things in the two modes**, and the default
   preset is the only one that cares. Single-account mode had no notion of
   how many trades fit in a session — a day ended only when the daily profit
   cap filled or one losing trade spent the allowance — while the fleet had a
   fixed trade budget and no early stop at all. With no consistency rule that
   is invisible, because nothing economic reads the day. FTMO 1-Step has a
   50% rule, and the keystone check failed on it in **396 of 400 runs**: 260
   trades over 10 challenges against 35 over 4, seven times the trading, on
   the preset the page opens with.

   Three faults underneath, each found by chasing the next divergence rather
   than reasoning about it: the two modes closed the day on different tests;
   a **rebuy was eating a trading slot** in the fleet, because `stepAccount`
   had no way to tell a trade from a bookkeeping step; and single mode closed
   the day lazily on the way into the next trade while the fleet closed it at
   the end of the session — one event apart, which is exactly where a death
   lands.

   A day now ends the same way in both: the trade budget is spent, or the
   profit cap leaves no useful room, or the daily loss allowance is gone.
   Single-account mode gained a `Trades / day` setting to say so. The
   keystone holds at **every** trade rate tested (1, 2, 3, 4, 5, 8) for all
   four products under both K policies, and the three `cons: 0` products are
   bit-identical to before — the proof that the day model is economically
   inert without a consistency rule. FTMO moved: target 4.38 → 4.40%, float
   $7,750 → $7,450.

**The keystone check holds again, and harder than before.** A one-lineage
fleet and the single-account model are now **identical on all 800 seeds under
both K policies** — not close, identical — which is what caught fault 3: it
was the only thing that made the two disagree.

### The headline, re-measured

FN Stellar 1-Step, 3 lineages, funded target 5.40%, 2 trades a day across the
fleet, 5-day payout lag, block-and-wait, 600 fleets per row.

| float | shared: grads / deadlock / P(liq) | separate: grads / P(liq) |
|---|---|---|
| $4,000 | 1.80 / 31.0% / 12.3% | 0.00 / 5.3% |
| $6,000 | 2.92 / 1.8% / 1.3% | 0.00 / 0.2% |
| **$8,000** | **2.99 / 0.0% / 0.5%** | 0.00 / 4.3% |
| $10,000 | 3.00 / 0.0% / 0.0% | 2.21 / 7.7% |
| $12,000 | 3.00 / 0.0% / 0.0% | 2.80 / 4.0% |
| **$16,000** | 3.00 / 0.0% / 0.0% | **2.99 / 0.0%** |
| $20,000 | 3.00 / 0.0% / 0.0% | 3.00 / 0.2% |

**Shared $8,000 against separate $16,000 — sharing still halves the capital,
and that is the finding that survived both corrections.** What moved is the
size: this table used to read $6,000 against $9,000.

Note the separate arm's liquidation rate is **not monotonic** (5.3% at
$4,000, 0.2% at $6,000, 4.3% at $8,000, 7.7% at $10,000). It is the same
shape as the deadlock non-monotonicity below and for the same reason: a
thinner float kills a lineage before it can climb far enough to be
expensive. More capital buys a longer rope.

### And the single-lineage numbers, per product

Target solved for break-even plus one fee; float is the p99 draw over 2,500
lineages. `CAP` means the solver wanted more than 90% of the funded max loss
and was clamped — a finding about the product, not a number to tune.

| product | target was -> is | float was -> is | payouts | net / lineage |
|---|---|---|---|---|
| FTMO 1-Step | 4.00 -> 4.38% | 2,300 -> **7,750** | 1 | $1,698 |
| FN Stellar 1-Step | 3.50 -> 5.40% `CAP` | 2,600 -> **7,600** | 1 | $819 |
| FN Stellar 2-Step | 2.70 -> 4.43% | 2,000 -> **5,600** | 1 | $763 |
| FundingPips 2-Step | 3.00 -> 5.40% `CAP` | 3,200 -> **21,650** | 2 | $1,835 |

**Every shipped float was a third to a sixth of what its own product needs**,
and two of the four cannot clear their sunk plus one fee inside 90% of the
funded max loss at all. FundingPips 2-Step is the extreme: a capped target
means one payout does not clear the lineage, so the p99 is set by a
two-payout tail and is the least stable figure here.

This float is the **no-refill bound**, deliberately. Single-account mode has
no calendar, so it cannot know whether the first payout lands before the
second climb starts; it reports what the lineage draws if it never does. The
fleet is where the payout lag is modelled, and there the shared float *does*
get refilled — which is why 3 lineages clear on $8,000 between them while one
alone draws $7,600 at p99. Two questions, two numbers, both on the page.

> This supersedes the first 30 Nov correction below for every FIGURE. Its two
> fixes stand — the fee is still a bankroll line, a payout in flight is still
> not at risk — and these are on top of them.

## CORRECTED 30 Nov, first pass — the float was carrying money that was never hedge cover

**Every figure in the two tables below moved**, and the direction is the same
each time: the fleet needs LESS float than this document used to say. Two
faults, both in what the float was being asked to hold:

1. **The fleet paid its evaluation fees out of the float.** A fee is a
   bankroll expense and never touches the hedge account — that is the live
   rule, and single-account mode had always followed it. The fleet did not, so
   "Float $" meant the hedge account in one mode and the hedge account **plus
   the fee pot** in the other. On three lineages that is **$1,800 of a $6,000
   float that was never hedge cover at all**.
2. **A payout still in flight was counted as money at risk.** `K = sunk /
   (room × c)`, and `sunk` was only reduced when the cash *landed*, a payout
   cycle after the firm already owed it. So a lineage taking a second
   withdrawal before the first cleared was hedged against money it had already
   won. Measured over 4,000 fleets, **2,673 did exactly that**; in the worst
   (seed 557) `sunk` read $3,332 when $2,800 of it was in flight, K went to
   **$579.92 against an honest $92.59 — six times the cover needed** — and the
   next climb cost $2,030 instead of $325. That one lineage asked the float
   for **$4,762 against a true need near $2,700**.

The second is **Invariant I3 in a second place**, and the same error as sizing
K from the shared balance: over-cover means the hedge returns the sunk *and*
the payout still lands, so blowing the account pays better than keeping it.
`sunk` now falls when the payout is **requested**; only the cash is late,
which is still modelled and is still the liquidity problem.

**The test that proves it:** a one-lineage fleet and the single-account model
must want the same float. They now agree to the dollar — median $2,108 both,
p90 $2,224 both, p99 $2,396 vs $2,399 over 3,000 runs each. Before the fix the
fleet wanted one whole fee more.

> This supersedes the 29 Nov correction below it, which fixed `tradesPerDay`
> being per-account and a rigged separate-float arm. Those fixes stand; these
> are on top of them.

## The 29 Nov correction, still in force

1. **`tradesPerDay` was per ACCOUNT, not per fleet.** Three lineages took six
   trades a day between them instead of two. Everything downstream moved three
   times too fast.
2. **The separate-float arm was given three times the trader.** It ran N
   independent one-account fleets, each with the full `tradesPerDay` to
   itself, so it was measuring trader time rather than capital.

The fleet shares **one queue** — `1, 2, 3, 1, 2, 3`, continuous across days —
and the separate arm is the *same fleet, same queue, same days*, differing
only in whether a lineage may draw on another's money.

## The headline

> **Superseded 30 Nov (second pass).** The table in this section and the two
> below it were measured with K re-struck every close and no friction on the
> bleed. The *shape* of every one of them still holds — that is what they were
> written to show — but the dollar figures are roughly half what they should
> be. Use the re-measured tables at the top of this document.

**Sharing wins decisively while capital is scarce, and converges to parity
once each lineage could afford a float of its own.**

| float | shared: grads / P(liq) / per $1k | separate: grads / P(liq) / per $1k |
|---|---|---|
| $3,000 | **2.47** / 7.1% / 0.822 | **0.00** / 0.0% / 0.000 |
| $4,000 | **2.90** / 5.7% / 0.726 | **0.00** / 0.0% / 0.000 |
| $5,000 | **2.99** / 0.3% / 0.599 | **0.00** / 0.0% / 0.000 |
| $6,000 | **3.00** / 0.0% / 0.500 | **0.00** / 0.0% / 0.000 |
| $7,000 | **3.00** / 0.1% / 0.428 | **2.74** / 10.1% / 0.392 |
| $9,000 | 3.00 / 0.0% / 0.333 | 3.00 / 0.0% / 0.333 |
| $12,000 | 3.00 / 0.0% / 0.250 | 3.00 / 0.0% / 0.250 |

700 fleets per cell. Float is **hedge cover only**; the $1,800 of fees is a
separate bankroll line.

**$6,000 shared carries all three with zero liquidations. Separate, the same
job needs $9,000.** That is a **33% capital saving** for the pool, and it is
the whole case for sharing.

Below that, the separate arm does not merely do worse — it does **nothing**.
Split three ways, $6,000 is $2,000 a lineage, and a standalone FN 1-Step
lineage cannot be carried on $2,000 under any draw: measured over 6,000
single-account runs the **luckiest one still bled $2,063**, because the
account must climb 13.5% (10% to pass, 3.5% to withdraw) and the hedge pays K
for every point of it. The floor is arithmetic, not luck.

The two arms converge at **$9,000 — $3,000 a lineage**, which is just above
the standalone p99 of $2,548. Above it, sharing earns nothing.

> **So the decision rule is a threshold, not a preference.** Below roughly
> $3,000 per lineage, one pool is not better — it is the only arrangement that
> works. At or above it, run them separately and keep the blast radius small.

## Your worked example, measured

The $4,000-for-three case from the meeting now **almost works**, where before
these fixes it starved:

| float | graduations | blocked turns | days |
|---|---|---|---|
| $2,000 | 0.69 | 7 | 19 |
| $3,000 | 2.40 | 7 | 45 |
| $4,000 | 2.90 | 2 | 50 |
| $5,000 | **3.00** | 0 | 51 |
| $6,000 | 3.00 | 0 | 51 |
| $9,000 | 3.00 | 0 | 51 |

400 fleets per row. $4,000 gets 2.90 of three and carries a 5.7% liquidation
rate; **$5,000 is where it stops failing and $6,000 is where it stops
liquidating.** Against a standalone requirement of about $2,400 each, three on
one float need roughly **$2,000 each**.

---

## Invariant I3, demonstrated rather than asserted

The simulator ships the **wrong** version behind a checkbox — K sized from the
shared balance instead of per lineage — so the failure can be shown:

| | graduations | blocked turns / fleet |
|---|---|---|
| K per lineage (correct) | **3.00** | 0 |
| K from the shared balance | **0.61** | 20 |

At $6,000 over 400 fleets.

And the failure is worse than the throughput suggests. Sizing from the shared
balance makes K a function of *every* lineage's sunk, so K inflates, which
inflates the hedge, which inflates the sunk — a feedback loop. Over 600 fleets
it produced deaths that **returned more than was sunk**, the worst overshooting
by $332 million of simulated money. The correct version produced none.

That is the F4 failure made visible: over-cover means failing the challenge
pays better than passing it.

---

## What the model still does not have

Stated plainly, because a model's gaps decide what its numbers are worth.

- ~~**No intra-trade excursion.**~~ **Built 30 Nov** — `Daily excursion %`.
  Once a day the instrument moves against the whole open book, drawn from an
  exponential (the tail is the only part that liquidates anything). `K` is
  already dollars per 1% of prop balance, so the floating loss is `ΣK × x`
  and no contract specs are needed. It is *floating*: the hedge is not
  closed and the float is not debited, it only asks whether the account
  survives being that far offside.

  **It defaults to 0**, so every figure in this document still stands as
  written — and every P(liquidation) in them is still a floor. The default
  stays 0 because the number is a property of the instrument and the
  broker's leverage; guessing it would be the kind of invented input this
  page exists to avoid.

  **Measured 1 Dec 2026 — 1.45%.** From `agent_equity`, prop role,
  11 Nov – 1 Dec: per reading the floating loss as a share of the balance
  at that moment, worst per trading day (the firm's day, rolling 21:00
  UTC). 21 days, **8 with a position open**: mean over those 8 is
  **1.45%**, mean over all 21 is 0.55%, worst day **3.47%**.

  The 8-day mean is the one to use: the model draws once a day against the
  whole OPEN book, so a flat day costs nothing whatever is drawn for it,
  and averaging the empty days in would measure how often this operator
  trades rather than how far the instrument moves. The 3.47% worst day
  sits near the 91st percentile of an exponential with that mean, so the
  distribution the model draws from is not merely assumed.

  It is thin — 8 active days, one account, one or two positions at a time —
  so it is an arm to run, not a constant to believe. The default stays 0 so
  the figures above keep reproducing; type 1.45 for the measured case. At a
  $8,000 float a 1% mean already takes the margin-call rate from 0.8% to
  4.0%, which makes this the input that moves the answer most.

  | float | x=0% | x=0.25% | x=0.5% | x=1% | x=2% |
  |---|---|---|---|---|---|
  | $8,000 | 0.8% | 1.5% | 2.3% | **4.0%** | **15.5%** |
  | $12,000 | 0.0% | 0.0% | 0.0% | 0.0% | 0.8% |

  **The float that clears deadlock is not the float that survives a margin
  call.** At $8,000 a 1% mean daily move takes the margin-call rate from
  0.8% to 4.0%; one step up it is gone.
- **No cross-broker netting.** Each lineage's hedge is accounted independently;
  nothing offsets. For same-symbol-opposite-direction fleets this understates
  capacity.
- **One firm per fleet.** The panel applies the chosen firm to every account.
  Mixed-firm fleets are the agreed live configuration and are not yet
  modelled.
- ~~**No correlation arm.**~~ **Built 30 Nov** — `Copied to all %`, the
  share of the trader's trades that reach every lineage at once instead of
  the next one in the queue. The shared draw is one uniform tested against
  each lineage's *own* win threshold, not one verdict pasted onto all of
  them: same market move, different distances still to climb. Defaults to 0,
  which is the round robin and is bit-identical to every figure above.

  | float | c=0% | c=25% | c=50% | c=75% | c=100% |
  |---|---|---|---|---|---|
  | $6,000 | 2.5% | 13.8% | 24.3% | 30.3% | 77.3% |
  | $8,000 | **0.8%** | 2.0% | 3.5% | 4.8% | 33.0% |
  | $12,000 | 0.0% | 0.0% | 0.5% | 0.3% | 1.8% |
  | $16,000 | 0.0% | 0.0% | 0.0% | 0.0% | **0.0%** |

  **Decorrelation is worth exactly double the float** — $8,000 against
  $16,000 — and a quarter of the trades being broadcast already triples the
  failure rate at $8,000. The original note, which stands:

  **~~No correlation arm, and this is the biggest one.~~** The build plan is
  explicit that the accounts are "deliberately decorrelated — different firms,
  different masters", and the simulator draws independently, so the default
  matches the design intent. What the plan also asks for and the simulator
  does NOT have is the arm that prices being *wrong* about it: `identical`
  (one master, every account copying it), which is "the configuration in
  which multi-hedge saves nothing and concentrates everything".

  **Measured by patching it in by hand**, one shared win draw per trade with
  every live lineage taking every trade — FN Stellar 1-Step, 3 lineages, 400
  fleets a point:

  | float | independent (shipped) | copier-fed, identical draws |
  |---|---|---|
  | $4,000 | 2.42 grads / 16.8% deadlock | 0.00 grads / **100% deadlock** |
  | $6,000 | **3.00 / 0.0%** | 2.34 / 22.0% |
  | $8,000 | 3.00 / 0.0% | 2.98 / 0.5% |
  | $10,000 | 3.00 / 0.0% | **3.00 / 0.0%** |

  On the pre-correction engine that is **$6,000 becoming $10,000 for the same
  outcome**; with the two cost corrections on top it is $6,000 becoming
  **$12,000** (55.3% deadlock at $6,000, clean at $12,000). So
  **decorrelation is worth roughly half the float**, which is the sharpest
  statement of why the plan calls it load-bearing rather than incidental —
  and it is a number nobody can read off the page today.
- **Blocking is assumed to work.** See below.

---

## The question that decides whether any of this applies

**Can a prop account actually be held back?**

The whole block-and-wait model assumes a blocked account does not trade. In
the simulator that is free. Live it depends on how the trades arrive:

- **copier-fed** — `router.evaluate`, the routing lock and the seat already
  gate it. Blocking works today.
- **hand-traded on the terminal** — nothing here can stop it, and a refusal
  produces an **unhedged** position rather than a skipped one.

If it is the second, every number above is optimistic: the `naked` arm is the
one that applies, and blocked turns become unhedged trades. The simulator
carries that arm so the difference can be measured rather than argued, but the
answer has to come from the live system.

> **The `naked` arm did not work, and was fixed on 30 Nov.** It placed the
> full hedge anyway and simply overdrew the float — measured at a $900 float
> on three lineages it ran the hedge account to **-$1,031 and liquidated 300
> of 300 runs**, which is an accounting impossibility rather than the cost of
> being wrong. A hedge account cannot hold a negative balance. It now places
> **no hedge order**, so the prop move is uncovered and the shortfall turns up
> at the fail line where it belongs: unrecovered sunk per death goes from
> $44.66 (hedged, frozen K) to **$625.30**. Any earlier reading of this arm
> should be discarded.
>
> **And note the two answers are not independent of the correlation gap
> above.** Copier-fed is the case in which blocking *works*; hand-traded is
> the case in which it does not. The configuration that needs the least float
> is the one where you can hold accounts back AND they are decorrelated —
> which means different masters, which means they are not copier-fed, which
> means blocking is exactly what you cannot do. **That tension is the real
> decision in front of the build**, and neither the plan nor the simulator
> states it yet.

---

## Verification

The engine the fleet uses is the same engine the single-account mode uses, and
the extraction that made that possible was proven not to change anything:

- **2,000 runs, 107,970 events, 24 fields per event** — single-account output
  byte-identical before and after.
- **1,200 fleets** — `float = float_in − fees + hedge P&L + payouts landed`
  holds to $0.000000.
- **900 lineages** — sunk conservation holds to $0.000000; no lineage is ever
  credited more than it was owed.

The extraction did not pass first time. A mechanical rename rewrote the inside
of string literals, including two event *kinds* and the ending string, and the
2,000-run diff is what caught them — a literal-by-literal scan had already
missed two.
