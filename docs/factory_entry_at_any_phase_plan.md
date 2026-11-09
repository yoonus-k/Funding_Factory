# The factory takes any phase, and feeds the ladder

**Status:** rev 10 — **§2 is BUILT, TESTED AND DEPLOYED.** What remains is
§4, the one-time migration of the five fleet accounts, which is operator
work rather than code.
**Date:** 8 Nov 2026

### Built, in four deploys

| § | What | Where it landed |
|---|---|---|
| 2.3 | K sized on the fall that is left | `hedger._spans_for`, `quote`, `start_stage`, `close_stage` · schema **v38** |
| 2.1 / 2.2 | `open_lineage` takes `phase`, `opening_balance`, `carried_in` | `factory.open_lineage`, `_resolve_stake`, `open_preview`, `POST /factory/lineage/preview` |
| 2.2 | **the stake is `fee + carried_in`, stored and subtracted** | `hedger.CARRIED_IN_SQL`, `set_carried_in`, `effectiveness`, `factory._lineage_net`, `journey`, `edit_lineage` · schema **v40** |
| 2.4 | risk per trade, on the row menu, with the policy cap said out loud | `dashboard.html` |
| 2.5 | the copier may feed a factory account | `factory.prop_is_watching`, `router.evaluate`, `fleet.node_bind` |
| 2.6 | `graduate` hands the account to the ladder | `factory.graduate`, `active_lineage`, `journey`, `hedger.mandate`, `FACTORY_OWNED_IDS` · schema **v39** |
| — | pause / resume copying, from the row menu | `dashboard.html` |
| — | the ＋ dialog shows K, the spans and both outcomes before you commit | `dlg-buy` |

### The one this plan got wrong

§2.2 said the ＋ dialog should take a **sunk cost**, defaulting to the
fee. It shipped that way, and it was two mistakes in one field.

* **Nothing subtracted it.** Every report of a RESULT -- `_lineage_net`,
  the journey row, the Hedge tab's history, and the break-even solve in
  `hedger.effectiveness` -- measured the cost of an attempt as its
  `eval_fee` cash flow. For a lineage bought fresh that is exact: the
  climb through Phase 1 and Phase 2 is a run of negative `hedge_pnl`
  rows on the same account, so the fee is genuinely the only part of the
  stake without a row. A lineage entering at Phase 2 or funded breaks
  that, and nothing noticed. Account 37 blew owing 1,800, the hedge
  returned 1,867.13, and the journey reported **+1,260.55** instead of
  +60.55.
* **The form was ambiguous.** It asked for the fee AND the sunk cost,
  and said nowhere whether the second included the first. It did. So
  "600 fee, 1,800 sunk" and "600 fee, 1,200 of hedge losses" were the
  same purchase typed two ways, and one of them sizes K at a third of
  what it should be.

Both are fixed by asking for the one thing the system cannot know. The
field is now **hedge losses already taken on this account**, it defaults
to zero, and the readout's first line is `Total to win back  1,800.00 =
600.00 fee + 1,200.00 already lost` -- the addition is on the screen as
it is typed. `carried_in` is a column on `hedge_ledger` (v40) rather
than a derivation, because `edit_lineage` moves a stage's
`sunk_at_entry` when a fee is corrected and would have invented a
carried-in out of a price cut. Both halves of the stake are correctable
from the edit dialog; only the fee writes a cash row.

Four adjacent bugs were found and fixed on the way, none of them in scope
when this was written:

* **`control.promote` did not restate the books**, so an account promoted to
  eval2 read the old stage's closing balance against the new stage's
  starting balance (§4).
* **`fleet.headroom` and `factory.daily_room` disagreed about the daily
  line** on a floating profit — 13,000 of room in the fleet table against
  5,000 on the Factory card, for five days, after one half was fixed on
  4 Nov and the other was not.
* **a closed account was skipped rather than excluded** from the routing
  candidates, so dropping the factory exclusion put twelve dead lineages
  into the forecast as a permanent "no terminal bound".
* **the risk dialog never mentioned `max_risk_pct`**, so 5% stored 5,
  routed 4.5, and the row read 5.00% for ever.

Every suite passes: factorycheck, controlcheck (417), livecheck, parity,
doctrine, hedgeparity, css.

---

---

## 1. The model

**An evaluation is born in the factory, hedged all the way through, and goes
to the ladder only once it has graduated.** Never the other way round.

```
   buy a challenge
         |
   +-----v----------------------------------------+
   |  THE FACTORY        one account at a time     |
   |  hedged, eval1 -> eval2 -> funded             |
   |  blown at any point -> gone, settles at ~0    |
   +-----+-----------------------------------------+
         | graduated: funded, first payout taken
         v
   +-----------------------------------------------+
   |  THE LADDER         many accounts, unhedged    |
   |  seats, rotation, the copier                   |
   +------------------------------------------------+
