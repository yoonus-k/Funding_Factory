# Profiles — a second trader on the system

> **Status: planned, not built.** Nothing in this document has shipped. It exists
> so the reasoning survives until someone implements it, and so the plan that was
> *rejected* is on record with the reason.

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
- `WWA_TRADESYNC_DB` already selects the database file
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

## The rule that this does NOT address

**The device/IP clause and the copy-trading clause are two different rules.**
Separate boxes satisfy the first one completely and permanently.

If both fleets follow **one** master, that is the copy-trading clause: whether one
strategy may run across multiple accounts or traders at all, which is unaffected
by where the orders originate. Separate infrastructure does not speak to it in
either direction.

`firm.copy_trading_allowed` is **unset** in the live database. It should be filled
in from the firm's actual terms before Phase 2 is built, because it is the thing
that decides whether Phase 2 should exist. **If the second trader places their own
trades, the question does not arise and the architecture is identical anyway** —
Phase 1 alone, twice.
