> **STATUS 2026-10-16: all eight phases are built, tested and deployed.**
> `26e1217` routing · `240aa3f`+`d5bde64` alerting · `a137a0f` the harness ·
> `74c09d6` Guardrails + chips · `3a24a71` terminals · `1207730` factory ·
> `8c4c335` hedge modal + forms · `7ddbb8a` ids.
> The served page is byte-identical to the checkout; `/health` reads `ok` with
> 0 critical alerts. What is left is in **Part III**, and it is yours to decide.

# The control centre: six changes you asked for, and ten the sweep found

*Written 2026-10-15, against `ecc8774`. Revised after a full sweep of the page,
the API and the live database. Read it, then say go.*

Your four answers are taken as given: **delete** the phantom row, the merged tab
is **🛡 Guardrails**, the overlap threshold and the badge are mine to choose.

The sweep changed the shape of this document. Your item 2 — *"why does a13 have
a record in the trade history"* — turned out to be the visible corner of
something larger, and it is now **Part I, item 2** at full size. Nine other
findings follow it in Part II. Three things I found are **not mine to decide**
and are in Part III.

**Nothing here is broken in a way that has cost money.** Two things could.

---

# Part I — the six you asked for

## 1. Pipeline: three cards become three chips

**Now.** `dashboard.html:1671` — a section title `🔀 Is the fleet actually
revolving?` over `#overlap-metrics`, which `renderOverlap()` (5377) fills with
Pairwise overlap, Effective accounts and Signals. Three full glass cards, ~140px,
for three scalars, *below* the chart that is the only reason to open the tab.

**Change.** They join the policy chips in the calendar's panel head:

```
every level · 5 seats · rung 1 · 4 on / 1 off   5 seated   overlap 0.7711   2.14 effective   30 signals   ⚙ 🎲 ↺
```

- Each card's sentence becomes the chip's `title=` tooltip. *"the number this
  whole architecture exists to hold down"* is worth keeping — on hover, once,
  not in 11px grey forever.
- **Tone on the overlap chip.** It is the number the architecture exists to hold
  *down*, so it should be able to go amber. Your answer was "do the best", so:
  green under 0.60, **amber 0.60–0.80, red above 0.80**. That is not arbitrary —
  `effective_accounts` is `n / (1 + (n-1)·ρ)`, and on five accounts ρ=0.80 gives
  2.0 effective, i.e. *half the fleet is decoration*. Red is the right word for
  that. At the measured 0.7711 the chip will read amber today, which is honest:
  2.14 of 5 is not what this design is for.
- Delete the section title and `#overlap-metrics`.
- `renderPipeline` and `renderOverlap` both write that row on the same 4s poll,
  so they get **separate spans** (`#policy-chips`, `#overlap-chips`) inside one
  `.chips` container, or each erases the other. Same trick row 1 of the Now tab
  already uses.

---

## 2. THE BUG — and it is bigger than the row you saw

### 2a. The row itself

The BUY LIMIT is **correct**. Signal 30 is a real pending order from the master:

```
signal 30 · origin master_ea · Master_VPS · master_ticket 10946938208
kind pending · order_type 2 (= ORDER_TYPE_BUY_LIMIT) · XAUUSD 0.33
@ 4006.00  SL 3976.00  TP 4316.00  ·  2026-10-14T12:46:40
```

What is wrong is **which accounts were asked about it**:

```
decision 152 | signal 30 | account 13 | node (none) | skip | node_unbound
decision 151 | signal 30 | account  5 | Slave_03    | skip | resting
decision 150 | signal 30 | account  4 | Slave_02    | copy | on_duty
```

Account 13 is a Funding Factory lineage — `broker_login 'pending-6'`, firm
`FTMO-100k-Hedge`, status `failed`. It has never had a terminal. It should never
have been asked.

### 2b. Why

`router.evaluate` (`tradesync/live/router.py:418`) opens with `FROM prop_account a
JOIN firm f USING (firm_id)` and **no ownership filter**. `prop_account` is
shared between the ladder and the factory — `factory.open_lineage` creates its
account through `control.account_add`, the same call the ladder uses — so every
factory lineage is a routing candidate.

