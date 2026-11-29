# The profile layer — several people, one architecture

> **Status: BUILT and deployed, 2026-11-22.** P0–P3 and P8 are in and live;
> P4/P5 were declined (snapshot aggregation was chosen over live, so no CORS and
> no third credential tier) and P6/P7 are parked by §2.1. §5 was left alone
> deliberately — the simulator keeps its one-trader invariant.
>
> It is the third document on this subject and it is the one that answers *"can
> the fleet hold accounts from more than one person?"* — with a measurement
> rather than an opinion.
>
> **What shipped, against §10:** `operator.yaml` + `src/tradesync/operator.py`
> and `checks/operator.py`; `agents/*.yaml` untracked with `.example` files and
> the five remaining literals removed; `operator_id` in `meta`, on
> `/admin/status` (**not** the public `/health` — see §6.1's note in the code)
> and stamped on every outbound message in `notify.enqueue`; the header chip and
> the browser tab title; `fleetctl operator` and `fleetctl operators`;
> `firm.max_funded_capital` at schema **v45** with `fleet.allocation` /
> `allocation_warning`, warning and never refusing.
>
> | document | owns |
> |---|---|
> | [onboarding_plan.md](onboarding_plan.md) | **identity** — making the repo belong to whoever installs it |
> | [profiles_plan.md](profiles_plan.md) | **distribution** — how one master's trades reach several boxes |
> | **this one** | **the layer above both** — what a profile *is*, and which parts of the system may cross one |
>
> **The decision is made, and it is in §2.1: every operator is a separate person
> trading their own accounts, with their own capital and their own payouts.** One
> install, one profile, one person. That answers the question this document opened
> with and it makes the plan **small — P0–P3, none of which touches the trading
> path.** No shared master, no relay, no shared seating chart, no pooled capital.
>
> §4 is why none of that is missed. Measured on this repository: joining two
> people's accounts into one fleet buys throughput and **no diversification
> whatsoever** — `effective_accounts` moves 1.5 → 1.6 for twice the accounts and
> twice the fees, while ROI against fees falls from **746% to 515%**. Separate
> traders on separate boxes are independent already, and that costs nothing.

---

## 1. The word, first, because it is already taken three times

`profile` means something in this codebase, and it is not a person:

| where | what it means |
|---|---|
| `tradesync/config/profiles/*.yaml` | a trader **archetype** — `win_prob`, `rr_mean`, `rr_std` |
| `--profile bleeder`, `config.profile`, `presets.profile_names()` | the same |
| `controls.py`'s profile selector, `checks/doctrine.py` §3 | the same |
| `ops/calibrate_profiles.py`, `ops/calibrate_live.py --write` | writes those files |

Renaming that is a wide blast radius for no gain, and two meanings of one word in
a system where `seq`-means-step is load-bearing is how the week-versus-trade
confusion happened.

**So the code word for a person is `operator`**, which is also what
[onboarding_plan.md](onboarding_plan.md) §3.3 already proposed for exactly this
object (`operator.yaml`). "Profile" stays the word we say out loud; `operator_id`
is the word in the source. This document uses them interchangeably in prose and
only `operator` in anything that would be typed.

## 2. The direct answer

**A profile already almost exists — it is a deployment.** Everything that makes
one person distinct is already per-box: their database, their two keys, their
terminals, their policy, their firm rows, their bankroll, their halt switch,
their Telegram topics. What is missing is not separation. It is three things:

1. **A name.** Nothing anywhere records *whose* deployment this is, so nothing
   leaving a box is stamped with its origin. One row in `meta` fixes that.
2. **A registry.** Nowhere lists the operators that exist, so there is nothing to
   iterate over and no way to render two fleets on one page.
3. **A word for the mode.** "Separately / together / coordinated" is currently a
   property of how somebody deployed, not a value anything can read.

The design that follows from that: **a profile is a deployment, not a row.** The
`profile_id`-on-every-table plan stays rejected, for the reason
[profiles_plan.md](profiles_plan.md) already gives and one more that §4 supplies.

### 2.1 The decision that shapes everything below

**Every operator is a separate person trading their own accounts, with their own
capital and their own payouts.** One install, one profile, one person. Taken
2026-11-22, and recorded here because five sections used to branch on it and now
do not:

| question | answer |
|---|---|
| does a profile share a master? | **no** — each person places their own trades |
| so does the copy-trading clause block anything? | **no**, it never arises (§9) |
| does one fleet hold accounts from several profiles? | **no** — and §4 measures that as the worse arrangement anyway |
| is capital pooled, or a hedge float shared? | **no** — each operator's money is their own |
| what is left to build? | a name, a registry, and a way to look at several fleets at once |

**Rejected, and recorded because it is what prompted this document.** The firms
cap one trader's total allocation — FundedNext at $400k — and the obvious route
past it is accounts opened in a second person's name but traded and beneficially
owned by the first, with the separate VPS, device and location existing to keep
the firm's correlation checks from reading them as one trader. Not built, not
planned, for three reasons that are not about software:

- the firm KYC'd a person who is not the one trading, which misstates the
  counterparty on the contract the payouts are made under;
- the separation would exist **in order to defeat the firm's own checks**, so the
  engineering is the evasion rather than incidental to it;
- the second person's name carries the liability and receives the money.

The capital ceiling it was reaching for has a real answer, and the answer is not
profiles.

### 2.2 The capital ceiling is a FIRM question, not a profile one

One trader may hold accounts at several firms, in their own name, and each firm
allocates its own ceiling. So the way past FundedNext's $400k is **a second firm,
not a second identity** — and it diversifies something the identity route does
not: a firm changing its rules, delaying a payout, or folding.

**The system is already built for this and it is worth knowing how far:**

| already there | |
|---|---|
| `firm` is a full CRUD surface | `firm_add` / `firm_set` / `firm_delete`, `fleetctl firm add\|set\|delete\|list`, the 🏛 Firms panel, `firm_import` from `config/firms/*.yaml` |
| `prop_account.firm_id` is per account and editable | and **moves the lines the account is judged on** |
| `fleet.headroom` is computed per *that account's* firm | including `fail_from` honouring `drawdown_is_trailing` per firm |
| the fleet table's `firm` column appears by itself | `new Set(accounts.map(a => a.firm_id)).size > 1`; `fleet_view` already sorts by `firm_id` first |
| per-firm daily rules already work | `to daily` hides on ANY-not-ALL, and `firm.daily_reset_hour_utc` labels each account's day on its own firm's boundary |

So **two firms on one box is configuration, not a build.** Two real gaps remain,
and both are small:

1. **Only `reference.yaml` ships.** There is no FundedNext or FTMO row in
   `src/tradesync/config/firms/`. The eight `REQUIRED_FIRM_FIELDS` have no
   defaults on purpose — *a fail line guessed on your behalf reads healthy right
   up until the firm closes the account* — so a human has to read each firm's
   terms and type them. Not automatable and not a bug.
2. **There is no capital ceiling.** `firm.max_funded_accounts` exists and the
   schema says of it *"Account terms. Recorded, not enforced"* — but FundedNext's
   limit is **dollars, not a count of accounts**, and nothing holds it. So the
   system cannot say *"$300k allocated of $400k at FundedNext, room for one more
   $100k"* and cannot refuse an account that would cross it. That is a
   `firm.max_funded_capital` column, a figure beside the rest of
   `fleet.headroom`, and a guard on the add-account path — call it ~120 lines, and
   it turns the ceiling into something managed rather than something hit.

**This is orthogonal to the profile layer** and is listed here so that nobody
re-derives the rejected route in §2.1 from the same starting pressure. It belongs
to one operator scaling, and it is phased as **P8** in §10 precisely because it
does not depend on anything else in this document.

## 3. What "together" can mean — five layers, and only one may cross

The request bundles five different kinds of sharing. They have different answers,
and separating them is most of the work:

| # | layer | may it cross a profile? | why |
|---|---|---|---|
| 1 | **execution** — terminals, API, router, database | **no** | the firm's device/IP rule; plus 2 vCPU at ~35% per five terminals |
| 2 | **signal** — who places the trade | **not needed** | §2.1: each operator places their own trades, so there is nothing to distribute |
| 3 | **seating** — who rests when, who opens when | **pointless** — see §4 | measured: no decorrelation to be had |
| 4 | **observation** — dashboards, alerts, the daily report | **yes, freely** | read-only, off the trading path entirely |
| 5 | **capital** — bankroll, fees, payouts, the hedge float | **no** | §2.1: each operator's money is their own |

**Layer 4 is the entire feature**, and it is the cheapest thing on the list.
Layer 3 is what the question was really about and the answer is no. Layers 2 and
5 are closed by §2.1 rather than by any technical argument — which is why this
plan is a fifth of the size the first draft of it was.

## 4. The measurement — does a joint fleet actually help?

§2.1 closes this by decision, so the measurement below is no longer load-bearing
for *whether* to build a joint fleet. It is kept because it is evidence, it cost
nothing to produce, and it is the reason nobody should reopen the question later
on throughput grounds.

The repository can answer it with **no new code**: a fleet holding two people's
accounts under one master is, in the model, simply a fleet with twice the seats
taking the same trade stream. `checks/common.run()` and the shipped defaults are
the whole instrument.

25 seeds, `bleeder` (the guide's losing trader — the case the thesis rests on),
250 trades, shipped defaults otherwise, all three levels widened together:

| arrangement | median payout | $0 runs | median fees | **ROI vs fees** | overlap | **effective accounts** |
|---|---|---|---|---|---|---|
| **1 profile** — 5 seats, 4/1, rung 1 | $67,784 | 3/25 | $7,500 | **746%** | 62.5% | **1.5** |
| 2 joined — 10 seats, 4/1, rung 1 | $98,776 | 2/25 | $14,500 | 515% | 62.2% | 1.6 |
| 2 joined — 10 seats, 8/2, rung 1 | $128,722 | 5/25 | $14,500 | 572% | 62.0% | 1.6 |
| 2 joined — 10 seats, 8/2, rung 5 | $57,701 | 3/25 | $13,500 | 246% | 57.2% | 1.7 |
| 1 profile — 5 seats, 4/1, rung 5 | $42,725 | 6/25 | $7,500 | 327% | 59.6% | 1.6 |

Four findings, in order of how much they matter:

**4.1 Doubling the accounts buys no diversification at all.**
`effective_accounts` — the number the whole architecture exists to raise — goes
**1.5 → 1.6**. Lifetime overlap is *unchanged* (62.5% → 62.2%). Ten accounts
behave as 1.6 independent ones, exactly as five behave as 1.5. This is
CLAUDE.md's own rule 1 (*"concurrency is the enemy, not the goal"*) measured at
the profile boundary, and it is the argument against layer 3 on its own.

**4.2 ROI against fees FALLS, by a lot.** 746% → 515%. The marginal account is
worse than the average account, because it is correlated with the ones already
there and its fee is not. Two separate fleets at 746% beat one joined fleet at
515% on the same capital. **Median payout rising is not the same as the
arrangement being better** — it rises because more money was deployed.

**4.3 The duty-cycle period is worth essentially nothing across profiles.** 4/1
and 8/2 are the same 80% duty ratio with periods of 5 and 10. At 10 seats a
period of 5 means **every duty phase is used twice** — the exact shape of two
synchronised five-seat fleets — and a period of 10 gives all ten accounts a
distinct phase. The difference in overlap is **0.2 percentage points** (62.2% vs
62.0%). Overlap is set by how long accounts are *alive* together, which the
ladder governs; the rotation moves it in the third decimal. So the elaborate
coordination in §8 — a shared step clock so two boxes can interleave their rest
blocks — would buy nothing measurable. That is the best possible reason not to
build it.

**4.4 The ladder is where the leverage is, and it is pointing the wrong way.**
Rung 5 is *worse* on every arrangement (746% → 327% at five seats). Worth knowing
before anyone widens anything.

### The caveat that decides whether any of this generalises

**Every row above assumes ONE trader.** `MarketModel.build()` generates a single
`MarketTick` stream and `stream_index()` returns `step % stream_length` for every
account — `checks/grid.py` §2b asserts exactly that, across 20 seeds, because the
alternative *manufactured* the diversification the simulator was built to test.

So the table measures one case precisely: **two people's accounts following one
master.** It says nothing about two people with two different traders — and that
is the whole point:

> **If the two profiles have different traders, their accounts are already
> independent, and achieving that requires building nothing.** Two deployments,
> two masters, no distribution layer, no registry, no shared chart. The
> correlation the joint fleet suffers from comes entirely from the shared signal.

**That is the case §2.1 chose**, which is the happy ending: the arrangement with
the best measured ROI is also the one that needs the least built, and the one that
needs machinery is measurably not worth having. The table above is therefore a
record of a road not taken, not a warning about one still open.

## 5. What the simulator cannot answer, and what it would cost

If you want a number on *"do two independent traders pooled into one structure
beat two separate structures"*, the simulator cannot give it. That needs a second
`MarketModel`, which means the "one trader, one trade" invariant becomes "one
trader per group, one trade" — and `checks/grid.py` §2b has to be weakened from
*no step shows two different `win` values* to *no step shows two different `win`
values within a group*.

**That weakening is precisely the hole the original correlation artefact came
through.** Every diversification figure produced before that invariant existed
was an artefact, and the check is the only thing standing between the model and
that class of error.

So: buildable, roughly `MarketModel` + `SeatingChart` gaining a group key and
~40 lines in `views.py`, and **not worth the risk unless a real decision depends
on the answer.** Listed here so it is a choice rather than an oversight.

## 6. The design — a profile is a deployment, not a row

### 6.1 One `operator_id`, in `meta`, and in no trading table

```sql
INSERT INTO meta (key, value) VALUES ('operator_id', 'yoonus');
```

That is the entire schema change. `meta` is already on `system_reset`'s **keep**
side, so it survives a rebuild, and it is read by one accessor.

The value of it is that **everything leaving a box can be stamped**: a Telegram
message, a digest, an exported CSV, a `/health` response, an alert. Today two
boxes produce byte-identical notifications and nothing says which fleet is in
trouble. This is the 1% of the multi-tenant design that buys the labelling, and
it carries **none** of the scoping risk, because the id never appears in a
`WHERE` clause. The rejected plan's dangerous property was a missed
`WHERE profile_id` routing a trade to the wrong person's account; an id that is
never used to filter cannot be missed from a filter.

**The rule to write down and keep:** `operator_id` may be *reported*. It may
never be *joined*, *filtered* or *routed on*. A check belongs on that —
`checks/operator.py` from the onboarding plan is the natural home, asserting no
SQL in `src/tradesync/live/` mentions it.

### 6.2 `operator.yaml` is the profile record

[onboarding_plan.md](onboarding_plan.md) §3.3 already specifies this file and the
loader discipline (a **required** `fallback`, as `paths.py` does). The profile
layer adds three fields to it and nothing else:

```yaml
operator:
  id: yoonus                 # -> meta, and the stamp on everything outbound
  name: "Yoonus K"
  coordination: standalone   # standalone | shared-master | observed
```

`coordination` is the answer to "separately or together". It is a value a human
sets and a deploy reads, **not** an architecture — which is what makes switching
modes a config change instead of a rebuild.

### 6.3 The registry, and where it must not live

```yaml
# operators.yaml -- held by whoever coordinates. Not shipped, not on a box.
operators:
  - id: yoonus
    control_url: https://sync.trading2030.online
    key_ref: env:TRADESYNC_KEY_YOONUS     # a reference, never a key
  - id: second
    control_url: https://sync.example.net
    key_ref: env:TRADESYNC_KEY_SECOND
```

**No box holds this file.** A box that knows the other boxes is a box that can
reach them, and the one thing the architecture is trying not to have is a
server-to-server path between two traders' deployments
([profiles_plan.md](profiles_plan.md) already refuses "box A forwards to box B"
for the same reason).

`key_ref` is a reference and not a value because of what the key is: **the
dashboard key halts the fleet and resets the database.** A file — or a service —
holding N dashboard keys is the highest-value target in the system, and
compromising it halts every fleet at once. See §7's L2 for the consequence.

## 7. The levels, each shippable alone

### L0 — Separate (what onboarding_plan delivers)

N deployments that do not know each other exists. **This is the whole feature if
each person places their own trades**, and per §4 it is also the arrangement with
the best measured ROI. Prerequisite for everything below: the repo must stop being
personalised to one operator (onboarding Phase 0).

### L1 — Reported together, for free

Zero code. `TRADESYNC_TELEGRAM_BOT_TOKEN` / `_CHAT_ID` /
`_ALERT_THREAD` / `_ACTIVITY_THREAD` are already per-box environment values, and
Telegram mutes a *topic*, not a chat. So:

> **One supergroup. Two topics per operator.** Every fleet reports into one place,
> each in its own lane, and the existing severity split is preserved.

The only code this wants is §6.1's stamp, so a message says which fleet it is
about. Do this first; it is an afternoon and it is most of what "coordinated"
feels like day to day.

### L2 — Observed together

Three ways, in increasing cost and decreasing safety:

| | how | cost | the catch |
|---|---|---|---|
| **a** | `pull_db.ps1` each box, open each with `store/live.py`'s `LiveView`, render side by side | ~80 lines | not live — a snapshot. Fine: "how are my fleets doing" is not a 2-second-poll question |
| **b** | browser-side switcher: extend the page's `localStorage` key to a list of `{name, url, key}` | `CORSMiddleware` per box + a Caddy header + preflight on every `X-API-Key` request | the keys stay in the operator's own browser |
| **c** | a server-side aggregator | a service, a deploy, and **a third credential tier** | it must hold every dashboard key — see §6.3 |

**(a) is the recommendation and it is barely on anyone's radar.** It needs no
CORS, no new auth, no network path between boxes, and `LiveView ⊂ RunView ⊂
Simulator` means every `get_*` derivation already works on a pulled file. It also
computes the one number §4 says to watch — overlap across the *union* of accounts
— which neither (b) nor (c) can do without joining data anyway.

(b) is [profiles_plan.md](profiles_plan.md)'s Phase 3 and remains correct if live
is required. **(c) should not be built without first adding
`TRADESYNC_READONLY_KEY`**, a third tier that can read `/dashboard/data` and
`/live/*` and cannot reach `/control/*` or `/admin/*`. That tier does not exist
today — `routes/auth.py` has exactly two keys — and an aggregator built on the
dashboard key is a single credential that halts every fleet.

### L3 — Coordinated: one master, N fleets — **PARKED by §2.1**

Already designed, in full, in [profiles_plan.md](profiles_plan.md): per-box FIFO
fan-out at N=2, the signal relay at N≥3, `signal.relay_id` UNIQUE for
exactly-once ingest. Nothing in this document changes any of it, and nothing in
this document asks for it — each operator places their own trades, so there is no
signal to distribute.

Two gates would stand in front of it if that ever changed: **§4 says the accounts
being joined are correlated, and §9 says the firm may not permit it at all.** The
one piece of it worth building on its own merits is the master's local FIFO queue,
because today a network blip costs the EA 17 blocked seconds
(`3 × 5000 ms + 2 × 1000 ms`) on a *single*-box system. That is a latency fix, not
a profile feature.

### L4 — Integrated: shared capital and a shared hedge — **PARKED by §2.1**

The Factory is further along here than anything else, and that is worth knowing
before designing: `hedge_account` (schema v25) is **already a registry** — many
accounts per deployment, `status` of `discovered`/`active`/`retired`,
`UNIQUE (broker_login, broker_server)`, its own `cash_flow` kinds
(`hedge_funding`, `hedge_withdrawal`), and `hedge_stage.account_id` ties each
stage to the prop account it hedges. So **one hedge account hedging several prop
accounts is already expressible — within one deployment.**

Across deployments it is not a schema question. It is §9.

## 8. The duty-cycle coordination question, answered and closed

Worth recording because it is the first thing anyone will propose, it is
genuinely subtle, and §4.3 kills it.

**Two boxes following one master are either identical or arbitrarily
misaligned, and neither is a chosen arrangement.** The live router computes the
duty phase fresh on every signal from the seat index and the policy alone
(`src/tradesync/live/copier/router.py:644` and `:750`):

```python
on, off = PolicyShim(policy).rotation_for(phase)
offset  = rotation_offset(seat_index, on, off)   # == (-k * off) % (on + off)
if not on_duty(seq, offset, on, off):
    verdicts.append(skip(SKIP_RESTING))
```

Nothing in that depends on *which* box it runs on. Same seat count, same policy,
same `seq` ⇒ byte-identical rest schedules, so box A's seat 1 and box B's seat 1
trade and rest on exactly the same signals. And `seq` is assigned locally per box,
so a box that joins later is offset by a constant nobody chose or recorded —
accidental decorrelation, correct one time in five at a period of 5, and
unmeasurable from either box.

Three fixes exist and none should be built:

| fix | cost | verdict |
|---|---|---|
| `rotation_phase_offset` in `LIVE_POLICY_COLUMNS` (`control.py:97`), added in `rotation_offset`'s two call sites | ~15 lines, one policy column | **worth 0.2pp of overlap** (§4.3) |
| make `signal.relay_id` the duty clock | two step denominations in one box — the week-vs-trade mistake | no |
| set `seq = relay_id` on relay ingest | one denomination, but `seq` stops counting *this fleet's* trades: box B's first trade is step 500, its calendar opens on 500 empty columns, and `max(seq)` as the horizon becomes fiction | no |

If L3 is ever built and the union's overlap is then *measured* (L2a gives you
that for free) and is genuinely bad, the first row is the cheap remedy. Measure
before adding the column, not after.

## 9. What cannot be shared — all three now settled

**1. The device/IP rule — settled by the firms.** Two traders may not operate from
one device or IP. Separate deployments satisfy it completely and permanently. This
is what retired the multi-tenant design and it is not reopened here.

**2. The copy-trading clause — no longer a gate, but still worth recording.**
`firm.copy_trading_allowed` (`schema.py:235`) is nullable and **unset in the live
database.** It asks whether one strategy may run across several traders' accounts
at all. Under §2.1 the question does not arise, because no operator's trades reach
another operator's accounts. **Fill it in anyway** when each firm's terms are read
for §2.2 — it is one integer beside `terms_url` and `terms_reviewed_at`, those
columns exist for exactly this, and it is the column that would have to be
believed if L3 were ever unparked.

**3. Whose accounts and whose money — answered by §2.1.** A prop account is signed
for by a person, and under this plan that person is the one trading it, with their
own capital and their own payouts. The two consequences are structural rather than
policy, and they hold for free:

- `fleet.bankroll` is one ledger per deployment **by construction** — there is no
  cross-deployment money path to build or to audit.
- `hedge_account` (schema v25) is a registry *within* a deployment, so one
  operator may run several hedge accounts; it has no notion of another
  deployment's, and needs none.

The sequencing is therefore simply **P0 → P3**, with nothing waiting on an
external answer. That is the whole practical effect of the decision.

## 10. Phases

| # | what | depends on | note |
|---|---|---|---|
| **P0** | onboarding Phase 0 — `operator.yaml`, untrack `agents/*.yaml`, replace the six hardcodes, `checks/operator.py` | — | already planned; **the prerequisite for every row below** |
| **P1** | `operator_id` in `meta`, stamped on every outbound message and on `/health`; the check that it is never joined on | P0 | ~60 lines |
| **P2** | one Telegram supergroup, a topic pair per operator | P1 | **config only, no code** |
| **P3** | `operators.yaml` + L2a: pull N databases, one aggregate page, overlap across the union | P1 | ~80 lines, no new auth, no CORS |
| **P4** | `TRADESYNC_READONLY_KEY` as a third tier | — | only if live aggregation is wanted; do it before L2b/L2c, not after |
| **P5** | L2b browser switcher + CORS | P3, P4 | [profiles_plan.md](profiles_plan.md) Phase 3 |
| **P8** | `firm.max_funded_capital` + the allocation figure + the add-account guard, and real firm rows typed from each firm's terms | — | **§2.2. Independent of every row above** — it is one operator scaling, not profiles |
| ~~P6~~ | ~~L3 — fan-out, then relay~~ | **parked by §2.1** | [profiles_plan.md](profiles_plan.md) keeps the design |
| ~~P7~~ | ~~L4 — shared capital or a shared hedge~~ | **parked by §2.1** | nothing to design while each operator's money is their own |

**P0–P3 is the whole of "profiles" as a usable feature**, and none of it touches
the trading path. P2 is the one with the best ratio of felt benefit to work, and
**P8 is the one that answers the pressure that started all this** — it is listed
last only because it depends on nothing, not because it matters least.

## 11. Alternatives considered and rejected

- **Accounts in a second person's name, operated as one trader's fleet.** The
  route past a firm's allocation cap, rejected in §2.1 with its three reasons.
  Recorded there rather than here because it is the reason this document exists,
  and §2.2 is what replaces it.
- **`profile_id` on the trading tables.** Rejected in
  [profiles_plan.md](profiles_plan.md) for the device/IP rule; §4 now adds a
  second reason — the fleet it would enable is measurably worse per fee dollar
  than two separate ones. Two independent reasons, pointing the same way.
- **A shared seating chart across boxes.** It needs a global seat allocator and a
  shared step clock, and `seat_account` → `chart.free_seat(phase)` is LRU over
  *this* box's chart. §4.3 measures the prize at 0.2pp of overlap. No.
- **Per-box seat ranges** (`seat_range_from` / `seat_range_to` on the policy, so
  box A owns seats 0–4 of a global 10 and box B owns 5–9). Smaller than a shared
  chart and still buys §4.3's nothing — and at 10 seats with a period of 5 the
  offsets collide pairwise anyway, so it does not even achieve distinct phases
  without also lengthening the period on both boxes in step.
- **One box, two IPs** (a second NIC, a VPN per fleet). Treats the rule as a
  technicality to route around rather than a term that was agreed to, and the CPU
  ceiling says no independently — five terminals plus Wine measured ~35% of a
  2-vCPU box.
- **A central router that decides for all boxes.** That is `router.evaluate` on
  the network, and it violates the relay's own rule 4 (*the relay must never
  route*) plus the slaves-never-touch-the-relay rule. The duplicated-model mistake
  this repository has removed twice.
