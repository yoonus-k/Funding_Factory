# The daily loss card — plan

> **STATUS 2026-10-18: built, and twice corrected since.** The card ships, and
> two things in this document were subsequently found to be wrong about it:
> the daily line is a fixed PRICE (`day_open − allowance`), so a banked gain is
> extra room rather than a smaller allowance (`16e7fe0`); and a freshly stated
> set of books cannot move without a trade, so a snapshot that disagrees with
> them is the terminal still showing the previous account and is ignored
> (`8ff0979`, `266ac0b`). Read
> [`funding_factory_reference.md`](../../guide/funding_factory_reference.md) §4 for what it
> actually does; this is the record of why it exists.

*Written 15 Oct 2026, for review before any code is written.*

## 1. What was asked

> in the factory tab, in the now tab, we need to add like a card to show the
> daily loss — it should show the daily loss allowed for today, and if it's near
> like -3-4% for this day, the card should turn red as a warning that the daily
> loss limit is reaching, and the daily loss limit should reset at 12AM each day
> Riyadh time, so it's like monitoring purposes where we know exactly this day
> how much lost and how much left.

Monitoring. Nothing in the core of this plan sends, closes or blocks anything —
the prop side stays read-only, as it always has been.

## 2. Why this is not cosmetic — what today looked like

Attempt 15 is running. Here is its own equity, from `agent_equity`, for the
Riyadh day that began 14 Oct 21:00 UTC:

| hour (UTC) | lowest equity | lowest balance |
|---|---|---|
| 08 | 98,974 | 100,000 |
| 11 | 96,080 | 96,080 |
| **12** | **91,741** | 96,080 |
| 13 | 95,809 | 96,080 |
| 14 | 94,561 | 96,080 |
| 17 (now) | 99,535 | 96,984 |

The day opened at 100,000. The firm's daily limit on this account is **5%** — a
floor of 95,000. **Equity was 8,259 below the day's opening at 12:xx, −8.26%,
and 94,561 again at 14:xx.** Both are past the daily line, and the 91,741 low was
0.74% from the 9% max-loss floor that ends the attempt outright.

Nothing on the page said a word, because nothing on the page knows what day it
is. Right now the balance alone is 96,984 — **3,016 spent of a 5,000 allowance,
60% of the day gone** — and the Now tab shows "2.98% to max loss" as though that
were the only line that can kill this account.

The equity series is thinned at 0.25% of balance, so the true low could be ~250
worse than 91,741. That thinning is also why §5 stops relying on it.

### What a daily breach costs, in money

K is sized so that **failing at the max-loss line returns the sunk cost**:
`K = sunk / (MLL% − Λ)`. Attempt 15: sunk 600, K **68.575** per 1%.

A daily breach kills the account *before* the drawdown reaches 9%, so the hedge
has not yet returned the fee:

