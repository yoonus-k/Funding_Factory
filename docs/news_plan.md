# The news guard — plan

**Status: BUILT, and shipped OFF (`news_guard_enabled = 0`).** Live schema v18.
The six open questions in §11 were answered as recommended: fleet-wide, 15/10/10,
flatten on, restricted-only with no impact floor, FTMO's calendar for both firms,
and `news_event` surviving `system_reset`. `checks/controlcheck.py` covers it
(239 checks). The one thing this document got wrong is recorded in §12.

A fleet of prop evaluations is not allowed to trade a restricted news release, and
the one this fleet actually trades — XAUUSD — sits under the single most violent
tag on the calendar. This is the plan for a guard that stops the fleet copying
into a release, gets it *out* of anything it is already holding, and says on a
page exactly when the next one is.

---

## 1. What the source actually gives us

```
GET https://gw2.ftmo.com/public-api/v1/economic-calendar
      ?dateFrom=2026-08-18T00:00:00%2B00:00
      &dateTo=2026-08-25T23:59:59%2B00:00
      &timezone=UTC
```

Public, no auth. `{"view": {...}, "items": [...]}`. Measured over eight weeks
(619 events):

```json
{
  "title": "Non-Farm Employment Change",
  "impact": "high",
  "instrument": "USD + US Indices + XAUUSD + DXY",
  "restriction": true,
  "eventType": "normal",
  "date": "2026-07-02T15:30:00+03:00",
  "forecast": "114 K", "previous": "172 K", "actual": null,
  "youtubeLink": "...", "articleLink": "..."
}
```

| field | vocabulary observed |
|---|---|
| `impact` | `low` (75%) · `medium` · `high` |
| `instrument` | `USD` `EUR` `GBP` `JPY` `CAD` `AUD` `CNY` `NZD` `CHF` · `DAX` `NATGAS` `Crude Oil` · **`USD + US Indices + XAUUSD + DXY`** · `All` |
| `restriction` | `true` on 65 of 619 |
| `eventType` | `normal` · `all-day` |

Six things the data says that the design has to answer:

1. **`restriction: true` is FTMO's own restricted-news flag, and it is applied by
   TIME, not by importance.** On 2026-08-17 it flags CAD CPI (high) *and*
   "Foreign Securities Purchases" (low) — because they share 15:30. So
   restricted-only already sweeps up the small events that ride alongside a big
   one, and adding an `impact >= high` floor on top would *undo* that.
2. **`USD + US Indices + XAUUSD + DXY` is the tag that matters here**, and it is
   rare and clean: 10 events in 8 weeks, every one `high`, every one restricted —
   NFP, CPI, FOMC Statement, Federal Funds Rate, FOMC Minutes, Advance GDP.
3. **Events cluster minutes apart.** 15:30 and 15:32 on 2026-08-17 are one news
   storm. Two ±10-minute windows treated separately leave a two-minute trading
   gap in the middle of it. **Windows must merge.**
4. **There is no id.** `(date, title, instrument)` is unique across all 619 rows;
   `(title, date)` is not — CAD and USD both publish "Trade Balance" at 15:30.
5. **Rows mutate.** `actual` fills in after the release; `forecast` gets revised.
   Ingest is an upsert, not an insert.
6. **The range is capped.** 14 days works, 21 returns
   `{"errorCode":"DATE_RANGE_VIOLATED"}`. Poll a 14-day window.

`timezone=UTC` is honoured and returns `+00:00` offsets.

---

## 2. The shape

One new module, one new table, seven new policy columns, one new gate, one new
tab. **No EA change and no recompile** — see §5, which is the single biggest
reason to build it this way.

```
tradesync/live/news.py        the rule, once
  refresh()             fetch + ingest + stamp        <- systemd timer / button
  ingest(conn, items)   parse + upsert                <- what the checks drive
  selected()            which events black out
  windows()             merged blackout intervals
  state()               the one answer everything reads
  flatten()             withdraw delivered decisions
```

### 2.1 Schema — live **v18**

