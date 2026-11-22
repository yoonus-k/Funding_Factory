# The profile layer — several people, one architecture

> **Status: plan only. Nothing here is built.** It is the third document on this
> subject and it is the one that answers *"can the fleet hold accounts from more
> than one person?"* — with a measurement rather than an opinion.
>
> | document | owns |
> |---|---|
> | [onboarding_plan.md](onboarding_plan.md) | **identity** — making the repo belong to whoever installs it |
> | [profiles_plan.md](profiles_plan.md) | **distribution** — how one master's trades reach several boxes |
> | **this one** | **the layer above both** — what a profile *is*, and which parts of the system may cross one |
>
> **The headline, measured on this repository in §4:** joining two people's
> accounts into one fleet buys throughput and **no diversification whatsoever** —
> `effective_accounts` moves 1.5 → 1.6 for twice the accounts and twice the fees,
> and ROI against fees falls from **746% to 515%**. The integration you would
> build is the one worth building least. Everything else on the list is cheap.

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

## 3. What "together" can mean — five layers, and only two may cross

The request bundles five different kinds of sharing. They have different answers,
and separating them is most of the work:

| # | layer | may it cross a profile? | why |
|---|---|---|---|
| 1 | **execution** — terminals, API, router, database | **no** | the firm's device/IP rule; plus 2 vCPU at ~35% per five terminals |
| 2 | **signal** — who places the trade | **yes, with a question** | technically solved (fan-out / relay); gated on the copy-trading clause |
| 3 | **seating** — who rests when, who opens when | **pointless** — see §4 | measured: no decorrelation to be had |
| 4 | **observation** — dashboards, alerts, the daily report | **yes, freely** | read-only, off the trading path entirely |
| 5 | **capital** — bankroll, fees, payouts, the hedge float | **not a technical question** | it is whose money it is; §9 |

Layer 4 is where nearly all the value is and it is the cheapest thing on the
list. Layer 3 is what the question was really about, and the answer is no.

## 4. The measurement — does a joint fleet actually help?

The repository can answer this today with **no new code**: a fleet holding two
people's accounts under one master is, in the model, simply a fleet with twice
the seats taking the same trade stream. `checks/common.run()` and the shipped
defaults are the whole instrument.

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

Which closes the question neatly. The version of "one fleet across profiles" that
would help is the one that needs no machinery; the version that needs machinery is
measurably not worth it.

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

### L3 — Coordinated: one master, N fleets

Already designed, in full, in [profiles_plan.md](profiles_plan.md): per-box FIFO
fan-out at N=2, the signal relay at N≥3, `signal.relay_id` UNIQUE for
exactly-once ingest. Nothing in this document changes any of it.

What this document adds is the gate in front of it: **§4 says the accounts you are
joining are correlated, and §9 says the firm may not permit it at all.** Build the
relay because you want one trader's signal on two boxes; do not build it believing
it diversifies anything.

### L4 — Integrated: shared capital and a shared hedge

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

## 9. What cannot be shared, and only one of the three is settled

**1. The device/IP rule — settled.** Two traders may not operate from one device
or IP. Separate deployments satisfy it completely and permanently. This is what
retired the multi-tenant design and it is not reopened here.

**2. The copy-trading clause — unanswered, and it gates L3.**
`firm.copy_trading_allowed` (`schema.py:235`) is nullable and **unset in the live
database.** It asks whether one strategy may run across several traders' accounts
at all, and no amount of signal plumbing addresses it. Fill it in from the firms'
actual terms before building the relay. If each person places their own trades the
question does not arise.

**3. Whose accounts and whose money — not a technical question at all, and it
gates L4.** A prop account is signed for by a person. If operator A's master
drives operator B's accounts, the firms' own terms are what decide whether B is
trading or whether A is managing B's account, and the answer governs payouts and
the account itself, not the software. The same applies to one hedge account
carrying two people's stages: the balance is one person's, both people's risk is
in it, and `fleet.bankroll` is one ledger per deployment by construction.

I am flagging these, not deciding them. The sequencing that follows is: **L0, L1
and L2 need none of the three answered. L3 needs 2. L4 needs 3.**

## 10. Phases

| # | what | depends on | note |
|---|---|---|---|
| **P0** | onboarding Phase 0 — `operator.yaml`, untrack `agents/*.yaml`, replace the six hardcodes, `checks/operator.py` | — | already planned; **the prerequisite for every row below** |
| **P1** | `operator_id` in `meta`, stamped on every outbound message and on `/health`; the check that it is never joined on | P0 | ~60 lines |
| **P2** | one Telegram supergroup, a topic pair per operator | P1 | **config only, no code** |
| **P3** | `operators.yaml` + L2a: pull N databases, one aggregate page, overlap across the union | P1 | ~80 lines, no new auth, no CORS |
| **P4** | `TRADESYNC_READONLY_KEY` as a third tier | — | only if live aggregation is wanted; do it before L2b/L2c, not after |
| **P5** | L2b browser switcher + CORS | P3, P4 | [profiles_plan.md](profiles_plan.md) Phase 3 |
| **P6** | L3 — fan-out, then relay | **§9 rule 2 answered** | [profiles_plan.md](profiles_plan.md), unchanged |
| **P7** | L4 — shared capital or a shared hedge account | **§9 rule 3 answered** | design when the ownership question has an answer |

**P0–P3 is the whole of "profiles" as a usable feature**, and none of it touches
the trading path. P2 is the one with the best ratio of felt benefit to work.

## 11. Alternatives considered and rejected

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

## 12. Decisions for you

1. **Do the profiles share a trader, or does each place their own trades?** This
   is the single question that decides the whole shape. Own trades ⇒ P0–P3 and
   stop; §4's correlation never arises and §9 rule 2 never arises. Shared master
   ⇒ P6 and the copy-trading clause first.
2. **§9 rule 2** — read the firms' terms, fill in `firm.copy_trading_allowed`.
   Needed before P6 and cheap to do now.
3. **§9 rule 3** — is the second operator a separate legal person with their own
   accounts and their own money? Needed before P7.
4. **Is live aggregation actually wanted, or is a pulled snapshot enough?** P3 is
   ~80 lines; P4+P5 is a new credential tier, CORS on every box and a preflight on
   every request. I would start with the snapshot.
5. **Does any decision depend on §5** — whether two *independent* traders pooled
   into one structure beat two separate structures? If not, leave the simulator's
   one-trader invariant alone.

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
