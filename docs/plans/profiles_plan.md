# Profiles — a second trader on the system

> **Status: planned, not built.** Nothing in this document has shipped. It exists
> so the reasoning survives until someone implements it, and so the plans that
> were *rejected* are on record with their reasons.
>
> It holds **three** designs, and only one of them should ever be built:
>
> | | when | state |
> |---|---|---|
> | `profile_id` on every table | never — the firm's device/IP rule forbids it | **rejected**, with the reasoning kept |
> | one box per trader + **master fan-out** | N = 2 | the plan |
> | one box per trader + **signal relay** | N >= 3 | the upgrade path |
>
> The two live designs share their first phase — a second deployment — and differ
> only in how one master's trades reach several fleets. The fan-out's per-box FIFO
> queue is the same code the relay needs in the master, so building the fan-out
> first wastes nothing.
>
> **Read [profile_layer_plan.md](profile_layer_plan.md) first.** It sits above this
> document: what a profile *is*, which of the five layers may cross one, and a
> measurement of whether a fleet holding two people's accounts is worth building.
> It does not change anything below — it is the gate in front of it.

## The question

A second person wants to run the architecture. Each trader needs their own prop
accounts, their own settings, their own halt switch and their own record — and
possibly their own master, or possibly both follow one.

## The constraint that decides everything

**Prop firm rules forbid two traders operating from the same device or IP
address.** That is not a preference to be designed around; it is the shape of the
answer.

It means the two fleets cannot share a machine. Which means they cannot share a
process, a database, or a port. Which retires the entire multi-tenant design.

## The plan this replaces, and why it is gone

The first plan was **`profile_id` on every table**: one database, one service, a
profile switcher in the dashboard, and a tenant column on ~20 tables. It was
costed and it was real work:

| | |
|---|---|
| schema v12 migrating ~20 tables, several needing a full rebuild | |
| ~230 SQL statements scoped across `router` / `control` / `safety` / `api` | |
| `signal.seq` split into a per-profile `fleet_step`, because **one master trade must become two steps** — a duty cycle is counted in *that fleet's own* trades | |
| `checks/profiles.py`, a two-profile mirror fixture, because a missed `WHERE profile_id` **routes a trade to the wrong person's account** and no human review holds across 230 statements | |

Every line of that existed to let two fleets share one box. Under the rule they
may not share one box, so **all of it is deleted from the plan**. The separation
the firm demands is the separation two deployments already have.

> **Recorded because it is the more interesting lesson**: the constraint did not
> make the problem harder, it made the expensive solution unnecessary. The
> dangerous part of the multi-tenant design — a silent scoping bug that misroutes
> a live order — cannot occur in a design where the second fleet has no rows in
> the first fleet's database to be misrouted to.

## The architecture

**One deployment per trader. Two boxes that do not know each other exists.**

```
   trader A's terminal                    trader B's terminal
   (master EA, own machine)               (master EA, own machine)
            |                                      |
            v                                      v
   ┌──────────────────┐                   ┌──────────────────┐
   │   VPS A          │                   │   VPS B          │
   │   own IP         │                   │   own IP         │
   │   tradesync.db   │                   │   tradesync.db   │
   │   own 2 keys     │                   │   own 2 keys     │
   │   5 terminals    │                   │   5 terminals    │
   └──────────────────┘                   └──────────────────┘
```

Almost nothing in the repository has to change, because the deployment path was
already parameterised:

- `push.ps1 -VpsHost <ip> -Domain <host>` — no hardcoded host
- `deploy.sh` mints its own dashboard and master key on a virgin box
- `TRADESYNC_DB` already selects the database file
- the master EA carries one `API_URL` input

The only hardcoded address in the codebase is `pull_db.ps1`'s default `-VpsHost`,
which is a default and takes a flag.

