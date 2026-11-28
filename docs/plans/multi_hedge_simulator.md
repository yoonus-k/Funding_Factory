# Expanding the simulator to a fleet on one hedge

Before any of [multi_hedge_build.md](multi_hedge_build.md) is written, the idea
has to be shown working — and shown failing — somewhere that costs nothing.
This is how the simulator gets there.

**What it has to answer**, in this order:

1. Does the shared float survive, and how often does it not?
2. How many accounts can one float carry?
3. What is the throughput gain against the same money in separate floats?
4. How long do accounts sit blocked, and what does being blocked actually mean?

Question 4 is the one most likely to be answered wrongly, and it is dealt with
in §4.

---

## 1 · One engine, two modes — not two simulators

The existing page keeps its single-account mode **unchanged**: it is the
validated reference, its invariants have been measured, and the trailing-vs-
static argument lives there. The fleet is a second mode on the same page,
driven by the **same physics**.

Two copies of the physics would drift, and the one that drifts is always the
one nobody re-checks. So the work starts with an extraction, not a feature:

| now | after |
|---|---|
| `simulate(o)` — one closed loop, all state in closure | `newAccount(o, seed)` → a state object |
| the `while` loop body | `stepTrade(acct, shared)` → one trade, one event |
| — | `simulateFleet(cfg)` — owns the clock and the shared float |
| — | `simulate(o)` kept as a thin wrapper: one account, its own float |

**`simulate(o)` must keep returning byte-identical results after the
extraction.** That is the first check and it is not optional: run the current
build and the refactored one over the same 2,000 seeds and diff every field of
every event. If they differ anywhere, the extraction is wrong and nothing
built on top of it means anything.

---

## 2 · The one modelling rule that decides whether this is honest

```js
// today, single account
const Kof = (bal, room) => (cap - bal) / (room * o.c);
```

K is sized from **the hedge balance**. With one account that is exactly right —
`cap − balance` *is* the sunk cost. With a shared float it is not: it is every
lineage's sunk added together, and sizing from it makes each account's cover
depend on the other accounts' outcomes.

So the fleet engine splits what is currently one number:

```
sunk_i      per lineage   fee + its own hedge losses - its own payouts
K_i         per lineage   sunk_i / (MLL_i × c)          <- cover
balance     shared        float + Σ all hedge P&L       <- whether, and margin
```

**`K_i` never reads the shared balance.** This is invariant I3 from the build
plan, and the simulator is where it gets proven rather than asserted.

> **Build the wrong version too, behind a toggle.** A "size K from the shared
> balance" switch, off by default, so the failure is visible rather than
> theoretical: on a float carrying three lineages it over-covers, and a max
> loss then pays out more than was sunk — which makes failing the challenge
> profitable. Being able to show that on a chart is worth more than a
> paragraph saying it must not happen.

---

## 3 · The clock

Single-account mode counts trades, because with one account nothing else is
happening. A fleet needs a shared clock, and it has to be **days**:

- the daily cap is per day
- the consistency rule is measured over days
- **the payout lag is in days, and it is the binding constraint** — the whole
  liquidity problem is that the hedge pays out the instant the prop wins while
  the payout that repays it arrives a week later

So: a global day loop. Within a day, each live account takes its trades up to
its own daily cap, consulting the shared float before each hedge. Accounts are
served in an order the policy chooses (§5).

Trade count per account per day becomes a setting. It is currently implicit.

---

## 4 · What "blocked" means, and why this is the question to get right

The obvious model is: no headroom → the account does not trade. **That model is
wrong, and it would make the whole idea look far better than it is.**

The trader places what they place. The prop terminal is not gated by this
system — there is no mechanism today that stands a prop account down, and
building one means this system acting on the prop side, which it has never
done. So a refusal does not prevent the trade. It produces an **unhedged**
trade.

The simulator therefore models the refusal policy explicitly, and it is a
first-class setting with three values:

| policy | what happens when headroom runs out | needs |
|---|---|---|
| **naked** | the prop account trades anyway, with no hedge | nothing — this is today |
| **stand down** | the prop account stops trading until headroom returns | a capability that does **not exist yet** |
| **halt fleet** | every account stops | the kill switch, which does exist |

**`naked` is the default**, because it is what the live system would actually
do. Running the study on `stand down` without building that capability first
would be measuring a system nobody has.

A naked trade is tracked separately all the way through: naked-trade count,
naked exposure in dollars, and whether any lineage died while naked — which is
the case where the sunk cost is simply gone.

---

## 5 · The allocator

