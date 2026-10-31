# The hedge gate — a READY / BLOCKED light on the header strip

**27 October 2026.** A single traffic light in the Funding Factory header that
answers one question, continuously:

> **Can the next prop trade actually be hedged, right now?**

…with every factor that decides it shown beside the light, each with its own
state, so a red light is never a mystery.

---

## 1. What I was asked to confirm, and what I found

### 1.1 Exness really does cut leverage around news — and the mechanism matters

**Confirmed.** Exness's own commodities page states that new XAU and XAG
positions are capped at **1:200** around high-impact news, **from 15 minutes
before the release to 5 minutes after**. Two further restrictions turned up
alongside it:

| Window | Cap | Source |
|---|---|---|
| High-impact news, T−15min → T+5min | **1:200** on new XAU/XAG | Exness commodities page (official) |
| 30 min before the daily break | **1:1000** on new XAU (increased margin) | Exness commodities page (official) |
| ~3h before Friday close, ~1h after Monday open | 1:200 on new gold positions | third-party review, **not confirmed** |
| Post-release tail: 5 min vs 90 seconds | — | sources disagree, **unresolved** |

**Now the arithmetic, on your actual account.** One lot of XAUUSD is 100 oz; at
$4,057 that is **$405,700 of notional**.

| Leverage | Margin for 1.00 lot |
|---|---|
| 1:2000 (your account now) | **$202.85** |
| 1:1000 (daily-break window) | $405.70 |
| **1:200 (news window)** | **$2,028.50** |

The live hedge account has **$1,159.64 of free margin.**

> **Inside a high-impact news window this account cannot open a 1.00-lot hedge
> at all.** It cannot open 0.6 lots. The absolute ceiling at 1:200 is about
> **0.57 lots** — and today's prop trade needed 1.00.

The margin figure the account is carrying right now — equity $1,362.48 minus
free margin $1,159.64 = **$202.84** — matches the 1:2000 column almost exactly,
which independently confirms the account is on ~1:2000 today.

**And this is not a soft failure.** A margin-rejected hedge is a failed send,
and per finding **F2** of the edge-case audit a failed send writes
`pair.state = "refused"`, which is not in `LIVE_STATES`, so `PairGuard` never
revisits it. **The prop trade stays unhedged for the rest of its life.** News
periods are therefore not merely a degraded window — they are the single most
likely way to produce a permanently naked prop position.

> **FIXED, 30 Oct 2026.** `LIVE_STATES` is now
> `("pending", "open", "closing", "unhedged")`. A send that fails for a reason
> that can change — a requote, a busy server, a shut venue, not enough margin
> this minute, and since 1 Nov also `10015 INVALID_PRICE` / `10016
> INVALID_STOPS` — writes **`unhedged`**, which is live, and `PairGuard`
> branch 3b retries the open on a 0.25s→60s ladder. `refused` is reserved for
> answers that will not change: no mandate, the wrong account, an unmapped
> symbol, a size over the ceiling, an invalid volume.

### 1.2 But "leverage below 1:2000" is the right instinct and the wrong instrument

Your proposed test was *"the leverage in the hedge account dropped below
1:2000"*. The instinct is correct; the measurement will not see it.

Exness does not change `account_info().leverage` during a news window. It raises
the **margin requirement on the symbol**. The account keeps reporting 2000 while
a new gold position silently costs ten times the margin. A check that reads the
account's nominal leverage will sit green through every single news window.

**The measurement that actually sees it** is to ask the terminal what the order
you are about to send would cost, right now:

```python
need = mt5.order_calc_margin(mt5.ORDER_TYPE_SELL, "XAUUSDr", lots, price)
# compare against account_info().margin_free
```

`order_calc_margin` returns the requirement **under whatever rule is in force at
this instant** — news restriction, daily break, weekend rule, or a rule Exness
introduces next year that nobody told us about. It is the same doctrine the
codebase already applies everywhere else: **ask the broker, do not read the
record** (`_leg_is_resting`, `_tolerance`, `_contract_size`).

So both checks ship, and they answer different questions:

* **`order_calc_margin` vs `margin_free`** — *can this hedge be placed?* This is
  the blocking check.
* **nominal leverage < 1:2000** — *has the account's own setting changed?*
  Catches a broker-side change, an account-type migration, or an Exness
  leverage-tier reset. A warning, not a block.

