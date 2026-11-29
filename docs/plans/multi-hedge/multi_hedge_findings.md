# What the fleet simulator measured

Built per [multi_hedge_simulator.md](multi_hedge_simulator.md). Every figure
below is reproducible in the simulator's **Fleet** panel — the settings that
produced each one are named, and the page recomputes them on any change.

Product throughout: **FN Stellar 1-Step, $100k, fee $600, MLL 6%, split 80%**,
3 accounts, round-robin, block-and-wait, 5-day payout lag, 2 trades per
account per day.

---

## The headline, and it is not the one the idea was pitched on

**Sized so it can never liquidate, sharing a float buys nothing at all.**

| 3 accounts, shared float | graduations | P(liquidation) | grads per $1k |
|---|---|---|---|
| $6,000 | 2.88 | **1.47%** | **0.480** |
| $7,000 | 2.98 | 0.73% | 0.425 |
| $9,000 | 2.99 | 0.27% | 0.332 |
| $11,000 | 3.00 | 0.07% | 0.272 |
| **$12,000** | **3.00** | **0.00%** | **0.250** |
| $14,000 | 2.99 | 0.00% | 0.214 |
| **3 × separate $4,000** | **3.00** | **0.00%** | **0.250** |

1,500 fleets per row.

Read the last two rows together. At the float where the shared fleet stops
liquidating — **$12,000** — it delivers **0.250 graduations per $1,000**, which
is *exactly* what the same $12,000 delivers as three separate $4,000 floats,
and the separate arrangement cannot liquidate at all.

**The entire capital gain lives in the region where you accept liquidation
risk.** At $6,000 sharing is 1.92× more efficient — and carries a 1.47% chance
per fleet of losing every lineage's sunk at the same instant.

That matters because the build plan already fixed the policy: **"survive the
worst case, always."** Under that policy, on these numbers, multi-hedge is
strictly more complexity for identical throughput. The honest conclusion is
not "don't do it" — it is **the decision is a risk appetite decision and
nothing else**, and it should be made with this table in front of you rather
than on the intuition that a shared float must be more efficient.

### Where sharing genuinely wins

Splitting a *small* total is the case where sharing is not merely better but
necessary. $6,000 across three separate floats is $2,000 each — and $2,000
cannot carry one FN 1-Step lineage to its target at all:

```
N=1, float $2,000   0 graduations   1,794 blocked turns   never finishes
N=1, float $4,000   1.00 graduation      7 blocked turns   24 days
```

So below roughly $4,000 per account, separate floats simply do not run, and
one shared float is the only arrangement that works. The crossover is the
number to know: **sharing wins while capital is scarce and stops winning once
it is not.**

---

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
