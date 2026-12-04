# Prop product comparison, through the Funding Factory

> ⚠️ **Superseded 4 Dec 2026.** Every figure below came from a simulator with 23 wrong numbers in it (`docs/audits/hedge_simulator_audit_2026-12-04.md`). The current ones are in `docs/plans/research/hedge_results.md`, written by the engine.

> ⚠️ **Written before the 30 Nov sweep, and its hedge figures are
> superseded.** Everything here was computed with K re-struck after every
> close and no friction charged on the bleed — the first is the policy
> `hedger.py` forbids and the build plan rules out as **I5**, the second is
> a term `hedger.payout_plan` already charges. Both were corrected in
> [`hedge_simulator.html`](hedge_simulator.html) that day and the float
> figures roughly doubled: FTMO 1-Step went from $2,300 to **$7,450**, FN
> Stellar 1-Step from $2,600 to **$7,600**. The *structure* of the argument
> below still holds and is still worth reading — the mechanics, the
> scenarios and the ordering of the products are unchanged. The dollar
> amounts are not. See
> [`../multi-hedge/multi_hedge_findings.md`](../multi-hedge/multi_hedge_findings.md).

**FN Stellar 1-Step · FN Stellar 2-Step · FTMO 1-Step — all at $100,000.**
Scored on **graduation**: the moment the sunk cost is fully recovered, the
hedge comes off, the float is released, and the funded account leaves the
factory with **no capital at risk**. Reaching "funded" is a milestone on the
way, not the goal.

> **The live model is [`stellar_1step_vs_2step.xlsx`](stellar_1step_vs_2step.xlsx)**,
> beside this file — ten tabs, 995 formulas, every figure below driven off an
> editable Inputs tab. Set the account size and fee there to compare $200K
> plans. The hedge mechanics under a trailing drawdown are traced row by row
> in [`trailing_hedge_review.md`](trailing_hedge_review.md).