**It also fixes the CPU ceiling.** Five terminals plus Wine measured ~35% of a
2-vCPU box; ten on one box would have been ~70%, which is where the machine was
when its load was first flagged as a problem. One fleet per box puts each back at
~35%. The rule and the resource limit happen to have the same answer.

Cost: a second VPS, roughly $8–15/month.

## Phases

| # | what | outcome |
|---|---|---|
| **1** | second VPS deployed, terminals installed, accounts seated, policy imported | the second fleet trades, independently |
| **2** | master fan-out in `Trade_M.mq5` — **only if both fleets follow one master** | one signal, two fleets |
| **3** | browser-side profile switcher + CORS | one dashboard over both boxes |

**Phase 1 is the whole feature if the second trader places their own trades.**
Phases 2 and 3 are convenience, and 3 is optional forever.

### Phase 3 note — the switcher belongs in the BROWSER

The page already keeps the dashboard key in `localStorage`. Extend that from one
key to a list of `{name, url, key}` and let the selected profile decide which
base URL every `fetch` uses. **No server-side coupling at all** — which is the
point, because a server-to-server link between the two boxes is the one thing the
architecture is trying not to have.

The cost is CORS: the page served from box A fetching box B needs
`CORSMiddleware` on each box and a Caddy header, and `X-API-Key` makes every
request a preflighted one. That is the only place the two boxes learn of each
other, and it is a browser-security formality rather than a trading path. The
cheaper fallback is two browser tabs, which at two profiles is close to fine.

## Phase 2 — the fan-out, and the performance question

### The second POST is not the overhead

Measured against what the system already does:

| | |
|---|---|
| payload | ~200 bytes of JSON per trade |
| trades | a handful a day |
| added latency, happy path | **one round trip, ~30–80 ms** (wininet keeps the connection alive) |
| what the slaves already add | they poll at 500 ms, so **~250 ms mean pickup delay** |

The second post adds tens of milliseconds to a path that already carries a
quarter-second of polling jitter. It is invisible, and the master runs on the
trader's own machine, so it costs the VPS nothing whatsoever.

### The failure path is the overhead, and it already exists

`SendHTTPPost` retries three times with a 5-second timeout and a 1-second sleep
between attempts. A box that is **down** therefore blocks the calling thread for

```
3 × 5000 ms  +  2 × 1000 ms  =  17 seconds
```

That is true of the single-box system today. What fanning out changes is *who it
hurts*: post serially to A then B, and **a dead box B stalls a live box A for 17
seconds**. During that block `OnTradeTransaction` cannot run, so a position the
trader closes in that window is reported late to the fleet that is working
perfectly.

**The coupling is not bandwidth or CPU. It is `Sleep()` on the hot path.** Two
independent boxes joined by one blocking retry loop are not two independent
boxes.

### So the fan-out is a queue, not a second call

1. **Post once per box, inline, no retries and a short timeout** — the pattern
   `SendTelemetryHTTPPost` already uses.
2. **On failure, append the payload to that box's pending queue** and return
   immediately. `OnTimer` already fires every 500 ms; drain there.
3. **The queue is FIFO per box, with head-of-line blocking.** Non-negotiable: if
   `/trades/open` is queued and `/trades/close` for the same ticket is then sent
   inline, the second box receives a close for a trade it never opened. Later
   posts for a box wait behind its own backlog, and only its own.

Neither box can then delay the other, and no signal is dropped — a box that is
down for a minute receives the backlog in order when it returns, subject to the
same `signal.expires_at` TTL that already governs stale entries.

**This is a better design for the single-box case too**, where today a network
blip costs 17 seconds of blocked EA. Worth doing on its own merits.

### Rejected: box A forwards to box B

Considered and refused. It would put box A's IP on box B's signal path, which is
precisely the separation the firm rule requires. The master posts to two
addresses; the boxes never speak.

---

# The signal relay — publish once, N subscribers