`factory.active_lineage` already knows the discriminator and says so in its own
docstring (`factory.py:59`):

> *A factory lineage is an account with a hedge ledger and no `closed_at`. The
> join matters: the ladder's own funded accounts are in this table too and must
> never be picked up as something to hedge.*

The rule was written for the factory's direction of travel and never mirrored in
the router's.

### 2c. What it has cost so far

Nothing was sent. The join is `LEFT JOIN node n ON … AND n.role = 'slave'`, and
the prop agent registers as role `prop`, so `node_id` came back NULL and the
verdict was `skip / node_unbound` before a single sizing rule ran.

- **One phantom row** in the trades history (the `a13 — factory` filter entry).
- **A permanent amber on the ladder.** `⚠ 3× no terminal bound` on your Pipeline
  screenshot is accounts 13, 14 and 15. The forecast tallies faults over every
  decided account, not the seated ones. Only a13 has a *row* today because 14
  and 15 did not exist when signal 30 arrived — **the next signal writes three.**
  A warning that is always on is a warning nobody reads.

### 2d. The part that matters — the factory's account is a LADDER account to every control in the app

This is what the sweep found, and it is the reason this item got longer.

`/control/accounts` returns **six** accounts, and account 15 — the live,
hedged, currently-breached lineage — is one of them, sorted first, above a1:

```
15  factory             eval1  seat None  node None
1   FTMO 100K #1        eval1  …
```

So it is a row in the 🏦 Fleet table, with the same `⋯` menu as the others.
`actionMenuItems` (`dashboard.html:4369`) offers it:

| Offered on account 15 | What it would do |
|---|---|
| 🪑 **Seat it** | puts the factory's prop account in the ladder's rotation |
| 🔗 **bind** (terminal column) | `control.node_bind` refuses only the **master** role — any slave terminal binds to any prop account |
| ⬆ **Record a pass** | changes the phase outside `factory.record_pass`, the call that books what the hedge paid and **freezes a new K** |
| 🚫 **Close the evaluation** / 🗑 **Delete permanently** | on an account with a live hedge ledger and open hedge positions |

**Bind a slave terminal and seat it — two clicks, both offered, no warning — and
the copier routes live trades onto the hedged prop account.** The hedge agent
knows nothing about those trades and will not mirror them, so they are naked
prop exposure, and they move the daily-loss and max-loss arithmetic the whole
factory is sized against.

Your standing rule is *"the prop side is always read-only; the factory never
sends an order to a prop account."* Right now that rule is held up by **one word
in a `LEFT JOIN` condition** — `'slave'`. That is not where a rule like this
should live.

### 2e. The fix

One predicate, in one place, used everywhere:

```python
# factory.py
FACTORY_OWNED = "account_id IN (SELECT account_id FROM hedge_ledger)"

def is_factory_account(conn, account_id) -> bool: ...
```

1. **`router.evaluate`** adds `WHERE a.account_id NOT IN (SELECT account_id FROM
   hedge_ledger)`. `evaluate` is the single definition of a routing decision —
   `route`, `forecast` and `rehearse` all go through it — so this one clause
   fixes live routing, the ghost key, the rehearsal and the history filter
   together. That is why it goes there and not in four callers.
2. **`control.seat`, `control.node_bind`, `control.promote`** refuse a factory
   account with a message that points at the right door: *"account 15 belongs to
   the Funding Factory. Record its pass with ▲ on the Factory tab — that is the
   call that freezes a new K."*
3. **`control.account_close` / `account_delete`** refuse while a hedge ledger is
   open; the factory's ▼ blown and 🗑 are the doors that settle the books.
4. **The Fleet table keeps the row** — it *is* a prop account with a target and a
   fail line, and hiding it would be worse — but it carries a `FACTORY` pill, its
   `⋯` menu is reduced to *Edit details · Broker credentials · **Open in
   Factory***, and its `seat` cell reads `— factory` rather than an unbound 🔗.

**Plus the cleanup you approved:** `ops/clean_factory_decisions.py` deletes
`routing_decision` rows for factory-owned accounts. Backs the DB up, prints what
it will delete, rehearses on a copy, applies only with `--apply`, rolls back
unless every check holds — same shape as `migrate_daily_2026-10-15.py`. One row
today (decision 152).

