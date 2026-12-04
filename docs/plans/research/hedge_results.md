# What the hedge simulator says

Written by `node hedge_report.js`. Nothing here is typed by hand, and the same
seeds give the same file.

No trading edge, 4.24% K allowance, 2.3% of the stop per trade, 1% cushion,
first payout graduates (the live rule), 5,000 chains. A trailing product uses the dynamic K.
Firm rules are from the research notes: check them before using any of this.

**The float excludes fees and margin.** The result excludes the funded account you keep.

## One account

| product | K | clean run | typical | 1 in 20 | 1 in 100 | graduate | challenges | result | not returned, 1 in 20 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| FTMO 1-Step | dynamic | 1,122 | 1,309 | 1,625 | 1,865 | 100.0% | 3.1 | 715 | 71 |
| FundedNext Stellar 1-Step | stage | 2,443 | 2,518 | 3,204 | 4,343 | 100.0% | 4.7 | 476 | 187 |
| FundedNext Stellar 2-Step | stage | 1,857 | 1,852 | 2,050 | 2,213 | 100.0% | 3.7 | 634 | 61 |
| FundingPips 2-Step | stage | 3,674 | 3,687 | 4,536 | 5,845 | 99.3% | 7.9 | 464 | 173 |

## The same, with no friction at all

A death returns everything, so a static chain always draws the clean float and ends on the cushion. A trailing one draws more when it chops, because its K follows the line.

| product | clean run | 1 in 100 | result | not returned, 1 in 20 |
|---|---:|---:|---:|---:|
| FTMO 1-Step | 978 | 1,159 | 768 | 0 |
| FundedNext Stellar 1-Step | 2,067 | 2,067 | 533 | 0 |
| FundedNext Stellar 2-Step | 1,593 | 1,593 | 638 | 0 |
| FundingPips 2-Step | 2,892 | 2,892 | 487 | 0 |

## What a frozen K costs on a trailing line

FTMO 1-Step, and the same product if its line were intraday.

| line | K | 1 in 100 float | not returned, 1 in 20 | result |
|---|---|---:|---:|---:|
| eod | stage | 3,344 | 688 | 727 |
| eod | dynamic | 1,865 | 71 | 715 |
| intraday | stage | 6,048 | 1,100 | 637 |
| intraday | dynamic | 3,552 | 84 | 627 |

## What each assumption is worth

1 in 100 float, one at a time, from the table above.

| product | as above | cost 4.24% | cost 0 | refused 5% | 2% of trades gap | 45% win rate |
|---|---:|---:|---:|---:|---:|---:|
| FTMO 1-Step | 1,830 | 2,962 | 1,261 | 3,547 | 3,009 | 1,776 |
| FundedNext Stellar 1-Step | 4,450 | 10,879 | 2,268 | 11,330 | 9,281 | 3,177 |
| FundedNext Stellar 2-Step | 2,183 | 2,986 | 1,726 | 5,460 | 3,644 | 2,093 |
| FundingPips 2-Step | 6,066 | 13,264 | 3,298 | 20,140 | 11,665 | 5,331 |

## Three accounts

400 fleets a row, two trades a day between them. `copied` is every trade to all three.

| product | float | shared | split | shared, copied | deadlocked, shared |
|---|---:|---:|---:|---:|---:|
| FTMO 1-Step | 3,000 | 2.93 | 0.00 | 0.20 | 2.3% |
| FTMO 1-Step | 5,000 | 3.00 | 2.87 | 2.96 | 0.0% |
| FTMO 1-Step | 8,000 | 3.00 | 3.00 | 3.00 | 0.0% |
| FTMO 1-Step | 12,000 | 3.00 | 3.00 | 3.00 | 0.0% |
| FundedNext Stellar 1-Step | 3,000 | 1.28 | 0.00 | 0.00 | 65.0% |
| FundedNext Stellar 1-Step | 5,000 | 2.88 | 0.00 | 0.08 | 4.5% |
| FundedNext Stellar 1-Step | 8,000 | 3.00 | 2.24 | 2.83 | 0.0% |
| FundedNext Stellar 1-Step | 12,000 | 3.00 | 2.97 | 2.98 | 0.0% |
| FundedNext Stellar 2-Step | 3,000 | 2.50 | 0.00 | 0.28 | 17.0% |
| FundedNext Stellar 2-Step | 5,000 | 3.00 | 0.00 | 2.98 | 0.0% |
| FundedNext Stellar 2-Step | 8,000 | 3.00 | 3.00 | 3.00 | 0.0% |
| FundedNext Stellar 2-Step | 12,000 | 3.00 | 3.00 | 3.00 | 0.0% |
| FundingPips 2-Step | 3,000 | 0.41 | 0.00 | 0.00 | 97.3% |
| FundingPips 2-Step | 5,000 | 2.18 | 0.00 | 0.01 | 32.3% |
| FundingPips 2-Step | 8,000 | 2.97 | 0.00 | 0.51 | 1.0% |
| FundingPips 2-Step | 12,000 | 2.98 | 2.55 | 2.86 | 0.5% |