> **The upgrade path, and the crossover is N = 3.** At two fleets the fan-out
> above is less machinery and has no shared failure point. At three the maths
> flips decisively, because the master stops changing *forever*. Designed now so
> that the fan-out is built knowing where it leads — and the fan-out's per-box
> FIFO queue is the same code the relay needs in the master anyway, so nothing is
> wasted either way.

## The idea: a durable HTTP tee, not a queue

The relay stores the master's raw calls — `(path, body, timestamp)` — and hands
them back in order. **It never parses them.**

That is the whole design, and it buys the headline: **the master EA changes by
zero lines.** `API_URL` points at the relay and it keeps posting `/trades/open`
exactly as it does now. All eight master endpoints keep their paths, and a ninth
added later needs no relay change at all.

```
  MASTER MT5 ──POST──▶  RELAY  (dumb append-only log)
                          │  │
                     GET  │  │  GET          <- an INGEST POLLER pulls
                          v  v
              +---------------+  +---------------+
              |    VPS #1     |  |    VPS #2     |
              |  tradesync API|  |  tradesync API|  <- full stack, unchanged:
              |   ^ 127.0.0.1 |  |   ^ 127.0.0.1 |     router, seats, dashboard
              |  5 slave EAs  |  |  5 slave EAs  |  <- still poll LOCALLY
              +---------------+  +---------------+
```

**THE SLAVES NEVER TOUCH THE RELAY.** They keep hitting
`127.0.0.1:8080/slaves/poll` and never learn it exists. If they polled the relay
directly it would have to decide who copies — and that is `router.evaluate`
reimplemented, the duplicated-model mistake this repository has removed twice.
Each box keeps its entire existing stack; the only new thing on it is a poller
that turns relay events into local API calls.

## Storage: SQLite, not PostgreSQL and not Redis

The fleet takes a handful of trades a day — call it 50 events on a busy one.
Against that volume:

- **Postgres** is a second daemon, a second backup regime and a second thing to
  tune, for a table holding a few thousand rows a year.
- **Redis** is the wrong shape. Durability is the *one* property a relay cannot
  compromise, and it is an in-memory store with durability bolted on. Not a silly
  instinct — Redis Streams have exactly the right consumer-group semantics — just
  over-provisioned here.
- **SQLite + WAL** is what the whole stack already runs, so `deploy.sh`'s
  patterns, the backup timer and `pull_db.ps1` work on it unchanged.

Revisit at many subscribers or multi-region. Not at N = 2 or 3.

## Five rules, and the third is the one that bites

**1. Cursor per subscriber, never a drain-queue.** If polling consumed events,
whichever box polled first would eat the trade.

**2. Subscribers hold the cursor, not the relay.** The relay then does not know or
care who subscribes — no registration, no per-box state, nothing to lose.
Retention is time-based (7 days), which dwarfs any realistic outage.

**3. `relay_id` is NOT `seq`.** The relay's id is a shared ordering; each box
assigns its **own** `seq` on ingest, because `seq` is *that fleet's* duty-cycle
step. Box B joining later starts at 0 while box A is at 500. This is exactly the
`fleet_step` problem that made the multi-tenant plan expensive, and separate
databases solve it for free.

**4. The relay must never route.** No seats, no phases, no accounts. See the
diagram note above.

**5. It must preserve the MASTER's timestamp.** Replay an hour-old event stamped
`now` and the box opens an hour-stale trade. Stamped with the original time,
`expires_at` has already passed so entry is refused — while closes and modifies
for positions the box *already holds* still apply, because `delivered_at`
survives expiry. **Catch-up is safe only because that TTL fix is already in.**

## The four components

### 1. The relay service — new, ~250 lines

```sql
CREATE TABLE event (
    relay_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    path        TEXT NOT NULL,       -- "/trades/open"
    body        TEXT NOT NULL,       -- raw JSON, never parsed here
    master_id   TEXT,
    received_at TEXT NOT NULL        -- the MASTER's clock, not the relay's
)
```

