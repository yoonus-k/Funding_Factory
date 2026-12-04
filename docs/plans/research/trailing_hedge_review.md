# Trailing drawdown + ratcheting hedge - traced on $100,000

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

> **FEE ASSUMPTION.** The screenshot prices the **$200,000** plan at EUR799 (from EUR999, -20%). FTMO does not publish the $100K 1-Step price on that card, so this uses **EUR479 = $527** at EUR/USD 1.10, scaled from FTMO's usual $100K-to-$200K ratio (~0.60). **Everything below scales linearly in the fee** - give me the real number and one cell changes.

FTMO 1-Step **$100,000** | target 10% ($10,000) | max loss 10% ($10,000) **trailing**, resets every new phase and every withdrawal | daily 3% | split 90% | hedge float $2,000

Eval risk 2.5% = $2,500/trade, wins +3.33% = $3,333 (three equal winning days, for the 50% consistency rule).
Funded risk 1.5% = $1,500/trade, wins +1.00% = $1,000 (three days again), withdrawal 3% = $3,000 gross, $2,700 at the 90% split.

**The column that matters is the last one.** `Cover` = what the hedge account would hold if the prop fell from here straight to its fail line, as a share of (float + fee). 100% means every dollar comes back. It must never drop below 100%.

---

## SCENARIO A - BEST CASE: three clean winning days, then funded


### Scenario A trace

| # | Event | Prop $ | Prop % | Peak % | Fail line % | Room % | Sunk S | K $/1% | Hedge bal | Pays if dead now | Cover |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | **OPEN**<br><sub>buy account, open hedge</sub> | 0 | +0.00% | +0.00% | -10.00% | 10.00% | $527 | $55.02 | $2,000 | $527 | 100% |
| 1 | **WIN -> RATCHET**<br><sub>winning day 1 of 3</sub> | 3,333 | +3.33% | +3.33% | -6.67% | 10.00% | $710 | $74.18 | $1,817 | $710 | 100% |
| 2 | **WIN -> RATCHET**<br><sub>winning day 2 of 3</sub> | 6,667 | +6.67% | +6.67% | -3.33% | 10.00% | $958 | $100.00 | $1,569 | $958 | 100% |
| 3 | **WIN -> RATCHET**<br><sub>winning day 3 of 3</sub> | 10,000 | +10.00% | +10.00% | +0.00% | 10.00% | $1,291 | $134.80 | $1,236 | $1,291 | 100% |
| 4 | **RULE RESET**<br><sub>challenge PASSED - new phase, trailing window resets</sub> | 0 | +0.00% | +0.00% | -10.00% | 10.00% | $1,291 | $134.80 | $1,236 | $1,291 | 100% |
| 5 | **WIN -> RATCHET**<br><sub>funded winning day 1 of 3</sub> | 1,000 | +1.00% | +1.00% | -9.00% | 10.00% | $1,426 | $148.88 | $1,101 | $1,426 | 100% |
| 6 | **WIN -> RATCHET**<br><sub>funded winning day 2 of 3</sub> | 2,000 | +2.00% | +2.00% | -8.00% | 10.00% | $1,575 | $164.43 | $952 | $1,575 | 100% |
| 7 | **WIN -> RATCHET**<br><sub>funded winning day 3 of 3</sub> | 3,000 | +3.00% | +3.00% | -7.00% | 10.00% | $1,739 | $181.60 | $788 | $1,739 | 100% |
| 8 | **WITHDRAW**<br><sub>+$2,700 paid out, SUNK CLEARED - GRADUATED</sub> | 3,000 | +3.00% | +3.00% | -7.00% | 10.00% | $0 | $0.00 | $3,488 | $0 | 138% |

**Result:** **PASSED and GRADUATED on the first withdrawal** &nbsp;|&nbsp; ratchets: 6 &nbsp;|&nbsp; lowest hedge balance **$788** (float used **$1,212** of $2,000) &nbsp;|&nbsp; hedge ends $3,488 &nbsp;|&nbsp; float+fee committed $2,527 &nbsp;|&nbsp; **net $+961**

Cash: fee -$527, payout +$2,700, **net +$2,173** - and the $2,000 float is released.