```
reservation_i = K_i × (target_i − current_i) × safety
committed     = Σ reservation_i over live lineages
headroom      = usable_equity − committed
```

Four details, each from the build plan:

1. **Reserve the path, not the endpoint.** Margin binds on floating P&L, so the
   reservation covers the maximum excursion, not the target.
2. **Recompute every day.** An account 1% from a 3% target needs `K × 1`, not
   `K × 3`. Pinning at stage entry over-reserves by up to 3× and manufactures
   starvation that would not happen.
3. **Serving order is a setting**, because it is a real decision with a known
   right answer worth demonstrating: `arrival` (FIFO), `closest-to-target`
   (shortest remaining — releases soonest and triggers the payout that refills
   the pool), or `largest-sunk-first`.
4. **`usable_equity` is equity less margin held**, not equity.

---

## 6 · Margin and liquidation

Crude and stable, deliberately — the same shape as `hedger.capacity_lots`,
which is the figure the live system actually uses:

```
dollars_to_zero = usable_equity / (Σ open lots × value_per_dollar)
```

If the instrument moves further than that against the book, **everything
liquidates at once**: every hedge closes, every prop position is naked at the
same instant, and the sunk cost of every lineage is gone. That is F2, it is the
only irreversible event in the model, and it is what the whole study is for.

The driver needs a price path for this, which single-account mode does not have
— today a "trade" is an abstract ±R with no intra-trade excursion. **The fleet
mode needs an excursion model**: per day, a drawn adverse move of the
instrument, applied to the whole open book at once. Without it the model cannot
produce a liquidation at all and would report that the float is always safe.

This is the largest genuinely new piece of physics, and the honest version is
the simple one: a daily excursion drawn from a distribution whose width is a
setting, with the measured session range as the default.

---

## 7 · Correlation

Different firms and different masters is the agreed configuration, so the
default is **independent draws per account**. But the comparison is the point,
so it is a setting: `independent`, `identical` (one master, all copies), and a
coefficient between them.

The reason it has to be adjustable: **the shared float's whole benefit comes
from accounts not failing and winning together.** Identical is the configuration
in which multi-hedge saves nothing and concentrates everything, and being able
to switch to it and watch the float die is the fastest way to understand why
decorrelation is load-bearing rather than incidental.

---

## 8 · What it draws

Three charts that single-account mode does not have:

- **The shared float over time**, with the margin line, the float+fees line and
  a marker at every liquidation. This is the headline.
- **A swimlane per account** — one row each, coloured by state over the clock:
  eval / funded / **blocked** / **naked** / dead / graduated. This is the chart
  that shows the mechanism, and it is where the sequencing the whole idea rests
  on becomes visible or does not.
- **Committed vs headroom**, stacked, over the clock — so the moments the
  queue forms are readable against the reason they formed.

Plus the Monte Carlo, reporting over N fleets: **P(liquidation)**, graduations
per year, naked-trade count, blocked days, the float at which liquidations
reach zero, and throughput per dollar of float against the same money run as
separate single-account floats — which is the number that says whether any of
this is worth doing.

---

## 9 · Order of work

1. **Extract the engine**, prove `simulate()` is byte-identical over 2,000
   seeds. Nothing else starts until this passes.
2. **Fleet driver with N = 1.** It must reproduce single-account mode exactly.
   A fleet of one that disagrees with the reference is a bug in the driver, and
   it is far cheaper to find there.
3. **Per-lineage K and the shared balance** (§2), with the wrong-version toggle.
4. **The excursion model and liquidation** (§6) — before the allocator, because
   an allocator that cannot be shown preventing a liquidation cannot be tuned.
5. **The allocator and the refusal policy** (§4, §5).
6. **The charts** (§8).
7. **Monte Carlo and the comparison against separate floats.**

Steps 1 and 2 are the ones worth being strict about. Everything after them is
only as trustworthy as the claim that the fleet engine and the validated
single-account engine are the same physics.

---

## Settings the fleet mode adds

| setting | default | why it exists |
|---|---|---|
| accounts | 3 | the configuration under discussion |
| per-account firm | FN 1-Step ×3 | each row picks its own preset |
| shared float | $4,000 | the worked example |
| correlation | independent | different masters |
| refusal policy | **naked** | what the live system would actually do |
| serving order | closest-to-target | the policy worth demonstrating |
| payout lag (days) | 5 | the binding constraint |
| trades per day | 2 | currently implicit |
| daily excursion | measured range | drives liquidation |
| margin share | from `capacity_lots` | matches live |
| safety multiplier | from the friction tail | not the 4.24% mean |
| K from shared balance | **off** | the wrong version, for demonstration |
