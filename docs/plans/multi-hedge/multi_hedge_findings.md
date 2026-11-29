# What the fleet simulator measured

Built per [multi_hedge_simulator.md](multi_hedge_simulator.md). Every figure
below is reproducible in the simulator's **Fleet** panel — the settings that
produced each one are named, and the page recomputes them on any change.

Product throughout: **FN Stellar 1-Step, $100k, fee $600, MLL 6%, split 80%**,
3 accounts, round-robin, block-and-wait, 5-day payout lag, and **2 trades a
day across the whole fleet** — the trader has one screen, not three.
**"Float" below always means hedge cover alone**; evaluation fees are a
bankroll line and never debit it.

---

## CORRECTED 30 Nov — the float was carrying money that was never hedge cover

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

- **No intra-trade excursion.** A trade resolves win-or-lose with no path, so
  the only route to liquidation here is the float being *spent* down to the
  floor — not an adverse move against open hedges. Real margin binds on
  floating P&L, which this cannot see, so **every P(liquidation) above is a
  floor, not an estimate**. The real figure is higher.
- **No cross-broker netting.** Each lineage's hedge is accounted independently;
  nothing offsets. For same-symbol-opposite-direction fleets this understates
  capacity.
- **One firm per fleet.** The panel applies the chosen firm to every account.
  Mixed-firm fleets are the agreed live configuration and are not yet
  modelled.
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