---

## SCENARIO B - WORST CASE: passes the eval, then dies in the funded account with the sunk at its largest

The deepest test of the invariant. By the time the funded account rolls over, the hedge owes the fee plus every ratchet paid on the way up.


### Scenario B trace

| # | Event | Prop $ | Prop % | Peak % | Fail line % | Room % | Sunk S | K $/1% | Hedge bal | Pays if dead now | Cover |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | **OPEN**<br><sub>buy account, open hedge</sub> | 0 | +0.00% | +0.00% | -10.00% | 10.00% | $527 | $55.02 | $2,000 | $527 | 100% |
| 1 | **WIN -> RATCHET**<br><sub>winning day 1 of 3</sub> | 3,333 | +3.33% | +3.33% | -6.67% | 10.00% | $710 | $74.18 | $1,817 | $710 | 100% |
| 2 | **WIN -> RATCHET**<br><sub>winning day 2 of 3</sub> | 6,667 | +6.67% | +6.67% | -3.33% | 10.00% | $958 | $100.00 | $1,569 | $958 | 100% |
| 3 | **WIN -> RATCHET**<br><sub>winning day 3 of 3</sub> | 10,000 | +10.00% | +10.00% | +0.00% | 10.00% | $1,291 | $134.80 | $1,236 | $1,291 | 100% |
| 4 | **RULE RESET**<br><sub>challenge PASSED - trailing window resets</sub> | 0 | +0.00% | +0.00% | -10.00% | 10.00% | $1,291 | $134.80 | $1,236 | $1,291 | 100% |
| 5 | **WIN -> RATCHET**<br><sub>funded winning day 1</sub> | 1,000 | +1.00% | +1.00% | -9.00% | 10.00% | $1,426 | $148.88 | $1,101 | $1,426 | 100% |
| 6 | **WIN -> RATCHET**<br><sub>funded winning day 2</sub> | 2,000 | +2.00% | +2.00% | -8.00% | 10.00% | $1,575 | $164.43 | $952 | $1,575 | 100% |
| 7 | **LOSS**<br><sub>funded losing day 1</sub> | 500 | +0.50% | +2.00% | -8.00% | 8.50% | $1,338 | $164.43 | $1,189 | $1,338 | 100% |
| 8 | **LOSS**<br><sub>funded losing day 2</sub> | -1,000 | -1.00% | +2.00% | -8.00% | 7.00% | $1,102 | $164.43 | $1,425 | $1,102 | 100% |
| 9 | **LOSS**<br><sub>funded losing day 3</sub> | -2,500 | -2.50% | +2.00% | -8.00% | 5.50% | $866 | $164.43 | $1,661 | $866 | 100% |
| 10 | **DEAD**<br><sub>hit the trailing fail line</sub> | -8,000 | -8.00% | +2.00% | -8.00% | 0.00% | $866 | $164.43 | $2,527 | $0 | 100% |

**Result:** **FAILED in the funded account** &nbsp;|&nbsp; ratchets: 5 &nbsp;|&nbsp; lowest hedge balance **$952** (float used **$1,048** of $2,000) &nbsp;|&nbsp; hedge ends $2,527 &nbsp;|&nbsp; float+fee committed $2,527 &nbsp;|&nbsp; **net $+0**

**The invariant holds at the deepest point.** The hedge lands on exactly float + fee = $2,527. Every dollar of float and the whole fee come back, with the sunk at $1,575. A failed lineage costs time, never money.

Note the float USED here (**$1,048**) is less than on the winning path - a death pays the hedge back on the way down, so **the float is sized by the path that PASSES, not the one that fails.**

---

## SCENARIO C - REALISTIC: choppy eval, funded drawdown before the payout

Wins and losses interleaved, so the peak advances in uneven steps and the hedge ratchets nine times instead of six. The round trips also bleed friction - the hedge pays K x move going up and is paid only K x move x 0.9576 coming back.


### Scenario C trace