- **Renaming the simulator's `profiles/` to make room for the word.** ~6 call
  sites, `--profile`, every stored run's config JSON, `checks/doctrine.py` §3, and
  two calibration tools, for a synonym. `operator` costs nothing.

## 12. Decisions

**Settled (§2.1):** each operator is a separate person trading their own accounts,
with their own capital and their own payouts. That retires what used to be
decisions 1, 2 and 3 here — the shared-trader question, the copy-trading clause as
a gate, and the ownership question — and parks P6 and P7 with them.

**Still open, and none of them blocks P0:**

1. **Live aggregation, or a pulled snapshot?** P3 is ~80 lines, no new auth and no
   CORS; P4+P5 is a third credential tier, `CORSMiddleware` on every box and a
   preflight on every request. **I would start with the snapshot** — "how are my
   fleets doing" is not a two-second-poll question, and it is the only option that
   computes overlap across the union without joining anything.
2. **Which firms, for §2.2 / P8.** Someone has to read each firm's terms and type
   the eight `REQUIRED_FIRM_FIELDS`. Tell me which firms and I will do the typing
   against their published numbers, but the numbers have to be read from the firm,
   not guessed, and `terms_reviewed_at` is the column that records when.
3. **Does `max_funded_capital` refuse or warn?** `firm.max_funded_accounts` is
   deliberately *"recorded, not enforced"*. A refusal is the safer default and a
   warning is more honest about who owns the decision; adding the column is the
   same work either way, so this is only about the guard.