- `POST /trades/*`, `/orders/*`, `/master/sync` — one handler, appends, returns 200
- `GET /events?since=<relay_id>&limit=200` — the tail
- prune past 7 days, reusing the `last_prune_at` meta pattern in `executions.py`

Two keys, mirroring the existing doctrine of one credential per reachable thing:
`TRADESYNC_MASTER_KEY` publishes, `TRADESYNC_SUBSCRIBER_KEY` consumes.

### 2. The ingest poller — one per box

A daemon **thread**, not an asyncio task: the endpoints are `def`, not
`async def`, so an async task would block the event loop. Started at app startup,
sleeping ~1s between polls.

For each event in strict `relay_id` order, call the function `api.py` already
exposes — in-process, no second HTTP hop:

```python
open_trade(TradeOpen(**body), node=master_id)
```

Stop on the first failure and retry next tick. A close must never overtake its
own open.

### 3. Exactly-once, and this is the part worth getting right

The obvious design is "advance the cursor in the same transaction as the ingest".
**It does not work here** — `open_trade` calls `conn.commit()` internally, so
there is no outer transaction to hold.

So do not make correctness depend on the cursor. Make the OPERATIONS idempotent
and let the cursor be an optimisation for where to resume:

| event | how replay is made safe |
|---|---|
| `/trades/open`, `/orders/place` | `signal.relay_id`, **UNIQUE** — a replayed insert conflicts and is skipped |
| `/trades/close`, `/modify`, `/orders/*` | already keyed by `master_ticket`; re-applying is a no-op |
| `/master/sync` | already an upsert |

One nullable column plus a unique index (box schema **v12**). A crash anywhere
then replays harmlessly, and a lost cursor costs a re-scan rather than a
duplicate trade.

### 4. The master EA — nearly nothing

`API_URL` -> the relay's domain. **But keep the local FIFO queue** from the
fan-out section: the relay is a single point of failure, and if it is down nobody
trades. The relay does not remove that queue, it means it is written once instead
of once per box.

## Deploy and checks

Third host, not box A or B. It holds no accounts and runs no terminal, so it is
infrastructure rather than a trading connection and does not bear on the IP rule.
Reuse `deploy.sh`'s shape: venv, systemd, Caddy, ufw, backup timer. `push.ps1`
needs a `-Relay` mode or a sibling script.

`checks/relaycheck.py` must assert the four things that would otherwise fail
silently:

1. two subscribers at different cursors both receive every event
2. a replayed batch creates **no** duplicate signal
3. ordering holds — a close never lands before its open
4. an event older than the TTL is ingested but **not entered**

## Phases

| # | what | outcome |
|---|---|---|
| **R1** | relay service + deploy + `checks/relaycheck.py` | publishes and serves; nothing consumes it yet |
| **R2** | box-side v12 (`signal.relay_id`) + ingest poller | box A runs off the relay instead of direct posts |
| **R3** | master `API_URL` -> relay, plus the local queue | one publish, one subscriber, in production |
| **R4** | box B | **N subscribers, and the EA never changes again** |

R1–R3 migrate the EXISTING single fleet onto the relay, with box B added at R4 as
a pure config step. That ordering is deliberate: prove the relay against a fleet
that is already understood, rather than debugging it and a new trader's fleet at
the same time.

---

## The rule that NONE of this addresses

**The device/IP clause and the copy-trading clause are two different rules.**
Separate boxes satisfy the first one completely and permanently. Neither the
fan-out nor the relay speaks to the second in either direction — they are signal
distribution, and the question is whether one strategy may run across several
traders' accounts at all.

`firm.copy_trading_allowed` is **unset** in the live database. It should be filled
in from the firm's actual terms before Phase 2 or R3 is built, because it is what
decides whether either should exist. **If the second trader places their own
trades, the question does not arise and the architecture is identical anyway** —
Phase 1 alone, twice, and no distribution layer of any kind.