```sql
CREATE TABLE news_event (
    news_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source       TEXT NOT NULL,          -- 'ftmo' | 'manual'
    at_utc       TEXT NOT NULL,          -- the release, normalised to UTC
    title        TEXT NOT NULL,
    instrument   TEXT NOT NULL,
    impact       TEXT NOT NULL,          -- low | medium | high
    restriction  INTEGER NOT NULL,
    event_type   TEXT NOT NULL,          -- normal | all-day
    forecast     TEXT, previous TEXT, actual TEXT,
    article_url  TEXT,
    -- the operator's own hand. A refresh never touches these two.
    ignored      INTEGER NOT NULL DEFAULT 0,
    ignore_note  TEXT,
    -- provenance
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    withdrawn_at TEXT,                   -- upstream stopped listing it
    UNIQUE (source, at_utc, title, instrument)
);
CREATE INDEX ix_news_at ON news_event(at_utc);

ALTER TABLE routing_decision ADD COLUMN withdrawn_at     TEXT;
ALTER TABLE routing_decision ADD COLUMN withdrawn_reason TEXT;
```

`fleet_policy` gains eight columns, all listed in `LIVE_POLICY_COLUMNS` so a
policy edit from the browser cannot silently reset them:

| column | default | |
|---|---|---|
| `news_guard_enabled` | **0** | ships OFF, like every other back-ported firm rule |
| `news_flatten_enabled` | 1 | block-only is a legitimate setting; closing early costs money |
| `news_block_lead_minutes` | 10 | stop routing this far before the release |
| `news_block_tail_minutes` | 10 | and resume this far after |
| `news_flatten_lead_minutes` | 10 | close what is open this far before |
| `news_restricted_only` | 1 | only events the firm itself flags |
| `news_instruments` | `["USD + US Indices + XAUUSD + DXY"]` | JSON array; `[]` = every instrument |
| `news_calendar_max_age_minutes` | 180 | past this the calendar is stale — see rule 10 |

No `news_min_impact`. See §1.1 — an impact floor undoes the restricted flag's own
time-grouping. If it turns out to be wanted it is one more column.

**A manual blackout is a `news_event` row with `source='manual'`**, not a second
table. It reuses the merge, the filter, the display and the audit for free.

### 2.2 `news.state()` — the one answer

```python
{"enabled": bool,
 "phase": "clear" | "pre_flatten" | "blocking" | "blackout" | "post",
 "in_blackout": bool, "flatten_now": bool,
 "window": {"from": ..., "to": ..., "flatten_at": ..., "events": [...]} | None,
 "next":   {"at": ..., "title": ..., "instrument": ..., "impact": ...,
            "block_at": ..., "flatten_at": ..., "in_seconds": int} | None,
 "stale": bool, "last_refresh": ..., "source_status": ...}
```

It runs on **every** `/slaves/poll` — five terminals at 500 ms, so ten times a
second — so it is one indexed range query over `news_event` plus arithmetic on a
policy row the caller already holds. Nothing else.

---

## 3. Where it bites — three touch points, no more

**1. `router.evaluate` gains a gate, second in the order:**

```
halted -> NEWS BLACKOUT -> node unbound -> node stale -> account closed
       -> routing locked -> awaiting recon -> not seated -> ladder -> duty cycle
       -> daily loss room -> fail-line proximity
```

Second because it is fleet-wide and it is not the account's fault — the same tier
as the kill switch. `SKIP_NEWS_BLACKOUT = "news_blackout"`,
`REASON_LABEL[...] = "news blackout"`. `evaluate` takes it as a parameter the way
it takes `halted`, so it stays a pure function and `forecast()` passes the same
value — the ghost column then shows the blackout before it happens, which is
exactly the question you ask when you are looking at that column.

**2. `router.routed_instructions` gains `AND d.withdrawn_at IS NULL`.**

That one clause is the flatten. The slave EA already closes a position whose
master ticket is absent from both lists twice running (`CheckForClosedTrades`,
`CLOSE_CONFIRM_POLLS = 2`) and already deletes a pending order whose master
ticket has left `/orders/pending` (`CheckForDeletedOrders`). Withdrawing the
decision makes the ticket vanish from that node's lists and the terminal does the
rest, within about one second, using its own market close at its own price.

**3. `tradesync/viz/palette.py: GHOST_BY_DESIGN` gains `news_blackout`.** A rest for
news is by design, not a fault, so the ghost cell draws dark grey rather than
wearing the amber stroke that means a terminal is dead.

---

## 4. The clock — and why there isn't one

**The API process has no scheduler and this must not add one to a request
handler.** Two clocks, each doing one job:

- **The fleet's own poll is the blackout clock.** `/slaves/poll`,
  `/trades/active`, `/orders/pending` and `/slaves/sync` each call
  `news.state()`, and call `news.flatten()` when `flatten_now` is true, before
  building their answer. Withdrawal is therefore real-time to within a second and
  needs nothing scheduled. `flatten()` is idempotent and writes only when there
  is something to withdraw, so the steady-state cost is one SELECT returning
  nothing.
