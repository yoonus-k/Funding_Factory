# Expanding the simulator to a fleet on one hedge

> ⚠️ **Superseded 4 Dec 2026.** Every figure below came from a simulator with 23 wrong numbers in it (`docs/audits/hedge_simulator_audit_2026-12-04.md`). The current ones are in `docs/plans/research/hedge_results.md`, written by the engine.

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

## 0 · CORRECTED 30 Nov — what the sweep found

A full logic sweep of the built page against the LIVE code, on the standing
instruction to treat it as real money. Six defects, four fixed, two left as
named gaps. Numbers and reproductions are in
[multi_hedge_findings.md](multi_hedge_findings.md); what belongs here is what
it means for the plan.

**Fixed in the page:**

1. **K was re-struck after every close** — the one thing `hedger.py` forbids
   and this plan's own **I5** rules out. It is now a setting, defaulting to
   the live rule. Every figure this document's findings ever quoted had been
   measured on a policy the live box will not run.
2. **The bleed paid no friction**, where `hedger.payout_plan` charges
   `K × (1 + friction)`. See **I10** in the build plan.
3. **A rebuy forgave the unrecovered sunk.** See **I9**.
4. **The lineage result ignored the hedge entirely.** `net cash` on the
   per-lineage Monte Carlo was `-fee + payouts` — it credited the payout a
   second time and never debited a cent of bleed, so it read **$3,192 per FN
   Stellar lineage where the honest figure is $666**, and came back identical
   under every policy, friction and float. The one number that says whether
   the business works was the one number that could not move. It is now
   printed as its three terms, which is why it cannot hide again: a net with
   no gross and no cost beside it is unauditable by construction.
5. **The `naked` arm placed the full hedge anyway** and overdrew the float
   into negative balance. It is the arm that prices §4's open question, so it
   was answering the most important question in this plan with an accounting
   impossibility.
6. **The float's low-water mark was a day-end sample** of an intra-day series.

**Both remaining gaps were then built, the same day:**

- **§7's correlation arm** is `Copied to all %`. Decorrelation is worth
  **exactly double the float** — $8,000 against $16,000 for 3 lineages —
  which makes it the single highest-leverage assumption in the design.
- **§6's excursion model** is `Daily excursion %`. It defaults to 0, so
  every P(liq) measured before it is still a floor, and the float that
  clears deadlock turns out **not** to be the float that survives a margin
  call: at $8,000 a 1% mean daily move against the book takes the
  margin-call rate from 0.8% to 4.0%.

Neither changes a number measured before it, by construction — both are off
at their defaults and the independent, no-excursion arm was verified
bit-identical across the full fleet sweep after the refactor.

**And one thing neither document says, which the sweep made obvious.** §4 and
§7 are not independent assumptions — they pull in opposite directions:

| | blocking works? | decorrelated? |
|---|---|---|
| copier-fed, one master | **yes** — `router.evaluate` gates it | **no** — every account takes the same trade |
| hand-traded, several masters | **no** — a refusal becomes a naked trade | **yes** — the design's own premise |

The configuration this plan assumes — blocked accounts wait, AND the accounts
are decorrelated because they follow different masters — **is not on that
table.** Getting both needs a third thing: a gate on the prop side that works
without the copier owning the signal. That is a build decision and it is not
in any plan yet.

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

**Two rules on what goes in each of those, both of which were wrong once and
both of which are Invariant I3 in disguise:**

- **A FEE NEVER DEBITS `balance`.** It is a bankroll expense, always — the
  live rule, and the only way "float" means the same thing here as it does in
  single-account mode. The fleet used to take it from the shared float, which
  on three lineages put **$1,800 of a $6,000 "float" into a pot that was never
  hedge cover**. The money is still counted (`feesPaid`), and the hedge still
  pays the fee back when the challenge blows — which is the entire reason
  `sunk_i` starts at one fee. A REBUY fee does debit the float, because the
  death has just credited it, so one failed attempt is float-neutral.
- **`sunk_i` DROPS WHEN A PAYOUT IS REQUESTED, NOT WHEN IT LANDS.** The
  instant the firm owes the money it is no longer at risk; it arrives whatever
  the prop account does next. Holding it in `sunk_i` until the cash cleared
  struck K against money already won — measured at **six times the cover
  needed** on a lineage taking a second withdrawal before the first had
  cleared. What is genuinely late is the CASH, and that stays late: the float
  sees nothing until the payout clears, which is the liquidity problem this
  whole study exists to measure.

