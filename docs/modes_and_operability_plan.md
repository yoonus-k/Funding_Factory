# Local mode, and making the thing operable

> **STATUS 2026-10-18: Part 1 shipped, Part 2 half shipped.** Local mode is
> live — `bus: direct` is what the agents run, and the fill path is ~80ms
> instead of ~700ms. Of Part 2, the readiness panel (§2.2) and refusals
> reaching the dashboard (§2.3) are built; **§2.4 (the setup window) and §2.5
> (the dashboard) are not.**

**Status:** plan, not implemented. Written 2026-10-09.

Two separate pieces of work that meet in one place — the setup window. Part 1 is
latency. Part 2 is everything this week taught us about how the system fails in
the hands of the person running it.

---

# Part 1 — Online and local modes

## 1.1 What the latency actually is

Measured, not estimated. Round trip from the trading PC to the control host,
five samples:

```
total 0.358s   0.473s   0.318s   0.349s   0.442s
  of which TLS handshake  0.248   0.229   0.211   0.245   0.247
  of which TCP connect    0.137   0.099   0.104   0.138   0.141
```

**Every request pays a full TLS handshake**, because `urllib.request.urlopen`
opens a new connection each time and nothing pools them. ~230 ms of the ~350 ms
is handshake that a reused connection would not pay.

The path a market fill takes today (`bus: http`):

| step | cost |
|---|---|
| prop role notices the fill (250 ms poll) | 0–250 ms, avg 125 |
| `POST /factory/events` to the VPS | ~350 ms |
| hedge role's next `GET /factory/events` | 0–250 ms, avg 125 |
| …and that GET's own round trip | ~350 ms |
| order to the hedge broker | ~30 ms |
| **total** | **~700–980 ms** |

Against the broker timestamps from the live run — prop deal to hedge order sent:

```
20:38:53.920 -> 20:38:54.522    602 ms
20:56:52.871 -> 20:56:53.602    731 ms
21:05:36.891 -> 21:05:37.351    460 ms
21:15:07.887 -> 21:15:08.842    955 ms
```

The budget predicts what actually happens. **The control host is in the way of
every fill, and it is the largest single term.**

## 1.2 What already exists

`prop_hedge/bus/` has three transports and the config already selects between
them (`bus: http | direct | local`):

* **`http`** — both roles talk only to the VPS. What runs today.
* **`direct`** — the prop role POSTs straight to the hedge role over loopback or
  LAN; `http` stays wired alongside as the ledger mirror. 143 lines, complete
  enough to read as finished.
* **`local`** — one process, used by the tests.

So local mode is largely designed and written. **It has never been run**, and
reading it against what we have since learned, it would not work:

| # | defect | effect |
|---|---|---|
| 1 | `DirectBus` has **no `fetch_mandate`** and no `heartbeat` | `getattr(bus, "fetch_mandate", None)` returns None, so the hedge role never gets a mandate and **refuses every trade**. Showstopper. |
| 2 | `poll()` dedupes inbound events with `store.enqueue` | the inbound/outbound conflation already fixed in `http.py` — received events join the send queue |
| 3 | `publish()` enqueues snapshots | snapshots are `ephemeral` now; queuing them replays stale state at PairGuard |
| 4 | `publish()` enqueues, *then* calls `mirror.publish`, which sees the key already queued and returns without sending | the ledger is fed only by `drain()` every 10 s. Works, but the mirror call is dead code that reads as if it does something |

None are hard; all are the kind of thing that only shows up when the path is
actually exercised. The honest summary: **70% built, 0% proven.**

## 1.3 The three modes, defined

| mode | transport | when | critical path |
|---|---|---|---|
| **online** | `http` | the two terminals are on different machines | prop → VPS → hedge |
| **local** | `direct` + http mirror | both terminals on one machine (or one LAN) | prop → hedge, loopback |
| **detached** | whatever is configured, control host unreachable | an outage, not a setting | cached mandate, queued ledger |

"Offline" turned out to mean two different things, and they need separating:

* **local** is a *transport* choice — the VPS is still the ledger and still
  issues the mandate, it is simply not between the fill and the hedge;
* **detached** is a *condition* — the VPS cannot be reached at all.

Detached operation is already mostly built and was exercised by accident this
week: the mandate has a 900 s TTL against a 60 s refresh precisely so a blip
cannot stop the hedging, the outbox survives a restart, and `PairGuard` closes
pairs without needing anyone's permission. What it lacks is **a visible state**
— the agent currently logs a warning and otherwise looks identical to healthy.

## 1.4 Design

