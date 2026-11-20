# Dynamic hedging — recovering what execution takes out

**Status:** plan, not implemented. Written 2026-10-07 from the first live
rehearsal (prop `10013043347` → hedge `474724154`, demo both sides).

The hedge is sized so that a full max-loss returns the sunk cost. It does not,
because execution takes a cut of every leg. This is the plan to make the hedge
land on its number anyway.

---

## 1. What the rehearsal measured

Six prop trades, four hedged. The three where the prop actually hit its stop are
the ones that matter — those are the trades the hedge exists for.

`due` = `K × |prop P&L as % of starting balance|`, the perfect-mirror obligation.

| prop ticket | prop P&L | due | got | short | entry basis | exit basis | leak |
|---|---|---|---|---|---|---|---|
| 152736907142 | −3,207.96 | 192.48 | 177.97 | 14.51 | 0.311 | 0.392 | 7.5% |
| 152736988534 | −3,391.83 | 203.51 | 149.80 | 53.71 | 0.853 | 0.376 | **26.4%** |
| 152737058537 | −2,955.68 | 177.34 | 178.75 | −1.41 | 0.218 | 0.000 | **−0.8%** |
| | | **573.33** | **506.52** | **66.81** | | | **11.7%** |

Across all four hedged trades including the one the guard killed: 581.29 due,
507.27 received, **12.7% leak**.

Decomposed by where the money went:

```
entry basis   $63.21   71%     spread + latency crossing into the hedge
exit  basis   $26.03   29%     market-closing the hedge instead of letting its bracket fill
```

### 1.1 Two findings that come before any sizing change

**The exit basis is self-inflicted.** `152737058537` leaked *nothing* — its hedge
exited on its own TP (`based on order #0`). The other two were market-closed by
the pairing invariant the instant the prop closed, and paid ~0.38 each for it.
When a prop trade hits its stop, the hedge's mirrored TP is **already sitting at
that price and already working**. Racing it with a market order buys a worse
fill for no reason. Removing that alone recovers 29% of the leak with no larger
positions and no feedback loop.

**One fill took 1,557 ms.** `152736988534`'s entry basis was 0.853 against 0.311
and 0.218 for its neighbours, and that single slow fill cost more than the other
two trades combined. λ̂ = 0.117 is one outlier away from 0.08. Three trades is not
a sample.

---

## 2. Why "add last trade's shortfall to the next hedge" is right, and incomplete

The idea is correct: the system currently has no memory that a hedge
under-delivered, so the shortfall is simply lost. Two things it cannot do alone.

**It treats a rate as a level.** Entry and exit basis both scale with lot size.
Add $50 to the next hedge and that larger hedge leaks ~12% more as well, so it
returns ~$44 and carries $6 forward for ever. A proportional loss needs a
multiplicative cure.

**Feeding realised P&L into sizing is the shape of the −$76,717 bug.** See
`prop-hedge-bug-history` #1. Any loop from outcomes back into size needs a hard
fence, and K must stay out of it.

### 2.1 Two terms, two jobs

| term | fixes | form | behaviour |
|---|---|---|---|
| **rate** | stops *new* deficit forming | gross up size by `1/(1−λ̂)` | converges in one step, self-limiting |
| **level** | recovers deficit *already* banked | amortise `D` over trades the stage can still take | finite, decays to zero |

```
n_left    = ceil(remaining_MLL% / risk%)
per_trade = (K × risk%  +  D / n_left) / (1 − λ̂)
            └── frozen ──┘  └─ level ─┘  └── rate ──┘
```

---

## 3. Half of this already exists

`hedger.Friction.per_unit_k()` computes

```
K = ratio × sunk / (MLL% − T·λ·risk%)
```

With the rehearsal's own numbers:

```
allowance = 3 × 0.117 × 3.3333 = 1.17
K         = 600 / (10 − 1.17)  = 67.95     →  1.133 × the uncorrected 60
gross-up  = 1 / (1 − 0.117)                =  1.132 ×
```