> ### ⚠ SUPERSEDED, 28–30 Oct 2026 — the paragraph above is wrong
>
> **`order_calc_margin` is a LOCAL formula and cannot see a server-side rule
> at all.** The terminal reads the symbol specification and the account
> leverage and divides for itself. On this broker `margin_initial` is 0.0, so
> it reduces to `notional / account_leverage` and returns the account tier for
> ever.
>
> Measured on the live float at 17:59 UTC on 28 Oct, one minute before an FOMC
> release: **a flat 1:2000 at every size from 0.01 to 5 lots.** The row built
> on this claim reported "matches the account tier" from inside the very
> window it was written to catch.
>
> It cost three wrong versions of the dashboard before it was measured rather
> than reasoned about:
>
> 1. inverting `order_calc_margin` — pinned to the account tier by construction;
> 2. asserting Exness's published 1:200 news cap — **disproved by a real fill
>    inside the window**: 28 Oct 18:27:39 UTC, 0.35 lots, 141,268 notional,
>    70.63 margin. 1:2000. A published rule is not a reading;
> 3. a single `order_check` — which returns the **account's total margin after
>    the order**, netted against open positions when `margin_hedged = 0`. With
>    a BUY 0.35 open, `SELL 0.35` answered 0.00. Taking that as the order's
>    cost made the gate report **1:3080**, a leverage above the account's own
>    tier, which is impossible and is what gave it away.
>
> **What ships instead:** the *marginal* margin of one lot, measured on the
> server — two `order_check` calls a lot apart, both clear of open volume. The
> difference is the server's own per-lot rate under whatever rule is in force,
> and `MarginQuote.source` says whether the answer came from the server
> (`order_check`) or fell back to the local formula. The broker's accept/refuse
> verdict is asked separately at the size that would really be sent, because a
> "no money" on a 2-lot probe says nothing about a 0.07-lot hedge.
>
> Verified live: `margin 14.34, source server, accepted True, notional
> 28,677.70, implied 1:2000, tier 1:2000`.
>
> See `Mt5Session.margin_quote` for the measurements, and
> `edge_case_audit_2026-10-27_resolution.md`.

### 1.3 The news calendar is live and usable — but it is filtered for the wrong broker

The feed is healthy: last refresh **2026-10-27T17:00:15, status ok**, 1,128
events on the calendar with real impact grading (123 high, 139 medium, 843 low,
23 holiday).

The existing `news.Guard` is complete and good — merged windows, lead/tail,
staleness detection, operator overrides. But it is configured for the **prop
firm's** rule, not the hedge broker's:

```
news_guard_enabled   = 1
news_block_lead      = 15 min
news_block_tail      = 10 min
news_restricted_only = 1
news_instruments     = ["USD + US Indices + XAUUSD + DXY"]
```

`news_restricted_only = 1` keeps only rows the feed tags as FundedNext-restricted
(96 of them). **Exness's margin rule does not care what FundedNext restricts.**
There are **54 high-impact events with `restriction = 0`** on the calendar — every
one of them will cut your gold leverage to 1:200 and none of them is visible to
the current guard.

So: **one calendar, two questions.**

| Question | Filter | Window | Effect |
|---|---|---|---|
| May the *prop* account trade? | `restriction = 1`, firm's instruments | policy lead/tail | existing fleet guard, unchanged |
| Can the *hedge* be placed? | `impact IN (high, medium)`, USD/XAU-relevant | **T−15 → T+5** (Exness) | **new** — the gate below |

The hedge window should be driven by its own settings, defaulted to Exness's
published numbers, and widened by a safety margin because the post-release tail
is unresolved between sources (I would ship T−20 → T+10 and tune down later).

---

## 2. Every factor that should move the light

Grouped by what they are about. **BLOCK** means a hedge sent now will fail or be
wrong. **WARN** means it will work but something needs attention.

### A. Hedge broker capacity — the new ones

