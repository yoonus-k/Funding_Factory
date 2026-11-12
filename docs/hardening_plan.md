# Hardening the factory for production

**Written 12 November 2026.** Everything below was read out of the running
code and the live database, not inferred from the design. Line references are
to the state of the two repos on that date.

Three decisions from the operator shape this plan, and they remove more work
than they add:

1. **Assume the prop account cannot auto-trade.** Algo trading will be off on
   prop accounts in future, so no EA places orders there. The account is
   traded **by hand**.
2. **Nothing is ever re-hedged.** A hedge that has gone is gone.
3. **One risk is accepted on purpose:** the hedge closing at a loss on a move
   that never carried the prop leg to its own target. That is the price of
   two brokers and one spread, and it is not a fault to be engineered away.

---

## What that first decision changes

The copier stops being part of the factory's chain. Today it is:

    master EA -> control host -> slave EA -> prop account -> prop agent -> hedge

With algo trading off it becomes:

    the trader's own hand -> prop account -> prop agent -> hedge

The hedge side does not care, and that is not luck: `roles/prop.py` diffs the
whole position set every tick and **does not ask who opened a position**. A
trade placed by hand is a new row in `positions_get()` and is mirrored exactly
like a copied one. Tasks 1-5 below are all on that observed path and are
unaffected by the change.

What *does* change is everything the router decides. **A gate that refuses to
send an order cannot refuse an order the trader places themselves.** Every
guard in `router.evaluate` — the daily loss lock, the fail-line proximity, the
duty cycle, the risk ceiling — becomes advisory the moment the copier is out
of the loop. The system can only *tell the trader*, before and after. Tasks
6-9 are written so that the same facts that used to stop an order now reach
the operator as words.

---

## What is true today, audited

### The risk is never reduced to fit. It is all or nothing.

`router.risk_pct_for` is:

```python
return min(float(account["risk_pct"] or 0.0),
           float(policy["max_risk_pct"] or 100.0))
```

A per-account number clipped by a fleet-wide ceiling. **Headroom is not in
it.** The verdict then carries that number verbatim:
`verdict["computed_risk_pct"] = risk_pct`.

So for the question "the account is 8% down with 2% left — does the copier cap
the trade to 2%?": **no.** There is no path that shrinks a trade to fit. Each
gate is binary — the full risk goes out, or nothing does.

And the two gates are not equally informed:

| gate | knows the trade's size? | |
|---|---|---|
| daily loss | **yes** | `daily_floor` compares the room against `risk_amount + daily_buffer_pct`, and takes the stricter of that and the 20% proximity floor |
| fail line | **no** | compares the room against `allowance × fail_proximity_pct` only |

`daily_floor`'s own docstring describes being taught this: *"A guard against
breaching the account has to know how big the next loss can be."* **The
fail-line gate never got the same lesson.** Worked through with today's live
settings (`max_risk_pct 4.5`, `fail_proximity_pct 20`, `daily_proximity_pct
20`, `daily_buffer_pct 0.2`):

    account         92,000.00     (8% down from 100,000)
    fail line       90,000.00     room 2,000.00
    allowance       10,000.00     x 20% = 2,000.00
    test            2,000 < 2,000  ->  False  ->  NOT skipped
    risk sent       3.33%  ->  3,063.60
    if it loses     88,936.40  =  -11.06%   ->  the account is blown

The daily gate does not save it either: with 5,000 of daily room and a floor
of 3,263.60, it passes. **The copier would send a trade that can fail the
account.** This is Task 6, and it is the most serious item in this document.

### Why the last three orders were not copied

Live, 12 November, from `routing_decision`:

    11375290128   skip   daily_loss_lock
    11375362278   skip   daily_loss_lock
    11375407649   copy   on_duty          risk 1.00%   delivered
    11375442531   skip   daily_loss_lock

    day opened at   100,000.00
    account now      96,652.96     down 3,347.04 today (3.35%)
    daily line       95,000.00     room 1,652.96
    risk at 3.33%     3,218.54  +  200.00 buffer   ->  does not fit

The refusals were correct. The one that went through was sized at 1.00%, which
fits; the risk was raised to 3.33% immediately afterwards and everything since
has been refused.