| killed at a total drawdown of | hedge returns | net on 600 sunk |
|---|---|---|
| 9.00% (the design) | 617 | ≈ 0 |
| 5.00% | 343 | **−257** |
| 3.02% (today's balance) | 207 | **−393** |
| 0% — a 5% day while in profit | 0 | **−600** |

So the daily limit is the one line that can make this system lose its whole
stake, and it is the only line it was not watching. That is the card's real job,
and it is why §6 Phase 3 puts one extra line on it: *net if the daily limit
kills it now*.

## 3. What already exists (most of this is wiring, not new machinery)

| piece | where | state |
|---|---|---|
| `firm.daily_loss_pct` | `firm` table | **5.0** on `FTMO-100k-Hedge` already |
| `firm.daily_reset_hour_utc` | `firm` table | **0 — wrong, see §4** |
| the day's opening balance | `prop_account.daily_start_balance` | rolled already |
| the day key | `prop_account.day_rollover_date` | rolled already |
| the roll itself | `fleet.touch_account` | runs at the firm's hour |
| which day a stamp is in | `fleet.trading_day` | done |
| room left, on the worse of balance and equity | `fleet.headroom(...)["daily"]` | done |
| a breach alert + lock | `safety.check_limits` → `DAILY_BREACH` | **never reached, see §4** |
| the prop account's balance/equity, every 5s | agent `PROP_SNAPSHOT` → `factory._apply_event` → `touch_account` | live |

The factory's prop account is fed by the agent's snapshot every five seconds, and
that call already rolls the daily anchor. The numbers exist; nothing asks for
them and nothing draws them.

## 4. Two defects to fix first

**4.1 The day rolls at the wrong hour.** `FTMO-100k-Hedge` — the firm row every
factory attempt uses — has `daily_reset_hour_utc = 0`, so its day turns over at
midnight **UTC**, which is 3AM Riyadh. `ftmo-100k` and `fundednext-100k` were
already set to **21** (= 00:00 Riyadh, UTC+3, no DST). The factory's own firm was
missed. Until this is 21, a loss taken between midnight and 3AM Riyadh counts
against the wrong day in both directions.

**4.2 `safety.check_limits` never runs for these accounts.** It is called from
the copier's sync path in `api.py`, not from the factory's heartbeat, so
`DAILY_BREACH` has never been evaluated for attempts 13, 14 or 15 — which is why
a −8.26% day passed in silence. Phase 4 decides what to do about that; the card
itself does not depend on it.

## 5. The definitions the card will use

One definition each, computed on the server, never in the browser.

* **day** — the window `[21:00 UTC, 21:00 UTC)`, labelled by `trading_day()`.
  Note the label is the *starting* date, so the window the operator calls
  "15 Oct" is keyed `2026-10-14`. The card prints the **Riyadh calendar date**
  (`utc + 3h`), never the key, or it will read a day behind your phone.
* **anchor** — `daily_start_balance`: the balance at the first snapshot after
  the roll.
* **mark** — `min(balance, equity)`, the same rule `headroom` uses. Floating
  *profit* does not buy back room the day has already spent; floating *loss*
  spends it immediately. Every firm publishing a daily rule counts it this way.
* **lost today** — `anchor − mark`, floored at 0.
* **allowance** — `anchor × daily_loss_pct/100` = 5,000 today.
* **left** — `allowance − lost`, and `left_pct` against the anchor.
* **worst today** — the lowest mark seen since the roll. This is the one that
  says whether the line has *already* been crossed, and a 0.25%-thinned chart
  series is not good enough to answer it, so Phase 1 records it exactly.
* **stale** — the age of the last prop snapshot. **A card that reads a calm
  0.0% because the agent is dead is worse than no card**; past 30s it says so
  and goes grey rather than green.

## 6. Phases

### Phase 0 — the firm's hour, and re-anchoring without losing today

`daily_reset_hour_utc = 21` on `FTMO-100k-Hedge`.

The hazard: changing the hour changes the day key, so the next snapshot sees
`day_rollover_date` ≠ the new label and **re-anchors the day to the current
balance** — today's 3,016 loss would vanish and the card would open at 0% while
the firm still counts −3%. So the same script, in one transaction:

1. sets the hour;
2. for every open factory account, recomputes the correct key for the window it
   is in, and sets `daily_start_balance` to the balance at that window's start
   taken from `agent_equity` (for attempt 15 that is 100,000 either way — the
   first snapshot of the new login — so today survives the change intact).

Rehearsed on a copy first, applied only if the before/after of all open accounts
is printed and agreed. Same shape as `ops/migrate_money_2026-10-14.py`, and a
gzip backup on the VPS before it runs.

### Phase 1 — the day's worst point, exactly (schema v26)

Two columns on `prop_account`: `day_low_equity`, `day_low_balance`, rolled
alongside `daily_start_balance` inside `fleet.touch_account` — so the low comes
from every 5s snapshot, not from the thinned chart series, and there is still
exactly one place that knows when the day turns over. Backfilled from
`agent_equity` for the current day so the card is honest the moment it ships.

### Phase 2 — the server-side answer

`factory.daily_room(conn, account)` returns one dict with every field in §5 plus
`status` (`ok` / `warn` / `danger` / `breached` / `stale` / `none`) and
`net_if_daily_kills_now` (`K × drawdown_from_start − sunk`). `state()` gains a
`"daily"` block; `/factory/state` already polls every 4s, so no new endpoint and
no new clock. `None` where the firm declares no daily rule — which is not zero
and must not render as zero.

### Phase 3 — the card

In `fsub-now`, its own strip `id="factory-daily"` directly under the header
cards, before Live pairs:

```
+- Today's loss ------------- 60% of the day's allowance used -+
|  -3,016   of 5,000 allowed          left 1,984  (1.98%)      |
|  day opened 100,000 - worst today 91,741 (-8.26%)  BREACHED  |
|  resets 00:00 Riyadh - in 3h 42m - net if it kills now -257  |
+--------------------------------------------------------------+
```

`fCard` gains a fourth `tone` argument and `.metric-card.tone-{ok,warn,danger}`
gets a tinted left border, so the colour is a class rather than inline style.
Thresholds come from `factory_policy` — new `daily_warn_pct` and
`daily_danger_pct`, defaulting to **2.5%** (amber) and **3.5%** (red) of the
anchor, with anything at or past the full allowance reading `BREACHED` in red
whatever the thresholds say. Defaults are chosen to match "near 3-4% → red" and
are editable from the policy dialog rather than hardcoded.

### Phase 4 — the alert, and the question I will not answer alone

Raising `hedge_daily_breach` through `safety.raise_alert` puts it in the Log tab
and the alert feed with everything else — cheap, and it fixes §4.2 for the
factory without touching the copier's path.

**What I am not doing without a decision from you:** acting on it. The pairing
invariant says that when one side dies the other must close, and a daily breach
*is* the prop account dying as far as the firm is concerned — but it is not
observable from the terminal, which keeps trading happily. Options, in order of
how much they assume:

1. **alert only** (recommended to start): the card goes red, the Log shows it,
   you decide.
2. **revoke the mandate**: the agent stops opening *new* pairs, existing pairs
   keep their mirror. Nothing is closed, nothing is left unhedged.
3. **close the lineage**: dead-man the open pairs and settle the attempt, as a
   max-loss breach already does.

(2) and (3) both act on a number the firm has not confirmed, and if their rule
differs even slightly from ours, (3) throws away an account that was still
alive. So: alert first, and the card will tell us within a week how often this
line is actually touched.

### Phase 5 — the tests

* `checks/factorycheck.py` group 27: the roll at 21:00 UTC, the anchor surviving
  Phase 0's hour change, the mark being the *worse* of balance and equity,
  floating profit **not** restoring room, `None` for a firm with no daily rule,
  `stale` beating `ok` when the heartbeat is old, and the thresholds crossing in
  the right order.
* `checks/pagerender.js`: the new strip renders against the live payload and
  every id it writes exists — the guard that caught the empty hedge table.
* `checks/controlcheck.py` already has the `headroom` daily cases; one more for
  the new columns.

## 7. What this will not do

* It will not touch the prop account. Read-only, as always.
* It will not change the 9% max-loss line or K. The daily limit is a *second*
  line, closer than the first, and the card says what it would cost to hit it.
* It will not change the copier fleet's behaviour. Phase 0 edits one firm row —
  the factory's own — and Phase 1 adds two columns the fleet benefits from but
  nothing else reads.

## 8. Decisions I need from you

1. **Thresholds** — amber 2.5%, red 3.5% of the day's opening, as above? Or red
   straight at 3.0%?
2. **The anchor** — the balance at the roll (what the code does today), or
   `max(balance, equity)` at the roll, which is stricter and is how FundedNext
   words it? The difference only shows when a position is open across midnight
   Riyadh.
3. **Phase 4** — alert only, or also revoke the mandate on a breach?
4. **Is 5% right for this firm?** `FTMO-100k-Hedge` says 5.0 and that is what
   the card will use. If the real account's daily rule differs, that one number
   changes everything on this card.