- **A systemd timer is the calendar clock.** `tradesync-news.timer`,
  `OnCalendar=*:0/30`, running `fleetctl.py news refresh`. `deploy.sh` already
  writes exactly this shape for `tradesync-backup.timer`, so it is four lines
  beside an existing pattern. Plus a `↻` button and `POST /control/news/refresh`.

**Never fetch from inside a poll handler.** An outbound HTTPS call with a 5 s
timeout, sitting in the path five terminals hit ten times a second, is how you
wedge the copier — and the failure mode is the copier going quiet, which is the
one thing this system must not do silently.

**If every terminal is offline when a flatten is due, nothing closes.** That is
raised as a **critical** alert (`news_flatten_stranded`) naming the account and
the ticket, from `/slaves/sync` and on `/admin/status`. It is not pretended away.

---

## 5. Rules — the ones that will be got wrong

These are the design, not commentary on it.

**1. THE BLACKOUT GATES ENTRY AND THE FLATTEN, NEVER AN EXIT.** A master close, a
master SL/TP modification, a stop-out and a closed-deal report all pass during a
blackout untouched. This repository has already shipped this bug twice — the
signal TTL dropping delivered tickets and closing live positions, and the
pending-order race reading absence as a close — and both times the lesson was
that "do not start" and "do not continue" are different questions. The withdrawal
is an explicit, recorded act on a named decision; it is never a side effect of a
filter.

**2. A FLATTEN IS FINAL FOR THAT SIGNAL.** Once withdrawn, the ticket never
returns to that node — not when the window clears, not while the master still
holds the position. Re-entering would buy back at a post-news price against a
stop computed for a pre-news structure, sized fresh off a balance that has since
moved: a different trade wearing the master's old ticket. The master's *next*
signal routes normally.

**3. A PENDING ORDER IS WITHDRAWN, NOT LEFT TO TRIGGER.** This is the case that
actually breaks the firm's rule — an order resting across the release fills
*inside* the restricted window, which is precisely what "no news trading" means.
A withdrawn pending order becomes `execution.status = 'cancelled'`, which live
schema v14 already means exactly: it keeps its place in the record, draws no
cell, enters no P&L, and raises no duplicate-entry banner.

**4. BLOCK EARLIER THAN YOU FLATTEN.** With `block_lead == flatten_lead`, a trade
entered one second before the boundary is flattened one second later, paying
spread and commission for nothing. `block_lead = flatten_lead + 5` avoids it
entirely. Shipped at 10/10 because that is what was asked; the argument goes in
the tab's help text so the setting explains itself.

**5. THE NEWS GUARD IS NOT THE KILL SWITCH.** It must never call `db.set_halt`.
`tradesync/live/db.py` says in as many words that a halt which clears itself is worse
than no halt, because you believe you have one. A news blackout clears itself by
design. Separate gate, separate word, reported separately on `/admin/status` and
`/health`.

**6. THE FIRM'S PUBLISHED RULE IS A FLOOR, NOT THE SETTING.**
`firm.news_blackout_minutes` already exists and is the firm's own number. The
operating window is the policy's job — the identical split as
`firm.daily_loss_pct` versus `policy.daily_proximity_pct`, and for the identical
reason: writing your preference into the firm row has the system reporting a rule
the firm does not hold you to. Effective lead and tail are
`max(policy, firm)` **per account**, because this fleet already carries two firms
that may publish different numbers.

**7. STORE UTC, DISPLAY BOTH.** Ask the API for `timezone=UTC`, store UTC, render
the operator's local time with the UTC beside it. `firm.daily_reset_hour_utc` is
the standing proof in this repo that an unlabelled hour is a bug waiting for a
boundary.

**8. EVERY EVENT IS STORED; THE FILTER DECIDES WHAT BLACKS OUT.** About 620 rows
per eight weeks. Storing only the matches would mean a filter change needs a
re-fetch, history you cannot re-read, and a News tab that can never show what it
*ignored* — which is the half you check when a release moved the market and
nothing stopped.

**9. ALL-DAY EVENTS DO NOT BLACK OUT.** `eventType = 'all-day'` is a bank holiday
or an OPEC meeting; there is no release minute to sit either side of. Listed on
the tab, excluded from windows.

