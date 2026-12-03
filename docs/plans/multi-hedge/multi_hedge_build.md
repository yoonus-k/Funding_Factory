# Building multi-hedge without losing money

The *what* is in [multi_hedge_plan.md](multi_hedge_plan.md). This is the *how*:
every change the system needs before several prop accounts may share one hedge
account, in the order they have to happen, with the invariant and the check
that proves each one.

**Read this first.** The system today is correct because of an assumption that
is nowhere written down as a rule and is about to stop being true:

> **Exactly one prop account is hedged at any moment.**

Five separate pieces of the code rely on that, three of them silently. Removing
it without removing the reliance first does not produce a bug that shows up in
a test — it produces a naked position on a funded account, or a hedge closed
against the wrong lineage, and the first anyone knows is the money.

Nothing in Group A may be built until Part 1 is done and has run clean for a
fortnight on the single-account system.

---

## Part 0 · What makes this different from the rest of the backlog

Every other item in the backlog fails *visibly*. A chart that will not render,
a menu behind a drawer, a phase count that is wrong — you look at it and you
can see it is broken.

**Multi-hedge fails invisibly and in the direction of loss.** Every failure
mode in Part 2 leaves a dashboard that reads healthy: the accounts are green,
the agent is connected, the heartbeat is current, and the hedge is either
missing, doubled, or attributed to the wrong lineage. The system's own
measurements would agree that everything is fine.

So the rule for this build, and it is not negotiable:

**Every change lands behind a state that can be observed before it is
trusted.** Compute the new answer, record it, compare it with the old answer,
and only let it decide anything once the two have agreed for long enough to
believe. The repo has done this before and has the scar from skipping it:
`dispatch_mode` shipped defaulting to `shadow` and a fleet that never threw
the switch was running `copy-all` while the operator read "Revolving Door" on
every screen. **Shadow first, then enforce, and the switch is thrown by a
person who has looked at the numbers.**

---

## Part 1 · The five assumptions, and what each one costs

### 1.1 · `mandate()` returns ONE lineage

`src/tradesync/live/hedge/hedger.py`, in `mandate()`:

```sql
SELECT a.account_id FROM prop_account a
  JOIN hedge_ledger l USING (account_id)
 WHERE a.closed_at IS NULL AND l.retired_at IS NULL
 ORDER BY a.account_id DESC LIMIT 1
```

`ORDER BY account_id DESC LIMIT 1`. With two open lineages this silently
returns the newer one and **the older account is not hedged at all** — no
error, no alert, and `prop_account` still shows it live and green.

The agent-side half is `prop_hedge/core/mandate.py`: `Mandate` holds one
`lineage_id`, one `k_per_percent`, one `starting_balance`, and `MandateCache`
caches one of them.

### 1.2 · `hedge_position.prop_ticket` is a GLOBAL primary key

```sql
CREATE TABLE IF NOT EXISTS hedge_position (
    prop_ticket   INTEGER PRIMARY KEY,
    account_id    INTEGER REFERENCES prop_account(account_id),
```

**MT5 ticket numbers are a per-server sequence.** FTMO and FundingPips will
hand out the same integer eventually — there is nothing to stop them, and with
three accounts across two or three brokers it is not a remote possibility, it
is a matter of time.

**Measured, not assumed:** of the 18 `WHERE prop_ticket=?` lookups in
`factory.py`, **16 carry no `account_id`** — only two (lines 1484 and 1588)
scope the ticket to an account. So sixteen code paths would match another
lineage's pair on a collision. So on a collision, one of two things happens
and **both cost money**:

- the INSERT violates the primary key, the pair is never recorded, and the
  prop position runs **naked** while the dashboard shows the account hedged;
- or a later lookup matches the *other* account's row, and the close path
  closes the wrong hedge — leaving one position naked and one doubled.

This is the single most dangerous item in this document, it is invisible until
it fires, and it is **already latent**: nothing about today's code prevents it
except that only one lineage is ever hedged.

### 1.3 · The prop role cannot watch two accounts

`prop_hedge/roles/prop.py` emits events as a **diff of two snapshots**, and its
own comment records what happened when the account underneath changed:

> a fresh account mid-session emitted ELEVEN fabricated fills

