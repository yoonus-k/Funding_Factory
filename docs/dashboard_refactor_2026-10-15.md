# Six changes to the control centre

*Written 2026-10-15, against `ecc8774`. Read it, then say go.*

Five of these are layout. **One is a real bug**, and it is item 2 — the copier's
router has been enumerating the Funding Factory's prop accounts as candidates to
send trades to. Nothing was ever sent, for a reason that is one word wide. That
item is written first in the work plan even though the user listed it second.

---

## 0. What is wrong today, in one page

| # | Ask | What the code actually does | Verdict |
|---|-----|------------------------------|---------|
| 1 | Pipeline: kill the three bottom cards, fold them into the toolbar | `renderOverlap()` writes three full `metric-card`s under a section title; the chart's own settings already live as chips in the panel head | **Do it.** Three chips, same row as the policy chips |
| 2 | Why does `a13 — factory` have a BUY LIMIT in the trades history? | `router.evaluate` selects **every** row of `prop_account`. Factory lineages live in that table. a13 got a `skip / node_unbound` on signal 30 | **A real defect.** Fix in one SQL clause |
| 3 | Merge Safety + News + Channel into one tab with sub-tabs | Three top-level tabs, three panels, three renderers; the sub-tab machinery exists but is hard-wired to `#panel-factory` | **Do it.** Generalise `showFactorySub` first |
| 4 | Terminals: fold the Master_VPS card into the slaves table; balances first | The master is a bespoke `.signal-source` panel above three balance cards above the slaves table | **Do it, with one carve-out** (below) |
| 5 | The 🏭 Funding Factory action row is static across all six sub-tabs | It is markup *outside* `.subtabbar`, deliberately — the comment at `dashboard.html:405` says so | **Partly right.** Split the row: status is global, lifecycle is Now's |
| 6 | Move the static cards to Economics, Agents into Now, declutter Hedge, account detail into a modal | Now carries 12 cards over three rows; Hedge carries 8 cards + 4 panels for a **single** account | **Do it.** This is the biggest change here |

---

## 1. Pipeline — three cards become three chips

**Now.** `dashboard.html:1671` is a section title `🔀 Is the fleet actually
revolving?` over `#overlap-metrics`, which `renderOverlap()` (line 5377) fills
with Pairwise overlap, Effective accounts and Signals. Three full-height glass
cards, ~140px of page, for three scalars — and they sit *below* the chart that
is the only reason to open the tab.

**The space they are moving into** is the panel head of 🪜 The rotation
calendar, which already carries `#policy-chips` — `every level · 5 seats · rung
1 · 4 on / 1 off` and `5 seated` — plus ⚙ 🎲 ↺.

**Change**
- `renderOverlap()` stops writing cards and appends three chips to the same row,
  after the seated chip and before the buttons: `overlap **0.7711**`,
  `**2.14** effective`, `**30** signals`.
- The sentence each card carried is not lost, it becomes the chip's `title=`
  tooltip — *"the number this whole architecture exists to hold down"* is worth
  keeping, but it is worth keeping on hover, once, not in 11px grey forever.
- The overlap chip takes a tone: it is the number the architecture exists to
  hold **down**, so ≥0.80 should read amber. That threshold is a judgement I
  am making, not one in the code today; say if you want a different line.
- Delete the section title and `#overlap-metrics` from the markup.
- `renderPipeline` writes `#policy-chips` and `renderOverlap` writes the
  overlap chips, on the same 4s poll, so they must write **separate spans**
  (`#policy-chips` and `#overlap-chips` inside one `.chips` container) or each
  will erase the other. This is the same trick row 1 of the Now tab already
  uses with two `display:contents` wrappers.

---

## 2. THE BUG — `a13 — factory` in the copier's trade history

### What you are looking at

The row is real and the BUY LIMIT is **correct**. Signal 30 is a genuine
pending order from the master EA:

