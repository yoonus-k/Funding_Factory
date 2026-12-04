# Hedge simulator audit, 4 Dec 2026

`docs/plans/research/hedge_simulator.html`, all 3,574 lines, as committed. This is
the page as it was; the resolution is at the end. The engine was extracted and run under node; the page was driven
in a browser.

**Measured** = reproduced with numbers. **Seen** = reproduced in the browser.
**Read** = follows from the code, not run. Severity: A changes a money answer,
B misleads a reader, C small.

Figures are FN Stellar 1-Step, 3 lineages, unless named.

## A. Wrong numbers

| # | finding | proof |
|---|---|---|
| A1 | **The random generator's first draw is not random.** Xorshift is seeded with 1, 2, 3... unscrambled. In the fleet Monte Carlo A1's first draw is under 0.1 in 600 of 600 fleets (A1 always wins its first trade), A2's is always about 0.349 and A3's about 0.681, so at RR 2 both always lose. The second draw still correlates 0.36 between A1 and A2 | Measured. The lineage Monte Carlo is not affected (mean 0.503) |
| A2 | `mcArm` and `fleetCfg` give each account its own seed and `newFleet` ignores it (`C.seed+i*104729`) | Read |
| A3 | **The reservation leaves out friction.** It reserves `K x span`; a win costs `K x span x (2-c)`, so an account allowed to trade can push the float under the floor | Measured: liquidations 17.7% to 13.2% at $4,000 |
| A4 | **A rebuy skips the float gate.** A dead account has no room, so its reservation is 0 and it passes; the same call buys, re-strikes K and trades, unchecked | Measured: 17.7% to 12.6%; with A3, 7.8%. At $6,000: 4.9% to 1.7% |
| A5 | **The daily excursion is measured on the wrong side.** 1.45% is the PROP account's floating LOSS. The hedge is the opposite trade: it is offside when the prop is in PROFIT | Read: page note and findings doc both say floating loss |
| A6 | The excursion hits every live account every day, at full K, whether or not it holds a trade, and never sees the trade's own floating loss. A losing trade's earlier run in favour goes past the reported drawdown in 13% of lineages, by $321 on average | Measured |
| A7 | **Broadcast trades are checked one at a time.** They open together; each is gated as if the ones before it had closed. On 12.9% of days at $8,000 the three together need more than the float | Measured |
| A8 | **The float ignores payouts for ever** (`usedR` adds back every payout). Deliberate as a bound, but it is the number the AUTO button puts in. p99 with and without the refill: FTMO 8,493 / 6,118, FN1 7,640 / 4,651, FN2 5,544 / 3,436, FP2 25,158 / 9,818. The truth lies between, and depends on payout days it does not model | Measured |
| A9 | **Friction is charged on the move, not the trade.** Spread and commission are paid on lots, so on the STOP. Wins at RR 2 pay twice too much; a full-risk trade for a sliver of target pays almost nothing. Charged per trade: FN2 p99 5,544 to 2,982, FP2 25,158 to 16,768, FTMO 8,493 to 9,108 | Measured |
| A10 | 4.24% is a live STAGE shortfall, chop included, and is applied to every trade of the stage, so chop is paid for twice | Read |
| A11 | **The break-even target leaves friction out of the climb.** The engine then charges it, so "break even" ends short: FTMO -$10, FN1 -$42, FN2 -$21, FP2 -$49 | Measured |
| A12 | The target solver compounds the trailing cost (a re-struck K) even when K is frozen, which is the default | Read |
| A13 | **Profit above the funded target is thrown away.** The payout is `size x target`, not the profit made. With the daily cap above the consistency limit: 1,226 of 1,252 FTMO payouts, $2,849 each. 0 at the shipped FTMO settings | Measured |
| A14 | **"Reached funded" divides lineages by challenges.** Printed / true: FN1 18.8 / 37.1%, FP2 8.7 / 24.5%, FTMO 26.8 / 41.7% | Measured; FN1's true figure matches the barrier law, 37.5% |
| A15 | **Cover is divided by float + fee**, so a bigger float hides the shortfall. Worst cover, same trades: 55% at $2,000, 86% at $7,600, 98% at $50,000 | Measured |
| A16 | **Trailing is neither kind.** The line moves on each closed trade: not end of day, not intraday equity. No "stops at the start" option | Read |
| A17 | **A separate float dying replays the day.** The day returns before it is closed, so survivors trade it again. 18 of 18 such fleets | Measured |
| A18 | A lineage whose last winning trade empties the float is recorded liquidated though it graduated, and is not counted as graduated: 12 of 6,000 | Measured |
| A19 | The recommended float is the 99th percentile of 400 runs, 4 results in the tail. Re-drawn it says FN2 3,453 to 5,696, FTMO 6,124 to 9,283 | Measured |
| A20 | The recommended float uses only lineages that graduated. FP2: 3.3% do not | Measured: small here, 22,085 against 22,150 |
| A21 | A pass or payout closes the day but not the day's trade count, so the next trade closes another: 294 of 300 passes. Days and consistency days are too many | Measured |
| A22 | Net per lineage is not comparable between products: FP2 reads $1,769 with friction and $775 without, because it takes two payouts to clear. The funded account itself is worth nothing in it | Measured |
| A23 | The "separate" low-water mark is one bank's, shown against the whole float | Read; only the shared one is printed |