A diff of two different accounts is fiction: the old account's open positions
read as closures and the new one's read as brand-new fills. **One prop role
watches exactly one account, and that is not a limitation to engineer away —
it is the thing that keeps the event stream honest.** Multi-account means *N
prop role processes*, not one cleverer role.

### 1.4 · The bus is point-to-point

`agents/prop.yaml` carries `direct_bind: 127.0.0.1:8772` and
`direct_peer: http://127.0.0.1:8771` — one bind, one peer. The prop role and
the hedge role are wired to each other, one to one. Three prop roles feeding
one hedge role is a **fan-in**, and the bus has no concept of it.

### 1.5 · What is already right, and must not be broken

Two things are in better shape than the rest and the design should lean on
them rather than replace them:

- **`hedger.capacity_lots` is already an aggregate ceiling.** It derives lots
  from the hedge account's *own equity* across everything open, not per
  lineage. It is the correct shape for multi-hedge as written.
- **`hedge_ledger` is already per account** (`account_id INTEGER PRIMARY KEY`),
  so sunk cost, K and friction are already tracked per lineage. No change.

---

## Part 2 · The failure modes, ranked by what they cost

Ranked by money, not by likelihood. The first three are the ones that can take
a funded account.

| # | failure | how it shows | cost |
|---|---|---|---|
| **F1** | Ticket collision across brokers (1.2) | nothing — dashboard reads hedged | a naked funded account, or the wrong hedge closed |
| **F2** | **Float liquidation** | margin call on the hedge broker | **every hedge closes at once; every prop position becomes naked simultaneously, and the sunk cost of all N lineages is unrecoverable** |
| **F3** | Wrong-lineage attribution | a plausible K, slightly wrong | systematic mis-sizing in whichever direction the wrong sunk points |
| **F4** | Over-hedge on a shared float | hedge gain exceeds sunk on a max loss | **failing the challenge becomes profitable** — the one direction this system must never drift in |
| **F5** | Reservation race | two accounts both pass the gate on the same tick | committed beyond the float; F2 follows |
| **F6** | Stale mandate on one of N | one account hedged at last stage's K | cover is wrong by the ratio of the two sunk costs |
| **F7** | Starvation read as safety | an account blocked, trading unhedged | the prop trades anyway; the hedge is simply absent |

**F2 is the one that defines the build.** The hedge loses exactly when the prop
account wins, so the float is drained by a prop *winning* streak — the case
nobody is watching for trouble in. `prop_hedge/core/mandate.py` already
records the arithmetic on the single-account system: equity \$1,362.48 against
one lot of gold is \$13.62 of adverse movement to zero, against a session range
of \$54.54. Multiply the open book by three and the same float is a third of
the distance from a liquidation that closes everything.

**F7 deserves a line of its own because it is the one that looks like safety.**
Refusing to hedge does not stop the prop account trading — the trader places
what they place, on a terminal this system does not gate. A refusal means the
trade happens *unhedged*. So "the allocator refused" is not a safe outcome, it
is an **unhedged outcome**, and it has to be alerted as loudly as a breach.

---

## Part 3 · The design

### 3.1 · Keyspace — do this first, on the single-account system

**Composite key `(account_id, prop_ticket)` everywhere.** `hedge_position`
gets rebuilt with `PRIMARY KEY (account_id, prop_ticket)`, and every
`WHERE prop_ticket=?` in `factory.py` gains `AND account_id=?`.

SQLite cannot add a primary key in place, so this is a table rebuild in a
migration, the same shape `cash_flow` was rebuilt for v12 and v25.

**It is worth doing even if multi-hedge is never built.** Today the collision
cannot happen; the day a second lineage is hedged it can, and the migration is
far cheaper now than with three live accounts on it.

The invariant, and `checks/factorycheck.py` asserts it:

> No two `hedge_position` rows share a `prop_ticket` **unless** they differ in
> `account_id`, and no code path looks a pair up by ticket alone.

The second half is enforced by grep, in the check suite: a
`WHERE prop_ticket` with no `account_id` within two lines fails the build.
Mechanical, but this is exactly the class of mistake that re-enters by
copy-paste.

### 3.2 · The mandate becomes a set

`mandate()` gains `mandates()` returning **every** open lineage; the singular
stays as a thin wrapper so nothing that reads one today changes.