**And none of it was said out loud.** `routing_decision.reason` is written and
rendered in the Pipeline calendar, and that is all. Nothing raises an alert,
so nothing reaches the channel. Hedge refusals *are* loud — `HEDGE_REFUSED`
raises a `critical` and is pushed — which is exactly the asymmetry to remove.

### Exit parity, and the one risk being accepted

Both legs carry their own broker-side brackets, so they exit together even if
every process here is dead. Which one goes first is decided by the book:

| | prop leg (BUY) | hedge leg (SELL) | first out |
|---|---|---|---|
| winning | TP on the **bid** | SL on the **ask** | **hedge** |
| losing | SL on the **bid** | TP on the **ask** | **prop** |

Whichever leg exits on the bid goes first. Both orderings are ordinary, both
are handled — the 60-second naked grace exists precisely because the hedge
leads on every winner.

The operator's cases, answered:

* *"the hedge hit the SL of a buy — the hedge should close"* — it does, at the
  broker, on its own bracket. Nothing here is involved.
* *"the prop hit the SL of a sell — the hedge's buy position may not get
  closed; it should be closed"* — correct, and this is the one that must never
  be allowed to fail. `_on_prop_closed` -> `_close_hedge` does it today, with
  a retry in sweep branch 1 if the send is refused. Task 5 makes that
  guarantee explicit and loud rather than merely present.
* *"the only risk is the hedge closing at a loss while the prop did not reach
  its TP"* — accepted, by decision. No task tries to prevent it.

---

## The tasks

Ordered by what they protect. Each names the file it lands in.

### 1. A resting mirror is not cover — the agent

**Today:** when the prop order fills and the mirrored order has not yet
triggered, `HedgeRole._on_prop_filled` finds the pair in `pending` and
returns no action, on the stated assumption that *"our mirror is resting at
the prop order's own price and fills on its own"*. True of the price, false of
the book side: the two legs fill off opposite sides, so a wick can take one
and not the other. `sweep` then treats a resting order as `hedge_alive` and
every branch skips.

**Change:** in `sweep`, a pair whose prop ticket is in `open_tickets` while its
mirror is still in `resting` raises a **warning** naming both states.

**Not doing:** converting it to a market hedge. That is hedging a position the
market has already moved away from, and it is the spread risk the operator has
accepted.

`prop_hedge/roles/hedge.py`

### 2. The host's "is it covered?" test means what its comment says

**Today:** `factory._check_naked` counts a prop position as covered when
`hedge_ticket IS NOT NULL` and the state is not `closed`/`refused`. Its own
docstring says the opposite: *"the thing that makes a prop position safe is a
position at the hedge broker."* A resting order satisfies the code and not the
sentence.

**Change:** cover requires a hedge leg the agent reports as a live **position**.
A pair still waiting for its mirror to trigger reads as uncovered.

**Why it matters more after algo-off:** this host-side check is independent of
the agent, and with no copier in the chain it is the only thing comparing the
two sets from outside.

`wwa/live/factory.py`

### 3. A prop fill on a pair whose hedge already died

**Today:** `_on_prop_filled` finds the existing pair, the `state == "pending"`
branch does not apply because the pair is `closed`, and it returns `[]`. The
position runs uncovered for the rest of its life.

**Change:** raise a **critical**. (No new hedge — decision 2.)

`prop_hedge/roles/hedge.py`

### 4. Say why the hedge went, every time

**Today:** sweep branch 2 sees the hedge gone and the prop still live, waits
out the 60-second grace, then reports `PROP TRADE IS UNHEDGED` without knowing
whether the hedge exited at its own SL — the designed outcome, premium spent —
or was stopped out on margin, closed by the broker, or closed by hand.

**Change:** read the realised exit with `session.closed_pnl` and name it. At or
within tolerance of its own SL: *"the hedge exited at its stop as designed"*,
severity **warning**. Anything else: **critical**, with the exit price in the
message.

Same message, two very different situations; today they are indistinguishable
in the log.

`prop_hedge/roles/hedge.py`

### 5. When the prop leg ends, the hedge leg ends — guaranteed and audible

The operator's own requirement, and the one invariant left standing now that
re-hedging is off the table.

**Today:** it works — `_on_prop_closed` -> `_close_hedge`, and sweep branch 1
retries a refused close with back-off, branch 3 catches a prop leg that
vanished with no event. What is missing is proof and noise: a close that keeps
failing backs off quietly, and the operator learns about a stranded hedge from
the Hedge tab rather than from the channel.