```
signal_id 30 · origin master_ea · master_node Master_VPS
master_ticket 10946938208 · kind pending · order_type 2  (= ORDER_TYPE_BUY_LIMIT)
XAUUSD 0.33 @ 4006.00  SL 3976.00  TP 4316.00   received 2026-10-14T12:46:40
```

`order_type 2` is MT5's buy limit. Nothing wrong there.

What is wrong is **which accounts were asked about it**:

```
decision 152 | signal 30 | account 13 | node (none) | skip | node_unbound
decision 151 | signal 30 | account  5 | Slave_03    | skip | resting
decision 150 | signal 30 | account  4 | Slave_02    | copy | on_duty
...
```

Account 13 is a Funding Factory lineage — `broker_login 'pending-6'`, firm
`FTMO-100k-Hedge`, status `failed`. It has never had a terminal and never
will have a *slave* terminal. It should not have been asked.

### Why it happened

`router.evaluate` (`wwa/live/router.py:418`) opens with:

```sql
SELECT a.*, f.…, o.…, n.node_id, n.last_ping
  FROM prop_account a
  JOIN firm f USING (firm_id)
  LEFT JOIN occupancy o ON o.account_id = a.account_id AND o.to_seq IS NULL
  LEFT JOIN node n      ON n.account_id = a.account_id AND n.role = 'slave'
 ORDER BY a.account_id
```

No ownership filter. `prop_account` is **shared** between the ladder and the
factory — `factory.open_lineage` creates its account through
`control.account_add`, the same call the ladder uses. So every factory lineage
is a routing candidate.

`factory.active_lineage` already knows the discriminator and says so in its own
docstring (`factory.py:59`):

> *A factory lineage is an account with a hedge ledger and no `closed_at`. The
> join matters: the ladder's own funded accounts are in this table too and must
> never be picked up as something to hedge.*

The rule was written for the factory's direction of travel and never mirrored
in the router's.

### How bad is it

**Nothing was ever sent to a prop account.** The `LEFT JOIN node` is
`AND n.role = 'slave'`, and the prop agent registers as role `prop`, so
`node_id` comes back NULL and the verdict is `skip / node_unbound` before a
single sizing rule runs. The read-only constraint held — *by one word in a join
condition*. That is the thing to fix: the safety of the prop side should not
depend on a role string in a `LEFT JOIN`, it should be that the account is not
in the candidate set at all.

What it *did* cost:

1. **One phantom row in the trades history** (`a13 — factory` in the account
   filter), which is what you saw.
2. **A permanent amber on the ladder's ghost key.** The forecast counts faults
   over every decided account, not just the seated ones, so
   `⚠ 3× no terminal bound` on your screenshot is accounts 13, 14 and 15 —
   three phantom faults on a healthy fleet. A warning that is always on is a
   warning nobody reads.
3. Only a13 has a row today because 14 and 15 did not exist when signal 30
   arrived. **The next signal writes three.**

### The fix

One clause in `router.evaluate`, with the comment that says why:

```sql
          FROM prop_account a
          JOIN firm f USING (firm_id)
          ...
         WHERE a.account_id NOT IN (SELECT account_id FROM hedge_ledger)
```

`evaluate` is the single definition of a routing decision — `route`, `forecast`
and `rehearse` all go through it — so this one clause fixes the live routing,
the ghost key, the rehearsal and the history filter together. That is exactly
why it goes there and not in four callers.

**Plus**, because the record should not keep a decision that should never have
been made: a one-off `tools/` script that deletes `routing_decision` rows for
factory-owned accounts, backs the DB up first, prints what it will delete,
rehearses, and only applies with `--apply` — the same shape as
`migrate_daily_2026-10-15.py`. One row today. **Tell me if you would rather
keep it as a historical record**; I will keep it and only fix forward.

**Tests** (`checks/factorycheck.py`, new group): a lineage account is never in
`evaluate`'s verdicts; a ladder account with no hedge ledger still is; a
settled/closed factory account is still excluded; the forecast's fault tally
drops to zero on a fleet whose only unbound accounts are factory ones.

---

## 3. Safety + News + Channel → one tab

