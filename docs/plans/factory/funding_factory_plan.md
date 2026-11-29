# Funding Factory — implementation plan

> **STATUS 2026-10-18: BUILT AND RUNNING.** Six challenge attempts have been
> bought, hedged and settled on the live box; the design record below is kept
> for the reasoning, not as a to-do list, and the **[DECIDE]** markers were all
> answered by building it. For what it does now — the architecture, the money
> model with measured figures, and the invariants — read
> [`docs/guide/funding_factory_reference.md`](../../guide/funding_factory_reference.md).
> For the buttons, [`factory_operating_guide.md`](../../guide/factory_operating_guide.md).

> **Status: DRAFT v4, for review.** Open decisions are marked **[DECIDE]**.
> Companion to `docs/plans/copier/production_plan.md`, same conventions.
>
> v4: **one Python package for both hosts.** No execution EA. Deployment, prop-firm
> policy and entry mode all remain configuration.

---

## 1. What this is

A production line that turns **challenge fees into risk-free funded accounts**.

One challenge account is traded at a time. A hedge on a personal Exness account is
sized so that **failing the challenge costs ~$0** — the hedge's gain on a max-loss
breach equals everything sunk into that account. When an account reaches its first
payout it has paid for itself, **leaves the factory**, and is handed to the the reference architecture ladder
to be farmed with a different strategy. A fresh challenge starts immediately.

```
   fee  ──►  ┌──────────────────┐  risk-free funded account  ┌─────────────┐
             │  FUNDING FACTORY │ ─────────────────────────► │ the reference architecture  LADDER │ ──► payouts
   hedge ──► │  sequential, 1:1 │      (manual seating)      │ concurrent  │
             └──────────────────┘                            └─────────────┘
                     ▲   │
                     └───┘  blown → $0 net → next challenge
```

**Why the hedge exists:** not to make money. It converts a **22.4% probability of
ruining a $3,000 bankroll** into near-zero, over 47 sequential attempts at the observed
30.4% pass rate. It is priced insurance, and at full ratio it is currently EV-negative
— see §12.

---

## 2. Scope

**In scope**
- One live challenge account at a time. Purchase → P1 → P2 → Funded → first payout.
- Automated hedging of that account's trades on a personal account.
- The sunk-cost ledger: fee, hedge premiums, friction, payouts, `K` per stage.
- A **Factory** tab in the Trade Sync Command Center.
- Handoff of graduated accounts to the the reference architecture ladder, seated manually.

**Not in scope**
- **No ladder, no seating, no duty cycle inside the factory.** Strictly sequential.
- Trading the graduated account. That is the ladder's job, different strategy.
- Placing the prop trades. You trade the prop account; the factory hedges it.

---

## 3. Constraints

### 3.1 Prop-firm automation policy varies

FundedNext forbids automation, so for that firm the prop side must be **read-only by
construction**. Other firms permit it. Per-firm configuration, not a system-wide
assumption — §4.3.

### 3.2 Any terminal may live anywhere

Prop terminal on your PC, a VPS, another machine, another country. Same for the hedge
terminal. Location is a node attribute (§4.1). The one real consequence is latency,
handled in §6.4.

### 3.3 Stops are tight, so basis error dominates

Median stop is **$3.15** on gold; the 10th percentile is **$1.59**. A hedge entering
$0.30 away carries a **~10% error on the entire hedge** — comparable to spread and
commission combined. Measured friction is already λ = 8.09% per round turn, and
λ = cost ÷ stop distance, so the stop dominates, not the broker's tariff.

**Price parity is the #1 engineering requirement.** §6 exists to serve it.

> **CORRECTION, 1 Nov 2026 — the dollars here are right and the POINTS were
> not, everywhere in this document.**
>
> The reasoning above is sound: $0.30 of basis on a $3.15 stop is ~10% of the
> hedge's value, and that is the bound. What was wrong is the translation into
> points, which this plan wrote as **30** and which several tables below
> repeat. One point of `XAUUSDr` is **$0.001** — measured, 30 Oct 2026, on the
> live symbol — so:
>
> | | |
> |---|---|
> | the bound, in dollars | **$0.315** (10% of a $3.15 stop) |
> | the bound, in `XAUUSDr` points | **315** |
> | what this plan said | 30 pts, which is **$0.03** |
>
> "30 pts ≈ $0.30" only closes if a point is $0.01, i.e. a 2-decimal gold
> symbol. The hedge broker quotes three. The same assumption was hardcoded in
> the control host as a `× 100` and put the stored `basis_points` column out
> by exactly ten for the life of the ledger.
>
> **Measured once the column was corrected: median basis 160 pts = $0.16 =
> 5.1% of a median stop** — half this plan's own bound. Live settings are now
> `basis_ready_points` 300 (the Phase 0 gate, on the median) and
> `basis_alert_points` 500 (the per-fill alarm, set off the tail of the
> distribution). See `edge_case_audit_2026-10-27_resolution.md` §F4/§F16.

---

## 4. Topology — one package, two roles

### 4.1 The shape