```

The five accounts sitting in the fleet today went straight to the ladder
without ever being hedged. That was the mistake. They go into the factory,
and after that the only way into the ladder is through it.

### What the factory decides, and what it does not

| | |
|---|---|
| It decides | how much hedge sits behind the account (K), and when the attempt is over |
| It does **not** decide | how the account is traded. Copied from the master, or placed by hand — the hedge mirrors whatever the prop agent sees on that terminal |

Copying works **inside** the factory and is independent of the ladder: a
factory account can take the master's trades without a seat, a rung or a
rotation slot.

---

## 2. What has to change — six things

### 2.1 `open_lineage` takes a phase, an opening balance and a sunk cost

Today it hardcodes `phase="eval1"`, the firm's start balance, and
`sunk_cost = fee`. It gains three arguments:

```
POST /factory/lineage   { firm_id, fee, phase, opening_balance, sunk_cost }
```

* **`phase`** — `eval1`, `eval2` or `funded`. The firm row already holds each
  stage's own target and fail line (`hedger.stage_params`); nothing else is
  needed.
* **`opening_balance`** — defaults to the firm's start balance.
  **Refused below it.** 100k account, 100k or better.
* **`sunk_cost`** — defaults to the fee. §2.2 is what it is for.

That is the whole of "enter at any phase". No adoption mechanism, no second
code path, no release button.

### 2.2 The fee and the sunk cost are two different numbers

They have been the same number since day one because a lineage always started
fresh, where the only thing spent was the fee. Entering at a later phase
breaks that.

> *An account that cost 600, where the hedge lost 600 in eval1 and 1,200 in
> eval2, going into the factory at FUNDED.*

```
fee        =   600      what left your CARD      -> a bankroll cash_flow row
sunk_cost  = 2,400      what the hedge must WIN BACK -> the ledger only
             600 fee + 600 eval1 + 1,200 eval2
```

**They are booked in different places and must not be confused.** The 1,800 of
hedge losses already left the float weeks ago and is already in the float's
balance; writing it as a cash flow now would count it twice and make the
bankroll wrong by 1,800. Only the fee is money moving today.

What that buys, with the funded fail line at 10% and friction at ~0.6 points:

```
K        = 2,400 / (10.0 - 0.6)     = 255.32 per point
blows    = 255.32 x 10 pts          = 2,553   against 2,400 sunk    OK
payout   = 5% x 100k x 80% split    = 4,000
           credit_payout drives sunk to 0, K to 0, hedging stops.
           It has paid for itself and graduates clean.
```

Leave `sunk_cost` at the 600 default instead and K is 63.83, a blow-up returns
638, and **you are 1,762 short with the system reporting it settled at zero.**

**Where the number comes from.** The fee is on the account's own `eval_fee`
row when there is one. The prior hedge losses are not — they happened on the
float, outside this lineage — so they are typed, off the float's statement,
and **rounded DOWN**. Over-stating makes K too big, a blow-up pays more than
was spent, and failing becomes the profitable outcome. Under-stating only
leaves you partly uninsured.

The dialog says so, and turns the *"if it blows"* line red the moment the
figure entered would return more than it claims was spent.

### 2.3 K is sized on the fall that is actually left

One line in `hedger.start_stage`, and the only change with money in it.

```python
# today
denom = p.mll_points - allowance            # the FIRM's max loss