Three tabs that answer three halves of one question: *what has already gone
wrong*, *what is about to stop us trading*, and *who gets told*.

**Name.** `🛡 Guardrails`, sub-tabs `🛡 Alerts` · `📅 News` · `🔔 Channel`.
(Rejected: "Risk" — the Factory already owns risk vocabulary and it would read
as the daily-loss line; "Watch" — too vague; "Safety" — keeping one of the
three names makes the other two feel demoted.)

**The machinery does not exist in reusable form yet.** `showFactorySub()`
(line 6231) hard-codes `#factory-subtabs`, `#panel-factory .sub-panel`,
`fsub-` and the `wwa_factory_sub` storage key. So:

1. Generalise it to `showSub(panelId, name, names)` keyed off
   `#<panelId>-subtabs`, `#<panelId> .sub-panel` and
   `localStorage['wwa_sub_' + panelId]`, keeping the *unknown-name-falls-back*
   rule the comment there was written for — a stored `'preflight'` must not
   blank a tab.
2. `showFactorySub` becomes a one-line call into it, so the factory's existing
   `journey`/`hedge`/`log` lazy-render hooks keep working unchanged.
3. `#panel-safety`, `#panel-news`, `#panel-channel` become
   `#gsub-alerts`, `#gsub-news`, `#gsub-channel` inside `#panel-guardrails`.
   The three renderers are untouched — they address elements by id and every id
   survives the move.
4. The poll dispatcher (line ~7924, `if (activeTab === 'news') …`) switches on
   `activeTab === 'guardrails'` and the active sub, so the News tab's own
   render cadence is preserved and nothing polls three panels at once.
5. `localStorage['wwa_tab']` may hold `'safety'`, `'news'` or `'channel'` in
   your browser right now — `showTab` must map those three to `guardrails`
   (+ the matching sub) or you come back to a blank page. Same class of bug
   as the one the factory comment warns about.

**A badge on the Guardrails tab itself**, not just inside: open critical alerts
is the single number that should pull you there, and today it is only visible
once you have opened the tab it is about. Count = open alerts; red if any are
critical. (This is me adding something you did not ask for — it is small, and
it is the reason the merge is safe to do at all. Say no and I will drop it.)

**UI inside each sub-tab, what is worth improving:**
- *Alerts*: the reconciliation table and the alert list are both here with a
  wall of hint text at the bottom. The hint paragraph moves to a `title=` on
  the section heading. No other change — it is a list of things that are wrong,
  and it is fine.
- *News*: already the most finished page in the app. Leave it.
- *Channel*: leave the structure, it is one list and one form.

---

## 4. Terminals & Trades — one Terminals table, balances first

**Now.** `.signal-source` panel (master) → three balance cards → `Slave
terminals` table → `The Trades Linker` table.

**After.**

```
  Fleet Balance      Fleet Equity      Fleet Floating P&L      ← first
  ───────────────────────────────────────────────────────────
  🖥 Terminals
     MASTER — signal source
       Master_VPS    4s ago   Exness  …balance… …equity… …open…
     SLAVES — copying it
       Slave_01      2s ago   …
       Slave_02      …
  ───────────────────────────────────────────────────────────
  The Trades Linker
```

One `.data-table` with two group header rows, not two tables — the point of
the change is that these are all terminals and the comparison runs down one
column of figures. Columns are the slaves' existing ten; the master simply has
no `initial`, which prints `—`, and its last-signal line goes in the group
header row where it belongs (`MASTER — signal source · last signal #30 ·
XAUUSD · 2h ago`).

**The one carve-out.** The `.signal-source` panel exists for a failure mode the
comment at `dashboard.html:1988` names exactly: *every slave can hold a
balance, ping green and trade nothing at all, and this panel is the only place
that says so.* A row in a table cannot shout. So:

- **Healthy master** → just a row in the table. No banner.
- **No master, or master stale** → the banner comes back, full width, above the
  balance cards, with its red border and its `Trade_M.mq5` setup instructions
  intact.