4. **Does anything depend on §5** — whether two *independent* traders pooled into
   one structure beat two separate structures? Under §2.1 they cannot share a box
   anyway, so the answer would be academic. If nothing depends on it, leave the
   simulator's one-trader invariant alone.

---

### Footnote: a documentation defect this measurement ran into

CLAUDE.md states both *"the shipped rung is 5 — one full duty period, which is the
floor `checks/doctrine.py` asserts"* and, two paragraphs earlier, *"the shipped
defaults are now 5 seats, a 1-trade rung and 4/1."* `defaults.yaml` says
`stagger_trades: 1` at all three levels, so the second is right and the first is
stale.

It matters more than a typo, because `checks/doctrine.py:104` really does assert
`config.stagger_for(phase) >= on + off` — a floor of 5 at the shipped 4/1 cycle —
and **the shipped defaults do not satisfy it.** The check never catches that
because it only ever runs against `common.DOCTRINE_BASELINE`, which injects
`stagger_trades=5` before asserting it. A check that passes by not looking at the
shipped configuration is the exact failure mode this repository has documented
several times over.

The table in §4 is measured at the real shipped defaults (rung 1), and includes two
rung-5 rows so the difference is visible rather than assumed. **Not fixed here** —
whether the shipped rung or the doctrine floor is the thing that is wrong is a
design call, and it is not what this document was asked to decide.