| # | Factor | Threshold | Source | Level |
|---|---|---|---|---|
| A1 | **Margin for the next hedge exceeds free margin** | `order_check`, differenced a lot apart — NOT `order_calc_margin`; see the correction in §1.2 | agent probe, every heartbeat | 🔴 BLOCK |
| A1b | **The broker would refuse the order outright** | `order_check` retcode at the real size. Drawn only when the answer is NO — an order can be priced perfectly and still be declined, which `order_calc_margin` has no verdict to report | agent | 🔴 BLOCK |
| A2 | Headroom thin | need > 50% of free margin | same | 🟠 WARN |
| A3 | **Nominal leverage below 1:2000** | `account_info().leverage < 2000` | agent, new field | 🟠 WARN |
| A4 | **Margin level near stop-out** | `equity / margin * 100 < 300%` | agent, derived | 🟠 WARN (🔴 below 150%) |
| A5 | **The book is past what the float can carry** | `open_hedge_lots > capacity_lots`, where capacity = `equity × share ÷ (excursion × $-per-$1-per-lot)` | server, audit F1 | 🔴 BLOCK (🟠 when one more prop lot would cross it) |

A5 is finding **F1** of the edge-case audit and belongs here: at $1,362 of
equity, a 1.00-lot hedge is liquidated by **$13.62** of gold. This gate is the
natural home for that check.

### B. News

| # | Factor | Threshold | Source | Level |
|---|---|---|---|---|
| B1 | **Inside an Exness leverage window** | high/medium impact, T−20 → T+10 | `news.Guard`, new filter | 🔴 BLOCK |
| B2 | **Window approaching** | next qualifying event within 60 min | same | 🟠 WARN, with a countdown |
| B3 | **Calendar stale or last refresh failed** | `news_last_refresh` > 6h, or status ≠ ok | `meta` | 🟠 WARN — *we cannot see* is not *it is clear* |
| B4 | Prop firm's own restricted-news window | existing fleet rule | existing guard | 🟠 WARN (prop-side concern) |

### C. Session and venue

| # | Factor | Threshold | Source | Level |
|---|---|---|---|---|
| C1 | **Hedge symbol not fully tradable** | `symbol_info.trade_mode != FULL` | agent | 🔴 BLOCK |
| C2 | **Market shut / stale quote** | last tick older than ~60 s | agent | 🔴 BLOCK |
| C3 | Daily break approaching | within 30 min of the break | clock + config | 🟠 WARN (1:1000 applies) |
| C4 | Friday close approaching / Monday open | ~3 h / ~1 h | clock | 🟠 WARN (unconfirmed rule) |

### D. Agents, terminals and the link

| # | Factor | Threshold | Source | Level |
|---|---|---|---|---|
| D1 | **Either agent not reporting** | heartbeat older than `node_stale_seconds` | existing preflight | 🔴 BLOCK |
| D2 | **Hedge terminal cannot trade** | `trade_allowed = false` | existing preflight | 🔴 BLOCK |
| D3 | Prop terminal is NOT read-only | `trade_allowed = true` on prop | existing preflight | 🟠 WARN |
| D4 | **Hedge terminal on the wrong login** | `broker_login != configured` | agent `_wrong_account` | 🔴 BLOCK |
| D5 | Control host unreachable from the agent | mandate fetch failing | agent facts | 🟠 WARN |
| D6 | Outbox backlog | `outbox_unsent > 50` | heartbeat | 🟠 WARN |

### E. Mandate and sizing

| # | Factor | Threshold | Source | Level |
|---|---|---|---|---|
| E1 | **Mandate unusable** | expired, revoked, stood down, K = 0 | existing preflight | 🔴 BLOCK |
| E2 | **Mandate lineage ≠ live lineage** | ids differ | existing preflight | 🔴 BLOCK |
| E3 | **Symbol unmapped or unresolved** | prop symbol not in map, or no spec | existing preflight | 🔴 BLOCK |
| E4 | Next hedge would exceed the lot ceiling | `lots > min(max_hedge_lots, capacity)` | server | 🟠 WARN |

### F. Current system state

| # | Factor | Threshold | Source | Level |
|---|---|---|---|---|
| F1 | **A prop position is open and unhedged right now** | `_check_naked` alert live | server | 🔴 BLOCK |
| F2 | **A pair failed to hedge and was never retried** | any pair in `refused`/`unhedged` with a live prop leg | server | 🔴 BLOCK |
| F3 | Mirror drift unresolved | `PairGuard` back-off active | agent facts | 🟠 WARN |
| F4 | Live pair with no hedge stop | `hedge_sl IS NULL` on a live pair | server (audit F5) | 🟠 WARN |
| F5 | Daily loss line breached | existing `hedge_daily_breach` | server | 🟠 WARN — monitoring only, never an action |
| F6 | **Shadow mode** | `execute = 0` | policy | 🔵 its own colour — *not live*, not *blocked* |