# instead
cover_points = (opening_balance - fail_price) / starting_balance * 100
denom        = cover_points - allowance
```

**Why.** `p.mll_points` is the right span only when the stage opens exactly at
the starting balance. Open at 101,500 against a 90,000 fail line and there are
11.5 points of fall, not 10:

```
K old   = 550 / (10.0 - 0.6) = 58.51/pt  ->  blow-up pays 672.90 vs 550 sunk
K new   = 550 / (11.5 - 0.6) = 50.46/pt  ->  blow-up pays 580.00 vs 550 sunk  OK
```

The old way **makes failing the challenge profitable** — the one direction
this system must never drift in. And §2.1's rule, never below the initial
balance, guarantees the error always runs that way.

The matching half: `close_stage` books the pass premium as `K × target_points`
and that becomes `K × climb_points`, measured from the same opening balance.

**Opening at exactly the initial balance gives the identical number to today.**
That is the first test written.

### 2.4 Risk per trade, changed in one click

`prop_account.risk_pct` is what the slave sizes a copied trade to, and
`router.risk_pct_for` already reads it off the account rather than the policy:

```python
return min(float(account["risk_pct"] or 0.0),
           float(policy["max_risk_pct"] or 100.0))
```

So *"4% on the next one, 5% after it stops out"* already works mechanically —
the value is read when the signal is evaluated, so a change applies to the
**next** trade and nothing already open. Three things are missing:

1. **It is on the wrong tab.** Editing it means leaving the Factory tab for
   the Fleet table. The live lineage header gets the control directly:
   `risk 1.00%` as a button, one click, type, done.
2. **The policy clips it silently.** `max_risk_pct` is **4.5** today, so
   typing 5% gives you 4.5% and nothing says so. The dialog must show the
   effective figure after clipping — and if you want 5% to mean 5%, the
   ceiling is a policy setting, not a code change. (`MAX_SANE_RISK_PCT`, 20,
   is the outer guard and stays.)
3. **It should show what it does to the hedge.** The hedge is
   lot-proportional: `lots_per_prop_lot` is a ratio, so doubling the prop risk
   doubles the hedge with no mandate refresh and no re-freeze of K. Good —
   but it also doubles what the float is asked to carry, against
   `capacity_lots` of 1.28 today. The dialog shows the prop lots that remain
   affordable at the new figure.

No new column, no change to how sizing works. One control, moved to where the
decision is made, with the ceiling and the float's capacity shown next to it.

### 2.5 The copier can feed a factory account

**How a trade reaches a slave today**, which the plan had not spelled out:

```
  Master EA  --POST /trades/open-->  signal row  (seq, master_ticket)
                                          |
                            router.evaluate, per account
                                          |
                            routing_decision  (one row per NODE)
                                          |
  Slave EA  --GET /trades/active-->  routed_instructions(node_id)
                                     {master_ticket: {risk_pct, tp}}
```

Two things tie an account into that chain, and only two:

* **`node.account_id`** — which slave terminal is this account
  (`fleet.node_bind`).
* **`occupancy`** — the seat, which is what `evaluate` requires before it
  will consider the account at all.

**The ladder is the second one. The copier is the first.** They have been
treated as one thing, and separating them is the whole change.

So, exactly two edits:

```
fleet.node_bind      raises on a factory account  ->  allowed when
                     `prop_is_watching` is true

router.evaluate      WHERE account_id NOT IN (FACTORY_OWNED_IDS)  -> dropped,
                     and for a factory account these three gates are skipped:
                          not seated / ladder rung / duty cycle
                     every other gate stays:
                          halted, news, node unbound, node stale, closed,
                          locked, awaiting recon, daily room, fail proximity
```

`routing_decision`, `/trades/active`, `mark_delivered` and the slave EA are
all keyed on `node_id` and do not care what kind of account it is. Nothing
there changes.

**`router.seat_account` and `control.seat` keep refusing, unchanged.** A
factory account bypasses the seat gate, so it never needs a seat — and the
rule that the ladder must not seat one stays exactly as it is.

**Copying is opt-in by wiring, with no new flag:** bind a slave terminal to
the factory account and it copies; leave it unbound and `SKIP_NODE_UNBOUND`
already means it receives nothing and you trade it by hand. Both modes, one
switch, and the switch is a thing that physically exists.

The condition that makes it safe:

```python
factory.prop_is_watching(account_id)
    a live `prop` heartbeat whose broker_login == this account's
    + the hedge heartbeat alive with a usable mandate