```
┌──── PROP HOST (PC, VPS, anywhere) ────┐   ┌──── HEDGE HOST (VPS, PC, anywhere) ───┐
│  prop terminal                        │   │  hedge terminal                        │
│         ▲ MetaTrader5 IPC             │   │         ▲ MetaTrader5 IPC              │
│  prop_hedge --role prop               │   │  prop_hedge --role hedge               │
└───────────────┬───────────────────────┘   └───────────────┬────────────────────────┘
                │                                           │
                │            ┌──── BUS (§4.4) ────┐         │
                └───────────►│ http  or  direct   │◄────────┘
                             └─────────┬──────────┘
                                       │ HTTPS
                                       ▼
                    ┌──── CONTROL HOST (VPS, Caddy + TLS) ────┐
                    │  tradesync/live API                            │
                    │    hedger.py   ← K, sunk ledger, mandate │
                    │    safety.py   ← staleness, orphans      │
                    │    SQLite      ← single source of truth  │
                    │  Command Center  🏭 Factory tab          │
                    └──────────────────────────────────────────┘
```

**One codebase, one install, two roles.** All three hosts may be the same machine, or
three machines, or any split.

### 4.2 Why two *processes* is a hard constraint, not a choice

The `MetaTrader5` Python package is a **per-process singleton**: `initialize(path=...)`
binds the process to exactly one terminal, and there is no second handle. Watching one
terminal and trading another therefore requires **two OS processes**, even on one
machine.

Alternating `initialize()` / `shutdown()` in a single process would technically work and
must not be done: it drops connection state, misses fills between switches, and adds
latency to the one path that cannot afford it.

So: **one package, two entry points, two supervised processes.** This is not a
compromise — it is also exactly how `tradesync/live` already models nodes, so each role
registers, pings and is judged alive by the existing machinery (§8).

### 4.3 The prop side is read-only. Always. No configuration.

**The factory never sends an order to a prop account.** Not for FundedNext, not for a
firm that would permit it, not ever. The prop role connects with **investor
credentials** and the connection type makes placing an order impossible.

This is an invariant, not a setting — there is no `prop_credentials` knob to get wrong.
It also makes the firm's automation policy irrelevant to the design: whether you place
the prop trade by hand or with your own EA is your business, and the factory cannot
tell the difference because its only job there is to **watch**. Execution happens on
the personal account and nowhere else.

Two consequences worth naming:
- Prop-firm policy stops being a design input. One code path covers every firm.
- The pairing invariant (§4.9) is **asymmetric by construction** — the factory can close
  a hedge but can never close a prop trade. That shapes §11.

*(Your existing `Trade_M.mq5` master EA still works as an alternative source — the
server already speaks its protocol — so it stays available at zero cost. Nothing new is
built on it.)*

### 4.4 The bus — pluggable transport, because §6.4 is a real trade-off

The critical path is: *prop fill detected → hedge order sent.* How many network hops
that takes is the difference between pending mode's indifference to latency and market
mode's sensitivity to it. So the transport is swappable:

| `bus` | path | hops on the critical path | use when |
|---|---|---|---|
| `http` | prop → control host → hedge | 2 | hosts are apart; pending mode |
| `direct` | prop → hedge (LAN/localhost), control host notified in parallel | **1** | hosts colocated; market mode |

Both publish the same events (§4.6) and both report to the control host. `direct` never
bypasses the ledger — it bypasses the ledger being *in the way*.

### 4.5 The mandate — why the server is out of the critical path

The hedge role does **not** ask the server how to size each trade. The server publishes
a **mandate** for the current lineage, and the hedge role caches it:

```
mandate     lineage_id, stage, k_per_percent, risk_pct, hedge_ratio,
            symbol_map, max_hedge_lots, entry_mode, mirror_brackets,
            version, issued_at, expires_at
```

From it, lots are one line:

```
hedge_lots = hedge_ratio × K × risk_pct ÷ stop_distance_points
```

**This works cleanly only because `K` is frozen for the whole stage** — the property the
simulator already enforces, and the reason the original runaway-K bug cannot recur. A
mandate changes at stage boundaries, which means there is *nothing to round-trip per
trade*, which means the server can own the brain without being on the hot path.

The server reconciles every fill afterward and reissues the mandate on any stage
change. A hedge role holding an expired mandate **stops opening new hedges** and says
so — it never guesses.

> **Keep the agent's arithmetic trivial.** The agent applies `K`; it must never
> *derive* `K`. The ledger, the friction estimator and the cost-aware denominator stay
> server-side in `hedger.py`. The moment the agent computes sunk cost there are two
> brains and §14's parity check stops meaning anything.

### 4.6 Event contract

```
PROP_ORDER_PLACED   ticket, symbol, side, type, volume, price, sl, tp
PROP_ORDER_FILLED   ticket, fill_price, fill_time
PROP_ORDER_CANCELLED ticket
PROP_MODIFIED       ticket, sl, tp
PROP_CLOSED         ticket, close_price, close_time, volume_closed, profit
PROP_SNAPSHOT       balance, equity, open positions        (heartbeat)

HEDGE_PLACED        prop_ticket, hedge_ticket, lots, price, sl, tp
HEDGE_CLOSED        prop_ticket, hedge_ticket, close_price, profit, exec_cost
HEDGE_REFUSED       prop_ticket, reason
```