| # | Event | Prop $ | Prop % | Peak % | Fail line % | Room % | Sunk S | K $/1% | Hedge bal | Pays if dead now | Cover |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | **OPEN**<br><sub>buy account, open hedge</sub> | 0 | +0.00% | +0.00% | -10.00% | 10.00% | $527 | $55.02 | $2,000 | $527 | 100% |
| 1 | **WIN -> RATCHET**<br><sub>win - peak to +3.33%</sub> | 3,333 | +3.33% | +3.33% | -6.67% | 10.00% | $710 | $74.17 | $1,817 | $710 | 100% |
| 2 | **LOSS**<br><sub>loss - no new peak, hedge gains back</sub> | 833 | +0.83% | +3.33% | -6.67% | 7.50% | $533 | $74.17 | $1,994 | $533 | 100% |
| 3 | **WIN -> RATCHET**<br><sub>win - new peak at +4.17%</sub> | 4,166 | +4.17% | +4.17% | -5.83% | 10.00% | $780 | $81.45 | $1,747 | $780 | 100% |
| 4 | **LOSS**<br><sub>loss</sub> | 1,666 | +1.67% | +4.17% | -5.83% | 7.50% | $585 | $81.45 | $1,942 | $585 | 100% |
| 5 | **WIN -> RATCHET**<br><sub>win - new peak at +5.00%</sub> | 4,999 | +5.00% | +5.00% | -5.00% | 10.00% | $856 | $89.43 | $1,670 | $856 | 100% |
| 6 | **WIN -> RATCHET**<br><sub>win - new peak at +8.33%</sub> | 8,332 | +8.33% | +8.33% | -1.67% | 10.00% | $1,155 | $120.56 | $1,372 | $1,155 | 100% |
| 7 | **WIN -> RATCHET**<br><sub>win, TP trimmed to the target - PASS at +10.00%</sub> | 9,999 | +10.00% | +10.00% | -0.00% | 10.00% | $1,355 | $141.55 | $1,171 | $1,355 | 100% |
| 8 | **RULE RESET**<br><sub>challenge PASSED - trailing window resets</sub> | 0 | +0.00% | +0.00% | -10.00% | 10.00% | $1,355 | $141.55 | $1,171 | $1,355 | 100% |
| 9 | **WIN -> RATCHET**<br><sub>funded winning day 1</sub> | 1,000 | +1.00% | +1.00% | -9.00% | 10.00% | $1,497 | $156.33 | $1,030 | $1,497 | 100% |
| 10 | **LOSS**<br><sub>funded losing day</sub> | -500 | -0.50% | +1.00% | -9.00% | 8.50% | $1,272 | $156.33 | $1,254 | $1,272 | 100% |
| 11 | **WIN +top-up**<br><sub>funded win - back to +0.50%, no new peak</sub> | 500 | +0.50% | +1.00% | -9.00% | 9.50% | $1,429 | $157.06 | $1,098 | $1,429 | 100% |
| 12 | **WIN -> RATCHET**<br><sub>funded win - new peak at +1.50%</sub> | 1,500 | +1.50% | +1.50% | -8.50% | 10.00% | $1,586 | $165.61 | $941 | $1,586 | 100% |
| 13 | **WIN -> RATCHET**<br><sub>funded win - new peak at +2.50%</sub> | 2,500 | +2.50% | +2.50% | -7.50% | 10.00% | $1,751 | $182.90 | $775 | $1,751 | 100% |
| 14 | **WIN -> RATCHET**<br><sub>funded win - new peak at +3.00%, withdrawal target</sub> | 3,000 | +3.00% | +3.00% | -7.00% | 10.00% | $1,843 | $192.45 | $684 | $1,843 | 100% |
| 15 | **WITHDRAW**<br><sub>+$2,700 paid out, SUNK CLEARED - GRADUATED</sub> | 3,000 | +3.00% | +3.00% | -7.00% | 10.00% | $0 | $0.00 | $3,384 | $0 | 134% |

**Result:** **PASSED and GRADUATED on the first withdrawal** &nbsp;|&nbsp; ratchets: 9 &nbsp;|&nbsp; lowest hedge balance **$684** (float used **$1,316** of $2,000) &nbsp;|&nbsp; hedge ends $3,384 &nbsp;|&nbsp; float+fee committed $2,527 &nbsp;|&nbsp; **net $+857**