## B. Says something untrue

| # | finding | proof |
|---|---|---|
| B1 | **The lineage view never receives its payout.** A graduated FTMO account reads "$1,880 sunk, balance -$1,353, must return $527", and its payout marker is amber "still short" | Seen |
| B2 | In the lineage view float is 0, so "float+fee" is only the fee, and "Cover" reads -457% | Measured |
| B3 | "The hedge handed back float and fee, whole" and "time, not cash" print after every failure. Not true with a frozen K and friction | Read |
| B4 | Labels say "hedge re-sized" at each peak. Under the default rule K did not change: 0 of 4 | Measured |
| B5 | The footer formula, the K note, and the "ratcheted" box describe the re-struck policy; the default is frozen | Seen |
| B6 | Deadlocked, liquidated and out-of-time lineages are reported as "consistency could not be satisfied", even with no consistency rule | Measured |
| B7 | "Hit the 40-challenge cap" counts everything that did not graduate, stalls included | Read |
| B8 | "Resets on: Never" still resets the balance and the peak at every pass; only K stops being re-struck | Measured |
| B9 | Monte Carlo results stay on screen after the settings change, under "every figure comes from the settings on the left" | Seen |
| B10 | "Time to graduate" includes lineages that never did | Read |
| B11 | The blocked tooltip subtracts every reservation; the rule subtracts none but its own, so it can say "needs $300, free $500" | Read |
| B12 | An account blocked once and then traded the same day is drawn blocked | Read |
| B13 | "The two curves have not met" is printed before the sweep has run | Read |
| B14 | The Firm panel's note says $8,000 / $12,000 / $16,000 "at the shipped settings" for every firm; they are FN1's, from a run with A1, A3 and A4 in it | Read |
| B15 | Preset comments and the findings doc disagree: FTMO 7,450 against 7,750 | Read |
| B16 | "Static K" is struck once on the first fee and never again, on any phase. No product works that way; it is a straw man | Read |
| B17 | The shared float stays $8,000 whichever firm is picked | Seen |

## C. Page faults

| # | finding | proof |
|---|---|---|
| C1 | **Opening the fleet Monte Carlo tab while it runs throws** `Cannot read properties of undefined (reading 'float')` | Seen |
| C2 | Two profiles named in Arabic share one key: the second replaces the first | Seen |
| C3 | Trades/day and "Hedge re-sized" leak from one firm to the next | Seen |
| C4 | "Defaults" does not reset the fleet settings or the K rule, though it says every profile is back | Seen |
| C5 | Payout lag 0 runs as 5; fleet seed 0 as 7; friction reserve 0 as 1; empty float as 6,000 | Read |
| C6 | No input is checked. Max loss 0 recommends a float of $0 | Seen |
| C7 | Removing accounts leaves none selected and shows a different, standalone run | Seen |
| C8 | Single-account mode is unreachable otherwise, so `seed` and `Trades / day` change the recommendation and not the lineage shown | Read |
| C9 | Changing the fleet count re-runs everything, which its own comment says was fixed | Read |
| C10 | A fleet setting runs the fleet twice and 800 recommendation lineages | Read |
| C11 | The lineage title "A1's share" is overwritten at once | Seen |
| C12 | Deleting a profile keeps its saved settings; a new one of that name inherits them | Read |
| C13 | A theme change does not redraw the fleet charts | Read |
| C14 | Profile names go into the page as HTML | Read |
| C15 | Percentiles round down (`floor(p x (n-1))`) | Read |
| C16 | Axis text overlaps: "d1" on "trade", "margin floor" on the last bar | Seen |
| C17 | Fleet axis ticks are raw quarters ($3,943, $7,886) | Seen |
| C18 | Monte Carlo blocks the page; the lineage one has no progress and no cancel | Read |
| C19 | Fonts come from the internet | Read |
| C20 | No tests. "The keystone check" is described and is not in the repository | Read |

