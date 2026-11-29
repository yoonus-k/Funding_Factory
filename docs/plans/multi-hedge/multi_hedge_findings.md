# What the fleet simulator measured

Built per [multi_hedge_simulator.md](multi_hedge_simulator.md). Every figure
below is reproducible in the simulator's **Fleet** panel — the settings that
produced each one are named, and the page recomputes them on any change.

Product throughout: **FN Stellar 1-Step, $100k, fee $600, MLL 6%, split 80%**,
3 accounts, round-robin, block-and-wait, 5-day payout lag, 2 trades per
account per day.

---

## CORRECTED 29 Nov — the first version of this had two broken inputs

The numbers below replace an earlier set that said *"sized so it can never
liquidate, sharing a float buys nothing."* **That conclusion was wrong**, and
it was wrong because of two modelling faults, not because the arithmetic
changed:

1. **`tradesPerDay` was per ACCOUNT, not per fleet.** Three lineages took six
   trades a day between them instead of two. Everything downstream moved three
   times too fast: accounts reached funded sooner, the float drained sooner,
   and a deadlock on "day 7" was really day 15.
2. **The separate-float arm was given three times the trader.** It ran N
   independent one-account fleets, each with the full `tradesPerDay` to
   itself. So the thing being compared against the fleet was trading 6 a day
   while the fleet traded 2 — the comparison measured trader time, not
   capital, and it flattered the separate arm.

Both are fixed. The fleet now shares **one queue** — `1, 2, 3, 1, 2, 3`,
continuous across days — and the separate arm is the *same fleet, same queue,
same days*, differing only in whether a lineage may draw on another's money.

## The headline

**Sharing wins decisively while capital is scarce, and converges to parity
once each lineage could afford a float of its own.**

| float | shared: grads · P(liq) · per $1k | separate: grads · P(liq) · per $1k |
|---|---|---|
| $6,000 | **2.66** · 3.7% · 0.444 | **0.00** · 0.0% · 0.000 |
| $7,000 | **2.98** · 0.3% · 0.425 | **0.00** · 0.0% · 0.000 |
| $8,000 | **3.00** · 0.0% · 0.375 | 1.67 · 0.0% · 0.209 |
| $9,000 | 3.00 · 0.0% · 0.333 | 2.84 · 0.0% · 0.316 |
| $12,000 | 3.00 · 0.0% · 0.250 | 3.00 · 0.0% · 0.250 |

700 fleets per cell.

Read the first two rows. Split three ways, $6,000 is $2,000 a lineage and
$7,000 is $2,333 — **neither can carry one FN 1-Step account to its target at
all.** Every slice deadlocks and nothing graduates. The same money in one pool
graduates 2.66 and 2.98.

**$8,000 is the figure to know.** Shared, it graduates all three with **zero**
liquidations. Separate, the same $8,000 manages 1.67. That is a **1.8×**
capital advantage at no extra risk, which is the opposite of what the first
version of this document said.

The two arms converge at **$12,000** — $4,000 a lineage, the point at which
each could stand on its own. Above that, sharing earns nothing and the extra
complexity is unpaid for.

> **So the decision rule is a threshold, not a preference.** Below roughly
> $4,000 per lineage, one pool is not better — it is the only arrangement that
> works. At or above it, run them separately and keep the blast radius small.

## Your worked example, measured

The $4,000-for-three case from the meeting **starves**:

| N | float | graduations | blocked turns | days |
|---|---|---|---|---|
| 3 | $4,000 | 0.82 | **5,357** | 900 (ran out of calendar) |
| 3 | $6,000 | 2.86 | 22 | 45 |
| 3 | $9,000 | 2.99 | 1 | 41 |

$4,000 is enough to *start* three lineages and not enough to carry them: the
first reaches funded, takes its reservation, and the other two block — then
the payout that would free them is five days away, and in the meantime nothing
else is generating the losses that refill the float. The queue never clears.
**$6,000 is the working figure for three**, and it is 50% more than the
example assumed.

---

## Invariant I3, demonstrated rather than asserted

The simulator ships the **wrong** version behind a checkbox — K sized from the
shared balance instead of per lineage — so the failure can be shown:

| | graduations | blocked turns / fleet |
|---|---|---|
| K per lineage (correct) | **2.87** | 176 |
| K from the shared balance | **0.59** | 4,344 |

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
