# Edge-case audit — the whole hedging system

> **CLOSED 30 October 2026.** Every finding below is fixed; two are answered
> differently from the way this document proposes, with the reasoning in full.
> See **`edge_case_audit_2026-10-27_resolution.md`**, which is the companion to
> this file and not a replacement for it — the arguments for WHY each of these
> costs money are here and are not repeated there.
>
> This file is left exactly as it was written. A finding rewritten after the
> fact to match what was built stops being evidence.


**27 October 2026.** A full read of `Prop_Hedge/prop_hedge/` (7,750 lines), the
hedging half of `wwa_simulator/wwa/live/`, and the live state of the control
host, looking for every way this system can behave in a way nobody intended.

The brief was: *the challenge costs $600, but an execution or management error
can cost $3,000.* So the ranking below is not by how clever the bug is. It is by
**how much money the failure can take, times how ordinary the trigger is.**

Every finding carries evidence from the source or from the live box, not a
suspicion. Where I checked something and it was fine, it is in §4 — so you know
what not to spend time on.

---

## 0. The one-page answer

| # | Finding | Trigger | Worst cost | Sev |
|---|---|---|---|---|
| **F1** | The hedge float cannot carry the hedges it is told to place, and the preflight row that should say so is hardcoded to pass | gold moves ~$13 against the hedge | float gone **+ every prop trade naked at once** | 🔴 |
| **F2** | A transient requote on the hedge send leaves the prop trade unhedged **for ever** — nothing retries | one requote | one fully unhedged prop trade | 🔴 |
| **F3** | The stand-down path is dead code in the transport you actually run | a lineage settles | **2× over-hedge** — blowing up becomes profitable | 🔴 |
| **F4** | Basis is stored 10× too small; the alert threshold is 400 and never fires | every trade | the model is calibrated on a wrong number | 🟠 |
| **F5** | The hedge runs with no SL/TP for the first seconds of every trade, and nothing anywhere records whether it ever got them | every market entry on this account | exit parity absent; invalidates F19's premise | 🟠 |
| **F6** | `deviation: 20` is **2 cents** of gold | any fast market | hedge rejected exactly when needed → F2 | 🟠 |
| **F7** | A failed *partial* close still decrements the pair's lot count | partial close + requote | silently over-hedged for the rest of the trade | 🟠 |
| **F8** | No aggregate exposure cap — `max_hedge_lots` is per trade | 3 concurrent prop trades | compounds F1 | 🟠 |
| **F9** | Normal exit-parity closes raise a spurious `PROP TRADE IS UNHEDGED` critical | every pair where the hedge exits first | alert fatigue on the most important alarm | 🟠 |
| **F10** | `type_filling` is hardcoded to IOC | broker/symbol change | hard refusal → unhedged | 🟡 |
| **F11** | `validate()` lets the direct bus run with no control host | a config edit | no mandate, no heartbeat, dashboard dark | 🟡 |
| **F12** | A **critical** notification can be dropped silently | env not loaded on restart | you never hear about a naked position | 🟡 |
| **F13** | The outbox is never pruned | time | slow growth, heartbeat scan | 🟢 |
| **F14** | Events can reach the server out of order after an outage | any outage | ledger confusion (partly handled) | 🟢 |

---

## 1. The three that can actually cost $3,000

### F1 — The hedge float cannot carry the hedges it is told to place 🔴

**The live numbers, right now:**

| | |
|---|---|
| hedge account equity | **$1,362.48** |
| margin free | $1,159.64 |
| margin in use | **$202.84** (so ~1:2000 leverage) |
| open hedge | **1.00 lot XAUUSDr** |
| policy ceiling `max_hedge_lots` | **6.0 lots** |
| `lots_per_prop_lot` | 0.2020 |

One lot of gold is 100 oz: **$100 of P&L per $1.00 of gold.** Against $1,362 of
equity that is **$13.62 of adverse movement to zero.** Today's own prop entries
span 4002.49 → 4057.03 — **$54.54 in a single session.** You are one ordinary
quarter-session move from a liquidation.