That keeps the alarm and removes the furniture. The `renderSignalSource`
function keeps its "absent" branch verbatim and loses its "healthy" branch to
the table renderer.

The ✕ *forget this terminal* button (offered only on a non-online node) moves
into the table row's actions cell under the same condition.

---

## 5. The 🏭 Funding Factory row — you are right, but only about half of it

That row holds two different kinds of thing:

| | What it is | Scope |
|---|---|---|
| `🟡 Funding Factory` + `shadow until all three hold: …` | readiness of the whole experiment | **tab-wide** — true on every sub-tab |
| `⚙` | hedge ratio, execution mode, N per stage, symbol map | **tab-wide** — calibration of the machine |
| `✎ 🗑` | edit / delete *this lineage* | **the attempt** |
| `▲ ▼ 💰 ＋` | passed / blown / payout / buy | **the attempt** |

The comment at `dashboard.html:405` defends the current arrangement — *"wanting
to record a pass does not depend on which view you happen to be reading"* —
and that argument is honest but it lost: six buttons about one attempt, pinned
above a page that might be showing you the Journey of ten other attempts, is
noise five sub-tabs out of six.

**Change.** Split the row.

- **Stays global, slimmed:** the title, the readiness note, and `⚙`. One line,
  no separators, no action buttons. It is a status bar.
- **Moves into `⚡ Now`:** `✎ 🗑 ▲ ▼ 💰 ＋`, in a panel head above row 1 reading
  `⚡ The attempt on the line` — which is precisely the pattern `💰 Hedge
  accounts` already uses for *its* object's buttons, and is what your second
  screenshot was pointing at. The two toolbars then follow one rule: **an
  object's actions sit on the panel that shows the object.**
- `＋ buy a challenge` is the one that is arguably global (you might want to
  open a lineage from anywhere). It is also the action for *"Nothing on the
  line"*, which is a Now-tab state. It goes to Now with the rest.

**"there is no button to the hedge accounts?"** — correct, there is not, and
after this change there should not be: Fund / Withdraw / ✎ / ▼ live on the
Hedge sub-tab's own panel head, which is where they already are and where they
belong. The inconsistency you spotted is being resolved in favour of *their*
arrangement, not the factory row's.

---

## 6. Factory internals

### 6a. Now → Economics: the four static cards

Moving, exactly as you said:

| Card | From | Why it is not a "now" fact |
|---|---|---|
| `K — hedge $/1%` | Now row 2 | frozen at stage start; cannot change until the stage ends |
| `Hedge ratio` | Now row 3 | a setting you typed |
| `Pairs observed` | Now row 3 | cumulative sample size |
| `Median basis` | Now row 3 | cumulative measurement |

**Staying in Now:** `Open pairs` — it is the only card on that row that can
change in the next second and the only one that means money is exposed right
now. Row 3 therefore collapses from four cards to one, so it stops being a row:
`Open pairs` joins row 2.

**Now becomes:**

```
row 1   Live · Account #15 · Equity · Today's loss          (unchanged)
row 2   Sunk cost · Recovered if it fails now · NET if it fails now · Open pairs
        🩺 Agents            ← the table, moved up from its sub-tab
        ⚖ Live pairs
```

### 6b. Agents table into Now

Above `⚖ Live pairs`, as asked. Rationale it earns on its own: *can the next
trade be hedged* is answered by the agent being up and the terminal being
linked, and that was one click away on a tab nobody opens when things are fine.

**Consequence:** `🩺 Agents` becomes an empty sub-tab. It is removed, and
`FACTORY_SUBS` drops to five — which means `showFactorySub`'s
unknown-name fallback has to catch a stored `'agents'`, exactly as it already
catches `'preflight'`. (The generalised `showSub` from item 3 gets this for
free.)

### 6c. Hedge → decluttered

You are right that the four bankroll cards do not belong there. `Available`,
`In hedge accounts`, `Settled result`, `Total` describe **the factory's whole
bankroll**, not the hedge account you are looking at — `Available` is cash that
is *not* in any hedge account at all.