Cash: fee -$527, payout +$2,700, **net +$2,173**.

---

## What the three traces establish

| | A - best | B - worst | C - realistic |
|---|---:|---:|---:|
| ratchets | 6 | 5 | 9 |
| peak sunk reached | $1,739 | $1,575 | $1,843 |
| lowest hedge balance | $788 | $952 | $684 |
| **float actually used** | **$1,212** | **$1,048** | **$1,316** |
| minimum cover seen | 100.0% | 100.0% | 100.0% |
| cash result | $+2,173 | $-527 | $+2,173 |

Deepest float use across the three: **$1,316**, on the choppy PASSING path. A $2,000 float covers it 1.52x.

---

## Float requirement - 200,000 random lineages

Eval risk 2.5%%, wins +3.33%%.  Funded risk 1.5%%, wins +1.00%%.  Float set far above any requirement so nothing is clipped.

| peak float used | $ |
|---|---:|
| median percentile | $1,346 |
| 75th percentile | $1,423 |
| 90th percentile | $1,513 |
| 95th percentile | $1,573 |
| **99th** percentile | **$1,744** |
| 99.9th percentile | $2,009 |
| max seen | $2,459 |

| float | covers |
|---|---:|
| $1,250 | 11.1% |
| $1,500 | 88.4% |
| $1,750 | 99.0% |
| $2,000 | 99.9% |
| $2,500 | 100.0% |

Eval attempts per graduation: **3.26**.  Ratchets per graduation: **12.6**.

**Recommended float: $1,750 per factory** (99th percentile, rounded up). Add the fee on top for the account itself: **$2,277 committed per parallel lineage**.

---

## $100K vs $200K - the finding that matters

The hedge is sized off the **sunk cost**, which starts at the fee. It never sees the account size. So the float requirement scales with the FEE, while the payout scales with the ACCOUNT.

| | $100,000 | $200,000 |
|---|---:|---:|
| fee | $527 | $879 |
| float used, clean pass | $1,212 | $2,022 |
| **float used / fee** | **2.30x** | **2.30x** |
| sunk at the first withdrawal | $1,739 | $2,901 |
| gross per 3% withdrawal | $2,700 | $5,400 |
| **E[total extracted] = MLL x size x split** | **$9,000** | **$18,000** |

So the $200K account costs **1.67x** the float and returns **2.00x** the money. **Per dollar of float the $200K plan is 20% better**, and that gap is just the fee ladder being sub-linear in account size.

---

## Implementation note - two bugs the tracing caught

Tracing this by hand found two defects in my own first design, and
both only showed up on the CHOPPY path. Worth stating, because the live
`hedger.py` would have inherited them.

**1. The sunk must be marked to market, not accumulated.** My first
version added each ratchet loss to a running total. Scenario C fell to
**99% cover**: chop below the peak bleeds friction an accumulator never
sees, because the hedge pays `K x move` going up and is paid only
`K x move x 0.9576` coming back.

**2. Re-sizing only at new peaks is not enough.** After fixing (1), one
row still read **99.7%** - a win that did not set a new peak, so nothing
re-sized, leaving the bled friction uncovered until the next peak.

The general rule fixes both and subsumes the old one:

```
K = (float + fee - hedge balance) / (room x c)
room = prop - (peak - MLL)
```

* at a new peak `room == MLL`, so this IS the familiar `K = S / (MLL% x c)`
* on a MONOTONE fall it returns the identical K, so nothing churns
* it differs ONLY after chop, sizing up by exactly the friction bled

Cover is now **100.0% on every row of all three traces**. In the traces
the correction fires once, tagged `+top-up`, and is worth about $8 - small,
but it is the difference between a scheme that is exactly right and one
that is nearly right.

**For the codebase:** `hedger.py` freezes K per stage and recomputes it
only at a stage boundary. Under a trailing rule it must be recomputed
**on every trade close**, with the rule above, and `hedge_stage` needs a
running-peak column. In practice put a threshold on it (only act when the
size changes by more than a tick) so the correction does not churn the
hedge on every poll.