**Change:**

* a close that has been retried past a threshold raises a **critical** naming
  the attempts and the last broker message;
* a pair whose prop leg is gone while its hedge is still at the broker, past
  the grace, is reported as `STRANDED HEDGE` — the mirror image of the naked
  alert, which does not exist today;
* a check that drives both paths, so the guarantee is tested rather than
  believed.

`prop_hedge/roles/hedge.py`, `checks/` in the simulator

### 6. Teach the fail-line gate how big the next trade is

**The serious one.** See the worked example above: an account 8% down can be
sent a trade risking 3.33% and be blown by it, because the fail gate compares
room against a fixed share of the allowance and never against the order.

**Change:** mirror `daily_floor`. The fail gate takes the **stricter** of

* `allowance × fail_proximity_pct` — the existing floor, which stops the last
  of the allowance being nibbled away, and
* `risk_amount + fail_buffer_pct × base` — one full loss plus a cushion.

**Skip, do not shrink.** Consistent with the daily gate, and a trade sized to
exactly the room left is one that blows the account precisely when it loses.
If capping is wanted instead it is a different decision and should be made on
purpose; this plan assumes skip.

**After algo-off** this gate stops *sending* nothing, because nothing is sent.
It keeps earning its place through Task 8: the same arithmetic, shown to the
trader before they size the position by hand.

`wwa/live/router.py`

### 7. No silent refusals

**Today:** a routing skip writes `routing_decision.reason` and nothing else.

**Change:** every refusal that is not part of the design raises an alert, which
means it reaches the channel through the existing `safety.raise_alert` ->
`notify.enqueue` path. In words, with the numbers:

> not copied — 1,652.96 of daily room left, this trade needed 3,218.54

**Stays quiet:** `resting` (the duty cycle), `pending_ladder`, `not_seated`.
Those are the strategy working, and an alert per rotation step is how an
operator learns to ignore alerts.

**Speaks up:** `daily_loss_lock`, `near_fail_line`, `node_stale`,
`node_unbound`, `account_locked`, `awaiting_reconciliation`, `fleet_risk_cap`,
`factory_unwatched`, `halted`, `news_blackout`.

One alert per refused signal — the dedupe key carries the signal id — so a
repeated condition is one line, not one per poll.

`wwa/live/router.py`, `wwa/live/safety.py`

### 8. The same numbers, before the trade, for a hand-traded account

The replacement for the gates once the copier is gone. The host already
computes room to the daily line, room to the fail line, and what one trade at
the account's risk setting would cost. Today they are only ever used to decide
whether to send an order.

**Change:** surface them on the Factory card as a standing line — *"room today
1,652.96 · to the fail line 6,652.96 · a 3.33% trade risks 3,218.54"* — and
raise a warning when a position is opened whose stop distance implies more
risk than the room allows. After the fact is still before the next one.

`wwa/live/web/dashboard.html`, `wwa/live/factory.py`

### 9. The last refusal, where the operator actually looks

`routing_decision.reason` renders in the Pipeline calendar. The Factory tab,
which is where this account is watched, does not show it.

**Change:** the Factory "Now" card carries the last verdict for this account
and its reason.

`wwa/live/web/dashboard.html`

---

## Deliberately not doing

* **Re-hedging anything** — operator decision. Tasks 1, 3 and 4 detect and
  report; none of them opens a position.
* **Preventing the accepted risk** — the hedge closing at a loss on a move that
  did not carry the prop leg to its target.
* **The slave EA's forced market entry** without a distance check
  (`Trade_S.mq5`, ~line 1099). Left as it is, by decision — and it leaves the
  chain entirely once algo trading is off.
* **Capping risk to fit the room.** Task 6 skips instead. Flagged here because
  it is a real alternative and the choice should be deliberate.

## Order of work

Tasks 6, 5, 2 first — they are the ones where the gap can cost an account.
Then 1, 3, 4. Then 7, 8, 9, which are about knowing rather than about
exposure.

Each task ships with a check in `checks/` or `tests/`, and the whole suite —
421 control checks, parity, grid, doctrine, store, and the agent's own
364 — passes before anything is deployed.