**10. A STALE CALENDAR WARNS; IT DOES NOT STOP THE FLEET.** Stored events do not
decay — Friday's NFP is still Friday's NFP. What staleness risks is an event
*added* or *moved* upstream. So: a `warning` alert past
`news_calendar_max_age_minutes`, and a `critical` one if we hold no future event
at all. Failing closed here would let one flaky outbound request stop a working
fleet, which is a worse trade than the one it prevents.

**11. WINDOWS MERGE.** 15:30 and 15:32 are one blackout. Overlapping or touching
intervals are unioned before anything reads them.

**12. THE MASTER IS NOT GATED.** The trader places what they place; this decides
what the *fleet* copies. Blocking the master is not ours to do and would need a
change to an EA on a laptop this system does not control.

**13. A SIGNAL ARRIVING IN A BLACKOUT STILL TAKES ITS STEP.** All verdicts skip,
reason `news_blackout` — exactly as `halted` behaves. The duty cycle moves on and
the calendar draws the grey column that says why.

---

## 6. Edge cases, and what happens

| case | behaviour |
|---|---|
| position open when the window arrives | withdrawn at `T − flatten_lead`; slave closes at market within ~1 s; `ReportClosedDeals` gives the exact P&L |
| pending order resting across the release | withdrawn; slave deletes its own order; recorded `execution.status='cancelled'` |
| master opens during the window | signal recorded, every verdict `skip` / `news_blackout`, step consumed |
| master closes during the window | passes, untouched (rule 1) |
| master modifies SL/TP during the window | passes, untouched (rule 1) |
| window ends, master still holds it | we do **not** re-enter (rule 2) |
| two events minutes apart | one merged window (rule 11) |
| event rescheduled upstream | new natural key → new row; the old one gets `withdrawn_at`. Loud, and the loss of an `ignored` flag fails *safe* |
| event dropped upstream | `withdrawn_at` set — but only for events inside the refreshed date range, or a 14-day refresh would erase everything beyond it |
| all terminals offline at flatten time | nothing closes; `news_flatten_stranded` critical alert |
| slave mid anti-detection delay (1–4 s) when the window opens | the entry was decided ≥ 10 min before the release and places ≤ 4 s later. Harmless — **and this is why no EA change is needed** |
| guard enabled mid-position | that position is flattened at the next window like any other |
| upstream API changes shape or 500s | `refresh` validates before writing and refuses a partial payload; the last good calendar stays; `news_last_refresh_status` records the failure and the staleness alert follows |
| `system_reset` | `news_event` **survives**, like `cash_flow`. The rows are cheap to re-fetch but the `ignored` flags are the operator's own input and are not |
| `account_delete` | untouched; no per-account rows |
| two firms, different published windows | per-account effective window (rule 6) |

---

## 7. Surfaces — every one of them, in the same pass

Per the standing rule that CLI-only is not shipped.

- **`tradesync/live/news.py`** — the rule, once.
- **`control.py`** — `news_refresh`, `news_ignore(news_id, ignored, note)`,
  `news_blackout_add(from, to, note)`, `news_blackout_clear`. All audited.
- **`control_api.py`** — `POST /control/news/refresh`,
  `POST /control/news/{id}/ignore`, `POST /control/news/blackout`,
  `GET /control/news`. News settings ride the existing policy endpoint.
- **`api.py`** — `/health` and `/admin/status` gain a `news` block;
  `/dashboard/data` gains `news` for the tab.
- **`fleetctl.py`** — `news refresh | list | next | ignore | blackout | settings`.
- **`web/dashboard.html`** — a seventh tab, **📅 News**, after 🛡 Safety:
  - a status strip: `CLEAR` / `BLOCKING IN 07:32` / `BLACKOUT — 4 min left`, naming
    the event driving it;
  - the next event: title, instrument, impact, local **and** UTC time, countdown,
    and the exact times routing stops and positions are closed;
  - the 14-day table: time, title, instrument, impact, restricted, `⛔ blacks out`
    / `—`, and a per-row 🔕 ignore toggle;
  - settings inline: on/off, the three minute fields, restricted-only, the
    instrument filter, `↻ refresh` with the last-refresh stamp;
  - a short "what it did" list — which tickets were withdrawn for which event;
  - a header badge beside the halt indicator whenever a window is open.

---

## 8. Checks

A new `== the news guard ==` section in `checks/controlcheck.py`, driven from a
**fixture**, not the network — a check that needs the internet is a check that
fails on a bad day. `ingest(conn, items)` is split out of `refresh()` precisely
so the parser is testable offline; one separate, opt-in check does a real fetch.

