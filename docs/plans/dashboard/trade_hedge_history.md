# Trade & hedge history: plan

Status: **built** (3 Dec 2026). Figures are from the live database.

## Findings

1. **The prop side is recorded but not shown.** The table reads only
   `hedge_position`, which has no prop lots, prop P&L or prop close price.

| value | where it is | coverage |
|---|---|---|
| prop lots | `factory_event` PROP_ORDER_PLACED / FILLED | 30 of 30 |
| prop SL / TP, hedge SL / TP, hedge exit | `hedge_position`, not drawn | recorded |
| prop P&L, exact: gross, commission, swap, net, close price, reason | copier `execution_close`, joined on account + ticket | 11 of 11 filled trades |
| prop P&L, approximate | `factory_event` PROP_CLOSED `profit` | 11 of 11 |
| prop close price | PROP_CLOSED `close_price` | **0 of 11**: the agent never sends it |

2. **PROP_CLOSED profit is the last floating value, not the result.** Wrong by
   up to 47.12 (ticket 292830556: -3,292.20 against a settled -3,339.32).
3. **Only the VPS has the copier.** The two-PC test has no `execution_close`,
   so there the agent must report the settled figures itself.
4. **Hedge P&L is wrong on one row.** The table adds `runon_pnl` to
   `realised_pnl`, which already contains it. 298665362 shows -249.68; the
   broker's figure is -247.22.
5. **19 of 30 rows never traded**: pending orders cancelled before filling, drawn
   as `closed` with a green 0.00. Real content: 7 hedged trades, 4 tokens.
6. **The state filter does not work**: "never traded" and "refused" match nothing
   here, and `token` is not offered.
7. `lots` mixes hedge lots and prop lots. Tokens stay `token` after closing.
   SL/TP is the last value, so the opening stop and R are lost.

## The table

One row per trade, grouped header, prop and hedge read left to right:

| TRADE | PROP | HEDGE | RESULT |
|---|---|---|---|
| closed, account, stage, symbol | side, lots, in -> out, SL / TP, net P&L, R, exit | side, lots, in -> out, SL / TP, net P&L | combined, offset, status |

* **net** is after commission and swap on both sides. A missing figure is a dash,
  never 0.00. An approximate one is marked `~`.
* **offset** = hedge gross / prop gross, beside the plan (`K*100/start`).
* **combined** = prop net + hedge net. Label it clearly: evaluation money is not
  cash, so it is a tracking figure and never enters the bankroll.
* **status**: open, hedged, token, refused, never filled, unmeasured.

Same seven trades, as it would read:

| ticket | prop lots | prop net | exit | hedge lots | hedge net | offset | plan |
|---|---|---|---|---|---|---|---|
| 298665362 | 1.44 | +2,487.16 | closed by hand | 0.14 | -248.20 | 9.91% | 9.44% |
| 294839030 | 2.16 | +5,080.27 | TP | 0.13 | -314.78 | 6.16% | 6.27% |
| 294310264 | 0.78 | -1,252.01 | SL | 0.04 | +61.14 | 4.92% | 6.22% |
| 293793592 | 1.96 | -3,577.37 | SL | 0.12 | +218.81 | 6.16% | 6.22% |
| 293291957 | 1.00 | +483.77 | closed by hand | 0.06 | -34.79 | 7.01% | 6.22% |
| 293036044 | 1.51 | -2,235.15 | closed by hand | 0.09 | +127.51 | 5.76% | 6.22% |
| 292830556 | 1.24 | -3,347.04 | SL | 0.07 | +189.51 | 5.69% | 6.22% |

**Above:** cards for trades (hedged / token / unhedged), prop net, hedge net, offset
against plan. They follow the filters.

**Filters:** account, stage, symbol, status, dates. Never-filled orders and tokens
hidden by default, with a count ("19 never-filled hidden").

**Row click:** both legs in full, SL/TP history, partial closes, basis, K, costs,
latency, tickets, notes, and the source of each P&L.

**Phone:** the row becomes a two-line card.

## Build (all four done; no migration was needed, the prop leg is read from stored events)

1. **Correct what is shown.** Drop the double count; dash instead of 0.00; real
   statuses. (Findings 4-6.)
2. **Server.** A `GET /factory/trades` endpoint with filters, paging and totals,
   off the 2-second `/factory/state` payload. Prop leg: `execution_close`, then
   agent-settled, then PROP_CLOSED marked `~`. No migration; history fills in.
3. **Table, cards, filters, row detail**, Arabic included.
4. **Agent.** On close, read the prop deal history (investor password is enough)
   and report net, commission, swap, close price, reason. Retry until the closing
   deal files, without delaying the hedge close. Migration for the stored prop
   columns, plus the opening SL/TP. Both PCs need a restart.

Steps 1-3 complete production. Step 4 is what makes the two-PC test exact.

## Acceptance

* The seven rows above match to the cent, and totals equal the sum of the rows.
* Two accounts with the same ticket stay separate.
* Open, token, refused, never filled, partial close, unmeasured each tested.
* One test trade per PC matches MT5 on both sides.
* Opened in a browser on desktop and phone before deploying.