The test that holds both honest: **a one-lineage fleet and the single-account
model must want the same float.** They agree to the dollar at the median, p90
and p99 over 3,000 runs each.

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

## 4 · The queue — ONE queue for the fleet, round robin, block and wait

> **Corrected 29 Nov.** This was first built as `tradesPerDay` **per
> account** — three lineages taking six trades a day between them. It is a
> property of the TRADER: one person, one session, a fixed number of trades,
> shared out. The pointer is continuous and does not reset at a day boundary,
> so with 3 lineages and 2 trades a day it runs `d1: A1 A2 · d2: A3 A1 ·
> d3: A2 A3`, and one lineage sits out each day **by rotation, not by
> shortage** — which is why the swimlane now has a separate `waiting` colour.


**Decided (29 Nov).** The accounts take turns. Account 1 trades, then 2, then
3, then 1 again. Before a turn, the account's hedge requirement is checked
against the float:

```
account 1's turn -> enough room?  yes -> it trades
account 2's turn -> enough room?  NO  -> blocked, "not enough float", skipped
account 3's turn -> enough room?  NO  -> blocked, skipped
all three blocked -> advance the clock until a payout lands, or any open
                     hedge takes a loss, and the room comes back
```

So a blocked account **does not trade**. It waits its turn again next round.
That is the mechanism the whole idea rests on, and it is what the swimlane
chart in §8 exists to show.

### The one thing to be careful about

A blocked account not trading is only true if **something can stop it
trading.** In the simulator that is free — the account simply does not take
its turn. Live it is not: the trader places what they place, and whether this
system can hold an account back depends on how its trades arrive.

- If the prop account is **fed by the copier**, the control plane already
  gates it — `router.evaluate`, the routing lock, the seat. Blocking is a
  capability that **exists**.
- If it is **traded by hand on the terminal**, nothing here can stop it, and a
  refusal produces an **unhedged** trade instead of a skipped one.

**This has to be settled before Phase 2 of the build plan**, because the two
cases have opposite consequences and the model is only honest about whichever
one is true. It does not block the simulator: `block` is the default and the
policy under study, and `naked` stays as a second arm precisely so the cost of
being wrong about this can be measured rather than argued about.

| policy | when the float is short | models |
|---|---|---|
| **block** (default) | the account waits its turn | the agreed design |
| naked | it trades unhedged | what happens if blocking is not enforceable |
| halt fleet | everything stops | the existing kill switch |

A naked trade is counted separately throughout — count, dollars exposed, and
whether a lineage died while naked, which is the case where the sunk is gone.

## 5 · The allocator

```
reservation_i = K_i × (target_i − current_i) × safety
committed     = Σ reservation_i over live lineages
headroom      = usable_equity − committed
```

Four details, each from the build plan:

1. **Reserve the path, not the endpoint.** Margin binds on floating P&L, so the
   reservation covers the maximum excursion, not the target.
   **`safety` must not also be the friction allowance** — see I10. As written
   it is documented twice, here as the excursion cover and in §9 as coming
   "from the friction tail", and one multiplier cannot be tuned for both: a
   factor sized for the excursion silently absorbs the friction, and the day
   someone widens one the other moves with it. Charge the friction in the
   bleed term, where `hedger.payout_plan` already charges it, and leave
   `safety` to mean excursion alone.
2. **Recompute every day.** An account 1% from a 3% target needs `K × 1`, not
   `K × 3`. Pinning at stage entry over-reserves by up to 3× and manufactures
   starvation that would not happen.
3. **Serving order is a setting**, because it is a real decision with a known
   right answer worth demonstrating: `arrival` (FIFO), `round-robin` (the agreed
   default: 1, 2, 3, 1, ...), `closest-to-target` (shortest remaining —
   releases soonest and triggers the payout that refills the pool), or
   `largest-sunk-first`.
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
| shared float | $6,000 | three FN 1-Step lineages, measured: all three graduate, no liquidations |
| correlation | independent | different masters |
| refusal policy | **block** | the agreed design: wait your turn |
| serving order | round-robin | the agreed default; others for comparison |
| payout lag (days) | 5 | the binding constraint |
| trades per day | 2 | currently implicit |
| daily excursion | measured range | drives liquidation |
| margin share | from `capacity_lots` | matches live |
| safety multiplier | from the friction tail | not the 4.24% mean |
| K from shared balance | **off** | the wrong version, for demonstration |