```

Lose the prop agent and the next signal is skipped with the reason named — the
router doing its ordinary job, not the factory taking an action.

### 2.6 `graduate` hands the account to the ladder instead of closing it

The core of the model, and the code already says so:

> *"The account row CHANGES HANDS rather than being recreated —
> `close_reason='paid_out'` is what the ladder picks up."*

…and then calls `account_close`, which sets `closed_at`. `evaluate` skips
anything with `closed_at`, and `UNIQUE (firm_id, broker_login, broker_server)`
forbids a replacement row. **`awaiting_seating: True` has never been
reachable.**

One column and five small edits:

```
hedge_ledger.retired_at          NULL while the factory is running it
fleet.FACTORY_OWNED_IDS          ... WHERE retired_at IS NULL
factory.active_lineage           ... AND l.retired_at IS NULL   <- required, or
hedger.mandate  (same query)     ... AND l.retired_at IS NULL      the graduated
                                     account stays "active" for ever
factory.graduate                 stamp retired_at, set close_reason='paid_out',
                                 leave closed_at NULL, phase stays funded
factory.advance (blown)          stamp retired_at too; closed_at as today
```

The ledger row survives as the record, so every history query that joins it
keeps working and `effectiveness` and `next_step` go on reading `close_reason`
unchanged. A graduated account then shows on the Fleet tab as **funded, no
seat, ready to be seated** — and at that point it is the ladder's, so binding
its slave and giving it a seat is the ordinary path.

---

## 3. Setting it up, end to end

**The same two EAs, both unchanged. There is no new copier to write.** Each
of them already works this way by design, and each says so in its own
docstring.

> `/trades/active`: *"It needs no EA update to mean this: the caller is
> already authenticated, so the server knows which node is asking and
> therefore which account it is bound to."*

The slave asks one question — *what should I copy?* — and gets a list of
tickets with a risk percent each. Seats, ladder rungs, rotation and the
factory are all decided server-side in `evaluate`. The slave has never known
what any of them are.

> `prop.py`: *"DIFFING, NOT LISTENING — each tick we read the full set of
> positions and pending orders and diff it against the last one."*

The prop agent does not care **who** opened a position. A trade placed by
hand, a trade placed by the slave EA, a trade placed by anything else: it is a
new row in `positions_get()` and it is mirrored.

### 3.1 The chain, with FN #2 as the example

```
   you place a trade on the MASTER
      |   master EA  ->  POST /trades/open
      v
   control host:  signal row  ->  router.evaluate
      |   the factory account is a candidate now          (change 2.5)
      v
   routing_decision for Slave_02
      |   Slave_02 polls GET /trades/active on its own interval
      v
   Slave_02 opens it on FN #2             <- the PROP leg now exists
      |   prop agent's next 50 ms diff sees a new position
      v
   PROP_ORDER_FILLED  on the loopback bus
      |   hedge agent sizes it:  hedge_lots = prop_lots x K x 100 / start
      v
   opposite position on the Exness float  <- the HEDGE leg