Agent side: `MandateCache` becomes keyed by `lineage_id`, and
`mandate.acquire` fetches the set. Each prop role still asks for *its own*
lineage and gets exactly one — the fan-in happens at the hedge role.

**The hedge role must be able to say which lineage a fill belongs to before it
sizes anything.** That is the whole of F3, and the answer is that the pairing
message carries the `account_id` and the hedge role refuses a fill it cannot
attribute, rather than falling back to "the current mandate".

> **A fill that cannot be attributed is refused and alerted, never guessed.**
> Guessing is how F3 produces a plausible, wrong K.

### 3.3 · The allocator — reservations, not a budget

From the plan: the float is a shared resource with a queue. Concretely:

```
reservation(account) = K_stage × (target_pct − current_pct) × safety
committed            = Σ reservation(a) for every open lineage
headroom             = usable_equity − committed
```

Four rules, each of which is a way to get this wrong:

1. **The reservation is against the PATH, not the endpoint.** Margin binds on
   floating P&L. An account mid-climb has an open hedge whose unrealised loss
   is already against equity, and the prop can overshoot its target intra-trade
   before the payout is taken. Reserve the maximum excursion, not the target.
2. **The reservation decays and is recomputed on every heartbeat**, not pinned
   at stage entry. An account 1% from a 3% target needs `K × 1`, not `K × 3`.
   Pinning over-reserves by up to 3× and starves the queue (F7).
3. **`usable_equity` is not equity.** It is equity less the broker's own margin
   requirement for what is open, and `order_calc_margin` **is blind to the news
   window cap on this broker** — see `prop-hedge-exness-margin-quote`. The gate
   uses the measured news-cap figure, never the broker's quote.
4. **One writer.** The reservation is granted by the control host inside the
   same transaction that records it. Two agents asking at once is F5, and the
   defence is that the check and the write are one statement, not two.

### 3.4 · The margin gate is hard, pre-trade, and fails closed

`capacity_lots` exists and is the right shape. It becomes a **gate** rather
than a warning, and it is evaluated on the aggregate book:

- refuse when the next hedge would put projected equity within the configured
  distance of the margin line;
- refuse on **missing or stale** data, never on the assumption that silence
  means safety. No heartbeat, no hedge.
- the refusal is an alert at `critical`, because of F7: a refused hedge is an
  **unhedged prop position**, not a quiet no-op.

### 3.5 · Topology

One prop role process per prop account, each with its own terminal, its own
`node_id`, its own port. One hedge role. The bus gains a fan-in: the hedge role
binds once and accepts from N peers, each identifying itself.

This is also item 5 of the backlog, and it is the same work. The relay design
in [profiles_plan.md](../scaling/profiles_plan.md) already covers the ordering and
back-pressure rules; its one hard rule — the slaves never touch it — applies
unchanged.

---

## Part 4 · The order, and why it cannot be reordered

## Build status — 1 Dec 2026

Read this before the phases below: most of the CODE in them is now written,
and what remains of Phases 0 to 2 is operational rather than a build.

| | | |
|---|---|---|
| **Phase 0** | composite key `(account_id, prop_ticket)` | ✅ schema **v47** |
| | the grep check | ✅ `factorycheck` |
| | attribution columns | ✅ already present |
| | a check per Part 5 invariant | ✅ **10 of 11** — I2 needed the allocator and now has it |
| | daily reconciliation, clean for two weeks | ⏳ job + `tradesync-recon.timer` **built** (v48); **the fortnight is running** |
| **Phase 1** | `mandates()` returns the set | ✅ `hedger.mandates` / `open_lineages` |
| | the allocator computes and records | ✅ `factory.allocation`, `hedge_allocation` (v49) |
| | the dashboard draws it | ✅ **⚖ The float, shared** |
| | it must agree with what the system did | ⏳ **observe it** |
| **Phase 2** | throw the gate switch | ✅ `allocator_enforce`, default off |
| | lift "one challenge at a time" | ✅ `max_lineages`, default 1 |
| | add the second lineage | ⏳ operational |
| | both cross a stage boundary | ⏳ operational |
| **Phase 3** | N firms — F1 reachable | ✅ keyed; F3 now **refuses** rather than guessing |
| | symbols / netting | ❌ open (A3) |

**Three gates remain and none of them is code**: fourteen clean
reconciliations, the allocator agreeing with reality, and two lineages each
clearing a stage. They are in that order for the reasons Part 4 gives.