## D. Not modelled

Daily loss limit (the stand-in is one trade's risk), what breaking it does, end of
day against intraday trailing, minimum days, time limits, firm max risk, different
max loss per phase and funded, payout minimum / cap / buffer, fee refund,
activation fee, 0.01 lot rounding of the hedge, margin and leverage, gaps and
slippage past the stop, swap, a trader with an edge, lineages from different firms
in one fleet, and what the live system does at the first payout (it retires the
hedge, whatever is still owed; the simulator keeps trading until it is clear).

## What held

At zero friction the hedge costs nothing, as it must: net equals payouts less fees
within noise on all four products. Pass rates match `loss / (loss + target)` on the
static ones. The frozen K, the carried-in debt, the fee as a bankroll expense and
money in flight are right.

---

# Resolution, 4 Dec 2026

The engine was rewritten as `docs/plans/research/hedge_engine.js` and the page on
top of it. Two modes became one: a lineage is a fleet of one. Forty-eight cases in
`tests/suites/hedge_engine_cases.js` run under pytest against the file the page
loads, named after these findings, and `test_hedge_engine.py` also requires Firm
Lab (Python, separate code) to agree on all four products.

| findings | what was done |
|---|---|
| A1 A2 | Scrambled seeds, a stream per account, tested from the first draw |
| A3 A4 | The gate includes the trade's cost; a rebuy happens before it. Blocking can no longer reach the floor |
| A5 A6 | The daily excursion is gone. Each trade carries its own floating loss, by the exact law for a fair walk |
| A7 | Copied trades are checked against each other, and go the same way |
| A8 | Payouts land after the lag, and refill what was drawn |
| A9 A10 | Cost is a share of the stop on every trade. 2.3% by default, because that reproduces the measured 4.24% stage shortfall |
| A11 A12 | Targets are solved with the engine's own rule, per K policy |
| A13 | The payout is the profit made |
| A14 A20 A22 | Counted per challenge; no survivorship; a note beside the result says what it leaves out |
| A15 | Cover is what a fall returns over what is owed |
| A16 | Static, end of day, intraday (exact law), with or without stopping at the start, and the dynamic K |
| A17 A18 A23 | A float dies alone, the day always moves on, graduated is graduated |
| A19 | Percentiles of 2,000 or 10,000 chains, nearest rank. The recommendation button is gone |
| A21 | A day is counted once; minimum days and payout cycles are waited out |
| B1-B17 | The page that said them is gone. Results are marked when settings have moved on |
| C1-C19 | Rebuilt: workers, stop buttons, named errors, unique profiles, escaped names, no outside fonts. "Reset this one" resets the product, the hedge and the fleet |
| C20 | Tests |
| D | Daily limit, time limit, minimum days, risk limit, per-phase rules, payout minimum / cap / buffer / cycle, refund, activation, monthly, lots, margin, gaps, refused hedges, an edge, mixed firms, and the live first-payout rule |

**Still not modelled:** swap, weekend gaps as such, a broker outage, two positions
open at once on one account, and news leverage (set the leverage by hand).

`hedge_results.md` is written by `hedge_report.js`. It replaces every figure in
`multi_hedge_findings.md`, `trailing_hedge_review.md` and
`prop_product_comparison.md`.