```

**The slave's poll interval delays when the PROP trade happens. It does not
widen the gap between the prop fill and its hedge.** That gap is still the
prop agent's 50 ms diff, exactly as it is for a hand-placed trade, so basis
is unchanged by copying.

### 3.2 The steps, in order

| # | Step | Note |
|---|---|---|
| 1 | Point the **prop agent** at FN #2's terminal — login, server, terminal path in `agents/prop.yaml` | Must be the machine that terminal is on, and the same machine as the hedge agent (§5) |
| 2 | **Bind** the slave node to the factory account — `fleetctl node bind Slave_02 --account N` | Refused today; allowed by change 2.5 |
| 3 | **Do not seat it.** No seat, no rung, no rotation | A factory account bypasses the seat gate, so it never needs one |
| 4 | Set `risk_pct` for the account | §2.4. Clipped at `max_risk_pct`, 4.5 today |
| 5 | **Start the prop agent BEFORE the slave takes its first trade** | See the warning below — this one bites |
| 6 | Check `prop watching` is green on the preflight, and that the mandate shows a K and a `lots_per_prop_lot` | |
| 7 | Place one small trade on the master and confirm a PAIR appears, not a lone prop leg | The real test |

**Step 5 is the one that bites.** From the same docstring:

> *"FIRST SNAPSHOT IS NOT A BURST OF FILLS. On startup — or after a reconnect
> — everything currently open looks new… so the first diff after a
> (re)connect is ADOPTED, not announced: it seeds the baseline and emits
> nothing."*

That is correct behaviour and it is also a trap at setup: **anything already
open on the account when the prop agent starts is never hedged.** Start the
agent on a flat account. (PairGuard reconciles the adopted state and will say
so, but an unhedged prop position is exactly what this system exists to
prevent.)

### 3.3 Things worth knowing before the first trade

* **A master trade with no stop loss is skipped by the slave**, because it
  cannot be sized from a risk percent. No prop trade, so no hedge —
  consistent, but it means some master trades simply will not appear on the
  factory account.
* **Unbind the slave and the account receives nothing** (`node_unbound`), and
  you trade it by hand. That is the switch between the two modes, and it is a
  physical thing rather than a flag.
* **If the prop agent dies, the next signal is skipped**, not sent naked —
  `prop_is_watching` goes false and `evaluate` says why.
* **Never let two terminals trade the same account.** The prop agent is
  read-only by construction (`ReadOnly` session, every write path raises in
  our own process), so the only writer is the slave EA.
* **The hedge needs no new wiring at all.** It opens the opposite position on
  the Exness float off `lots_per_prop_lot`, which is in the mandate already.

---

## 4. The one-time migration: five accounts out of the fleet

They should never have been on the ladder, so they are moved, not adopted.

**Two steps per account:**

1. **Delete the fleet row** — `control.account_delete`. This also deletes its
   `eval_fee` cash flow, which is what makes step 2 come out right.
2. **Open a factory lineage** at that account's real phase, real balance and
   real fee. `open_lineage` books the fee again, so the bankroll nets back to
   exactly where it was.

Deleting is also what frees the login: `UNIQUE (firm_id, broker_login,
broker_server)` binds closed rows too, so closing would not have been enough.

What is lost is the account's trade history on the ladder. That is the point —
it should not have been there.

**Today's five, and the order:**

| # | Account | Now | When |
|---|---|---|---|
| 1 | FTMO 100K #1 | eval1, 100,186.98 | **First — eligible today.** And **unseat it now**: left copying, it can drift below 100,000 and stop being eligible. 187 of margin. |
| 4 | FundedNext #2 | eval1, 107,887.55 | when it clears Phase 1 and the firm issues eval2 books at 100,000 |
| 5 | FundedNext #3 | eval1, 107,927.90 | after #4 settles — one lineage at a time |
| 2 | FTMO 100k #2 | eval1, 93,628.15 | only if it trades back to 100,000; otherwise it blows on the ladder and leaves |
| 3 | FundedNext #1 | eval1, 94,544.95 | same |

**One sharp edge.** `control.promote` does not restate the books — it changes
the phase and leaves `balance` where Phase 1 ended. So a freshly promoted
account reads 107,900 at eval2 against a starting balance of 100,000, and
opening a lineage at that figure would freeze K against 18 points of fall that
do not exist. The firm issues new books at 100,000; type that. Fixing
`promote` to restate the books the way `factory.advance` already does is a
handful of lines and is in the build order.

---

## 5. Where things run — both options, for both systems

Nothing here depends on which machine anything is on. Two rules:

1. **The prop agent must be on the machine holding the factory account's
   terminal.** It reads that terminal directly.
2. **The prop and hedge agents should be on the same machine**, because
   `bus: direct` is a 50 ms loopback hop and the control host is deliberately
   not on the path between a prop fill and its mirror.

```
            LOCAL (your PC)                  VPS
master      works                            works   (Master_VPS today)
slaves      works                            works   (Slave_01..05 today)
agents      works   (prop-pc-1 + hedge-pc-1  works   (needs a Windows Python
                     today, bus: direct)              under wine + one more MT5)