**The settings that gate it all**, on the Factory policy form:

```
max_lineages          30    how many challenges may be hedged at once
allocator_enforce     1     refuses a lineage that does not fit; 0 is shadow
reservation_excursion 1.5   the path, not the endpoint
```

A second lineage needs all three of: the limit raised, the allocator
enforcing, and a float that is not already over-committed. `open_lineage`
checks them in that order and says which one refused.

---

### Phase 0 — harden what exists  *(no new capability)*

1. Composite key migration (3.1) + the grep check.
2. `hedge_position` gains the attribution columns the pairing needs.
3. Every invariant in Part 5 gets its check, **running against the single
   account**, where the right answer is already known.
4. Reconciliation: a daily job that recomputes sunk, K and committed from the
   pair rows and compares them with the ledger. **It must run clean for two
   weeks before Phase 1.**

Phase 0 ships to production and changes no behaviour. If any check in step 3
fails on the single-account system, there is a bug today and multi-hedge would
have multiplied it.

### Phase 1 — observe  *(still one hedged lineage)*

5. `mandates()` returns the set; the allocator computes reservations and
   headroom for **every** open lineage and records them.
6. Nothing acts on those numbers. The dashboard draws them. Compare the
   allocator's answer for the one hedged lineage against what the system
   actually did — they must agree exactly.

### Phase 2 — two accounts, same firm, hand-watched

7. Throw the gate switch: the allocator now refuses.
8. Add a **second** lineage. Same firm, same symbol, smallest size available,
   float sized for the worst case per A5 and not a dollar less.
9. Run until both have passed at least one stage boundary each.

### Phase 3 — N accounts, different firms

10. Only now does the cross-broker ticket collision (F1) become reachable, and
    the key work from Phase 0 is what makes it safe.
11. Different symbols / netting (A3) — **last**, because netting changes the
    margin calculation and nothing above it should be in flight while that
    is being proven.

**The order is not a preference.** Phase 0 before 1 because the checks have to
be calibrated where the answer is known. Phase 1 before 2 because a shadow
allocator that disagrees with reality must be fixed before it is allowed to
refuse. Phase 2 before 3 because one new variable at a time.

---

## Part 5 · The invariants

Each one gets a check in `checks/factorycheck.py` or `checks/hedgeparity.py`.
A check that cannot fail on today's data is not a check — each of these must
be shown failing on a deliberately broken fixture before it is trusted.

| # | invariant | why it is here |
|---|---|---|
| **I1** | A pair is identified by `(account_id, prop_ticket)` and by nothing less | F1 |
| **I2** | `Σ reservations ≤ usable_equity` at every heartbeat | F2, F5 |
| **I3** | For every lineage, hedge gain at exactly MLL% equals sunk ± friction allowance — **never more** | F4; failing the challenge must never be profitable |
| **I4** | Every open prop position has a pair in `open`, or an alert naming it | F7 |
| **I5** | K is frozen within a stage; it changes only at a boundary and only by `start_stage` | existing rule, now across N lineages |
| **I6** | Every `hedge_position` row's `account_id` matches the lineage its `stage_id` belongs to | F3 |
| **I7** | A refusal raises an alert at `critical` and names the account | F7 |
| **I8** | The sum of per-lineage sunk equals the float's own drawdown, ± recorded exec cost | reconciliation; catches everything above late but catches it |
| **I9** | A new lineage's `sunk_cost` opens at `fee + carried_in`, where `carried_in` is whatever the previous one did not recover | added 30 Nov; see below |
| **I10** | Every cost projection charges the bleed `K × span × (1 + friction)`, never `K × span` | added 30 Nov; see below |
| **I11** | `graduate` retires the hedge only when the lineage's sunk is actually CLEARED, not merely because a payout was taken | added 30 Nov; see below |

**I9 and I10 are the two the simulator got wrong**, and both only bite once
I5 is enforced — which is why they were invisible while the research page was
re-striking K every close.