### 4.7 What Python costs versus an in-terminal EA, and the mitigations

Stated plainly, because this is the real trade-off of the decision:

| | MQL5 EA | Python + MT5 API |
|---|---|---|
| Lives | inside the terminal | external process over IPC |
| Trade events | **pushed** (`OnTradeTransaction`) | **polled** — no push equivalent exists |
| Terminal restart | EA reloads automatically | connection drops; must reconnect |
| Reconnect | handled by the terminal | your problem |
| Requires | nothing extra | terminal running, logged in, Algo Trading enabled |
| Testable off-market | barely | **fully — fake the session (§5)** |
| One language across the system | no | **yes** |

Mitigations, all of which the design already wanted:

1. **Mirrored brackets (§6.5)** — broker-side SL/TP mean a dropped connection never
   leaves unmanaged risk. This was already the plan; all-Python makes it load-bearing.
2. **Run as a supervised service** — systemd on Linux, NSSM (or Task Scheduler) on
   Windows. Never a console window someone closes.
3. **`supervisor.py`** — reconnect with backoff, re-assert the symbol/contract
   assertions on every reconnect, re-sync open positions before resuming.
4. **Heartbeat to the control host**, so a dead role shows up as stale in the same
   table as everything else (§8).
5. **Poll fast enough to matter, and record it** — `poll_interval_ms` is configuration
   and the observed distribution goes on the Factory tab.

**The testability row is worth more than it looks.** The entire hedge path — sizing,
bracket mirroring, partial closes, orphan handling — becomes unit-testable against a
fake MT5 session, with no terminal and no market. None of that was practical in MQL5.

### 4.9 The pairing invariant — the factory's prime directive

> **A prop position and its hedge are one position. Never hold one leg.**

The hedge exists to neutralise a specific prop trade. A hedge whose prop trade is gone
is not reduced risk — it is a **naked directional position in gold**, which is strictly
worse than having never hedged. The same is true in reverse.

So the lifecycle is paired, and enforced in the direction it *can* be:

| event | action | enforceable? |
|---|---|---|
| prop position closes — TP, SL, manual, partial, force-close | **close the hedge immediately** | **yes, automatically** |
| prop account blown or disabled | **close every hedge for that lineage** | **yes, automatically** |
| prop pending cancelled | **cancel the mirrored pending** | **yes, automatically** |
| hedge closes first — its SL/TP, margin, manual | prop trade is now unhedged | **no — §4.3 forbids it.** Alert `critical` + push notification so you close it by hand |
| either side unreconcilable | alert, lock the account, stop opening new pairs | yes |

`PairGuard` (§5) owns this. It is the one component allowed to close a position without
being told to, and it runs on every poll rather than only on events — because the whole
point is to catch the case where an event never arrived.

### 4.8 Rules that follow from being distributed

| Rule | Why |
|---|---|
| Each role buffers to local SQLite and replays on reconnect | A dropped connection must not lose a fill |
| Every event is idempotent on `(prop_ticket, kind)` | Replay must not double-hedge |
| Control host clock is authoritative; roles stamp their own too, server records both | Two clocks, and drift is a real diagnosis |
| TLS via Caddy with `DOMAIN=` set | The dashboard key crosses the open internet |
| The prop role holds **investor** credentials unless the firm permits otherwise | A stolen laptop cannot trade the prop account |

---

## 5. Implementation — the package

One installable package, run twice with different roles.

```
prop_hedge/
  __main__.py          python -m prop_hedge --role prop|hedge  [--config path]
  config.py            layered settings: defaults ← YAML ← env ← CLI
  events.py            the §4.6 contract as frozen dataclasses, with codecs
  mandate.py           fetch, cache, validate, expire (§4.5)
  sizing.py            lots from K and stop distance. Deliberately trivial.
  store.py             local SQLite: replay queue, prop↔hedge position map
  supervisor.py        reconnect/backoff, heartbeat, graceful shutdown
  telemetry.py         pings, snapshots, basis and latency reporting

  bus/
    base.py            Bus protocol: publish(event), subscribe(handler)
    http.py            via the control host
    direct.py          peer-to-peer, colocated

  mt5/
    session.py         the singleton guard: connect, health, reconnect
    symbols.py         symbol map, contract size and point value ASSERTIONS
    orders.py          place / modify / close / cancel, with retry classification
    fakes.py           FakeSession — the whole test surface

  roles/
    prop.py            watch the prop terminal, emit PROP_* events
    hedge.py           consume PROP_*, place and manage the mirror

tests/
  test_sizing.py       lots vs the simulator's own figures
  test_hedge_role.py   full lifecycle against FakeSession: open, modify,
                       partial close, cancel, orphan, reconnect-resync
  test_replay.py       idempotency under duplicate delivery
```