**Tests** (`checks/factorycheck.py`, new group): a lineage account never appears
in `evaluate`'s verdicts; a ladder account with no hedge ledger still does; a
*settled* factory account is still excluded; the forecast's fault tally goes to
zero; and `seat`, `node_bind` and `promote` each refuse a factory account and
say where to go instead.

---

## 3. Safety + News + Channel → 🛡 Guardrails

Three tabs, three halves of one question: *what has already gone wrong*, *what
is about to stop us trading*, *who gets told*.

**The machinery does not exist in reusable form.** `showFactorySub()` (6231)
hard-codes `#factory-subtabs`, `#panel-factory .sub-panel`, `fsub-` and the
`tradesync_factory_sub` key. So:

1. Generalise to `showSub(panelId, name, names)`, keeping the
   *unknown-name-falls-back* rule its comment was written for — a stored
   `'preflight'` must not blank a tab.
2. `showFactorySub` becomes one line into it; the factory's lazy-render hooks
   (`journey`/`hedge`/`log`) keep working unchanged.
3. `#panel-safety|news|channel` → `#gsub-alerts|news|channel` inside
   `#panel-guardrails`. The three renderers are **untouched** — they address
   elements by id and every id survives the move.
4. The poll dispatcher (7941) switches on `activeTab === 'guardrails'` plus the
   active sub, preserving News's deliberate *not-version-gated* exemption.
5. **`localStorage['tradesync_tab']` may hold `'safety'`, `'news'` or `'channel'`
   right now** — `showTab` maps those three to `guardrails` + the matching sub,
   or you come back to a blank page. Same class of bug the factory comment warns
   about.