**I9 — a frozen K does not return the whole sunk.** K is struck on the sunk at
the START of a stage. If the account then climbs, the hedge bleeds and the
sunk grows, but K does not; a blow-up therefore returns the figure K was
struck on and the climb's bleed is gone. Measured on the simulator across
~50,000 deaths: **$44.66 a death on FN Stellar 1-Step and $324.67 on FTMO
1-Step**, whose fail line trails — room does not grow as the account climbs,
so a frozen K goes stale seven times faster. The money has to walk into the
next lineage as `carried_in` or every subsequent K is struck against a sunk
that is genuinely larger than recorded. `hedge_ledger.carried_in` already
exists and `_resolve_stake` already reads it; what this invariant adds is that
`factory.advance`'s `blown` branch must **compute and hand it on**, which it
does not do today — it closes the lineage and the remainder is dropped.

> **Do NOT fix I9 by re-striking K.** That is the -$76,717 bug in `hedger.py`'s
> own header, and I5 forbids it. The remainder belongs in the NEXT stage's
> starting sunk, which is a stage boundary and therefore allowed.

**I11 — "it has paid for itself" is an assumption, and one product breaks
it.** `factory.graduate` says so in its own docstring — *"Take the first
payout. The account leaves the factory for the ladder. It has paid for
itself, so hedging it is over"* — and then retires the ledger, zeroes K and
revokes the mandate unconditionally. That is sound exactly when one payout
clears the sunk, which is what the payout target is solved for. It is not
always true, because the target is **capped at 90% of the funded max loss**
and a lineage owing more than that cap can return cannot clear itself in one
go.

Measured over 2,000 lineages per product, sunk still outstanding at the
moment the FIRST payout is taken:

| product | lineages needing a 2nd payout | still owed at payout 1 (mean / p90) |
|---|---|---|
| FTMO 1-Step | 9.6% | $93 / $0 |
| FN Stellar 1-Step | 9.1% | $40 / $0 |
| FN Stellar 2-Step | 3.4% | $17 / $0 |
| **FundingPips 2-Step** | **69.1%** | **$475 / $1,163** |

On FundingPips the common case is the broken one: the account leaves the
factory **unhedged while still owing**, and every figure the simulator
reports for that product assumes the hedge is still on for the second
payout. Two ways out, and it is a decision rather than a bug fix: refuse to
graduate while `sunk_cost > 0` and keep hedging to the next payout (what the
simulator models), or accept the remainder as a loss and say so out loud.
Silently doing the second while the research page models the first is the
one option that must not happen.

**I10 — friction is paid on both legs.** `hedger.payout_plan` already has
this right and says so in words: per 1% the account climbs, "the hedge costs
you `K × (1 + friction)` ← 100%, it is your float". Nothing else in the
system repeats it, and the allocator formula in
[multi_hedge_simulator.md](multi_hedge_simulator.md) §5 is written
`reservation_i = K_i × (target_i − current_i) × safety` — with `safety`
documented as coming "from the friction tail". **That is one multiplier doing
two unrelated jobs**: covering the excursion and covering the friction. Size
them separately, or a safety factor tuned for one silently absorbs the other.
Charging the bleed gross moved the simulator's p99 float by **+26% on FN
Stellar 1-Step and +43% on FTMO 1-Step** on its own.

### What the simulator assumes, and what the box must therefore do

Added 30 Nov, after a sweep that compared the research page against this
repository's live code line by line. **Every row is something the page's
numbers depend on.** Four were found wrong in the page and fixed there; the
rest are live-side obligations, and a box that does not honour one of them
will not reproduce any figure the page reports.

| # | the page assumes | where that lives live | state |
|---|---|---|---|
| 1 | K is frozen for a stage and re-struck only at a boundary | `hedger.start_stage`, **I5** | ✅ both |
| 2 | the bleed costs `K × span × (1 + friction)` | `payout_plan` has it; the allocator does not | ⚠️ **I10** |
| 3 | a blown lineage hands its unrecovered sunk to the next | `hedge_ledger.carried_in`, unset by `advance` | ⚠️ **I9** |
| 4 | hedging stops only when the sunk is clear | `graduate` stops at payout 1 | ⚠️ **I11** |
| 5 | the fee never debits the float | enforced live; was wrong on the page | ✅ both |
| 6 | a payout retires the risk when REQUESTED, cash later | enforced live; was wrong on the page | ✅ both |
| 7 | cover is sized per lineage, never off the shared pot | **I3** | ✅ both |
| 8 | a blocked lineage does not trade | true only if copier-fed — see §4 of the simulator plan | ❓ **undecided** |
| 9 | the lineages are decorrelated | different firms, different masters | ❓ costs 2× float if wrong |
| 10 | a trading day holds `tpd` trades, ending early on the cap or the loss allowance | nothing live counts this | ❌ **not modelled live** |
| 11 | no minimum trading days | every firm here has one | ❌ **not in the page** |
| 12 | the daily loss line is monitoring only, never a kill | matches live today | ✅ both |
| 13 | nothing else gates a trade | the news guard, the daily floor and the fleet cap all do | ❌ **not in the page** |