### Why this shape

- **Roles are thin; shared machinery is shared.** `roles/prop.py` and
  `roles/hedge.py` are each a loop plus handlers. Everything reusable — session,
  symbols, bus, store, supervisor — sits below them, so the two roles cannot drift in
  how they reconnect, stamp time, or report health.
- **`mt5/` is the only place that imports `MetaTrader5`.** Everything above it takes a
  session object, which is what makes `FakeSession` cover the whole system rather than
  a corner of it.
- **`sizing.py` is separate and tiny on purpose** — one formula, heavily tested against
  the simulator's own numbers, and the obvious place to look when a lot size surprises
  you.
- **Not one big file.** A single module would force the two roles to share a process,
  which §4.2 forbids, and would put `MetaTrader5` imports in the test path.
- **Not a separate package per role.** Two installs that must stay version-matched is a
  deployment failure waiting to happen; a `--role` flag cannot drift.

### Server-side, unchanged in location

`hedger.py` (ledger, `K`, friction estimator, mandate issuance), `factory_policy`, the
new tables, and the Factory tab all stay in `tradesync/live` — the control host is still the
single source of truth.

### Deployment

`pip install prop_hedge` (or `-e .`), one config file per host, one service unit per
role. Python **[DECIDE]** — suggest 3.11+. The only hard runtime dependency on the
edge is `MetaTrader5` (Windows-only), which is already true of the terminals.

---

## 6. Price parity

### 6.0 Entry style is observed per order, not configured

**Correction to v4, which over-configured this.** Whether a prop trade arrives as a
market order or a pending depends on how you chose to take that particular setup, and it
can differ trade to trade. So there is no `entry_mode` setting to pick:

| what the prop order is | what the hedge does |
|---|---|
| pending (limit/stop), not yet filled | mirror as a **pending at the same price** — zero entry basis (§6.2) |
| market, already filled when first seen | hedge **at market**, record the basis (§6.3) |

The hedge role reads the order type off the prop order and mirrors it. The only
remaining switch is a global `require_confirm` for Phase 1, which gates *all* entries
behind a dashboard click regardless of type.

### 6.1 Two separate problems, two mechanisms

| problem | mechanism | works in |
|---|---|---|
| **Entry parity** — both sides open at the same price | pending mirroring (§6.2), or accept measured basis (§6.3) | mode-dependent |
| **Exit parity** — both sides close at the same price | **mirrored brackets (§6.5)** | **every mode** |

Exit parity is solvable unconditionally and should always be on. Entry parity trades
against execution style, and is configurable.

### 6.2 Pending mirror — zero entry basis

A pending order on the prop side is seen before it fills. The hedge role rests the
opposite pending **at the same price**, so both fill at the same number *by
construction*. Entry basis collapses to each side's own slippage, and placement latency
is irrelevant — the hedge is already in the book when price arrives.

### 6.3 Market execution — first-class, with a measured cost

A market entry cannot be anticipated, so the hedge reacts:

```
basis = prop fill → poll detects → bus → hedge order → hedge fill
```

Two properties keep this safe rather than merely acceptable:

**Basis does not corrupt sizing.** Lots come from the *stop distance*, known from the
prop order and unaffected by what price the hedge got. Basis is a **purely additive P&L
error**, never a wrong-sized position.

**Basis is just more friction, and the sizing model already absorbs friction:**

```
λ_total = λ_exec + λ_basis        λ_basis = mean |basis| ÷ stop distance
```

Cost-aware sizing already solves `K = sunk / (MLL% − Λ)`, so a market-mode hedge is
automatically sized larger to cover its own slippage. No new mechanism — the estimator
learns a bigger λ, and the Factory tab shows the split so you can see what execution
style costs.

### 6.4 Latency budget — this decides hosting and bus choice

| configuration | detect | bus | fill | ≈ total | gold drift, typical |
|---|---|---|---|---|---|
| pending mirror, any hosting, any bus | n/a — pre-placed | n/a | — | **0** | **$0.00** |
| market, `direct` bus, colocated hosts | ≤ poll | ~1–5 ms | 50–200 ms | ~150–300 ms | ~$0.01–0.06 |
| market, `http` bus, split hosts | ≤ poll | 60–200 ms | 50–200 ms | ~400 ms–1 s | ~$0.03–0.30 |

On a $3.15 stop, $0.30 is **~10% of the hedge's value** — which on the hedge
broker's three-decimal quote is **300 points, not 30**; see the correction in
§3.3. So:

- **Pending mode: host anything anywhere, `http` bus is fine.**
- **Market mode: colocate the hedge and prop roles and use the `direct` bus.** Polling
  interval becomes the dominant term, so tune `poll_interval_ms` first.

`entry_mode` is per firm and per account, so one control host can run pending mode for
one firm and market mode for another.

### 6.5 Mirrored brackets — exit parity in every mode

```
prop:   LONG  entry 2650.00   SL 2646.85   TP 2657.56
hedge:  SHORT entry 2650.00   SL 2657.56   TP 2646.85
```