**Keep the mandate on the VPS.** It is the one thing that must have a single
source: K is frozen per stage there, and two hosts inventing their own sizing is
the failure the mandate pattern exists to prevent. Local mode moves *events* off
the VPS, not *authority*. The 900 s TTL already makes the VPS absent from the
critical path for sizing.

**Work, in order:**

1. **Delegate to the mirror.** `DirectBus.fetch_mandate` / `heartbeat` forward to
   the http mirror. Without this nothing else matters.
2. **Port the three fixes** from `http.py`: `note_inbound` for received events,
   `ephemeral` skipped on publish, and drop the dead `mirror.publish` call in
   favour of relying on `drain()` (documented, not implicit).
3. **Fallback on the inbound side.** `DirectBus.poll()` drains only its local
   queue, so a failed direct send is never recovered — the docstring claims the
   peer "will catch up when it polls the control host", and it does not. Make
   `poll()` also pull from the mirror on a slow clock (every few seconds), so a
   dropped loopback POST still arrives.
4. **Shorten the poll interval in local mode.** With the network gone from the
   path, the two 250 ms polls dominate:

   | | prop detect | transport | hedge pickup | order | total |
   |---|---|---|---|---|---|
   | online, 250 ms | 125 | 350 | 125 + 350 | 30 | **~980 ms** |
   | local, 250 ms | 125 | ~2 | 125 | 30 | **~280 ms** |
   | local, 50 ms | 25 | ~2 | 25 | 30 | **~80 ms** |

   `positions_get` is cheap; 50 ms is affordable on a machine whose job is to run
   two terminals. Make it a mode default rather than something to remember.
5. **Keep-alive for online mode too.** Reusing one connection removes ~230 ms of
   TLS handshake from every request, for everyone, local mode or not. This is the
   cheapest latency win available and it is independent of all the above.

### 1.4.1 Choosing the mode

The setup window already knows both terminal paths. If both are on this machine,
it can offer local mode and fill in `direct_bind` / `direct_peer` itself
(`127.0.0.1:8771`, shared secret generated once). The operator sees a choice, not
a pair of host:port fields:

```
( ) Online   — the terminals are on different machines
(•) Local    — both terminals are on THIS machine   [faster: ~80ms vs ~700ms]
```

### 1.4.2 Detached, made visible

A `control host: reachable | detached (Nm)` line on the Run tab and on the
Factory tab, driven by the existing heartbeat. Plus the rule written down: while
detached the agent **keeps managing existing pairs and refuses new ones once the
mandate expires** — which is current behaviour, just never stated anywhere the
operator can see.

## 1.5 Verification

* `detect_latency_ms` and `fill_latency_ms` are already recorded per pair and
  nothing reads them. Surface p50/p95 on the Factory tab, then **measure the
  before and after** rather than asserting an improvement.
* An end-to-end test on the direct bus mirroring the existing `http` rig —
  the suite currently proves `LocalBus` and `HttpBus` and leaves `DirectBus`
  entirely uncovered, which is exactly how it came to have four defects.
* A test that a failed direct send is still delivered via the mirror.

---

# Part 2 — Operability

## 2.1 The evidence

Every failure this week, and what it looked like to the operator:

| what broke | what the operator saw |
|---|---|
| wrong auth header | "the control host is unreachable" (it was not) |
| mandate envelope not unwrapped | same |
| `lineage_id` pinned to a settled lineage ×3 | "no usable mandate" |
| GUI reset `execute` on every Save | "REFUSED — shadow mode" after arming it |
| symbol map replaced by the server's | "unknown symbol 'XAUUSDm'" — a broker error for a config gap |
| `setx` invisible to the running GUI | "$PH_MASTER_KEY is not set" while it was set |
| `Event.key` collision | brackets silently stopped mirroring |
| guard closed a hedge 36 ms after placing it | a naked prop position, no error anywhere |

**Not one of these announced itself as what it was.** The common shape is a
component refusing correctly and the reason never reaching the person who could
fix it in ten seconds.

That is the thing to design for. Not prettier panels — *a shorter distance
between a refusal and its cause.*

## 2.2 The centrepiece: a readiness panel

One question, answered continuously, on the Factory tab and in the setup window:

> **Will the next prop trade be hedged? If not, why not?**

```
  READY TO HEDGE                                    ✓
  ├ control host      reachable            120ms
  ├ mandate           lineage 9 · K 75.00 · fresh 12s
  ├ prop terminal     472872008 · online · read-only ✓
  ├ hedge terminal    474724154 · online · algo ON
  ├ symbol map        XAUUSDm → XAUUSDr  ✓ resolves on both
  ├ mode              execute ON · no confirmation
  ├ account           $2,880 · covers 0.4 lots at this K      ⚠
  └ next trade        4.0 prop lots → 0.30 hedge lots
```