F6 deserves its own state rather than being folded into green or red. "Shadow"
is a deliberate, correct configuration; painting it red teaches you to ignore
red, and painting it green is the exact failure `preflight`'s docstring warns
about — *"a green tick next to 'nothing reaches a broker'"*.

---

## 3. What the header looks like

Four states, not two. Each factor group gets a chip beside the light with its
own dot, so the summary never hides the reason.

```
┌──────────────────────────────────────────────────────────────────────────┐
│ ● Funding Factory   HEDGING READY                                   [⚙]  │
│   #25 · fundednext-100k · funded                                         │
│   ●margin  ●leverage  ●news  ●session  ●agents  ●mandate  ●symbol  ●pairs│
└──────────────────────────────────────────────────────────────────────────┘
```

Blocked, with the reason on the line itself:

```
┌──────────────────────────────────────────────────────────────────────────┐
│ ● Funding Factory   BLOCKED · news in 4 min — gold margin goes to 1:200  │
│   #25 · fundednext-100k · funded                                         │
│   ●margin  ●leverage  ○news  ●session  ●agents  ●mandate  ●symbol  ●pairs│
└──────────────────────────────────────────────────────────────────────────┘
```

| State | Colour | Words | Means |
|---|---|---|---|
| ready | 🟢 green | **HEDGING READY** | every blocking factor passes |
| degraded | 🟠 amber | **READY · <n> warnings** | it will hedge, but something needs you |
| blocked | 🔴 red | **BLOCKED · <reason>** | a hedge sent now fails or is wrong |
| shadow | 🔵 blue | **SHADOW** | deliberately not sending |

Rules for the strip:

* **The chips are always visible**, not only when something is wrong. A row of
  green dots is how you learn what the row looks like when it is healthy, which
  is what makes one black dot legible at a glance.
* **The headline names the single worst blocker**, with its countdown or number
  — `news in 4 min`, `margin 2,028 needed, 1,160 free`, `prop agent silent 94s`.
  Never a generic "blocked".
* **Clicking a chip opens that factor's detail**: current value, threshold, and
  *the fix*, reusing the `fix` field `preflight` rows already carry.
* **Separate from the Phase-0 readiness badge.** The strip currently shows
  `r.ready` — *"basis is tight enough and the ledger agrees — ready to leave
  shadow mode"*. That answers a question about the **experiment**. This one
  answers a question about the **next five seconds**. `preflight`'s docstring is
  explicit that conflating them is a mistake; the readiness sentence moves to
  the second line or into the ⚙ panel.

---

## 4. Implementation plan

### Phase 1 — the agent can see the broker (half a day)

`Prop_Hedge/prop_hedge/`

1. **`mt5/session.py`** — add to `AccountInfo`: `leverage: int`,
   `margin: float`. Add a method:

   ```python
   def margin_for(self, symbol: str, side: Side, lots: float) -> float | None:
       """What the broker would charge for this order RIGHT NOW.

       Not derived from the account's nominal leverage: Exness restricts gold
       by raising the MARGIN REQUIREMENT, and `account_info().leverage` keeps
       reporting 2000 the whole time. This asks the terminal, so it sees the
       news window, the daily break and any rule nobody told us about.
       """
   ```

   …wrapping `order_calc_margin`. Mirror it in `FakeSession` with a settable
   multiplier, so a test can simulate a news window.

2. **`roles/hedge.py` `facts()`** — add `leverage`, `margin_level`,
   `margin_free`, `margin_for_one_lot`, `symbol_trade_mode`, `tick_age_s`.

3. **`roles/hedge.py` `_open()`** — a pre-send margin check: if
   `margin_for(...) > margin_free * safety_share`, refuse **with a retryable
   state**, not `refused`. This is where audit F2's fix lands; the gate reports
   the condition, and the agent stops burning the trade on it.

### Phase 2 — the server decides (one day)

`wwa_simulator/wwa/live/`

4. **`news.py`** — add a second filter alongside the firm rule:

   ```python
   def hedge_window(conn, policy, at=None) -> Guard:
       """The window the HEDGE BROKER imposes, which is not the prop firm's.

       Exness caps new XAU/XAG at 1:200 from 15 minutes before a high-impact
       release to 5 minutes after, regardless of what the prop firm restricts.
       There are 54 high-impact events on this calendar with restriction=0 --
       every one cuts the leverage and none is visible to the fleet guard.
       """
   ```

   New settings on `factory_policy`, defaulted to Exness's published numbers
   with a margin for the unresolved tail: `hedge_news_lead_minutes = 20`,
   `hedge_news_tail_minutes = 10`, `hedge_news_min_impact = "medium"`.