```

**If the agents and the factory terminal end up on different machines**,
`bus: http` already exists and routes through the control host — but it is
**~350 ms round trip against 50 ms**, of which ~230 ms is the TLS handshake,
and a fill crosses it twice. That is basis, and basis is a cost the friction
model pays. A fallback, not a design.

**To move the agents to the VPS**: a Windows Python inside wine
(`prop_hedge/mt5/session.py` is the only module importing `MetaTrader5`, and it
binds one process to one terminal, so two processes), plus one more MT5 install
for the Exness float. Wine, the five slaves and the master are already there.
The box runs at load ~2.0 on 2 cores, so measure `fill_latency_ms` and
`basis_points` on a demo pair for a day first — and if it reads worse, leave
the agents where they are. No hardware upgrade.

---

## 6. Build order

```
1  K on the fall available              hedger.start_stage, close_stage
   + promote restates the books         control.promote
                                        -- the money, and the path to eval2

2  open_lineage takes phase, opening_balance and sunk_cost
   + the + dialog shows K, the spans, the float's capacity and
     "if it blows / if it passes" BEFORE you commit -- it shows none
     of that today

3  the copier may feed a factory account   TWO edits
   fleet.node_bind      allow when prop_is_watching
   router.evaluate      drop the blanket exclusion, bypass three gates
   + the risk control on the Factory tab

   ---- deploy. Move FTMO #1 in and run it end to end. ----

4  graduate hands the account to the ladder
   its own commit and its own deploy: it changes what closed_at means
```

Steps 1 and 2 are the plan. Step 3 makes the account tradeable where it sits.
Step 4 waits until one lineage has actually gone through, because it changes
the end of the lifecycle.

### Tests

```
a  a lineage opened at the firm's start balance produces the SAME K as today
b  opened above it, K is sized on the fall available, and a blow-up settles
   at ~0 net rather than in profit
c  opened below the initial balance is refused
d  opened at eval2 reads eval2's target and eval2's fail line
e  sunk_cost above the fee sizes K on the LARGER figure, and books only the
   FEE to the bankroll -- the funded 600 / 2,400 case of 2.2, end to end:
   opened, blown, settles at ~0
f  ...and the same lineage graduated instead: the payout drives sunk to 0,
   K to 0, and hedging stops
g  a factory account with a slave bound and a live prop agent on its login
   receives signals, with no seat and no rotation
h  ...the same account with the prop agent gone is skipped, reason named
i  ...and with no slave bound receives nothing (node_unbound), which is the
   hand-traded mode
j  risk_pct changed mid-lineage applies to the NEXT signal and not to
   anything open, and the hedge ratio follows it without re-freezing K
k  a graduated account stays open at funded, is no longer the active lineage,
   and can be seated
l  a blown account still closes and still cannot be seated
```

---

## 7. What this plan no longer contains

Earlier revisions grew an adoption mechanism, a release button, account groups,
several ladders and a second master. All of it fell out of one sentence — *an
account is born in the factory and the ladder is downstream* — because that
makes entering at any phase a **parameter**, not a feature.

Left out on purpose:

* **Adoption and release.** `open_lineage` with two more arguments does it.
* **Account groups and several ladders.** Separate work. It rewrites
  `evaluate`'s candidate set, which step 3 touches once, and `evaluate` is the
  single definition of a routing decision.
* **A second master.** A note for when it comes: `master_ticket` is a PRIMARY
  KEY in two tables and the dedupe key in `_record_signal`, so two masters can
  collide on a ticket and silently drop a real trade. It needs
  `(master_node, master_ticket)` and a slave-EA change. Do not run two masters
  before that.
* **Concurrent lineages.** The float carries one account's exposure.

---

## 8. Answered

**Risk per trade.** `risk_pct` is the number, it belongs to the account, and
it must be changeable in one click between trades — 4% now, 5% after a stop
out. §2.4. Two things to know before relying on it: the policy's
`max_risk_pct` of **4.5** silently clips anything above it, and the hedge
follows the prop risk pound for pound, so the float carries proportionally
more at 5% than at 1%.

Nothing else is open. The plan is ready to build.