Both positions close at the same price at the same moment — **with no live link
required**.

This is what makes "any terminal anywhere" (§3.2) and an external Python process
(§4.7) safe rather than merely possible: if the prop role dies mid-trade, the hedge is
not an orphaned naked position awaiting a dead-man timer; it self-terminates exactly
where the prop trade closes. It applies equally to market entries, recovering exit
parity even where entry parity was lost.

Residual gap: a prop trade **closed early by hand** moves price to neither level, so the
hedge runs on its brackets until the prop role reports the close. Supervisory failure,
not catastrophic. §11.

### 6.6 Pre-armed confirm

Dashboard stages the hedge; you click to send. Phase 1 trust-building, and the degraded
path when the prop role is down.

### Not chosen: double entry

Typing the trade into two systems invites the one mistake that costs most — a hedge on
the wrong side or size. The prop role exists so the prop account stays the single place
a trade is entered.

---

## 7. Command Center integration

The Command Center (`tradesync/live/web/dashboard.html`, served at `/`, fed by
`/dashboard/data`) is an eight-tab glassmorphism SPA. The factory becomes a **ninth
tab**, built from the existing `.glass-panel`, `.data-table`, `.portfolio-grid` and
`.num.good/.bad` primitives so it looks native rather than bolted on.

```
🏦 Fleet | 🪜 Pipeline & Ladder | 📜 Trades History | 🛡 Safety
📅 News  | 🔔 Channel | 💵 Money | 🖥 Terminals & Trades | 🏭 Factory   ← new
```

### `#panel-factory`

**1. Lineage header** — `.portfolio-grid` tiles for the account on the line:

| tile | source |
|---|---|
| Phase + days in it | `prop_account.phase`, `phase_transition` |
| Balance / equity, distance to target, distance to max-loss | `fleet.headroom()` |
| Sunk cost | `hedge_ledger.sunk_cost` |
| `K` — hedge $ per 1% | `hedge_ledger.k_per_percent` |
| Recovered if it fails right now | `K × remaining MLL distance` |
| Net if it fails right now | the number the whole design is about — should read ≈ $0 |

**2. Hedge positions table** — one row per live pair: prop ticket, hedge ticket, side,
lots, prop entry, hedge entry, **basis (pts)**, live P&L both sides, net. Basis is
colour-coded, because it is the one number that says whether the hedge is working.

**3. Ledger strip** — sunk vs recovered vs friction accrued, `hedge_ratio`, the
estimator's live **λ_exec / λ_basis split** and T̂, and the **current mandate version**.

**4. Factory history** — one row per retired lineage: outcome, fee, hedge P&L, payout,
net, hedge trades, exec cost. Same shape as the simulator's Accounts sheet, so backtest
and live read identically.

**5. Health strip** — §8. Shows role liveness, credential mode, entry mode, bus, and
the observed poll and basis latency distributions — all of which change how the numbers
above should be read.

### Endpoints

- `GET /factory/state` — everything above, behind `DASHBOARD`. Status computed
  **server-side** via `fleet.node_status`: one definition of "online", never
  re-implemented in JavaScript.
- `POST /factory/events` — roles → server, the §4.6 contract, idempotent.
- `GET /factory/mandate/{lineage_id}` — the hedge role's cached mandate (§4.5).
- `POST /factory/lineage` — purchase a challenge, record the fee.
- `POST /factory/graduate` — take the payout, retire the ledger, offer to the ladder.

### Modals

Reuse `form-account`, `form-cash`, `form-payout`. Add `form-factory-policy` for §9.

---

## 8. Health, staleness and "is anything dead"

**No new mechanism.** The Command Center already answers this:

| Concern | Existing machinery |
|---|---|
| Is a role alive? | `fleet.node_status(last_ping)` vs `STALE_AFTER_SECONDS` — one definition, server-side |
| Nobody has pinged in too long | `safety.check_stale_nodes(conn, limit_seconds)` raises an alert |
| Alerting, dedupe, severity | `safety.raise_alert` / `clear_alert` / `open_alerts`, on 🛡 Safety and `/alerts` |
| Broker holds a position we do not know about | `safety._orphans()` — already written, already reconciled per telemetry post |
| Stop trading this account | `safety.lock_account` + the audit trail |

What the factory adds:

- Both roles register as nodes and ping like any other, so a dead host shows as
  **stale** in the same table as everything else — whichever machine, whichever role.
- The health strip shows *prop role* / *hedge role* / *last observation age*, mirroring
  the existing terminals panel, which already distinguishes "the terminal is alive"
  from "its trades are reaching us". That distinction matters more here than anywhere:
  a role heartbeating through a 401 looks perfectly healthy while hedging nothing.
- **MT5 session health is separate from process health** — a role can be running with a
  dead terminal link. Both are reported.
- A hedge position with no matching prop position is an **orphan** and raises a
  `critical` alert, not a warning (§11).

---

## 9. Everything configurable