5. **`factory.py` `preflight()`** — add the rows from §2 that are not already
   there (A1–A5, B1–B3, C1–C4, D4, D6, E4, F2–F4), each with its real threshold
   and a `fix` string. Replace the hardcoded `capacity` row — which today passes
   unconditionally — with a real comparison.

6. **`factory.py` `state()`** — add a compact `hedge_gate` block so the header
   gets the light on the existing 4-second poll without a second request:

   ```python
   "hedge_gate": {"state": "ready|degraded|blocked|shadow",
                  "headline": "news in 4 min - gold margin goes to 1:200",
                  "groups": [{"key": "news", "state": "bad",
                              "label": "news", "detail": "...", "fix": "..."}]}
   ```

   Group the preflight rows into the eight chips; a group takes its worst row.

### Phase 3 — the strip (half a day)

7. **`web/dashboard.html`** — render the light, the headline and the chip row
   from `d.hedge_gate`; click a chip for detail + fix. Move the Phase-0
   readiness sentence to the second line.

8. **`Prop_Hedge/prop_hedge/gui/app.py`** — the same strip on the Cockpit page,
   from `/factory/preflight`, so the setup window and the dashboard answer
   identically. Two screens that disagree about whether you are hedged is worse
   than one screen.

### Phase 4 — make it earn its place

9. **A critical alert when the gate goes blocked while a prop position is
   open.** A light nobody is looking at is not a control. This is the one that
   reaches Telegram.
10. **A warning 20 minutes before a known news window**, so there is time to
    close or size down rather than discovering it at the release.
11. **Record every gate transition** in `audit_log`, so "why was that trade not
    hedged" is answerable afterwards.

### Tests

* `checks/factorycheck.py` — a group that drives each factor to bad and asserts
  the gate's state, headline and chip states.
* `tests/test_hedge_role.py` — the pre-send margin check, with the fake's
  multiplier simulating a 1:200 window.
* A news test asserting a `restriction = 0` high-impact event **blocks the hedge
  gate** while leaving the fleet guard alone — the exact distinction in §1.3.

---

## 5. What this does not do

* **It does not stop the trader.** The prop side is read-only and always will
  be. A red light says *your next prop trade will not be hedged*; acting on it
  is yours.
* **It does not close anything.** Same rule as the daily-loss guard: monitoring
  only, no actions.
* **It does not replace the alerts.** The light is the glanceable summary; the
  critical alerts remain the thing that reaches you when you are not looking.

---

## 6. One open question for you

Exness's post-release tail is **5 minutes** on their own commodities page and
**90 seconds** according to two third-party reviews, and the weekend rule
(1:200 from ~3 h before Friday close) appears only in a secondary source. I have
planned the defaults wide (T−20 → T+10) because being blocked for ten unneeded
minutes costs nothing and being unblocked for one real minute can cost a
permanently unhedged trade.

Worth confirming against your own account's contract specifications in MT5
before we tune the numbers down — and in any case **A1 (`order_calc_margin` vs
free margin) is the check that does not depend on getting the rulebook right**,
which is why it is the blocking one and the news window is a forecast of it.

---

## Sources

- [Exness — Commodity trading](https://www.exnessbank.com/commodities/) — the 1:200 news cap (T−15 → T+5) and the 1:1000 daily-break rule
- [Exness Help Centre — Commodities](https://get.exness.help/hc/en-us/articles/17854173039388-Commodities)
- [Exness Leverage 2026: Unlimited Leverage, Maximum Leverage & Margin Requirements Explained](https://fx-review-x.com/exness-leverage/)
- [Exness Unlimited Leverage: Rules, Limits and Margin](https://fxrecap.com/top-broker/exness-review/leverage)
- [Trade Gold (XAUUSD) on Exness: Spreads, Leverage, Hours](https://fxrecap.com/top-broker/exness-review/trade-gold)
- [Exness Margin Requirements — Full Breakdown for Traders](https://scribehow.com/page/Exness_Margin_Requirements__Full_Breakdown_for_Traders__y7X_nHcSRPWKLNazvojFiQ)