**The same correction, agreeing to three decimals.** The rate half is built and
mathematically right. It has never had data: `per_unit_k` returns `0.0` while
`lam_samples == 0`, and until 2026-10-07 the basis it would have learned was out
by 10× (`prop-hedge-bug-history` #13).

> ⚠️ **They must not both run.** Cost-aware K and a per-trade gross-up are the
> same correction; together they compound to ~1.28×. Pick one. This plan picks
> the per-trade form, because it adapts *within* a stage — and the stage is
> exactly where the deficit accumulates. `cost_aware_sizing` becomes mutually
> exclusive with `deficit_carry` in policy, enforced server-side.

**The level term is genuinely new work.**

---

## 4. Defining the deficit so it cannot spiral

```python
expected = -K * prop_pnl_pct          # SIGNED
D += expected - actual
```

The sign is the whole safety argument. When the prop trade **wins**, `expected`
is negative — the hedge is supposed to lose its premium. That loss is the
business model, not a deficit. Only execution error accumulates.

Get this wrong and D grows on every winning trade, the hedge grows with it, and
the position spirals while the account is doing fine. This is the single most
important line in the design.

### 4.1 Fences

All of these are non-negotiable and each gets a check:

| fence | value | why |
|---|---|---|
| K frozen per stage | — | the carry is a *separate* term, never folded into K |
| λ̂ clamped | ≤ 0.35 → gross-up ≤ 1.54× | bounds the multiplicative term |
| λ̂ requires samples | ≥ 20, else 0 | three trades is not a sample |
| D capped | ≤ 0.5 × sunk | a deficit bigger than half the fee is a broken assumption, not something to trade out of |
| per-trade cap | `K × remaining_MLL%` | **cannot recover more than the prop has left to lose** |
| `max_hedge_lots` | refuses, never clamps | existing rule. **Aggregate since 30 Oct 2026** — it is a ceiling on the whole book, not per trade (audit F8), so a dynamic top-up competes for the same room as everything already open |
| `capacity_lots` | warns by default | a SECOND ceiling, derived from the hedge float's equity rather than typed (audit F1). A deficit top-up is exactly the path that walks into it, because D grows while the float is being drained |
| D resets | at stage boundaries | it is a stage-level account |

The per-trade cap matters for the case the rehearsal actually reached. At 9.07%
drawdown there was ~1% of room left. Loading the full deficit onto that hedge
builds a large position that pays only if the prop loses the final 1%, and costs
real premium if it recovers.

---

## 5. The price

Grossing up 1.13× raises the **pass** cost by the same 13%: `K × target%` goes
from ~$480 to ~$543 per evaluation stage. That is the trade — an exact fail-gain
bought with a higher premium. It is the same trade cost-aware K was always
making; this makes it visible and measured rather than estimated once per stage.

---

## 6. Work, in order

### Step 1 — exit grace window *(do this first, regardless of the rest)*

Recovers 29% of the leak. No sizing change, no feedback risk, smallest diff.

When the prop leg closes, decide *how* it closed:

* **closed at a bracket** (exit price within tolerance of prop SL or TP) → the
  hedge's mirrored bracket is at that price and already working. Wait up to
  `exit_grace_seconds` (default 3) for it to fill. Only force a market close if
  the grace expires.
* **closed away from its brackets** (manual, or a partial) → no bracket will
  fire; market-close immediately, as today.

The pairing invariant is preserved: the hedge still always closes. The grace
window changes *how*, not *whether* — and the dead-man remains the backstop.

Files: `roles/hedge.py` (`_close_hedge` gains a bracket-aware path),
`config.py` + policy (`exit_grace_seconds`), `checks/` + tests.

### Step 2 — instrument fill latency

`fill_latency_ms` is already recorded per pair but nothing reads it. Surface
p50/p95 on the Factory tab next to basis. If slow fills cluster, mirroring as a
**pending at the prop's price** costs zero entry basis and beats any sizing fix —
that is 71% of the leak addressed by a mechanism change rather than by carrying
more risk.

### Step 3 — turn the rate half on, with real λ

Needs ≥20 settled hedges. Until then `per_unit_k` correctly returns 0.

### Step 4 — build the level term

`stage_deficit` on `hedge_ledger`; `observe_trade` accumulates it with the signed
definition above; the mandate carries `deficit`, `lambda_net` and `n_left`;
`sizing.py` applies both terms inside the existing refuse-don't-clamp rule.

---

## 7. Files

| file | change |
|---|---|
| `tradesync/live/hedger.py` | `stage_deficit` column; signed accumulation in `observe_trade`; mandate fields |
| `tradesync/live/factory.py` | policy exclusivity (cost-aware K **xor** deficit carry) |
| `tradesync/live/schema.py` | v21 — one column |
| `prop_hedge/sizing.py` | gross-up + carry, both fenced |
| `prop_hedge/roles/hedge.py` | exit grace window |
| `prop_hedge/mandate.py` | carry the new fields |
| `web/dashboard.html` | D, λ̂, live gross-up, fill-latency percentiles — **unauditable if invisible** |
| `checks/factorycheck.py` | invariants below |
| `mql5/tester/Include/*.mqh` | mirror in the simulator so the backtest can price the change |

### 7.1 Invariants to assert

1. a **winning** prop trade adds nothing to D
2. the carry never changes `k_per_percent`
3. D → 0 over a stage where execution is perfect
4. every fence holds at its boundary (λ̂ = 0.4 clamps; D = 0.9 × sunk clamps)
5. per-trade hedge never exceeds `K × remaining_MLL%`
6. with `cost_aware_sizing` and `deficit_carry` both on, policy is **refused**

---

## 8. Open decisions

1. **Catch-up speed** — all of D on the next hedge, or amortised over `n_left`.
   *Recommendation: amortised.* Spiky sizing interacts badly with the final-trade
   cap and with `max_hedge_lots`.
2. **The last 1%** — when remaining room is less than one trade's risk, cap the
   hedge at what is recoverable (*recommended*), or let it size up and accept the
   premium if the prop recovers.

---

## 9. What this does not fix

λ̂ is measured from the hedge broker's fills against one prop broker's prices. It
is **not** a property of the strategy and does not transfer: a different prop
firm, a different symbol suffix, or a different time of day is a different λ. The
estimator is fleet-wide by design (`factory_friction`) because the tariff belongs
to the broker — but if the prop side changes, the measurement starts again.