No behavioural constant is a Python literal. `factory_policy` mirrors `fleet_policy` —
versioned, edited from a dashboard modal, audited on change. Agent-side settings come
from the same policy, delivered in the mandate, so there is one place to change them.

| knob | scope | default | what it moves |
|---|---|---|---|
| `bus` | deployment | `http` | `http` \| `direct` (§4.4) |
| `poll_interval_ms` | node | **250** | Detection latency — the dominant term for market entries |
| `mirror_brackets` | global | **on** | Exit parity (§6.5). Leave on. |
| `hedge_ratio` | account | **0.50** | Linear on both cover and cost. The main dial — see note below. |
| `require_confirm` | global | **on** until Phase 2 | Gate every entry behind a dashboard click |
| `cost_aware_sizing` | global | on | `K = sunk / (MLL% − Λ)` vs `sunk / MLL%` |
| `include_basis_in_lambda` | global | on | Measured basis feeds the estimator (§6.3) |
| `friction_alpha` | global | 0.20 | EMA weight in the λ / T̂ estimator |
| `max_friction_share` | global | 0.50 | Cap on the K gross-up. Do not raise — the fence around the runaway-K failure mode. |
| `mandate_refresh_seconds` | global | **60** | How often a role re-pulls its mandate |
| `mandate_ttl_seconds` | global | **900** | How long it may act on a cached one. Refresh often, expire slowly: a role that refuses to hedge leaves a prop trade naked, so a brief control-host blip must not stop it. |
| `spread_points`, `slippage_per_side`, `commission_per_side`, `point_value` | firm/broker | §12 | Cost model |
| `stale_after_seconds` | global | inherit fleet | Role liveness |
| `deadman_seconds` | global | **1800** | Hedge open with no prop heartbeat for 30 min → close it. A backstop behind the mirrored brackets (§6.5), consistent with §4.9: never sit on an unsupervised leg. |
| `basis_alert_points` | account | **500** | The per-fill ALARM, in the hedge broker's points. $0.50, about a sixth of a median stop. Set off the tail of the measured distribution (88 pairs: median 160, p90 325, max 693) — at 300 it fired on one fill in seven, which is noise. Was **30**, which is $0.03: see §3.3. |
| `basis_ready_points` | account | **300** | The PHASE 0 GATE, on the **median** rather than on each fill — a different question, and the two shared one column until schema v33. $0.30 ≈ 10% of a median stop, which is this plan's own bound in the right unit. |
| `on_basis_blowout` | global | **`alert`** | `alert` \| `close_both`. Default keeps the pair, because closing the hedge alone *creates* a one-legged position (§4.9) — the thing this system exists to avoid. |
| `max_hedge_lots` | account | **6.0** | Measured peak was 5.00. Hard ceiling; refuse rather than place. **Applies to the whole book, not per trade** — it was per trade until 30 Oct 2026, so three concurrent positions made a 6.00 "safety limit" permit 18 lots (audit F8). |
| `hedge_capacity_excursion` / `hedge_capacity_equity_share` / `hedge_capacity_action` | account | **15.0 / 0.80 / `warn`** | A SECOND ceiling, derived from the hedge float's own equity rather than typed: the lots at which a $15 adverse move consumes 80% of equity. `max_hedge_lots` bounds nothing about the account the hedges are actually held on — audit F1. `warn` by default because refusing turns a thin float into no insurance at all; that is the operator's call. |
| `symbol_map` | broker pair | `XAUUSD → XAUUSDm` | Instrument mapping |

> **On `hedge_ratio = 0.50`.** Full cover (1.0) is what makes "failing costs $0" true,
> and it is also measurably EV-negative at the observed 30.4% pass rate (§12). 0.50 is
> the balance point in the measured sweep — roughly half the cost, P(ruin) 14% instead
> of 22%, and a failure settling near −$400 instead of $0. It is one config value;
> change it when Phase 0 gives you better numbers than the backtest did.

Challenge parameters — target %, MLL %, trades-to-fail, profit split, fee — stay on
`firm` and `prop_account`, where they already are.

---

## 10. Data model

Reusing what `tradesync/live` already has:

| Factory concept | Existing table |
|---|---|
| challenge lineage | `prop_account` — phase, starting_balance, peak/trough, daily_start_balance |
| P1 → P2 → Funded | `phase_transition` |
| fee out, payout in | `cash_flow` |
| pooled bankroll | `fleet.bankroll()` |
| every trade, broker-reconciled | `execution` / `execution_close` |
| alerts, locks, audit | `alert`, `audit_log`, `reconciliation` |

New:

```
hedge_ledger        one row per prop_account (lineage)
  account_id, stage, sunk_cost, k_per_percent, friction_allowance,
  friction_accrued, lambda_exec, lambda_basis, stage_hedge_pnl,
  hedge_ratio, mandate_version, updated_at

hedge_position      one row per prop trade
  prop_ticket, hedge_ticket, side, lots, k_at_open, entry_mode,
  prop_entry, hedge_entry, basis_points,      -- the number that proves it works
  prop_sl, prop_tp, hedge_sl, hedge_tp,       -- mirrored brackets, §6.5
  prop_exit, hedge_exit, exec_cost, realised_pnl, state,
  detect_latency_ms, fill_latency_ms          -- feeds §6.4 back with real data

factory_policy      versioned config — §9
```