> **Assumptions, stated once.** No fee refund and no
> performance-reward-from-challenge on any product. The only waiting modelled
> is **minimum trading days** (or the consistency rule that stands in for
> them), **one day between attempts**, the **eval → funded transition**, and
> the **payout cycle**. The trader is **driftless** — zero edge, the only
> honest assumption without a sample, and the exact point at which the hedge
> is EV-neutral.
>
> **FTMO fee is an assumption.** The published card prices the **$200K** plan
> at €799. The $100K price is not on that card, so this uses **€479 ≈ $527**
> (FTMO's usual 0.60 ratio, EUR/USD 1.10). Everything scales linearly in the
> fee.

---

## 0. The headline

| | **FN 1-Step** | **FN 2-Step** | **FTMO 1-Step** |
|---|---:|---:|---:|
| drawdown | static | static | **TRAILING** |
| max loss / split | 6% / 80% | 10% / 80% | **10% / 90%** |
| fee | $600 | $600 | **$527** |
| P(reach funded) | 37.5% | 37.0% | **41.5%** |
| cost to reach funded | $1,644 | $1,676 | **$1,313** |
| float required | $2,046 | $1,549 | **$1,739** |
| capital / factory | $3,157 | $2,536 | **$2,266** |
| E[net per funded account] | $3,129 | $6,308 | **$6,823** |
| factory cycle | **19.0 d** | 54.6 d | 29.5 d |
| **$ / factory / year** | $60,108 | $42,169 | **$84,357** |
| **return on capital** | 19.0× | 16.6× | **37.2×** |

### **FTMO 1-Step wins — 1.40× the FN 1-Step on income, 1.95× on capital.**

It wins despite paying a trailing-drawdown penalty, for three compounding
reasons: **10% of room against FN 1-Step's 6%**, a **90% split**, and a
**lower fee**. The first two set what a funded account is ultimately worth —
`MLL% × size × split` — which is **$9,000 against $4,800**.

---

## 1. The rule set

| | **FN 1-Step** | **FN 2-Step** | **FTMO 1-Step** |
|---|---|---|---|
| Fee | $600 | $600 | €479 ≈ $527 |
| Profit target | 10% | 8% then 5% | 10% |
| **Maximum loss** | **6% static** | **10% static** | **10% TRAILING** |
| Daily loss | 3% | 5% | 3% |
| Minimum trading days | 2 | 5 per phase | none — but see below |
| Consistency rule | none | none | **50%** |
| First reward | 5 business days | 21 days | 14 days + 2 processing |
| Subsequent reward | 5 business days | 14 days | 14 days + 2 processing |
| Eval → funded | 1 day | 1 day | 2 days |
| **Reward share** | 80% | 80% | **90%** |
| Max risk / trade | 3%, funded only | 3%, funded only | — |

**FTMO has no minimum trading days, but the 50% consistency rule does the
same job**: no single day may be more than half the total profit, so the
climb has to be spread across about three days. That is not a scheduling
nuisance — under a trailing rule it is a direct tax on the pass rate, because
every extra step pays the trailing toll. See §2b.

---

## 2. Pass probability — the two products are the same bet

For a driftless trader the barrier result is exact and depends on **nothing
else** — not reward:risk, not position size, not trade count:

```
P(pass) = MLL / (MLL + target)
```

| | room | target | P(pass) | Monte Carlo |
|---|---:|---:|---:|---:|
| **1-Step** Challenge | 6% | 10% | 37.5% | 37.5% |
| **2-Step** Phase 1 | 10% | 8% | 55.6% | 55.7% |
| **2-Step** Phase 2 | 10% | 5% | 66.7% | 66.7% |
| **1-Step** → funded | | | **37.50%** | **37.48%** |
| **2-Step** → funded | | | **37.04%** | **37.13%** |

**2.67 attempts per funded account against 2.69.** Identical, because the firms
are pricing identical risk. So nothing here is decided by which is easier to
pass — it is decided entirely by *time* and by *what the funded account is
worth once you have it*.

Monte Carlo: 200,000 paths per phase, 1:2 RR, fair odds, trimmed take profit,
daily loss enforced as a throttle.

---

## 2b. FTMO trails, and that changes the arithmetic

A short hedge pays on **displacement from the start**. A trailing rule kills
on **drawdown from the peak**. Under a static rule those are the same number;
under a trailing one they differ by exactly the peak excursion.

**A static hedge simply breaks.** Account peaks at P%, dies at (P − MLL)%, so
an unratcheted hedge returns `fee × (1 − P/MLL)`:

| peak before death | 0% | 4% | 8% | 9.9% |
|---|---:|---:|---:|---:|
| **hedge returns** | 100% | 60% | **20%** | **1%** |

**The fix is a ratchet.** At every new peak the fail line moves with it, so
the distance from *here* to the fail line is MLL again — always. Re-size
against the sunk as it then stands and a fall of MLL from **any** peak
returns it exactly. The sunk then compounds instead of growing linearly:

```
K = (float + fee − hedge balance) / (room × c)       room = prop − (peak − MLL)
```

At a new peak `room == MLL`, so this **is** the familiar `K = S/(MLL% × c)`.
On a monotone fall it returns the identical K — nothing churns. It differs
**only** after chop, sizing up by exactly the friction bled. Traced over three
scenarios in `trailing_hedge_review.md`, **cover holds at 100.0% on every
row**, and a death lands the hedge account on exactly `float + fee`.

**And here is what surprised me: under trailing, R:R suddenly matters.** From
any peak a driftless walk climbs `d` before drawing down MLL with probability
`MLL/(MLL+d)`, so climbing T in steps of d pays that toll T/d times:

```
P(pass) = ( MLL / (MLL+d) ) ^ (T/d)        cost factor = (1 + (T/n)/(MLL×c))^n
```

| peak steps n | 1 | 2 | 3 | **3.47** | 10 | continuous |
|---|---:|---:|---:|---:|---:|---:|
| P(pass) | 50.0% | 44.4% | 42.2% | **41.5%** | 38.6% | 36.8% |
| cost factor | 2.044 | 2.317 | 2.450 | **2.491** | 2.700 | 2.841 |
| premium vs static | **0%** | 13% | 20% | **22%** | 32% | 39% |

**At one jump trailing costs nothing.** Fewer, bigger winning days win on
both counts at once — higher pass rate *and* cheaper hedge. Which is exactly
what the 50% consistency rule forbids: it floors the step count at 3, and
losses creating extra peaks bring the calibrated figure to **n = 3.47**
(matched to 300,000 simulated trades).

**So trailing is survivable, not fatal.** It costs FTMO 22% on the sunk and
~9% of lifetime extraction — and FTMO still wins by 1.4× after paying it.

---

## 3. The hedge ledger — cumulative, in one account

**This is the correction that matters most.** Every hedge loss lands in the
**same** Exness account, and nothing pays it back until the first prop
withdrawal arrives. So the float must carry the **whole run of passes**, not
the worst single stage.

`K = sunk / (MLL% × (1 − 4.24%))`, frozen per stage. 4.24% is the measured
shortfall over 31 settled stages. A **pass** lifts the prop by target% and the
hedge pays `K × target%`. A **fail** drops it by MLL% and the hedge returns the
whole sunk.

### Starting the hedge account with $3,000 — 1-STEP (3.5% withdrawal)

| event | K per 1% | hedge P&L | **hedge balance** | sunk |
|---|---:|---:|---:|---:|
| open float | | | **$3,000** | $600 |
| Challenge passes (+10%) | $104.43 | −$1,044 | **$1,956** | $1,644 |
| funded, run to +3.5% | $286.18 | −$1,002 | **$954** | $1,644 |
| payout 1 lands, day 7 | | +$2,800 | **$3,754** | **$0 — GRADUATED** |

### Starting the hedge account with $3,000 — 2-STEP (2.7% withdrawal)

| event | K per 1% | hedge P&L | **hedge balance** | sunk |
|---|---:|---:|---:|---:|
| open float | | | **$3,000** | $600 |
| Phase 1 passes (+8%) | $62.66 | −$501 | **$2,499** | $1,101 |
| Phase 2 passes (+5%) | $115.00 | −$575 | **$1,924** | $1,676 |
| funded, run to +2.7% | $175.05 | −$473 | **$1,451** | $1,676 |
| payout 1 lands, day 21 | | +$2,160 | **$3,611** | **$0 — GRADUATED** |

**Your arithmetic was right.** The 2-Step's cumulative hedge loss to
graduation is ~$1,549 (you said ~$1,500), and the 1-Step's is ~$2,046 — not
the $575 / $1,044 "worst single stage" figures the earlier version of this
document printed. Those were the wrong question.

| | pre-funded hedge | funded hedge | **peak drawdown** | float + 25% | + one fee | **capital / factory** |
|---|---:|---:|---:|---:|---:|---:|
| **1-Step** | $1,044 | $1,002 | **$2,046** | $2,557 | $600 | **$3,157** |
| **2-Step** | $1,076 | $473 | **$1,549** | $1,936 | $600 | **$2,536** |

**$3,000 of hedge float covers the 1-Step 1.47× and the 2-Step 1.94×.** Both
work; the 2-Step has more headroom for a gap or a news-cap margin spike.

**Failures help the float.** A failed attempt's hedge *gains* ~$600, so the
worst case for the hedge account is a straight run of passes — which is exactly
the path to graduation, and exactly what the table above traces. Sizing to
that path is correct and conservative.

---

## 4. Graduation — time, probability, cost

Graduation needs the first payout to exceed the sunk:

```
payout 1 net  =  w × (size × split / 100  −  K_funded)
```

| | sunk | K funded | net per 1% of w | **w to graduate on payout 1** |
|---|---:|---:|---:|---:|
| **1-Step** | $1,644 | $286.18 | $513.82 | **≥ 3.20%** |
| **2-Step** | $1,676 | $175.05 | $624.95 | **≥ 2.68%** |

| | **1-Step @ 3.5%** | **2-Step @ 2.7%** |
|---|---:|---:|
| P(payout per cycle) | 63.2% | **78.7%** |
| payouts needed to graduate | 1 | 1 |
| P(reach funded) | 37.5% | 37.0% |
| **P(graduate, from a fresh start)** | 23.7% | **29.2%** |
| time to funded | **12.0 d** | 33.6 d |
| funded occupancy to graduation | 7.0 d | 21.0 d |
| one chain attempt | **19.0 d** | 54.6 d |
| **E[time to a graduated account]** | **30.1 d** | 69.3 d |
| **graduated accounts / factory / year** | **12.13** | 5.26 |

**A lineage that dies before graduating costs nothing** — the hedge returns the
outstanding sunk, you are whole, and you start again. The only thing a failure
consumes is **time and tied-up capital**. That is the whole economics of the
factory: *the cost is never cash, it is throughput.*

---

## 5. Value per account — with the sunk subtracted

The earlier version of this document reported `$4,198` and `$7,690` here. Those
figures **omitted the sunk cost** and omitted what the hedge returns on a
death. Corrected:

```
E[net] = −sunk  +  Σ (P(reach cycle) × payout net)  +  Σ (P(die) × sunk outstanding)
```

| | sunk | E[total withdrawn] | hedge paid | hedge returned | **E[net per funded account]** |
|---|---:|---:|---:|---:|---:|
| **1-Step** | −$1,644 | +$4,800 | −$633 | +$606 | **$3,129** |
| **2-Step** | −$1,676 | +$8,000 | −$372 | +$356 | **$6,308** |

The withdrawal total comes from an invariant worth knowing:

```
E[total ever withdrawn from a funded account] = MLL% × size × split
```

**independent of withdrawal size.** A driftless account gives up exactly its
room: $4,800 for the 1-Step (6%), $8,000 for the 2-Step (10%). Slicing it
differently changes only the cadence — which is why §6 can tune `w` freely
without giving anything up.

---

## 6. The decision

| | **FN 1-Step** | **FN 2-Step** | **FTMO 1-Step** | winner |
|---|---:|---:|---:|:---:|
| drawdown | static | static | TRAILING | - |
| P(reach funded) | 37.5% | 37.0% | **41.5%** | FTMO |
| cost to reach funded | $1,644 | $1,676 | **$1,313** | FTMO |
| float required | $2,046 | **$1,549** | $1,739 | FN 2-Step |
| capital / factory | $3,157 | $2,536 | **$2,266** | FTMO |
| E[net per funded account] | $3,129 | $6,308 | **$6,823** | FTMO |
| P(graduate, fresh start) | 23.7% | 29.2% | **31.2%** | FTMO |
| **factory cycle** | **19.0 d** | 54.6 d | 29.5 d | FN 1-Step |
| E[time to a graduated account] | **30.1 d** | 69.3 d | 39.3 d | FN 1-Step |
| graduated accounts / factory / yr | **12.13** | 5.26 | 9.29 | FN 1-Step |
| **$ / factory / year** | $60,108 | $42,169 | **$84,357** | **FTMO** |
| **return on capital** | 19.0x | 16.6x | **37.2x** | **FTMO** |

### Verdict: **FTMO 1-Step**, by 1.40x on income and 1.95x on capital

The FN 1-Step still cycles fastest - 19.0 days against 29.5, and 12.1
graduations a year against 9.3. **It loses anyway, because each account it
graduates is worth less than half as much.**

That comes down to one line:

```
E[total ever withdrawn from a funded account] = MLL% x size x split
```

**$4,800 / $8,000 / $9,000.** FTMO pairs the bigger room with the better
split, and 2.18x the account value beats the FN 1-Step's 1.31x throughput
advantage.

On capital the gap is wider still - **37.2x against 19.0x** - because FTMO's
float is sized off a smaller fee and it graduates on the first payout.

**What would change the answer:**

| if... | then |
|---|---|
| the real $100K FTMO fee is much above EUR479 | the gap narrows roughly linearly in the fee |
| FTMO's trailing tracks **live equity**, not closed balance | an unrealised spike sets a peak you have not sized against - the one unresolved gap |
| you are operations-constrained, not capital-constrained | FN 1-Step's 19-day cycle still produces the most *accounts* per factory |
| you want the least variance per lineage | FTMO is also best here, at 31.2% graduation |

**Buy the $200K where capital allows.** The hedge is sized off the sunk cost,
which starts at the fee - **it never sees the account size**. So the float
scales with the *fee* while the payout scales with the *account*: the $200K
costs 1.67x the float and returns 2.00x the money, **20% better per dollar of
float**, purely because the fee ladder is sub-linear.

---

## 7. The single biggest lever: withdrawal size

**Tuning the 1-Step's withdrawal from 3.0% to 3.5% is worth +24.6% for free.**

| 1-Step `w` | P(payout) | payouts to graduate | t to graduation | **$/factory/yr** | on capital |
|---:|---:|---:|---:|---:|---:|
| 2.0% | 75.0% | 2 | 43.1 d | $47,148 | 16.3× |
| 3.0% | 66.7% | 2 | 53.3 d | $48,279 | 15.9× |
| 3.2% | 65.2% | 2 | 55.4 d | $48,487 | 15.9× |
| **3.5%** | 63.2% | **1** | **30.1 d** | **$60,108** | **19.0×** |
| 4.0% | 60.0% | 1 | 31.7 d | $60,064 | 18.0× |
| 5.0% | 54.5% | 1 | 34.8 d | $59,987 | 16.2× |

| 2-Step `w` | P(payout) | payouts to graduate | t to graduation | **$/factory/yr** | on capital |
|---:|---:|---:|---:|---:|---:|
| 2.5% | 80.0% | 2 | 102.8 d | $34,992 | 13.8× |
| **2.7%** | 78.7% | **1** | **69.3 d** | **$42,169** | **16.6×** |
| 3.0% | 76.9% | 1 | 71.0 d | $42,160 | 16.2× |
| 4.0% | 71.4% | 1 | 76.4 d | $42,132 | 14.9× |

**The cliff is the payout count, not the withdrawal size.** Since total
extraction is invariant in `w`, the only thing `w` controls is how many
survival coin-flips stand between you and graduation. At 3.0% the 1-Step falls
**$103 short** on payout 1 and has to survive a second cycle at 66.7% — which
costs it 23 days and $11,800 a year.

**Rule: set `w` to the smallest value that clears the sunk on payout one, then
stop.** Going higher only lowers P(payout) for no gain. That threshold is
`w ≥ sunk / (size × split/100 − K_funded)`:

- **1-Step: 3.20%** — use 3.5% for margin against fees and slippage
- **2-Step: 2.68%** — use 2.7–3.0%

This belongs in the Economics card as a derived figure, beside K.

---

## 8. Two more changes worth making

### Cut the challenge risk — free, and currently costing you

The 3% cap is funded-only, so challenge risk is an operator choice. **P(pass)
is risk-independent**, so risk cannot buy probability. And because the daily
loss limit stands the account down after one full-risk loss, it does not buy
speed either:

| 1-Step risk | losses to death | losses/day allowed | P(pass) | trading days | **cycle** |
|---:|---:|---:|---:|---:|---:|
| **2.50%** | **2** | 1.2 | 37.3% | 2.5 | 23.5 d |
| 2.00% | 3 | 1.5 | 37.8% | 2.5 | 23.8 d |
| **1.50%** | **4** | 2.0 | 37.6% | **1.8** | **21.8 d** |
| 1.00% | 6 | 3.0 | 37.5% | 1.8 | 21.8 d |

At 2.5% the 1-Step **dies on two losses** — one slipped stop, one news gap, one
copier fault. Dropping to **1.5% doubles the loss tolerance AND shortens the
cycle**, because below 2% the 3% daily limit stops throttling you to one trade
a day. Strictly better on both axes.

For the 2-Step, minimum trading days (5) dominates completely — risk changes
the cycle not at all — so cut it as low as convenient. The 3.33% originally
proposed is both a worse risk posture and (above 3%) outside the funded cap it
would inherit on promotion.

### Confirm the take profit is being trimmed

A win carrying the balance past the target is deleted by the phase reset; the
extra distance only bought more chance to reverse. `router.trimmed_tp` with
`target_buffer_pct = 0.2` already does this, worth up to **9 points of pass
rate**:

| | raw | trimmed | recovered |
|---|---:|---:|---:|
| 1-Step Challenge (4.00 R) | 35.6% | 37.4% | +1.7% |
| 2-Step Phase 1 (2.40 R) | 46.7% | 55.7% | **+9.0%** |
| 2-Step Phase 2 (1.50 R) | 58.0% | 66.7% | **+8.7%** |
| funded (1.50 R) | 57.8% | 66.7% | **+8.9%** |

The 1-Step barely suffers because 10%/2.5% = **exactly** 4.00 R, which two 1:2
wins land on precisely. The 2-Step's 2.40 R and 1.50 R do not divide, so they
overshoot. **Every figure here assumes trimming is in force** — without it the
2-Step is materially worse than stated.

---

## 9. What the hedge is actually buying

Not expected value. At every stage of both products:

```
hedged expected cost   = p × K × target = sunk × tgt / ((MLL+tgt) × 0.9576)
unhedged expected loss = (1−p) × sunk   = sunk × tgt /  (MLL+tgt)
ratio = 1 / 0.9576 = 1.0443
```

| | stage | hedged | unhedged | ratio |
|---|---|---:|---:|---:|
| 1-Step | Challenge | $392 | $375 | 1.0443× |
| 1-Step | Funded | $572 | $548 | 1.0443× |
| 2-Step | Phase 1 | $278 | $267 | 1.0443× |
| 2-Step | Phase 2 | $383 | $367 | 1.0443× |
| 2-Step | Funded | $404 | $387 | 1.0443× |

**The hedge is insurance priced at 104.4% of fair value — identically, at every
stage, for both products.** The 4.4% is the measured friction and nothing else.
So the hedge does not decide which product wins and it does not make money.

What it buys is the **$0 floor**, and that is the entire reason the business
works: without it, a run of failures is a bankroll-survival problem; with it,
it is purely a throughput problem, and throughput is what §6 optimises.

**Stop hedging the instant the sunk clears.** Past graduation there is nothing
to insure and the hedge is pure cost. At the tuned withdrawal that is payout
one for both products.

---

## 10. Caveats

1. **The driftless assumption is load-bearing.** Every pass rate is
   `MLL/(MLL+target)` with no edge — the floor the structure delivers on its
   own, and the exact break-even of the hedge. A positive edge raises both
   columns and favours the 2-Step more (more funded cycles to express it in).
   A negative edge is survivable *only* because of the $0 floor.
2. **1:2 RR, fair odds.** Changing the reward:risk shape moves trade counts and
   therefore the 1-Step's phase length, since trade count is its binding
   constraint. It moves no pass rate.
3. **The 4.24% shortfall is the one empirical input**, measured over 31 settled
   stages, and small enough to change no conclusion here.
4. **Reward share taken as a flat 80%.** FN publishes "up to 95%". At 95% every
   net figure scales by 1.1875, the graduation thresholds in §7 fall, and the
   ranking does not change.
5. **Payout cadence is the 1-Step's whole advantage and the figure most worth
   re-verifying:**

   | 1-Step payout cadence | $/factory/yr | vs 2-Step |
   |---|---:|---:|
   | every 5 business days (7.0 cal) | $60,108 | **1.43×** |
   | every 7 business days (9.8 cal) | ~$50,200 | 1.19× |
   | every 10 business days (14.0 cal) | ~$40,300 | 0.96× |
   | every 14 business days (19.6 cal) | ~$31,800 | 0.75× |

   **The 1-Step's win survives to about 9 business days and no further.** If
   the real first-reward eligibility is 10 business days rather than 5, the
   2-Step wins instead. Confirm against FN's own dashboard, not the comparison
   page, before committing capital.
6. **FTMO's trailing is the biggest open risk.** Everything here assumes it
   tracks the **closed balance** and resets every new phase and every
   withdrawal (confirmed by FTMO's own "RULE RESETS" card). If it tracks
   **live equity** instead, an unrealised spike sets a peak the hedge has not
   been sized against, and cover slips until the next close. The trimmed TP
   caps how far that can go, but it is the one gap in the scheme.
7. **The FTMO fee is an assumption** - EUR479 for the $100K plan, scaled from
   the published $200K price. Every FTMO figure scales linearly in it.
8. **Peak-step counts are calibrated, not derived.** n = 3.47 for the eval and
   3.04 for a withdrawal come from matching the closed form to 300,000
   simulated trades. The consistency rule floors the eval at 3; losses
   creating extra peaks supply the rest.
9. **Minimum trading days is the other lever.** At 2 days vs 5 the 1-Step gains
   2.83× on time to funded; if FN raises the 1-Step minimum to 5, the two
   products converge sharply.