Rows 11 and 13 both push the same way and neither is modelled: they **reduce
the trades actually placed per day**, which stretches every lineage over more
calendar days, which pushes every payout further behind its payout lag. The
page's liquidity numbers are therefore optimistic on elapsed time even where
they are right on money. Neither is hard to add — `tpd` is now a setting, so
both are a multiplier on it — but until they are, read `days` as a floor.

Row 10 is the inverse and is a live-side gap: the page now has one definition
of a trading day and the box has none, so there is nothing on the live side to
compare the consistency rule against.

**I3 is the one to be most careful about.** On a shared float the temptation is
to size against the shared balance; doing so makes cover depend on other
accounts' outcomes, and the first time it over-covers, a max loss pays out more
than was sunk. `hedger.py` already says this is the one direction the system
must never drift in. Per-lineage K, always, and the shared float constrains
*whether* a hedge opens — never *how big* it is.

---

## Part 6 · What this deliberately does NOT do

- **No cross-lineage netting of K.** (I3.) Netting may reduce *margin*; it must
  never reduce *cover*.
- **No automatic top-up of the float.** The allocator refuses and alerts; a
  person moves money. An automated transfer under margin pressure is a bug with
  a wire attached.
- **No sharing of a hedge position between lineages.** One prop fill, one hedge
  order, one pair row. The shared thing is the *account*, not the position.
- **No second trader.** Unchanged firm rule; see
  [profiles_plan.md](../scaling/profiles_plan.md).
- **No change to how the ladder's own funded accounts work.** They are not
  hedged and must stay out of `mandates()`, exactly as the `hedge_ledger` join
  keeps them out today.

---

## Part 7 · Rollback

Every phase must be reversible without touching the money.

- **Phase 0** is a schema migration. The down path is the old table shape; the
  pair rows are unchanged in content, so a rollback loses nothing.
- **Phase 1** writes numbers nothing reads. Rollback is turning off the writes.
- **Phase 2 and 3** roll back by retiring the extra lineages — `retired_at` on
  their ledger rows — which the existing `mandate()` path already treats as
  "authorises nothing". The hedges already open are closed by the existing
  close path, per lineage, in the normal way.

**The one irreversible act is a liquidation**, which is why F2 governs the
design rather than being one row in a table. There is no rollback from the
float being gone: every prop position is naked at the same instant and the sunk
cost of every lineage goes with it.

---

## Open, and to be settled before Phase 2

- ~~**The symbol mix** (A3)~~ **DECIDED 1 Dec 2026: a mix is allowed.**
  The operator's answer is that the lineages may trade different symbols, so
  the design may NOT assume netting. That is the conservative branch of A3's
  three and it costs float: with different symbols the hedges do not offset,
  the broker's margin is the full sum rather than the net, and what is bought
  instead is uncorrelated P&L.

  **The allocator already assumes this and needs no change** -- it SUMS the
  per-lineage reservations, which is exactly the no-netting case. Had the
  answer been "same symbol, both directions", summing would have over-reserved
  and the figure would have had to come down.

  The consequence to carry into Phase 2: size the float against the measured
  excursion arm (1.45% mean, 3.47% worst), not the zero-excursion baseline,
  and do not expect a margin saving from the shared account. Its gain is the
  shared float and the diversification, which was always the weaker of the
  three cases.
- **How many accounts per hedge.** An output of the study, not an input.
- **The safety multiplier in `reservation()`.** Must come from the measured
  friction *tail*, not the 4.24% mean — the mean is what a buffer is for on an
  average day, and the buffer exists for the other kind.
- **Whether a refusal should also stand the prop account down.** It would make
  a refusal safe instead of merely loud, but it means this system acting on the
  prop side, which it has never done. Needs a decision, not a default.