`node.role` CHECK currently allows `('master','slave')` — add `'prop'` and `'hedge'`
through the versioned migration list in `schema.py`.

---

## 11. Failure modes

A hedge without its counterpart is a **naked directional position**, not a reduced one.
§6.5's mirrored brackets remove most of this surface; what remains:

| Failure | Policy |
|---|---|
| Prop host or role dies, hedges open | Mirrored brackets self-terminate each hedge at the prop trade's own exit levels. Alert as stale; `deadman_seconds` flattens only if the prop side cannot be confirmed at all. |
| **Terminal restarts under a running role** | `supervisor.py` reconnects, re-asserts symbol/contract checks, and **re-syncs open positions before resuming**. Never resume on stale state. |
| Prop trade closed **early by hand** | The one real orphan case. Reported on reconnect; until then the hedge runs on its brackets. Dashboard shows an unmatched-pair count. |
| Prop closes, hedge does not | `safety.py` treats an orphaned hedge as **lock-triggering**, not a warning. |
| Partial close on the prop side | Proportionally reduce the hedge. |
| Pending cancelled on the prop side | Cancel the mirrored pending. A resting hedge for a trade that never happens is a naked position waiting to trigger. |
| Mandate expired | **Refuse to open new hedges**, keep managing existing ones, alert. Never guess `K`. |
| Account breached mid-trade | Firm force-closes. Hedge flattens on the next observation. |
| Symbol or contract-size mismatch | `symbol_map` plus assertions at startup **and on every reconnect**. Refuse to start. |
| Prop trade has no SL | Hedge cannot be sized. Refuse and alert. **Every prop trade must carry a stop.** |
| Market-mode basis blows out (news, gap) | `basis_alert_points` alerts; **[DECIDE]** whether it also suspends hedging until acknowledged. |
| Algo Trading disabled on the hedge terminal | Detected at startup and on reconnect. Refuse to run rather than silently not hedge. |
| Weekend / swap | `swapPerTrade` is 0 in the model today. Short-gold swaps are real; measure in Phase 0. |
| Margin rejection | Pre-trade free-margin check. Never discover this on the order send. |
| Control host unreachable | Roles buffer locally and replay; events idempotent on `(prop_ticket, kind)`. With `direct` bus, hedging continues while the ledger catches up. |

---

## 12. What the numbers currently say

**Commission is $3.50 per lot per side = $7.00 round turn.** The last simulator run was
configured with $3.50 round turn and therefore understated cost.

> **Config action:** `InpHedgeCommissionRT` → `7.00`. Cost per lot becomes **$26.00**
> (spread $9 + slippage $10 + commission $7). *(The Exness gold page returns 403 to
> automated fetches, so the per-side figure is yours, not verified by me — and spread
> and slippage remain unmeasured assumptions either way.)*

From the 2025 full-year run (47 lineages, 30.4% pass rate), restated at $26/lot:

| | as run ($22.50) | corrected ($26.00) |
|---|---|---|
| Hedge execution cost | $13,034 | **$15,061** |
| Net with hedge | +$7,680 | **+$5,653** |
| Net without hedge | +$27,800 | +$27,800 |
| Cost of the insurance | $20,120 | **$22,147** |
| Break-even pass rate | 17.0% | ~16% |
| Measured pass rate | 30.4% | 30.4% |
| Unhedged bankroll low | +$2,400 | +$2,400 |
| Unhedged P(ruin) on $3,000 | 22.4% | 22.4% |

At full ratio the hedge is **EV-negative** and protected against nothing that actually
happened last year. Its case rests entirely on the ruin column — real, and
front-loaded, since an early run of failures ends the venture before any payout
arrives.

Slippage at 5 pt/side ($10/lot) is the **largest single cost component** and is still a
placeholder. In market mode λ_basis (§6.3) adds to it. Phase 0 measures both.

**This is why the plan front-loads shadow mode**, and why `hedge_ratio` is the first
account-scoped knob in §9 rather than a constant.

---

## 13. Handoff to the the reference architecture ladder

On first payout the factory:
1. records the payout in `cash_flow`,
2. sets the lineage `status = graduated`, `close_reason = 'payout_taken'`,
3. **stops hedging it** — `K` goes to zero, the ledger is retired, the mandate is
   revoked,
4. marks the account **available to the ladder**,
5. purchases the next challenge and starts a fresh lineage.

The same `prop_account` row changes hands — nothing is recreated. **Seating is manual:**
the account appears in the Factory tab as *awaiting seating* and on 🏦 Fleet as
available; you seat it from the existing fleet controls. The factory never touches it
again.

### Margin, for the record

Only one account is ever live, so hedge exposure peaks at a single account's need:
measured **max 5.00 lots** of gold, ~$1.33M notional. Exness leverage is high enough
that this is not a constraint — but `max_hedge_lots` exists so a sizing bug cannot
place a position you did not intend, and the pre-trade free-margin check stays.