**The badge** (you said do the best): a count on the Guardrails tab itself —
open alerts, **red if any is critical, amber otherwise, hidden at zero**,
following the rule already written at `dashboard.html:6259` (*"a badge reading 0
teaches you to stop reading badges"*). This is the reason the merge is safe:
burying Safety one click deeper is only acceptable if the thing that would have
pulled you there still does.

Inside: *News* is the most finished page in the app, leave it. *Channel* is one
list and one form, leave it. *Alerts* loses its wall of closing hint text to a
`title=` on the heading.

---

## 4. Terminals & Trades — one Terminals table, balances first

**After:**

```
  Fleet Balance      Fleet Equity      Fleet Floating P&L     ← first
  ──────────────────────────────────────────────────────────
  🖥 Terminals
     MASTER — signal source · last signal #30 · XAUUSD · 2h ago
       Master_VPS   4s ago   Exness   —      …balance… …equity… …open…
     SLAVES — copying it
       Slave_01     2s ago   Exness   100,000  …
  ──────────────────────────────────────────────────────────
  The Trades Linker
```

One `.data-table` with two group-header rows, not two tables — the point is that
these are all terminals and the comparison runs down one column of figures. The
master has no `initial`, which prints `—`; its last-signal fact goes in the group
header where it belongs.

**The one carve-out.** The `.signal-source` panel exists for a failure the
comment at `dashboard.html:1988` names exactly: *every slave can hold a balance,
ping green and trade nothing at all, and this panel is the only place that says
so.* A table row cannot shout. So:

- **Healthy master** → a row in the table, no banner.
- **No master, or master stale** → the banner returns, full width, above the
  balance cards, red border and `Trade_M.mq5` instructions intact.

`renderSignalSource` keeps its *absent* branch verbatim and loses its *healthy*
branch to the table. The ✕ *forget this terminal* button (offered only on a
non-online node) moves into the row under the same condition.

---

## 5. The 🏭 Funding Factory row — right about half of it

That row holds two different kinds of thing:

| | What | Scope |
|---|---|---|
| `🟡 Funding Factory` + readiness note | state of the experiment | **tab-wide** |
| `⚙` | hedge ratio, execution mode, N per stage, symbol map | **tab-wide** |
| `✎ 🗑 ▲ ▼ 💰 ＋` | edit / delete / passed / blown / payout / buy | **this attempt** |

The comment at `dashboard.html:405` defends the current arrangement — *"wanting
to record a pass does not depend on which view you happen to be reading"* — an
honest argument that loses: six buttons about one attempt, pinned above a page
that may be showing the Journey of ten others, is noise on five sub-tabs of six.

**Split it.** Title + readiness + `⚙` stay global and slim — a status bar.
`✎ 🗑 ▲ ▼ 💰 ＋` move into `⚡ Now`, on a panel head reading **`⚡ The attempt on
the line`** — which is exactly the pattern `💰 Hedge accounts` already uses for
its own object's buttons, and is what your second screenshot was pointing at.
One rule for both: **an object's actions sit on the panel that shows the
object.**

`＋ buy a challenge` goes to Now with the rest: it is the action for the
*"Nothing on the line"* state, which is a Now-tab state.

**"there is no button to the hedge accounts?"** — correct, and after this there
should not be. Fund / Withdraw / ✎ / ▼ live on the Hedge sub-tab's own panel
head. The inconsistency you spotted resolves in favour of *theirs*.

---

## 6. Factory internals

### 6a. Now → Economics

| Card | From | Why it is not a "now" fact |
|---|---|---|
| `K — hedge $/1%` | row 2 | frozen at stage start; cannot move until the stage ends |
| `Hedge ratio` | row 3 | a setting you typed |
| `Pairs observed` | row 3 | cumulative sample size |
| `Median basis` | row 3 | cumulative measurement |

**`Open pairs` stays** — the only card on that row that can change in the next
second, and the only one that means money is exposed right now. Row 3 collapses
to nothing; `Open pairs` joins row 2.

```
row 1   Live · Account #15 · Equity · Today's loss        (unchanged)
row 2   Sunk cost · Recovered if it fails now · NET if it fails now · Open pairs
        🩺 Agents          ← moved up
        ⚖ Live pairs
```

### 6b. Agents into Now

Above `⚖ Live pairs`. It earns the place: *can the next trade be hedged* is
answered by the agent being up and the terminal being linked, and that was one
click away on a tab nobody opens when things are fine.

**Consequence:** `🩺 Agents` becomes empty and is removed; `FACTORY_SUBS` drops
to five, so a stored `'agents'` must fall back — which the generalised `showSub`
from item 3 already does.

### 6c. Hedge → decluttered

`Available`, `In hedge accounts`, `Settled result`, `Total` describe the
factory's **whole bankroll**, not the account you are looking at — `Available`
is cash that is in *no* hedge account at all. They move to **Economics**, which
becomes the money page, with section titles so it does not become a dumping
ground:

```
💰 The bankroll            Available · In hedge accounts · Settled result · Total
⚙ The instrument           Hedge ratio · K — hedge $/1% · Pairs observed · Median basis   (tight)
🔬 Friction and latency     Λ · λ exec · λ basis · This stage · Latency p50 · p95 · Mandate
⚖ Is the insurance worth it  Settled lineages · Pass rate · Net with hedge · Cost
📊 Verdict
```

**Not the 💵 Money tab:** that is the *ladder's* bankroll off `cash_flow`, and
two different "Available" figures under one heading is how attempt 13 lost its
accuracy in the first place.

### 6d. Hedge accounts — order, and the modal

**Column order.** Today identity and health are split by six money columns, so
*"is it alive"* is read at the far right. Proposed — identity, then the money in
the order it moves, then the check:

```
account · status · last seen │ login · funded → earned → paid out → book │ broker · drift
```

**The modal.** 💵 Its money and 🧾 What it carried are two full tables under a
chart under four cards, on a page listing one account. Click the row:

```
┌─ 💰 Exness hedge float ──────────────── ACTIVE ─┐
│ Funded with · Broker says · Profit · Book vs broker │
│ 📈 the equity curve                                 │
│ 💵 Its money       (table)                          │
│ 🧾 What it carried (table)                          │
└──────────────────────────────────────────────────┘
```

Native `<dialog>`, same as the trades-history modal — ESC / ✕ / backdrop close
it, and the rule that one already follows applies: **the 4s poll must not
rebuild a dialog you have open**, so it re-fills from cache and redraws the Vega
curve only when the spec changes. `/factory/hedge` already takes
`?hedge_account_id=`, so this is a fetch, not a new endpoint.

The Hedge sub-tab becomes **one panel**: the accounts table with its buttons.

**Trade-off, stated:** with one hedge account you lose the at-a-glance
`Book vs broker · agrees`. The `drift` column already carries that verdict,
coloured, and it stays on the row — so the reconciliation is still visible
without the click. Everything else earns one.

---

# Part II — what the sweep found

Ordered by what it would cost to leave alone.

## 7. `raise_alert` writes to the live database ten times a second

```
alert 154 | news_calendar_stale | critical | seen_count 1,140,521
raised 2026-10-14T12:40 · last_seen 2026-10-15T20:30
```

**1.14 million sightings in 32 hours — about 10 a second.** `safety.raise_alert`
(`safety.py:92`) runs an `UPDATE alert SET last_seen=?, seen_count=?, detail=?`
on **every** sighting, and `news.observe` is on the fleet's poll path, which
`api.py:457` describes precisely: *"five terminals asking every 500 ms is ten
calls a second"*. Each one is an UPDATE plus a commit on the same SQLite file
that carries the live trade record. The WAL on the VPS is **8 MB** against a
24 MB database.

The docstring assumes a 5-second cadence — *"a condition that persists for an
hour is one alert seen 720 times"*. It is seen **36,000** times. The sibling
call one line away, `notify.push_news`, is explicitly deduped *"so the poll path
can reach this ten times a second and it posts once."* `raise_alert` never got
the same treatment.

**Fix.** Re-sighting an open alert writes at most **once every 30 seconds**:
skip the UPDATE when `last_seen` is newer than that. `seen_count` then means
"times re-confirmed", which is what the page already shows it as. 1.14M → ~3,800,
and the write rate falls from 10/s to 0.03/s. The `notified_at is None` branch
is untouched — a never-announced alert still announces on its next sighting.

## 8. An alert's severity is frozen at its first sighting

`raise_alert`'s existing-row branch updates `last_seen`, `seen_count` and
`detail` — **not `severity`, not the summary.** And `news._staleness_alert`
(`news.py:545`) deliberately shares **one** dedupe key across a `critical`
branch and a `warn` branch. So whichever fires first owns the severity for the
life of the alert, and the Safety page, the Telegram floor and `/health` all
read the stale one.

**Fix.** Update `severity` and the summary on re-sighting; when the severity
*rises*, clear `notified_at` so it re-announces at the new level. (An alert that
quietly goes from warn to critical and never re-announces is the failure the
channel exists to prevent.)

## 9. `news_calendar_stale` is critical for an entirely normal condition

This is why `/health` has read `"degraded"` for 32 hours. It is **not** a broken
fetch — `meta.news_last_refresh_status = ok` at 20:30:07 today, and the calendar
holds 931 events out to 18 Oct. The guard filters to `restriction=1` **and**
`instrument = 'USD + US Indices + XAUUSD + DXY'`, and there are exactly 12 such
events in the whole database:

```
2026-08-19  FOMC Meeting Minutes          2026-09-16  Federal Funds Rate / FOMC Statement
2026-09-04  Non-Farm Employment Change    2026-10-02  Non-Farm Employment Change
2026-09-11  Core CPI / CPI m/m / CPI y/y  2026-10-07  FOMC Meeting Minutes
                                          2026-10-14  Core CPI / CPI m/m / CPI y/y
```

The feed publishes them about **five days ahead** (`first_seen` on each row
proves it). Between CPI, NFP and FOMC there are legitimately none scheduled —
which is most of the month. The message says *"nothing will black out"*, which
reads as a fault and is in fact the correct state of a quiet week.

**Fix.** The two conditions are already distinguishable and should be:

- **critical** — the calendar is empty ahead **and** the refresh is failing or
  stale (`news_last_refresh_status != 'ok'`, or older than
  `news_calendar_max_age_minutes`). *That* means the guard is blind.
- **warn** — empty ahead with a healthy refresh. Worded for what it is: *"no
  restricted USD release is scheduled in the next N days — the next one usually
  appears about five days out."*

Combined with item 8, the alert then moves between the two by itself.

## 10. The header says "● Live Sync" while half the page is frozen

There are **two poll loops**: `pollDashboard` every 2s (`/dashboard/data`) and
`pollControl` every 4s (everything else). Only the first one sets the header
badge (`setStatus`, 3565). `pollControl` ends in:

```js
} catch (error) { console.error('control refresh failed:', error); }
```

So if `/factory/state` starts failing — a 500 on one bad row is enough — the
Factory tab keeps showing the **last good snapshot**, the equity figure stops
moving, the daily-loss card freezes at whatever it last said, and the header
stays **green**. On a page whose entire job is to notice things, that is the
same failure the daily-loss work was about: *nothing noticed.*

**Fix.** One shared health state fed by both loops. The badge goes amber on a
failed control poll and names the endpoint; every panel strip carries a quiet
`updated 4s ago` that turns amber past 15s. Cheap, and it is the difference
between "I am showing you the system" and "I am showing you a picture of it".

## 11. The hidden half of the page polls anyway

`pollDashboard` runs every 2 seconds **regardless of the active tab**, fetching
`/dashboard/data` and rendering into a hidden `#panel-terminals`. The other loop
explicitly refuses to do this — *"Only the visible panel is rendered. Four tabs'
worth of fetches on every tick would make the poll the slowest thing on the
page, and three of them would be invisible."* One loop follows the rule and the
other does not. Neither pauses on `document.hidden`, so a backgrounded browser
tab polls forever.

**Fix.** `pollDashboard` renders only when `terminals` is active (it must still
*fetch*, because the master-down banner and the balance cards are needed — so:
fetch always, render the tables only when visible), and both loops back off to
30s when `document.hidden`.

## 12. Twenty `prompt()` calls, sixteen `confirm()`

In an app with a dozen styled `<dialog>` forms, the leftovers are the ones that
matter most:

```js
prompt('Seat at which level? eval1 / eval2 / funded', 'eval1')   // free text for an enum
prompt('Promote to? eval2 / funded', 'eval2')                    // free text for an enum
prompt('Close reason: blown / passed / paid_out / retired')      // free text for an enum
prompt('firm_id for this challenge?' + known)                    // free text for a FOREIGN KEY
prompt('Payout NET actually received (after the split):')        // free text for MONEY
prompt("Fee you actually PAID (blank = the firm's list price):") // free text for MONEY
```

The server validates (`control.promote` refuses anything but `eval2`/`funded`),
so a typo gives an error toast rather than corruption — **the server is sound;
the UI is the weak part.** But:

- `Number(net).toFixed(2)` on junk input makes the confirm read **"Bank NaN and
  RETIRE account 15"**, and `JSON.stringify(NaN)` is `null`, so the payout POST
  carries `net: null`.
- `prompt` is unstylable, cannot show the firm's list price next to the field,
  and is blocked outright in some embedded browsers.

**Fix.** The six that take an enum, a foreign key or money become small
`<dialog>` forms with `<select>`s and `type="number"` — the firm picker lists
the firms that exist, the fee field pre-fills the list price, the payout field
shows the split. The remaining `confirm()`s on irreversible lineage actions stay
as they are: they already print the figure they are about to book, which is the
part that matters.

## 13. `.toFixed()` on nullable fields, in the panel whose job is to shout

```js
dashboard.html:3466   ${m.margin_level.toFixed(2)}%      // signal-source panel
dashboard.html:3729   ${Number(s.margin_level || 0).toFixed(2)}%   // slaves table — guarded
```

Same field, two lines, one guarded. A master that reports no margin level throws
a `TypeError` inside `renderSignalSource` and **blanks the only panel that says
"nothing is being copied"**. Same unguarded pattern at 3770, 3805, 3841 on
`volume`.

**Fix.** Route them all through the existing `fNum()`, which already returns `—`
for null. Item 4 rewrites this renderer anyway.

## 14. The render harness covers four renderers out of thirteen

`checks/pagerender.js` runs `renderFactory`, `renderJourney`, `renderHedge` and
`renderFactoryAlerts`. It does not run `renderFleet`, `renderHistory`,
`renderPipeline`, `renderOverlap`, `renderNews`, `renderChannel`, `renderMoney`,
`renderSafety` or `renderDashboard` — which is nine renderers, and **items 1, 3,
4 and 12 rewrite most of them.**

Its own comment names the second gap: *"'Non-empty' is a weak assertion — a card
reading '-undefined' is non-empty."* The assertion was never written.

**Fix, and it is the test strategy for this whole piece of work:**
1. Export and exercise every renderer, with a DOM stub complete enough for
   `closest()` and `querySelectorAll()` (today they return null and the fleet
   renderer dies in the harness for a reason that is not a real defect).
2. Assert no panel renders the literal `undefined`, `NaN`, `null` or
   `[object Object]`.
3. Run it against the **live** payloads, as the deploy check already does.

## 15. Two heading patterns, and 36 dead ids

14 `.section-title` against 17 `.panel-head` for the same job — Channel uses
`.section-title` *inside* a `.glass-panel panel`, which nothing else does. And 36
ids exist in the markup that nothing references (`fp-alpha`, `fp-ratio`,
`policy-buffer-note`, `account-cost-section`, …), left behind when those forms
moved to `name=`-based serialisation.

**Fix.** One heading pattern (`.panel-head` inside a panel, `.section-title` only
for a bare group of cards), and delete the dead ids. Cosmetic, but these are the
files the next change gets made in.

## 16. 470 MB of August backups on the VPS

```
tradesync.db.pre-v14  pre-v15  pre-v16  pre-v17  pre-edit
pre-renumber  pre-cash-restore  pre-rebaseline  pre-v19        (14–30 Aug)
```

Nine files, 66 MB each, next to a 24 MB live database. Disk is fine (63 GB free),
so this is housekeeping, not a risk — but they predate four schema versions and
none of them can be restored into the current code. **I will not delete these
without you saying so**; say the word and they go, or they get gzipped to one
archive.

---

# Part III — found, and not mine to decide

These change **trading behaviour** or the **strategy model**, so they are
written down and left alone.

## A. `checks/doctrine.py` has 10 failures — the recommendation you asked for

**Nothing changed. Here is why, and what I would do.**

These compare the SIMULATOR's config against the strategy document. They do not
touch live trading: the fleet reads its rules from the `firm` table, not from
YAML. They split into three kinds, and only one of them is a question.

### 1. Six are the firms' own published terms, and must not move

```
funded_lock_pct       5.0  vs  3.0      funded_fail_pct   9.0  vs  6.0
payout per lock    5000.0  vs  3000.0   evals per lock     10  vs  6
```

FTMO really does lock at 5%. FundedNext's Phase 1 target really is 8%. The
live `firm` rows carry what the firms publish, and the Fleet table's own
comment says why that matters: *"an account filed under the wrong one is
measured against rules it is not held to."* Editing a firm's rule to agree
with a strategy document would be writing a preference into a row that is
supposed to hold a fact. **Leave them.**

The three derived failures (payout per lock, evals funded by one lock, eval
risk band) are arithmetic on those same numbers, so they move by themselves if
the inputs ever do.

### 2. Two are the model's own archetype, and are cosmetic

```
bleeder win rate   0.327  vs  0.43      bleeder R per trade  0.482  vs  -0.12
```

A generator's sample statistics drifting from the figures quoted in the guide.
It changes what a backtest prints and nothing else.

### 3. ONE is a live trading decision, and it is the one worth your attention

```
eval1 / eval2 / funded: ladder rung is at least one duty period   False  vs  True
```

`defaults.yaml` sets `stagger_trades: 1` at all three levels, and the live
fleet policy agrees — **rung 1, 4 on / 1 off**, which is what the Pipeline
chips read today. The check's own comment spells out the consequence:

> *A rung of 1 satisfied the first and failed the second — it put a colliding
> entrant one trade behind, which is less than the duty cycle was already
> giving it, and the whole opening ramp was over by trade 4.*

One duty period is `4 + 1 = 5` trades. At a rung of 1, five seats are all live
by trade 4, so the ladder — the thing that is supposed to stop accounts
entering together — buys less separation than the rotation already provides.

**This is the lever on the number that just went amber.** Pairwise overlap is
0.7711 and the chip is amber from 0.60; `effective_accounts` is 2.14 of 5.
Accounts that ramp in together take the same trades, and the rung is the
setting that decides how far apart they start.

**My recommendation:** do not change the live fleet on my say-so — it would
alter which accounts take the next trade. Instead let me **run the simulator at
rung 1 against rung 5** on this fleet's shape and show you what each does to
overlap, to effective accounts and to the pass rate. That is a measurement, it
costs nothing live, and then the change is a decision with a number behind it
rather than a document citation. Say the word and I will run it.

---

## A-OLD. (the original note, kept for the record)

Pre-existing, unrelated to this work. They compare the simulator's
`defaults.yaml` against the strategy PDF:

```
FAIL funded_lock_pct                           5.0  vs  3.0
FAIL funded_fail_pct                           9.0  vs  6.0
FAIL payout per lock on a $100K account     5000.0  vs  3000.0
FAIL evals funded by one lock                   10  vs  6
FAIL eval risk in the 4-4.5% band            False  vs  True
FAIL eval1/eval2/funded: ladder rung is at least one duty period   False  vs  True
FAIL bleeder win rate / R per trade
```

The last group is the one that touches the fleet you are running: the live
policy is **rung 1 with 4 on / 1 off**, so a seat is activated every trade while
a duty period is five — doctrine Rule 10/p3 says the rung should be at least one
duty period. The fleet is laddering five times faster than the document.

That may well be deliberate. **I am not changing it.** Tell me which is right —
the config or the PDF — and I will make one match the other.

## B. `checks/livecheck.py`: `cells were produced: 0 cells`

Environmental. The local `tradesync.db` has no signals, so the calendar renders
nothing to check. Not a defect; worth a skip-with-reason so it stops reading as
a failure.

## C. Account 15 is still breached, and the day rolls tonight

`hedge_daily_breach:15:2026-10-15` is open and correct. At **21:00 UTC = 00:00
Riyadh** the window rolls, the card returns to green with a fresh 5,000, and the
alert stops being re-sighted. The row stays as the record of today. Nothing to
do — noting it so tonight's change on the page is expected rather than alarming.

---

# Work plan

| Phase | What | Files | Ships |
|---|---|---|---|
| **1** | **Item 2** — the router clause, the four control refusals, the Fleet pill + reduced menu, the cleanup script, tests | `router.py`, `control.py`, `factory.py`, `dashboard.html`, `checks/factorycheck.py`, `tools/` | **own commit, own deploy** |
| **2** | Items 7, 8, 9 — the alert write throttle, severity refresh, news severity split | `safety.py`, `news.py`, `checks/` | own commit |
| 3 | Item 14 — extend `pagerender.js` *first*, so phases 4–7 are checked as they land | `checks/pagerender.js`, `checks/controlcheck.py` | — |
| 4 | Items 3, 1 — `showSub`, Guardrails merge, `tradesync_tab` migration, badge, pipeline chips | `dashboard.html` | |
| 5 | Items 4, 13, 11 — Terminals table, conditional master banner, null guards, poll gating | `dashboard.html` | |
| 6 | Items 5, 6a, 6b, 6c — factory toolbar split, card moves, Agents up, Economics sections | `dashboard.html` | |
| 7 | Items 6d, 12 — hedge modal, the six `prompt()` replacements | `dashboard.html` | |
| 8 | Item 15 — heading pass, dead ids. Then: full check suite, `push.ps1`, re-render the **served** page against live payloads | all | |

**Phase 1 and phase 2 are server changes** and each gets its own commit and
deploy — a routing change and an alerting change should not land inside a
1,500-line page refactor.

**No schema change.** Nothing here adds a column or a migration.

**Phase 3 before 4.** Nine renderers are about to be rewritten and four of them
have never been executed by a test. Extending the harness first is the only
thing that makes phases 4–8 verifiable at all.

---

# What I still need from you

Only two, and neither blocks phase 1:

1. **The nine August backups on the VPS** (item 16) — delete, gzip to one
   archive, or leave?
2. **Doctrine (Part III A)** — the config or the PDF? Not part of this work, but
   while three of those failures describe the ladder you are running live, it is
   worth an answer.

Everything else I will do as written.