- windows merge (15:30 + 15:32 → one interval)
- an event outside the instrument filter does not black out
- an `all-day` event does not black out
- an `ignored` event does not black out
- in-window `/trades/open` → every verdict `skip` / `news_blackout`
- in-window: a **delivered** decision is withdrawn and leaves `/trades/active`
- after the window: the withdrawn ticket does **not** come back
- after the window: a new signal routes normally
- a master **close** during a window still reaches the fleet
- guard disabled → nothing blacks out
- `firm.news_blackout_minutes` widens the window for that account only
- a manual blackout works, and expires
- `policy_set` does not reset the eight news columns (`_carry_live_columns`)
- `system_reset` keeps `news_event`
- the page still parses (`node --check`, already in place)

And one line in `checks/parity.py`: **no news field may reach
`tradesync/models/config.py`.** The simulator has no clock and no calendar; a config
field the engine never reads is the inert-parameter debt this repo has already
paid off once.

## 9. What does not change

- `tradesync/engine/`, `tradesync/models/`, `tradesync/config/` — untouched. Live-only, exactly as
  `signal_ttl_seconds` and `node_stale_seconds` are.
- **`Trade_S.mq5` and `Trade_M.mq5` — no change and no recompile.** The whole
  guard rides on withdrawal from the two lists the EA already polls and already
  acts on.

---

## 10. Rollout

1. Schema v18, `news.py`, fixture-backed checks. No behaviour change:
   `news_guard_enabled = 0`.
2. The router gate, the withdrawal, `/admin/status`.
3. The tab, the CLI, the systemd timer.
4. **Deploy with the guard OFF.** Refresh the calendar and watch the tab through
   one real release with `news_guard_enabled = 0`, confirming it names the right
   event at the right minute. The next one is **FOMC Meeting Minutes,
   2026-08-19 18:00 UTC** — restricted, tagged
   `USD + US Indices + XAUUSD + DXY`.
5. Turn it on.

Step 4 is not ceremony. The first thing that proves this works is watching it
*predict* correctly for a week before it is allowed to close anything.

---

## 11. Open questions

1. **Scope of the blackout** — fleet-wide across every symbol, or only when the
   signal's symbol matches the event's instrument tag? *Recommend fleet-wide for
   v1*: it is what was asked, and symbol→tag mapping is a second table of
   judgement calls (does EURUSD stop for a EUR event, a USD event, or both?).
2. **Defaults** — 10 / 10 / 10 as asked, or block 15 / flatten 10 / resume 10
   (rule 4)? *Recommend 15 / 10 / 10.*
3. **Is flatten on by default**, or block-only until you have watched it? Closing
   early is a real cost paid on every window. *Recommend flatten ON, since it is
   the half that keeps the firm's rule.*
4. **Filter** — restricted-only with no impact floor (recommended, §1.1), or an
   impact floor as well?
5. **Source** — FTMO's calendar for both firms, or also pull FundedNext's? *One
   source: the underlying releases are the same events.*
6. **`news_event` survives `system_reset`** — agreed?

---

## 12. What building it changed

Three things the plan above did not have right.

**The flatten lead had to be able to widen the WINDOW.** §5 rule 4 treats block
and flatten as independent leads. They are not: set the flatten wider than the
block and the guard closes positions at T−20 while still routing new ones at
T−18. `Guard.lead()` is `max(block, flatten, firm)`, and `flatten_from` is
clamped to the window at both ends — the lower clamp because a manual blackout
takes no lead at all, so subtracting one from its start printed a deadline ten
minutes *before* the blackout it belonged to.

**"No future event" is only alarming while nothing is happening.** The first cut
raised a `critical` staleness alert whenever the calendar held nothing ahead —
including while the fleet was standing inside a window, i.e. at the exact moment
the guard was demonstrably working. It is now suppressed while a window is open.

**`LIVE_POLICY_COLUMNS` cast by a suffix heuristic** — `int` for anything ending
`_seconds`, `float` otherwise. Fine while every live column was a number, wrong
the moment `news_instruments` arrived carrying a JSON array; `str()` on a Python
list produces single quotes, which is not JSON, which `news.settings` would then
fall back out of — silently restoring the shipped filter over the one just
chosen. The cast now reads the type off the documented default.

And one portability defect worth naming: **the CLI section is pure ASCII.** A
Windows terminal is cp1252 and `print("⛔")` raises `UnicodeEncodeError` there, so
the one command an operator would reach for as a release approached died on its
own legend. The page keeps its glyphs; it is UTF-8 by declaration.