They move to **Economics**, which becomes the money page. To stop Economics
from turning into the dumping ground, it gets section titles — it is 19 cards
otherwise:

```
💰 The bankroll          Available · In hedge accounts · Settled result · Total
⚙ The instrument         Hedge ratio · K — hedge $/1% · Pairs observed · Median basis   (tight)
🔬 Friction and latency   Λ · λ exec · λ basis · This stage · Latency p50 · p95 · Mandate
⚖ Is the insurance worth it   Settled lineages · Pass rate · Net with hedge · Cost
📊 Verdict
```

*Not* the 💵 Money tab: that tab is the **ladder's** bankroll off `cash_flow`,
and two different "Available" figures under one heading is how attempt 13 lost
its accuracy in the first place.

### 6d. Hedge accounts — column order and the modal

**Column order.** Today: `account · status · login · funded · earned · paid out
· book · broker · drift · last seen`. The identity of the thing and its health
are split by six money columns, so "is it alive" is read at the far right.

Proposed: **identity and health first, then the money story left-to-right in
the order the money moves, then the check.**

```
account · status · last seen │ login · funded → earned → paid out → book │ broker · drift
```

**The modal.** `💵 Its money` and `🧾 What it carried` are two full tables for
one account, below a chart, below four more cards — on a page listing exactly
one account. Click the row:

```
┌─ 💰 Exness hedge float ────────────────────── ACTIVE ─┐
│  Funded with   Broker says   Profit   Book vs broker  │   ← the 4 cards
│  📈 the equity curve                                   │
│  💵 Its money        (table)                           │
│  🧾 What it carried  (table)                           │
└────────────────────────────────────────────────────────┘
```

Same pattern as the trades-history modal: a native `<dialog>`, ESC / ✕ /
backdrop all close it, and — the rule that one already follows — **the 4s poll
must not rebuild a dialog you have open**, so the modal re-fills from the cache
and only redraws the Vega curve when its spec changes. `/factory/hedge` already
takes `?hedge_account_id=`, so this is a fetch, not a new endpoint.

The Hedge sub-tab is then **one panel**: the accounts table with its Fund /
Withdraw / ✎ / ▼ buttons. Clean, as asked.

**One trade-off, stated plainly:** with exactly one hedge account today, you
lose the at-a-glance `Book vs broker · agrees`. I will keep that one fact on
the table row — it is already there as the `drift` column, coloured — so the
reconciliation verdict is still visible without the click. Everything else is
detail and earns a click.

---

## Work plan

| Phase | What | Files | Risk |
|---|---|---|---|
| **1** | **The router fix** + tests + the one-off cleanup script | `router.py`, `checks/factorycheck.py`, `tools/` | low, isolated, ships on its own |
| 2 | Generalise `showSub`; merge Safety/News/Channel; `wwa_tab` migration | `dashboard.html` | low |
| 3 | Pipeline chips | `dashboard.html` | low |
| 4 | Terminals table + conditional master banner | `dashboard.html` | medium — two renderers become one |
| 5 | Factory: split the toolbar, Now/Economics card moves, Agents up, sub-tab removal | `dashboard.html` | medium |
| 6 | Hedge modal | `dashboard.html` | medium — new dialog, poll interaction |
| 7 | `checks/controlcheck.py` id expectations; render every panel through `pagerender.js` against live payloads; `factorycheck`; deploy via `push.ps1`; verify the served page | `checks/`, VPS | — |

Phase 1 is a server change and wants its own commit and its own deploy. Phases
2–6 are all `dashboard.html` and go together.

**No schema change.** Nothing here adds a column or a migration.

---

## What I need from you

1. **Phase 1, the a13 row:** delete the phantom `routing_decision`, or keep it
   as the historical record of what the router did? (Default if you do not say:
   **delete**, with a backup.)
2. **`🛡 Guardrails`** as the merged tab's name — or your own.
3. The overlap chip turning amber at **≥0.80** — my number, not the code's.
4. The **alert-count badge** on the Guardrails tab: in or out?

Everything else I will do as written.