Every row is a thing that has already broken, and every row is checked from the
live system rather than from a config file. Red rows say what to do, not what
went wrong:

```
  ✗ symbol map     XAUUSDm is not mapped
                   add "XAUUSDm:XAUUSDr" in Factory settings → symbol map
```

> **SHIPPED, and the row list grew.** `GET /factory/preflight` is live on the
> Factory tab's header strip and in the setup window's Cockpit. The mockup
> above is the shape; the rows actually drawn, grouped by chip, are:
> **margin** (`margin_check`, `float`, `capacity`, `margin_level`) ·
> **leverage** (`restriction`, `leverage`) · **news** · **venue** (`venue`,
> `spread`) · **daily loss** (`daily_loss`, `max_loss_room`) ·
> **agents** (prop/hedge agent, terminals, `hedge_can_trade`, `clock`) ·
> **mandate** (`mandate`, `mandate lineage`, `max_loss`) · **symbol** ·
> **pairs** (`naked`, `unhedged`, `brackets`, `drift`) · **mode**
> (`mode`, `bus`).
>
> Several are drawn **only when the answer is bad** — `margin_check`, `float`,
> `brackets`, `clock` — because a row that reads "fine" on every poll is a
> line nobody reads twice, and the healthy answer is already carried by the
> chip's colour.

This single panel would have caught **seven of the eight failures above** before
a trade was placed. It is worth more than every other item in Part 2 combined,
and it should be built first.

## 2.3 Refusals must reach the dashboard

`HEDGE_REFUSED` already travels to the control host and is already stored. The
Factory tab does not draw it. So the one event that means *"a prop trade is
running unhedged right now"* is visible only in a console window on the trading
PC.

A **Refusals** strip above Live pairs: time, prop ticket, reason, and whether the
prop leg is still open. A refusal on a still-open prop position is the single
most urgent state this system can be in and currently it is the quietest.

## 2.4 The setup window

What it is now: four tabs, which work, and which this week showed to be
footgun-shaped. What to change, in order of harm prevented:

1. **Stop writing what it did not ask.** Already fixed for `execute` /
   `require_confirm`; the lesson generalises — the window must never silently
   author a value the operator did not see. Audit the rest of `_save`.
2. **One status line per tab** instead of a wall of text: `✓ connected ·
   read-only · XAUUSDm resolves` beats twelve lines of prose nobody rereads.
3. **Mode selector** (Part 1.4.1) with the latency difference stated.
4. **Preflight button** that runs §2.2 end to end and refuses to start the agents
   on a red row — with an override, because sometimes you know better.
5. **Stop needing a restart.** Symbol map, execute and confirm all come from the
   mandate and can be re-read live; only credentials and terminal paths truly
   need a restart. Say which is which on screen.

## 2.5 The dashboard

* **Latency** — p50/p95 of `detect_latency_ms` and `fill_latency_ms`, which
  already exist and are already recorded. Also the only way to prove Part 1.
* **Basis** in money as well as points — `316 pts` means nothing until it reads
  `$0.32 · 3.8% of this hedge`.
* **Pair state in plain language.** `confirmed`, `pending`, `closing` are
  internal words; the operator wants *waiting for your click*, *order resting*,
  *closing now*.
* **The deficit and λ̂** from `dynamic_hedge_plan.md`, when that lands. A
  self-adjusting hedge size that nobody can see adjusting is a liability.

## 2.6 What not to do

* **No new framework.** The dashboard is one HTML file with conventions that took
  three attempts to get right (`.metric-card`, `.portfolio-grid` at section
  level, `.act` as a single glyph). Rewriting it would re-learn all of that.
* **No auto-arming.** Readiness showing green must never start trading by itself.
  The two-switch rule stays: this host and the dashboard must both say execute.
* **No hiding refusals behind a summary count.** "3 refusals" is how an operator
  learns to ignore refusals.

---

## Sequencing

Both parts are independent of the dynamic-hedge work, and §2.2 should come first
regardless — it is the cheapest insurance against the next hour lost to a
component refusing correctly and silently.

1. Readiness panel (§2.2) + refusals on the dashboard (§2.3)
2. Keep-alive (§1.4 step 5) — biggest latency win per line changed, helps everyone
3. Direct bus: mandate delegation, the three ported fixes, inbound fallback
4. Mode selector and the local-mode poll interval
5. Latency percentiles, to prove step 3 and 4 worked
6. The remaining setup-window items