---

## 14. Keeping three implementations honest

There are now three places the hedge math appears, and that is two more than is safe
unless something forces agreement:

| where | owns |
|---|---|
| MQL5 simulator | the invariants. **The oracle.** |
| `hedger.py` (control host) | the live ledger: sunk cost, `K`, friction estimator |
| `sizing.py` (agent) | one formula: lots from `K` and stop distance |

- `checks/hedgeparity.py` — run one trade sequence through the simulator and through
  `hedger.py`; assert identical `K`, sunk cost and P&L at **every step**. Same
  convention as `checks/parity.py` and `checks/doctrine.py`: **when the two disagree,
  the simulator is right and the live code is wrong.**
- `tests/test_sizing.py` — assert the agent's lots match the simulator's `hedgeLots`
  for a table of `(K, risk%, stop distance)` taken from real runs.

Two invariants to assert live, not only in backtest:
1. A blown lineage settles at **$0.00** net.
2. A full journey settles at the workbook's own figure.

---

## 15. Phasing

### Phase 0 — shadow. 3–4 weeks. Do not skip.

Both roles run live against the real accounts. Every hedge is computed, logged and
marked to market. **No orders are sent** — the hedge role runs with execution disabled,
which in an all-Python design is a config flag rather than a separate build.

Measuring:
- real basis per entry mode — *the number that decides the whole thing*
- the §6.4 latency budget as actually observed on your hosting, from
  `detect_latency_ms` / `fill_latency_ms`
- true slippage per side, and real spread at your trading hours
- MT5 session stability: reconnects per day, longest outage
- live ledger vs simulator, via `checks/hedgeparity.py`

Run **both entry modes** in shadow if both are plausible — it costs nothing and settles
§6 with data instead of argument.

Exit criterion **[DECIDE]** — suggest median basis under 15 pts in the chosen mode, and
no unexplained parity breaks for two consecutive weeks.

### Phase 1 — manual confirm
Factory tab arms the hedge, you click to send. Catches sizing bugs at human speed.

### Phase 2 — automatic
Chosen `entry_mode`, `hedge_ratio` below 1.0. Raise only against measured results.

### Phase 3 — ladder handoff
Graduated accounts appear as available; you seat them.

---

## 16. Answered

| # | Question | Answer |
|---|---|---|
| 1 | Investor credentials | **Yes** — available for FundedNext |
| 2 | Entry types | **Pending or market** — both first-class and configurable (§6) |
| 3 | Exness leverage | **Yes** — high, not a constraint (§13) |
| 4 | Commission basis | **Per lot per side** → $7.00 RT. Config correction in §12 |
| 5 | Hedge ratio | **Configurable**, with everything else (§9) |
| 6 | Ladder handoff | **Manual seating** (§13) |
| 7 | Dead-man / liveness | Reuse existing node-status + alert machinery (§8) |
| 8 | Hosting | **Any terminal, any host** — a node attribute (§4.1) |
| 9 | Firms that allow automation | `prop_credentials = trade`; one module, not two (§4.3) |
| 10 | Language | **All Python, one package, two roles** (§4, §5). No execution EA. |

## 17. Decisions closed in v5

| was open | decided |
|---|---|
| `hedge_ratio` | **0.50** — the measured balance point (§9) |
| `mandate_ttl_seconds` | **900**, refreshed every **60** (§9) |
| Basis blowout | **`alert`** by default; closing the hedge alone would create the one-legged position §4.9 forbids |
| `deadman_seconds` | **1800** — close the hedge; a backstop behind mirrored brackets |
| Phase 0 exit | **A readiness badge on the Factory tab**, not a judgement call: ≥20 observed pairs, median basis under `basis_ready_points`, and ≥1 settled lineage. The dashboard says ready or not ready and why. |
| Entry mode | **Observed per order, not configured** (§6.0) |
| Python / service | **3.11+**; NSSM on Windows, systemd on Linux |
| Prop-side credentials | **Always read-only, no setting** (§4.3) |

### Phase 0 exit, in plain terms

Shadow mode logs what the hedge *would* have done. It is finished when the Factory tab's
readiness badge turns green, which needs three things to be true at once:

1. **At least 20 hedge pairs observed** — fewer is not a sample.
2. **Median basis below `basis_ready_points` (300 pts = $0.30)** — the hedge is
   landing close enough to the prop fill that the model's numbers are achievable.
   Its own column since schema v33: this read `basis_alert_points` until then, which
   is the per-fill alarm and was 400 on the live host, so the gate was satisfied by
   anything at all. The threshold is 300 and not 30 for the reason in §3.3.
3. **No unexplained parity breaks for 14 consecutive days** — the live ledger agrees
   with the simulator step for step (§14).

Nothing to judge. The badge is red with a reason until all three hold.

## 18. Still open

1. **Spread and slippage** are still assumptions, not measurements (§12). Phase 0 fixes
   this, and it is the largest remaining uncertainty in the economics.