At the policy ceiling it is far worse: 6 lots is $600 per dollar, so the number
the system treats as its *safety limit* permits a position that **$2.27 of gold
liquidates.** A 10-lot prop trade (today's was 5 lots) sizes to 2.02 hedge lots
→ $6.81 to zero.

**Why nothing stops it.** `size_hedge` (`sizing.py:170`) caps on
`min(spec.max_lot, max_hedge_lots)` — a broker limit and a policy number.
`margin_free` and `equity` are reported by the agent, stored by the server
(`factory.py:1472`), and **never read by any guard.** I grepped the whole
control plane: there is no capacity check anywhere.

And the preflight row literally called *"can the hedge account carry it"*:

```python
# factory.py:2406
if hedge and hf.get("lots_per_prop_lot"):
    equity = float(hf.get("equity") or 0.0)
    factor = float(hf["lots_per_prop_lot"])
    detail = (f"{equity:,.0f} {hf.get('currency') or ''} - "
              f"{factor:.4f} hedge lots per prop lot")
    check("capacity", "hedge account", True, detail, "", warn=False)
```

It prints the two numbers and **passes unconditionally**. It never compares
them. `preflight`'s own docstring warns that *"a green tick next to 'nothing
reaches a broker' is how an operator comes to believe they are hedged when they
are not"* — this is that, on the row that matters most.

**Why this is the worst one.** The hedge loses money exactly when the prop
account *wins*. So the float is drained by a **prop winning streak** — the
scenario where you are least likely to be watching for trouble. And when the
broker liquidates:

1. Every hedge position closes at once.
2. `PairGuard` branch 2 fires for every pair: *"hedge closed while the prop
   position is still open — PROP TRADE IS UNHEDGED"*. All of them, together.
3. The float (~$1,400) is gone.
4. The sunk-cost recovery that K promises is gone with it — so if the prop
   account then fails, the $600 fee is a straight loss with nothing against it.

That is the $3,000 path, and it needs no bug anywhere else to fire.

**Fix, in order of value:**

1. **A capacity-derived lot ceiling, computed by the control host and shipped on
   the mandate.** Not a policy constant — a number derived from the float's own
   equity. Something like: the lots at which an adverse excursion of *X* (a
   configured number of dollars of gold, or a multiple of recent ATR) consumes
   no more than a stated share of equity. Then `max_hedge_lots` becomes
   `min(policy, capacity)` and `size_hedge` refuses above it, loudly, the way it
   already refuses everything else it cannot do honestly.
2. **Make the preflight row compare.** `state="bad"` when the next trade at the
   current factor would exceed the capacity ceiling; `warn` when it is within
   some margin of it. The row already has the equity and the factor in hand.
3. **A margin-level alert** on the hedge heartbeat (`equity/margin`), critical
   below some floor, so the float being thin is something you are told rather
   than something you discover.
4. **Decide the float deliberately.** `funded 6020.08`, `balance 1457.78` —
   $4,610 has been withdrawn. A float that thin cannot carry the lot sizes the
   mandate is issuing. Either the float goes back up or the factor comes down;
   the system currently assumes the first without checking.

---

### F2 — A requote on the hedge send leaves the prop trade unhedged for ever 🔴

`OrderResult.retryable` exists, is documented at length, is covered by tests —
and is **used nowhere in production code.** I grepped the whole package:

```
session.py:114        def retryable(self) -> bool:      <- the definition
tests/test_hedge_role.py:326,336,337                    <- the only callers
```

So when a hedge send fails:

```python
# hedge.py:336
if not res.ok:
    pair.state = "refused"
    pair.note = f"send failed: {res.comment} (retcode {res.retcode})"
    self.store.upsert_pair(pair)
    return [Action("refused", ..., severity="critical", ...)]
```

And `refused` is **not** in `LIVE_STATES`:

```python
# store.py:72
LIVE_STATES = ("pending", "open", "closing")
```

`PairGuard.sweep` iterates `store.live_pairs()`. A refused pair is therefore
**never looked at again by anything.** One critical line in the log at the
moment of failure, and then the prop position runs naked for its entire life.

The triggers are the most ordinary things that happen to an order: `REQUOTE`
(10004), `PRICE_OFF` (10021), `REJECT` (10006), `TOO_MANY_REQUESTS` (10024),
`connection lost` (10031). All five are in `_RETRYABLE` — the system knows they
are transient and does nothing with that knowledge.

The control host's `_check_naked` does catch it after 60 seconds and raises a
critical. That is a **notification, not a remedy** — and per your standing rule
the guard takes no action, so the alert is the end of the line.

**Fix.** A failed send must leave the pair in a state the guard revisits.
Concretely: add `"unhedged"` to `LIVE_STATES`, set it instead of `refused` when
`res.retryable` or `res.venue_shut`, and give `PairGuard` a branch that retries
the *open* with the same back-off ladder `_attempt_close` already uses
(0.25s → 60s, and 5s → 900s for a shut venue). Keep `refused` for the permanent
refusals — no mandate, wrong account, unmapped symbol, size over the ceiling —
because those genuinely are not retryable and should stay out of the live set.

The mechanism is already written and proven; it is applied to closing a hedge
and not to opening one. Opening is the side that costs money.

---

### F3 — The stand-down is dead code in the transport you actually run 🔴

Commit `5e6f6bc` *"A mandate must not outlive the lineage it was issued for"*
fixed a serious bug: a lineage settles, the operator resets the demo and starts
the next challenge, and for up to 900 seconds the agent is still hedging from
the **dead attempt's K** — a fresh eval1 (K ≈ 72) mirrored at a blown eval2's
(≈ 145) is a **2× over-hedge**, and an over-hedged failure pays out *more* than
was sunk, which turns blowing up into a profit. That is the one invariant the
whole model rests on.

The fix distinguishes three answers, and the distinction is carried by one flag:

```python
# mandate.py:465
def _answered(bus) -> bool:
    return bool(getattr(bus, "last_mandate_answered", False))
```

`HttpBus` sets `last_mandate_answered` in four places. **`DirectBus` does not
forward it.** It forwards `last_mandate_reason` and stops:

```python
# direct.py:159
@property
def last_mandate_reason(self) -> str:
    return getattr(self.mirror, "last_mandate_reason", "")
```

So under `DirectBus`, `_answered()` returns the `getattr` default — `False` —
always. `Answer.stand_down` is `answered and mandate is None`, so it is **never
true.** The agent can never stand down. It coasts on the cached mandate for the
full TTL, exactly as it did before the fix.

And both agents run that transport:

```
agents/hedge.yaml:7:  bus: direct
agents/prop.yaml:7:   bus: direct
```

The fix is live in the code and inert in the deployment.

**Fix.** One property:

```python
@property
def last_mandate_answered(self) -> bool:
    return bool(getattr(self.mirror, "last_mandate_answered", False))
```

…and a test that drives the stand-down path **over `DirectBus`**, not only over
`HttpBus`. The general lesson is worth writing down: *a safety behaviour proved
only against one transport is not proved for the deployment.* Anything read off
the bus with `getattr(..., default)` silently degrades to the default on a bus
that has not been taught it, and a safety flag whose default is "do nothing" is
the dangerous direction for that to go.

---

## 2. Measurement and parity

### F4 — Basis is recorded 10× too small, and the alert is effectively off 🟠

`_recompute_basis` takes the agent's own figure — measured in the hedge broker's
own points, from that broker's published spec — and prefers it over a local
guess. The docstring is emphatic about why: *"the first live fill was 316 points
to the agent and 31.6 here… the ledger was out by 10× on the number the whole
model is calibrated against."*

But look at **where** `reported` is passed:

| call site | passes `reported`? | is `hedge_entry` set yet? |
|---|---|---|
| `factory.py:890` — PROP_ORDER_PLACED / FILLED | **yes** | **no** — returns early |
| `factory.py:906` — PROP_MODIFIED | no | maybe |
| `factory.py:1029` — HEDGE_PLACED | **no** | **yes** |

On a market entry the prop fill arrives first, carrying the agent's `reported`
value — and `_recompute_basis` returns immediately because `hedge_entry` is
still NULL. Then `HEDGE_PLACED` arrives, `hedge_entry` is set, and that call
**does not pass `reported`**, so it falls through to the hardcoded
`× 100` guess the docstring says is wrong.

**Proven on the live box**, prop ticket `2129870098`:

```
agent's HEDGE_PLACED payload : basis_points = 159.99999999985448
hedge_position row           : basis_points =  15.9999999999854
```

Exactly 10×. The correct number is computed, sent, received — and discarded on
the only code path that ever has both prices.

It then gets worse, benignly: the live `basis_alert_points` is **400.0**, so
neither the true figure (160) nor the stored one (16) ever trips an alert. The
alarm has been silent because it is set ten times higher than the dashboard's
own stated threshold of 30 — and the factory check's comment admits tightening
it *"would have wedged the ledger on the first loose fill."*

**What it costs.** Not a trade, directly — but `basis_points` feeds
`lambda_basis`, the friction estimate, the cost-aware denominator that sizes K,
and the Phase 0 readiness gate (*median basis ≤ 30 pts*). All four are running
on a number that is an order of magnitude wrong. You will exit Phase 0 on
evidence that does not mean what it says.

**Fix.** Pass `reported=ev.get("basis_points")` on the `HEDGE_PLACED` call. Then
set `basis_alert_points` to a real number in the correct unit and watch what
fires — 160 points of gold is $0.16 on a 1-lot hedge, which on these stops is
material.

---

### F5 — The hedge is unbracketed for the opening seconds of every trade, and nothing records whether it ever gets brackets 🟠

This is how the account actually trades, from today's event log for prop
`2129870098`:

```
15:00:56.299  PROP_ORDER_FILLED   market, 5.0 lots, price 4057.03   (no sl, no tp)
15:00:56.533  HEDGE_PLACED        market, 1.0 lot,  price 4056.87   (no sl, no tp)
15:01:06.157  PROP_MODIFIED       <- the stop appears, ~10 seconds later
15:01:10.615  PROP_MODIFIED
15:01:17.120  PROP_MODIFIED
```

The prop trade is opened **with no stop**. `mirrored_brackets(None, None)`
returns `(None, None)`, so the hedge is placed with **no SL and no TP**. The
trader adds the stop ten seconds later and the mirror follows.

Ten seconds, on a 1-lot gold position, on a $1,362 account. And the window is
not bounded by anything — it is however long the trader takes.

In that window:

* **Exit parity does not exist.** Plan 6.5 — `hedge_tp = prop_sl`, the property
  that lets the hedge self-terminate at the broker if the agent dies — is simply
  absent. The hedge is a naked directional position whose only protection is
  this Python process staying alive.
* **The hedge has no stop loss at all.** If the prop leg closes and the agent is
  down, nothing closes the hedge. Ever.

And it is invisible. The `hedge_sl` / `hedge_tp` columns are **NULL on 0 of 57
pairs ever recorded**, while `prop_sl` is set on 54 of 57:

```sql
SELECT COUNT(*), SUM(hedge_sl IS NOT NULL), SUM(prop_sl IS NOT NULL)
  FROM hedge_position;
→ 57 | 0 | 54
```

`HEDGE_PLACED` only writes what the event carried (nothing, at placement), and
the `PROP_MODIFIED` branch writes `prop_sl`/`prop_tp` and never the mirrored
pair. So **the control host cannot answer "is this hedge bracketed?" for any
pair, ever** — the single question that decides whether the hedge survives the
agent dying.

**This also invalidates the stated rationale for the dead-man.** `PairGuard`
branch 4 (`hedge.py:1022`) closes the hedge when the prop side stops reporting,
and justifies it with: *"Mirrored brackets mean the hedge will still exit where
the prop trade would have, so this is a backstop."* When the brackets are `None`
that sentence is false, and branch 4 is taking a real, irreversible action on a
premise that does not hold.

**Fix:**

1. Write the mirrored brackets on the server from the `PROP_MODIFIED` path, so
   `hedge_sl`/`hedge_tp` stop being permanently NULL.
2. A preflight row and an alert: **a live pair whose hedge has no SL** is a
   standing critical, cleared when the brackets land.
3. In the agent, emit one `warning` Action per pair when a prop trade arrives
   with no stop — the comment in `_open` already promises this (*"say so once
   per pair rather than silently"*) and the code never does it.
4. Consider a **protective stop on the hedge even when the prop has none**, set
   from the capacity ceiling of F1 rather than from parity. An unbracketed hedge
   on a $1,362 float is the same exposure as F1 with no backstop at all.

---

## 3. Execution mechanics

### F6 — `deviation: 20` is two cents of gold 🟠

```python
# session.py:388 (place_market) and :481 (close)
"deviation": 20,
```

MT5's `deviation` is in **points of the symbol**. `XAUUSDr` is a 3-decimal
symbol — proven by F4's arithmetic: a price difference of 0.16 came back as 160
points, so one point is 0.001. Twenty points is therefore **$0.02 of gold.**

The observed entry basis on the live pair is 160 points — **eight times the
slippage the order is willing to accept.** It fills today only because the
deviation is measured against the broker's own quote at execution, not against
the prop side. In a fast market, a news spike, or the Sunday open, the hedge
order is rejected — and a rejected *open* is F2, which is permanent.

**Fix.** Express slippage in price, not points, and convert:
`deviation = int(slippage_dollars / spec.point)`. A sane budget for gold is
$0.30–$0.50, i.e. 300–500 points on this symbol. The same applies to `close`,
where a rejection costs a retry cycle rather than the trade.

### F7 — A failed partial close still shrinks the pair's lot count 🟠

```python
# hedge.py:614-618
if self.execute:
    self.session.close(pair.hedge_ticket, lots=lots)
pair.lots = round(pair.lots - lots, 2)
self.store.upsert_pair(pair)
```

**The result is not checked.** If the partial close is requoted or the venue is
shut, the hedge at the broker is unchanged — but the pair record now says it is
smaller. From then on the agent believes it holds less than it does: the hedge
is silently **over-sized** relative to the remaining prop position, and the
eventual full close uses the wrong figure. Nothing reconciles lot *size* —
`_reconcile_mirror` compares price and brackets, not volume.

**Fix.** Check `res.ok`; on failure leave `pair.lots` alone and put the pair
into the retry ladder. Separately, `round(x, 2)` should be the broker's
`lot_step`, not a hardcoded two decimals — correct for gold today, wrong the
moment a symbol with a 0.1 step appears.

### F8 — No aggregate exposure cap 🟠

`max_hedge_lots` is applied **per trade** (`sizing.py:170`). Three concurrent
prop positions produce three independent hedges, each sized against the same
ceiling, with no limit on the total. Today's factor of 0.202 and a trader
running three 5-lot positions is 3 lots of gold on a $1,362 float — $300 per
dollar of gold, liquidated by a **$4.50 move.**

**Fix.** The capacity ceiling from F1 must be computed against *open hedge
exposure plus the proposed trade*, not against the trade alone. The agent
already has `store.live_pairs()` in hand.

### F9 — A normal exit raises a spurious "PROP TRADE IS UNHEDGED" critical 🟠

`PairGuard` branch 2 (`hedge.py:989`):

```python
if pair.hedge_ticket and not hedge_alive:
    store.set_state(pair.prop_ticket, "closed", "hedge leg closed first")
    if prop_live is not None and pair.prop_ticket in prop_live:
        actions.append(Action("naked", ..., severity="critical",
            detail="hedge closed while the prop position is still open - "
                   "PROP TRADE IS UNHEDGED..."))
```

There is **no grace period.** Exit parity means both legs close at the same
price at the same moment — and whichever lands first, there is a window of up to
one snapshot interval in which the hedge is gone and the prop ticket is still in
the last snapshot. Every pair that exits hedge-first therefore raises a critical
alarm that is not true.

That is the most dangerous kind of false positive: it trains you to ignore the
one alert that means "you are carrying naked directional risk right now."

**Fix.** Give branch 2 the same treatment `_check_naked` already has on the
server — a grace period (it uses 60 s) before escalating, with the pair held in
a provisional state meanwhile, so a parity close resolves itself and only a
genuine orphan escalates.

---

## 4. Lower severity, still worth fixing

**F10 — `type_filling` hardcoded to IOC** (`session.py:391`, `:484`). A symbol
whose `filling_mode` forbids IOC answers `10030 UNSUPPORTED_FILLMODE`, which is
in **neither** `_RETRYABLE` **nor** `_VENUE_SHUT` — so it reads as a hard
failure and becomes F2. Read `symbol_info(symbol).filling_mode` and pick.

**F11 — `validate()` does not require a control host on the direct bus**
(`config.py:155-160`). It checks `control_url` and the key only for `bus: http`.
But `build_bus` constructs an `HttpBus` mirror for `direct` too, and that mirror
is the **only** source of the mandate and the heartbeat. A direct-mode config
with a blank `control_url` passes validation, builds a bus whose every request
fails, and the agent runs with no mandate while the dashboard shows both agents
dead. Require both whenever `bus != "local"`.

**F12 — A critical notification can be dropped silently.** `enqueue` writes
`state='dropped'` when `_would_send` is false (`notify.py:310`), and
`_would_send` returns false if `configured()` is false — i.e. if the Telegram
env vars are not loaded. One **critical** (`mt5_heal_failing:M`, 25 Oct) is
already `dropped` in the table. A restart that loses the env turns every alert
into a silent table row. Worth an explicit guard: a dropped *critical* should
itself be visible on `/health`.

**F13 — The outbox is never pruned.** `Store.prune_sent` is defined
(`store.py:169`) and called from nowhere. The table grows for the life of the
install, and every heartbeat runs `unsent(limit=1000)` against it. Slow, not
dangerous — call it on a daily clock in the supervisor.

**F14 — Events can reach the server out of order after an outage.**
`HttpBus.publish` sends a new event immediately even while older ones sit
unsent, and `drain` catches up later. The server already handles the specific
case it has met (a `HEDGE_PLACED` arriving nine minutes after its
`HEDGE_CLOSED`), but the ordering is a structural property, not an accident, and
each new handler has to be written knowing it.

**F15 — Clock skew between the two hosts.** `_snapshot_covers` compares
`prop_seen_at` (prop host's clock) against `pair.opened_at` (hedge host's
clock). Both agents are on the same PC today, so this is inert — but it stops
being inert the moment one role is moved, and the failure is the guard either
closing a live pair early or never closing a dead one. Worth a note in the
config, or a skew measurement on the heartbeat (the field exists for it).

---

## 5. What I checked and found sound

Not everything is a problem, and these are the parts worth **not** touching:

* **Replay safety.** `Event.key` + `INSERT OR IGNORE` on both the agent outbox
  and `factory_event` is correct, including the subtle parts: snapshots carry a
  process-unique counter, `PROP_MODIFIED` carries `seq` so a bracket returning
  to a previous value is not swallowed, and partial closes key on the
  strictly-decreasing volume.
* **`ingest` cannot be wedged by one bad event** (`factory.py:781`) — the row is
  committed before `_apply_event` runs, and a failure raises an alert instead of
  500-ing the batch.
* **The read-only prop session.** `ReadOnly` raises in-process on every write
  path. Belt and braces over the investor login, and correct.
* **The relogin guard.** The prop role detects an account change between
  snapshots and re-seeds instead of emitting fabricated fills; the hedge role
  re-reads `account().login` immediately before every send. Both are responses
  to real incidents and both are right.
* **`_prop_is_stale` and `_snapshot_covers`.** The two hardest pieces of
  reasoning in the system — "a process that just started has not observed
  anything" and "was the account looked at *after* this pair existed" — are
  correct, including the `>=` for Windows' 15 ms clock granularity.
* **The venue-shut third answer** and its 5 s → 900 s back-off. Correct, and the
  ladder is exactly what F2 should reuse.
* **Notification delivery.** Working: today's criticals were delivered within
  3 seconds.
* **`size_hedge` refuses rather than clamps.** Rounding *down* to the lot step,
  refusing below the minimum and above the ceiling rather than silently
  adjusting, is right for the same reason everywhere else: an over-hedged
  failure pays more than was sunk.

---

## 6. Suggested order of work

**Before the next trade**

1. **F1** — a capacity ceiling on the mandate, and make the preflight row
   compare instead of passing. This is the one that can take everything.
2. **F3** — the one-line `last_mandate_answered` forward on `DirectBus`, plus a
   test over that bus.

**This week**

3. **F2** — a retryable `unhedged` state and a `PairGuard` branch to open it,
   reusing the back-off ladder that already exists.
4. **F6** — slippage in dollars, converted to points.
5. **F5** — record the hedge's brackets, alert on a live pair with none, warn
   once per pair on a prop trade with no stop.
6. **F7** — check the result of the partial close.

**Then**

7. **F4** — pass `reported` on the `HEDGE_PLACED` recompute, then set a real
   `basis_alert_points` and watch what fires.
8. **F9** — a grace period on branch 2, so the critical means something.
9. **F8** — make the capacity ceiling aggregate.
10. F10 – F14 as cleanup.

---

## 7. The pattern underneath

Four of the findings above are the same shape, and it is worth naming because it
will produce the fifth:

> **A safety mechanism that is written, tested, and not wired to the path that
> matters.**

* `OrderResult.retryable` — written, tested, called by nothing (F2).
* The stand-down — written, tested over `HttpBus`, inert over the bus that runs
  in production (F3).
* `_recompute_basis(reported=…)` — written, correct, passed only on the call
  that returns early (F4).
* The `capacity` preflight row — written, reads the right two numbers, hardcoded
  to pass (F1).

The common cause is that each was verified *in the shape it was written*, not
*on the path it has to defend*. The defence against it is the same one this
codebase already applies to brokers and to fakes: **test against reality, not
against the record.** A test that proves `retryable` returns True for 10004 does
not prove anything retries. A test over `LocalBus` does not prove the deployed
transport behaves. The question to ask of every guard is not "does it compute
the right answer" but "what, specifically, acts on it, and is that path the one
a real failure takes."
