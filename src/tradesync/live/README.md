# Trade Sync Engine & Command Center

> A multi-account trade synchronization system for MetaTrader 5 with a centralized Web Dashboard.
> Automatically mirrors trades from a Master account to multiple Slave accounts across different devices, with built-in variance algorithms to ensure each account maintains a unique trading fingerprint.

---

## Table of Contents

1. [System Overview](#system-overview)
2. [Architecture Diagram](#architecture-diagram)
3. [File Structure](#file-structure)
4. [Backend Setup (Command Center API)](#backend-setup-command-center-api)
5. [Master EA Setup](#master-ea-setup)
6. [Slave EA Setup](#slave-ea-setup)
7. [The Glassmorphism Dashboard](#the-glassmorphism-dashboard)
8. [How Variance & State Recovery Works](#how-variance--state-recovery-works)
9. [API Reference](#api-reference)
10. [Log Code Reference](#log-code-reference)
11. [Troubleshooting](#troubleshooting)

> **Status: all six phases of [../docs/plans/copier/production_plan.md](../docs/plans/copier/production_plan.md) are
> implemented.** The control centre is behind one dashboard key and the two `/admin` endpoints that
> could wipe or dump the database are gone; there is a durable, append-only trade record
> with real closed-trade P&L; accounts, firms and terminals have names; the **fleet
> manager** decides per signal per account who copies and who sits it out; every
> telemetry post is **reconciled against the broker**, with alerts, per-account locks and
> an audit trail; the simulator's dashboard draws this fleet; and `ops/calibrate_live.py`
> turns your own record back into the trader profile the model runs.
>
> **Routing is UNCONDITIONAL.** A slave receives the signals routed to it and nothing
> else — there is no shadow mode, no `dispatch` command and no button. It shipped behind
> one, defaulting to shadow, which meant a fleet nobody switched over was trading
> `copy-all`: the arm `checks/doctrine.py` §5 measures as paying a losing trader nothing.
> **Import a policy before you point terminals at the box** — until one exists the router
> has no opinion, and `/trades/active` answers **503** rather than quietly serving every
> slave every trade. Watch `fleetctl.py overlap`: ~10% is the Revolving Door, ~23% is
> copy-all wearing its clothes.
>
> **The rotation calendar now draws this fleet.** Copy `tradesync.db` down from
> `/var/backups/tradesync`, open the simulator's dashboard, and load it from
> **💾 Runs → 📡 Live fleet**. Same charts, same derivations — see `tradesync/store/live.py`
> and `checks/livecheck.py`.
>
> **Auth without TLS is close to decorative** — the key crosses the network in cleartext on
> every request. Point a domain at the VPS and deploy with `DOMAIN=…` so Caddy terminates
> TLS; see [Backend Setup](#backend-setup-command-center-api).

---

## System Overview

The Trade Sync Engine consists of three components:

| Component | Location | Role |
|-----------|----------|------|
| **Python Backend & Dashboard** | VPS (behind Caddy/TLS) | Central API server that stores trade signals and serves the Command Center UI. |
| **Master EA** | Your main FTMO 200k MT5 terminal | Detects your manual trades and streams account telemetry to the API. |
| **Slave EA** | Each additional account's MT5 terminal | Polls the API, applies variance, executes trades, and streams execution metrics back to the Dashboard. |

### The Command Center Loop

1. **Trade Execution:** You place a manual trade on the **Master**. The Master EA broadcasts the signal via a POST request to `/trades/open`.
2. **Slave Replication:** Slave EAs continuously poll the API. When a new trade appears, they queue it, apply dynamic Price, Lot, and Stop/TakeProfit variance, and execute it.
3. **Live Telemetry:** Every 5 seconds, both the Master and all Slaves send their complete account status (Balances, Equities, Margin) and physical active MT5 positions back to the API.
4. **Dashboard Visualization:** The control centre (`web/index.html` plus `web/css/` and `web/js/`) aggregates this telemetry and visually links Master trades to all cloned Slave child trades in an accordion table.

---

## Architecture Diagram

```text
┌──────────────────────────┐
│     MASTER TERMINAL      │◄───────┐
│     (FTMO 200k #1)       │        │ 5-sec Telemetry
│   TradeSyncMaster EA     ├────────┘
│   (MASTER_ID="Master_01")│
└────────────┬─────────────┘
             │ Signals (Open/Close/Modify)
             ▼
┌──────────────────────────┐       ┌────────────────────────┐
│     PYTHON BACKEND       │──────►│ COMMAND CENTER UI      │
│  (VPS, behind Caddy)     │       │ web/index.html + css+js│
│  FastAPI + SQLite        │◄──────│ Port 8080 (Browser)    │
└────────────┬─────────────┘       └────────────────────────┘
             │ Polling & Telemetry
             ▼
┌──────────────────────┐  ┌──────────────────────┐
│  SLAVE TERMINAL 1    │  │  SLAVE TERMINAL 2    │
│  (SLAVE_ID="Slv_1")  │  │  (SLAVE_ID="Slv_2")  │
│                      │  │                      │
│  TradeSyncSlave EA   │  │  TradeSyncSlave EA   │
│  + Variance Queue    │  │  + Variance Queue    │
│  + DB State Recovery │  │  + DB State Recovery │
└──────────────────────┘  └──────────────────────┘
```

---

## File Structure

**This is `tradesync/live/` — part of the simulator's package, not a separate system.**
It was a `Master_Slave_Copy/` directory beside it that reached into `tradesync/` by file
path for the three modules it needed, and the seam showed everywhere: two READMEs,
a chart you could only see by copying a database to another machine, and a fleet you
could only administer over SSH. One package removes all three.

```
tradesync/live/
├── api.py               # FastAPI: the EA wire protocol (unchanged for the EAs)
├── control_api.py       # HTTP for every operator action — thin, no logic
├── control.py           # THE operations, once. api and fleetctl both call these
├── views.py             # the live rotation calendar, as a Vega-Lite spec
├── auth.py              # the one dashboard key, and the node-id header
├── db.py                # SQLite connection (WAL) + persisted risk state
├── schema.py            # Table DDL + ordered, versioned migrations
├── executions.py        # The durable trade record: open, observe, close, recover
├── fleet.py             # Firms, accounts, nodes: identity, headroom, bankroll
├── router.py            # THE FLEET MANAGER: who takes this trade, and why not
├── safety.py            # Reconciliation, alerts, locks, the audit trail
├── notify.py            # Telegram push (stdlib only, fail-soft, optional)
├── seating_bridge.py    # re-exports the simulator's ladder/duty rules unmodified
├── fleetctl.py          # CLI: the same operations, formatted for a terminal
├── deploy.sh            # Server side of the deploy: venv, systemd, Caddy, backups
├── push.ps1             # Windows side: pack, upload, run deploy.sh, verify
├── requirements.txt     # fastapi, uvicorn, pydantic, pyyaml + numpy/pandas/altair
├── web/index.html       # The control centre: the shell
├── web/css/dashboard.css #   its rules, served at /css/dashboard.css
├── web/js/dashboard.js  #   its script, served at /js/dashboard.js
(the EA source moved to mql5/copier/Trade_M.mq5 and Trade_S.mq5 -- all MQL5
lives under mql5/ now, and the control plane needs no MetaTrader source)
```

From the repo root: `python serve.py` runs the service, `python fleetctl.py …` the CLI.
On the VPS the service is `uvicorn tradesync.live.api:app` under systemd, and the CLI is the
**`tradesync` wrapper** the deploy installs — `tradesync fleetctl …`, `tradesync keys …`.

> **On the VPS, never invoke the modules directly.** `./venv/bin/python -m tradesync.live.keys`
> inherits no environment, so `db.py` falls back to `<package>/tradesync.db` and silently
> creates a *second* database while the service reads the one named in `tradesync.env`.
> The symptom is a policy import and freshly minted keys that the running service cannot
> see, and slaves refused with 503 for "no policy". The wrapper sources that same env
> file, so there is one database by construction.

---

## Backend Setup (Command Center API)

### Prerequisites

- A VPS running **Ubuntu 24.04** (or similar Linux).
- SSH access to the VPS, by key. See Step 0.
- **443** open with a domain, or **8080** open without one. On a hosted VPS that usually
  means two firewalls — the provider's, in front of `ufw` — and a port has to be open in
  both. [docs/guide/deploy_hostinger.md](../../docs/guide/deploy_hostinger.md) walks through it.

### Step 0: SSH keys, not a password

Use key-based SSH and disable password login. **Never put a server password in this file
or any other file in the repo** — a credential in a document is a credential in every
copy, clone and backup of that document.

```bash
ssh-copy-id root@<your-vps>
# then on the VPS, in /etc/ssh/sshd_config:
#   PasswordAuthentication no
systemctl restart ssh
```

### Step 1: Upload and deploy — one command

Copy the `tradesync/` package. That is the whole upload — the service, the CLI, the seating
rules, the chart code and the YAML config are all inside it. From the **repo root**:

```powershell
.\tradesync\live\push.ps1 -VpsHost <your-vps>                            # interim, plain HTTP :8080
.\tradesync\live\push.ps1 -VpsHost <your-vps> -Domain sync.example.com   # TLS, the real one
```

`push.ps1` packs, uploads, runs `deploy.sh` over SSH and health-checks the result from
*your* machine as well as from the box — a service that is up but firewalled off passes
the second check and fails the first, and only the first is the one the terminals care
about. For a Hostinger VPS specifically — the panel firewall in front of `ufw`, the DNS
record, the interim-to-TLS flip — follow [docs/guide/deploy_hostinger.md](../../docs/guide/deploy_hostinger.md).

> **It ships a tarball rather than `scp -r tradesync`, and refuses to upload one containing a
> credential.** The recursive copy this section used to prescribe sent the whole tree,
> including the developer machine's `tradesync.db` (landing beside the real fleet's), any
> `*.env`, `bootstrap_admin_key.txt`, and `__pycache__` — where a `.pyc` whose source has
> been deleted still imports. `push.ps1` lists the archive and aborts if any of those
> four patterns are in it.

> **An earlier version copied twelve named files plus three more into a `a hand-picked source/`
> directory that `seating_bridge.py` loaded by path**, to keep numpy and pandas off the
> box. That bought a deployment step which could silently ship a *stale* copy of the duty
> rule — and it is moot now the control centre draws the real rotation calendar, which
> needs the chart code anyway. One package, one copy, no vendoring.

> **Those three `tradesync/` files are not optional and must not be retyped.** The ladder,
> the duty cycle and the collision push are the same bytes the simulator and
> `checks/grid.py` run. `seating_bridge.py` refuses to start rather than fall back to a
> local copy — one rule, one implementation. See §13 of the production plan.

### Step 2: What `deploy.sh` does

`push.ps1` runs it for you. By hand — from a Linux box, or when debugging — it is run
from the directory holding `tradesync/`, not from inside it:

```bash
ssh root@<your-vps>
cd /root/tradesync-deploy       # wherever the package was unpacked

# With a domain pointed at this box -- Caddy gets a Let's Encrypt certificate,
# uvicorn binds to localhost, and 8080 stops being reachable from outside.
DOMAIN=sync.example.com bash tradesync/live/deploy.sh

# Without one (NOT recommended: the dashboard key travels in cleartext and the
# EA endpoints, which carry none, are open to the world):
bash tradesync/live/deploy.sh
```

The script will:
0. With `DOMAIN` set: **refuse to continue unless that name already resolves to this
   box.** A certificate that cannot be issued leaves uvicorn on localhost and 8080
   closed — the API unreachable from everywhere, for a reason nothing points at.
   `SKIP_DNS_CHECK=1` overrides it.
1. Install Python 3, pip, sqlite3, curl and ufw.
2. **Stage** the package at `/opt/tradesync/.stage` (the install is mode 700).
3. Create a virtualenv and install dependencies — before anything stops.
4. Write `/opt/tradesync/tradesync.env` (mode 600) on a first install, and **keep it**
   on every later one, including the dashboard key it minted on the first run.
5. Create a **systemd service** with `Restart=on-failure` and a burst limit.
6. Stop the service, **swap** `tradesync/` (keeping the old tree as `tradesync.old`), start it.
7. Allow SSH, configure the ports, and **enable ufw**. With `DOMAIN` set: install Caddy,
   get a certificate, close 8080.
8. Install a **backup timer** — `sqlite3 .backup` every 15 minutes into
   `/var/backups/tradesync`, kept 7 days.

It then curls `/health` on the box and **exits non-zero if the service is not
answering**, printing the rollback command rather than "Deployment Complete".

> **Steps 2, 4, 6 and 7 are written for the second run, not the first.** `cp -r` over an
> existing install merges, so a module deleted from the repo stayed importable on the
> server — a stale second copy of a rule this design says exists once. Rewriting
> `tradesync.env` every run silently turned Telegram alerting off whenever the deploy
> shell no longer had the token exported. And `ufw allow` against an *inactive* ufw
> returns success, changes nothing, and reads in the log exactly like a firewall being
> configured.

`LimitNOFILE=65535` is still set, which prevents the "Too many open files" failure seen
under heavy polling load.

### Step 3: The two keys

**Two credentials, one per thing reachable from off the box.** `deploy.sh` mints
both on the first install and never regenerates them on a redeploy.

| key | guards | who holds it |
|---|---|---|
| `TRADESYNC_DASHBOARD_KEY` | the control centre, `/control/*`, `/admin/*` | your browser |
| `TRADESYNC_MASTER_KEY` | `/trades/open`, `/trades/modify`, `/trades/close`, `/orders/*`, `/master/sync` | the master EA, on the trader's own machine |

They are **not** interchangeable, and that is the point: the dashboard key halts
the fleet, promotes accounts and resets the database, while the master key opens
and closes trades. Only one of those belongs in an MT5 input on a laptop.

The slave terminals hold neither — see below.

#### The dashboard key

`deploy.sh` writes it to
`/opt/tradesync/tradesync.env` as `TRADESYNC_DASHBOARD_KEY`, and prints it at the end of the
run. It never regenerates it on a redeploy — that would log you out of your own control
centre with no warning.

```bash
grep TRADESYNC_DASHBOARD_KEY /opt/tradesync/tradesync.env
```

Open `https://sync.example.com/`, paste it once, and this browser remembers it in
`localStorage`. Click the **Live Sync** indicator to forget it.

To change it: `TRADESYNC_DASHBOARD_KEY=<new> bash tradesync/live/deploy.sh`, or edit
`tradesync.env` and `systemctl restart tradesync`. Leave it unset and the control
centre is **open** — `/health` then reports the service as `degraded`, which is
the only warning you get.

#### The master key

```bash
grep TRADESYNC_MASTER_KEY /opt/tradesync/tradesync.env
```

Paste it into the master EA's `MASTER_KEY` input. Rotating it stops every trade
being copied and says nothing about it — the master goes on posting into a 401
and the fleet just looks quiet — so change it only deliberately, and re-paste it
when you do.

#### The SLAVE terminals carry no key at all

There used to be a per-node key table with four roles, minted with a `keys.py`
CLI, one secret per MT5 terminal. It is gone, and `tradesync/live/auth.py` records why:
**the slaves and the API run on the same box**, so those keys authenticated a
loopback call to itself. Their real cost was operational — six secrets to mint,
distribute, paste into five terminals and re-issue on every rebuild.

**The two EAs are configured differently, because they are in different places.**

| | slave | master |
|---|---|---|
| runs on | this VPS, one per prop account | the trader's own machine |
| `API_URL` | `http://127.0.0.1:8080` — loopback, **not** the domain | `https://sync.example.com` — the domain |
| id input | `SLAVE_ID` = the node id you bound | `MASTER_ID` = any name |
| key | none | `MASTER_KEY` |
| in the fleet? | yes — holds a seat, a rung, a phase | **no.** Signal source only |

Both send their id as `X-Node-Id`. **That is identity, not authentication** —
`/trades/active` has to know which slave is asking or it cannot route, and a
request that does not say gets served nothing.

**Caddy refuses the slave endpoints from off the box**, which is what makes "no
key" safe: `/trades/active`, `/orders/pending`, `/slaves/*`,
`/executions/closed` and `/telegram/*` answer 403 through the public domain and
work normally on loopback. Point a slave at the domain by mistake and it fails
loudly instead of trading unauthenticated over the internet.

The master's paths are *not* refused — they cannot be, since the master is
off-box — so `/trades/*` is deliberately not one rule. Each path is listed by
which side owns it, and a new endpoint has to be classified rather than
inheriting a prefix's answer.

> If the SLAVES ever move off this VPS, that is the moment per-node keys have to
> come back — the loopback argument is the entire basis for their absence.

### Step 5: Verify

```bash
curl https://sync.example.com/health
# {"status":"ok","database":"ok","dashboard_auth":"enforced","master_auth":"enforced"}

curl -H "X-API-Key: $KEY" https://sync.example.com/admin/status

# The boundary, in three questions.
# 1. a SLAVE endpoint through the domain -> 403 (loopback only)
curl -o /dev/null -w '%{http_code}
' https://sync.example.com/trades/active
# 2. the same on the box itself -> 200
curl -o /dev/null -w '%{http_code}
' -H 'X-Node-Id: Slv_1'      http://127.0.0.1:8080/trades/active
# 3. a MASTER endpoint through the domain -> 401 without the key, not 403
curl -o /dev/null -w '%{http_code}
' -X POST -d '{}'      -H 'Content-Type: application/json' https://sync.example.com/master/sync
```

Then open `https://sync.example.com/` in a browser. The page prompts once for the
dashboard key and remembers it; click the **Live Sync** indicator to forget it.

### Step 6: Name the fleet

Until this is done the system knows `Slv_3` and nothing else — not which firm, not which
login, not which rules apply. **Nodes register themselves the first time they sync**, so
you bind an already-listed node rather than typing its name in.

```bash
cd /opt/tradesync   # commands below: A=./venv/bin/python; or use the web UI at /

# 1. Firms. Import the shared numbers straight from the simulator's own YAML so
#    the live rules and the model's cannot drift.
tradesync fleetctl firm import --dir ./tradesync/config/firms      # scp tradesync/config/firms/*.yaml here

# 2. The rules that actually fail evaluations, none of which are in that YAML.
tradesync fleetctl firm set --firm reference \
        --daily-loss-pct 5 --min-trading-days 3 --drawdown-is-trailing 0 \
        --eval-fee-refundable 1 --copy-trading-allowed 0 --terms-reviewed-at 2026-08-07
tradesync fleetctl firm list      # prints what is still unset

# 2b. A SECOND CHALLENGE IS A SECOND FIRM. A profit target belongs to the firm,
#     not to the account -- every `to target` and `to fail` on the fleet table is
#     computed from this row -- so a challenge whose stage 1 is 8% where this one
#     says 10% is a new row rather than a per-account override. The eight numbers
#     below are required: a fail line guessed on your behalf reads healthy right
#     up until the firm closes the account.
tradesync fleetctl firm add --firm ftmo-100k --label "FTMO 100K 2-step" \
        --eval-fee 540 --eval-start-balance 100000 \
        --eval-p1-target-pct 8 --eval-p2-target-pct 5 --eval-fail-pct 10 \
        --funded-start-balance 100000 --funded-lock-pct 5 --funded-fail-pct 10 \
        --daily-loss-pct 5
tradesync fleetctl firm delete --firm ftmo-100k   # refused once anything reads it

# 3. Accounts. --fee is what you actually PAID, and it books into the cash
#    ledger at purchase. The firm's eval_fee is a LIST price -- it knows
#    nothing about your discount code, your reset, or the account that came
#    free in a promotion -- so it is used only if you ask for it
#    (--charge-fee). A bankroll that quietly disagrees with the card
#    statement is worse than one with a gap in it.
tradesync fleetctl account add --firm reference --login 5100234 \
        --server FTMO-Server --label "FTMO 100k #1" --phase eval1 --fee 89

# 4. Bind terminal to account. Backfills that node's existing executions and
#    snapshots, and seeds the account's balance from its latest telemetry.
tradesync fleetctl node list
tradesync fleetctl node bind --node Slv_1 --account 1

# 5. The bankroll. It does NOT come from MT5 -- fees and payouts are card and
#    bank movement, and they are the denominator of every ROI figure.
#    Start with your own CAPITAL, or there is no budget for the fees to
#    come out of and `available` reads 0 while you are plainly solvent.
tradesync fleetctl cash add --kind deposit --amount 5000 --reference "card 4417"
tradesync fleetctl cash add --kind payout --amount 3000 --account 1 --reference "wire 8812"
tradesync fleetctl bankroll
tradesync fleetctl account list
```

`account list` shows, per account, the distance **in dollars** to its **target** and to
its **fail line**, computed from that firm's own numbers. Seats are named `S1`…`Sn` —
the same names the rotation calendar draws. `seat_index` is 0-based in the database
because it indexes an array of seats; that is an implementation detail and is never
shown.

```
id  label            phase   seat     balance   to target    to fail  node    status
1   FTMO 100k #1     eval1   S1       100,120      $9,880    $10,120  Slv_1   online  days 1/3
```

A `-` in those columns means the firm has not declared that rule — which is not the same
as no room left, and is why it is not rendered as zero. There is no `to daily` column
unless `firm.daily_loss_pct` is set, and no `firm` column: with one firm on file every
cell read `reference`, and a column that cannot vary carries no information.

> **Binding refuses a second terminal on one account** unless you pass `--force`. Two
> terminals on one account double every trade.

> **The live-only firm rules cannot go in `tradesync/config/firms/*.yaml`.** `presets._build`
> raises on any key `FirmRules` has no field for, so adding `daily_loss_pct` there would
> break every simulator run. They are DB-first until Phase 6 moves them.

### Step 7: Turn on the Revolving Door

This is the step the whole plan is for. Until it is done, every slave copies every trade —
lifetime overlap 100% by construction, which is the `copy-all` arm `checks/doctrine.py`
measures as paying a losing trader **nothing** (bleeder: $0 median, 19 of 25 runs paying
zero; the Revolving Door: $3,225 and 11 of 25).

```bash
cd /opt/tradesync   # commands below: A=./venv/bin/python; or use the web UI at /

# 1. The policy: seats, ladder rung and duty cycle, straight from the
#    simulator's defaults.yaml. Versioned -- every decision stamps its policy_id.
tradesync fleetctl policy import --file ./tradesync/config/defaults.yaml

# 2. Seat the accounts. Each gets the longest-empty seat, that seat's duty
#    offset, and a first-trade sequence one ladder rung per seat index.
for i in 1 2 3 4 5; do tradesync fleetctl seat --account $i --phase eval1; done
tradesync fleetctl policy show

# 3. From the first signal on, the slaves get only what the router gives them.
#    This is how you check it is giving them the right thing: ~10% is the
#    Revolving Door, ~23% means the fleet has collapsed into one account.
tradesync fleetctl overlap
```

**Steps 1 and 2 are not optional and they are not "later".** With no policy the router
cannot decide anything, so every slave is refused with a 503 and the fleet trades
nothing. That is deliberate: the alternative — falling back to serving everyone
everything — is the control arm, and shipping it as a fallback is how it becomes the
resting state.

`policy show` prints the seating chart the fleet will actually run:

```
    eval1   5 seats | rung 5 | duty 4 on / 1 off | offsets [0, 4, 3, 2, 1]
  seated:
    eval1   seat 0  account 1   first trade at seq 0
    eval1   seat 1  account 2   first trade at seq 5
    eval1   seat 2  account 3   first trade at seq 10
    eval1   seat 3  account 4   first trade at seq 15
    eval1   seat 4  account 5   first trade at seq 20
```

**`seq` — the count of signals the master has emitted — is the simulator's `step`.** That
is the keystone: it means `on_duty()`, `first_activation()` and `start_step_for()` run
live and unmodified, and "4 trades ON / 1 OFF" means exactly what `defaults.yaml` says.

**A promotion re-seats on the ladder.** A pass is a firm decision that arrives by email,
so you record it — and two accounts promoted on the same signal do *not* start on the same
signal, because `start_step_for` pushes the second one a rung on:

```bash
tradesync fleetctl promote --account 2 --to eval2 --evidence "email 2026-08-09"
```

#### Reading `overlap`

```
  average pairwise overlap : 0.75
  effective accounts       : 2.25
  verdicts:
    copy  on_duty                   80
    skip  pending_ladder            50
    skip  resting                   20
```

**0.75 is the arithmetic of a 4-on/1-off cycle over 5 seats, not a disappointment.** At any
step exactly one seat rests, so for a given pair both are live on 3 of 5 steps out of the
4 of 5 either is live — 0.75 exactly. The simulator's 10% lifetime-overlap figure is a
*different and longer* measurement: it includes accounts blowing up, being promoted and
being replaced across 250 trades, and the duty cycle is only one of the three things
producing it. Expect this number to fall as the fleet turns over, and treat a rise as the
warning `CLAUDE.md` describes — the fleet collapsing into one account.

---

## The control centre

**Open `https://<your-box>/` and paste the dashboard key once.** Everything below can
be done from there — the CLI and the page call the same functions in `control.py`, so
neither is "the real one".

| tab | what it is for |
|---|---|
| 🏦 **Fleet** | every account with its distance to target, fail line and daily limit; **＋** on the table adds an account you bought, **🔗** in its *terminal* column binds the MT5 terminal that trades it; seat, promote, risk, login and close |
| 🪜 **Pipeline & Ladder** | the **live rotation calendar** — one row per seat, one cell per trade, three level bands — with **⚙** seats/rung/duty, **🎲** Simulate trades and **↺** reset on its own toolbar, and the overlap metrics below |
| 📜 **Trades History** | one row per **master trade**; open it for every account's verdict, the lots and fill each terminal actually opened, and how each one closed — gross, commission, swap, net, R, and whether the close was reported or inferred |
| 🛡 **Safety** | open alerts and reconciliation drift — broker balance against ours |
| 💵 **Money** | bankroll, and payouts from request to received |
| 🖥 **Terminals & Trades** | the original per-terminal view: balances, equity, and which slave copied which master ticket |

Four things worth knowing about that page:

- **A form that is used once does not live on the page.** Adding an account, binding a
  terminal, setting seats/rung/duty, rehearsing and resetting are all dialogs behind an
  icon. What stays on screen is the thing you came to read — the table, or the calendar —
  with the settings it was drawn under shown as chips on its own toolbar. The forms were
  permanently stacked below the chart before, which meant the one chart whose grain is
  *one cell per trade* got whatever pixels were left.
- **A poller never redraws an open dialog.** The page refetches every 4 seconds; a tick
  that rebuilds a `<select>` or a grid of inputs is a tick that throws away what you were
  half way through typing. Each render checks `dialog.open` first.
- **↺ on the calendar is the full system reset**, and it is the one that empties the
  record: signals, routing decisions, seats and tenancies, executions, telemetry, alerts —
  every account back to eval1 at its firm's starting balance and re-seated in account
  order, so the ladder opens on the same staircase it did the first time. The firms, the
  fleet policy, the terminals and their bindings and the audit log all survive; the kill
  switch is *not* cleared, and nothing routes until every terminal reconciles again. It
  shows the row counts it is about to destroy and needs the word `RESET` typed, because a
  dialog is a thing people dismiss. The rehearsal's own **Take back the rehearsal**, inside
  🎲, is the other thing entirely: a surgical undo of exactly the rows tagged `rehearsal`,
  which refuses on a database holding real signals.
- **The rotation calendar is not a second chart.** The server builds the Vega-Lite spec
  with the same `tradesync.viz.calendar.rotation_calendar` the simulator's own dashboard uses,
  over `LiveView`, and the browser only renders it. A change to the model's chart changes
  this one. It needs Vega from a CDN, so the *browser* needs outbound internet; if it
  cannot reach it the tab says so instead of showing an empty panel.
- **It redraws on events, not on a timer.** `/live/version` is three counters — signals,
  executions and closes, open alerts — and the page refetches only when one moves. An
  open position's floating P&L updates on the fast 2-second poll; an SL or TP hit changes
  a close count, so the calendar and the balances redraw then.
- **The last column is the NEXT trade, not the last one.** After the cursor there is a
  grey **ghost column**: one cell per seat for the signal that has not arrived yet. Light
  grey means the router would send that trade to that seat; dark grey means it would sit
  out. The caption above the chart counts it — *"signal 31: 4 of 5 will copy"* — and hovering
  a cell says why that seat is in or out.

  **An amber border is the one thing to look for.** Sitting out is normal: a seat rests one
  trade in five and a fresh account waits for its rung. Amber means it is sitting out
  because something is *broken* — a terminal that has stopped reporting, an account not
  reconciled since a restart, one too near its fail line — and the caption names it in
  words. Without that split, a fleet with two dead terminals and a fleet working perfectly
  both read as "3 of 5", which is the most expensive thing this page could get wrong.

  The numbers come from `router.forecast()`, which is the real routing function with the
  database write left out, so the ghost cannot say one thing and the fleet do another.
  Seats and rest days are arithmetic and exact; the fault checks read state that moves on
  its own, so the column answers *"as of now"* and is re-asked on every poll.

Roles are enforced: a `dashboard` key draws everything and changes nothing; every write
needs an `admin` key and lands in `audit_log` under **that key's node id**, not a generic
"operator". `python checks/controlcheck.py` asserts all of that against a real server.

## Running it day to day

Steps 0–7 are done once. This is the loop after that. **You trade on the master and
nothing else is automatic** — every action below reads, except the four that record
things only you know (a firm's email, a wire arriving, a rule you are overriding).
Each has a button on the Fleet or Money tab; the CLI is what keeps working when the
browser cannot reach the box.

### Each trading day

```bash
cd /opt/tradesync && A=./venv/bin/python

$A -m tradesync.live.fleetctl alerts          # anything the reconciler found, most severe first
$A -m tradesync.live.fleetctl account list    # distance to target / fail line / daily limit, per account
```

`alerts` empty and `account list` showing every account `online` is the whole morning
check. **An account inside its daily-loss column is the one number that ends a day** —
the engine treats it as a kill, and so does the firm.

Then trade the master normally. Every signal is routed as it arrives; nothing needs to be
told to copy.

### When something happens

| event | what you run | why it is manual |
|---|---|---|
| firm emails a pass | `fleetctl.py promote --account 2 --to eval2 --evidence "email 2026-08-09"` | Only the firm knows, and it re-seats on the ladder |
| firm emails a fail | `fleetctl.py account close --account 2 --reason blown` | Same — and it frees the seat behind it |
| a payout lands | `fleetctl.py payout receive --payout 4 --amount 3000 --reference "wire 8812"` | Bank movement; MT5 cannot see it |
| you start with a new firm, or a different challenge | `fleetctl.py firm add --firm ftmo-100k …` | A target is the FIRM's rule. Different numbers = a different row, not an override |
| an account hits its target | *nothing to run* — it LOCKS itself and alerts | Routing stops so the pass cannot be traded away. Ask the firm, then `account promote` |
| the firm sends the new login | `fleetctl.py account promote --account 3 --to eval2 --login 9900001` | Lifts the target lock, re-seats one level up, resets the balance curve |
| you buy an evaluation | `fleetctl.py account add --firm reference --login … --fee 89` | `--fee` is what you PAID. It is the ROI denominator and comes straight off your budget |
| you fund the operation | `fleetctl.py cash add --kind deposit --amount 5000` | Your own capital. Without it `available` has nothing to spend from |
| a row should never have existed | `fleetctl.py account delete --account 7` | Prints what it would destroy, then needs `--confirm 7`. Use `close` for one that really traded |
| `recon_drift` that will never clear | `fleetctl.py account rebaseline --account 3` | Only after a **reset or an import** — our record is short by trades that really happened. Measures drift from here so the NEXT divergence is visible. Does **not** move the target or the fail line |
| one account must stop | `fleetctl.py lock --account 3 --reason "firm review"` | Routing skips it; the rest of the fleet is untouched |
| everything must stop | the header's **⏻ STOP**, or `fleetctl.py halt` | Stops the fleet TAKING trades and takes back every instruction not yet in the market. Persisted — survives a restart, and only you clear it. **Closes nothing:** the master's own close, its stop moves and a stop-out all still go through |

### Each week

```bash
$A -m tradesync.live.fleetctl overlap          # is the fleet still revolving, or collapsing into one account
$A -m tradesync.live.fleetctl recon --limit 20 # broker versus our record, worst drift first
$A -m tradesync.live.fleetctl bankroll         # fees out, payouts in — the only real money figure
$A -m tradesync.live.fleetctl audit --limit 20 # every override, and who made it
```

**`overlap` is the one to watch.** It is the number the whole architecture exists to hold
down; if it climbs toward 1.0 you are running one account with extra fees.

### Each month, or after ~200 trades

Feed the record back into the model, so the trader it simulates is *you* rather than one of
the field guide's five illustrations:

```bash
# on your machine, with tradesync.db copied down from /var/backups/tradesync
python ops/calibrate_live.py                # report + Wilson 95% interval
python ops/calibrate_live.py --write        # writes tradesync/config/profiles/live.yaml
python simulate.py --profile live --cycles 12 --no-sweep
```

It refuses under 200 trades unless you pass `--force`, because below that the confidence
interval is wider than the gap between the guide's own archetypes — a profile that looks
measured but is not is worse than an archetype that admits what it is.

To *see* the live fleet rather than read it, open the simulator's dashboard and load
**💾 Runs → 📡 Live fleet**: the same rotation calendar, funnel and diagnostics the model
draws, pointed at real accounts.

---

## Master EA Setup

**The master is the SIGNAL SOURCE, not a member of the fleet.** It is where the
trader places trades — most likely a demo, and on their own machine rather than
this VPS. It holds no seat, takes no ladder rung, has no phase to pass and no
drawdown limit; its balance is not in the bankroll and it is excluded from the
fleet totals on the page. `fleetctl node bind` **refuses** it.

**Its lot size is not copied.** Each slave sizes from its own account's
`risk_pct` applied to the master's entry and stop, so what you trade here can be
0.01 lots or 10 and the fleet trades identically. What travels is the intent:
symbol, direction, entry, SL, TP, and every later modification and close.

### Step 1: Allow WebRequest
1. In MT5, go to **Tools → Options → Expert Advisors**.
2. Check **"Allow WebRequest for listed URL"**.
3. Add your API base URL, e.g. `https://sync.example.com`.

### Step 2: Attach to Chart
1. Drag `Trade_Copier\Trade_M` onto **any chart**.
2. Set the inputs:
   - `API_URL`: `https://sync.example.com` — **the public domain.** This terminal
     is off the VPS, so unlike the slaves it does not use loopback.
   - `MASTER_ID`: Unique name for the dashboard (e.g., `Master_FTMO`). Rides out
     as `X-Node-Id` and names the signal in the audit trail.
   - `MASTER_KEY`: `TRADESYNC_MASTER_KEY` from the server's `tradesync.env`. Required —
     these posts cross the internet. Leave it empty against a public `API_URL`
     and the EA warns at startup, then every post 401s.
3. Check **"Allow Algo Trading"** and click OK.

> Running the master on the VPS instead? Set `API_URL` to `http://127.0.0.1:8080`.
> The key is still checked — the guard is in the app, not only at Caddy.

---

## Slave EA Setup

### Step 1: Configuration
Just like the Master, drag `Trade_S` onto any chart and allow WebRequests to the API URL.

### Slave EA Inputs
| Input | Default | Description |
|-------|---------|-------------|
| `API_URL` | `http://127.0.0.1:8080` | **Loopback, not the domain.** The slaves share the box with the API; Caddy answers 403 on these paths from outside. |
| `SLAVE_ID` | `Slave_01` | **CRITICAL:** this node's id, sent as `X-Node-Id`. It is what `/trades/active` routes on — a wrong one is served nothing, not everything. |
| `POLL_INTERVAL_MS` | `500` | How often to check for signals |
| `NO_STOP_LOTS` | `0.0` | What to do with a master trade that has **no stop loss**. Risk sizing needs a distance, so there is nothing to compute: `0` skips the trade, which is the safe answer on an account with a drawdown limit. Set a fixed volume only if the trader opens first and attaches the stop afterwards. |
| `LOT_VARIANCE_PCT` | `3.0` | Random lot size variance (+/- %) |
| `MIN_DELAY_MS` | `1000` | Minimum execution delay |
| `MAX_DELAY_MS` | `4000` | Maximum execution delay |
| `SL_VARIANCE_PIPS` | `2.0` | Random SL offset range (+/- pips) |
| `TP_VARIANCE_PIPS` | `2.0` | Random TP offset range (+/- pips) |
| `PRICE_VARIANCE_PIPS`| `1.5` | Pending order entry price variance |
| `MAGIC_NUMBER` | `0` | `0` = Hides EA fingerprint, looks manual |

> **TIP:** Use DIFFERENT delay ranges and variance percentages across different slave accounts to avoid detection by prop firms.

---

## The Glassmorphism Dashboard

Open your web browser and navigate to:
`https://sync.example.com/`

**Features:**
- **Live Polling:** Refreshes automatically every 2 seconds.
- **Global Portfolio:** Aggregates Master and Slave account equities and calculates total system-wide floating profit.
- **Account Monitors:** Displays individual balances and margin levels for all connected MT5 terminals.
- **Trades Linker:** A visual accordion table. Clicking on a Master Trade sliding down to reveal every cloned Slave Trade, exposing slippage, execution price, and individual profit.
- **Rogue Trade Detection:** If a trade is opened manually on a Slave account (or breaks link), the dashboard prominently flashes a red warning highlighting the Orphaned manual trade.

---

## How Variance & State Recovery Works

### 1. Database State Recovery (The Bulletproof Linker)
Previously, Slave EAs guessed ("Heuristic Matching") which trade belonged to them if they restarted. **This has been entirely replaced.**
If a Slave terminal crashes or the EA is removed, the moment you attach it again, it queries the `/slaves/recovery/{SLAVE_ID}` endpoint. The backend provides the exact `master_ticket <-> slave_ticket` mapping seamlessly, recovering the EA's memory instantly.

*(Heuristic matching is now strictly isolated strictly to micro-second delay queues to catch MT5 server timeout ghosts).*

### 2. Time & Parameter Variance
- **Lot Sizing:** `Balance × risk% ÷ (master stop distance × value per lot) × Random(1 ± LotVariance)`.
  The master's lots are not an input — see "Risk is a property of the account".
- **Delays:** Randomly queues entry between Min and Max ms inputs.
- **Stop Levels:** SL and TP are randomly offset by up to `VARIANCE_PIPS`.

---

## API Reference

**The `auth` column has three values, one per surface.**

`key` — the `X-API-Key` header carrying **`TRADESYNC_DASHBOARD_KEY`**: the control centre and
the `/admin` switches.

`master` — the same header carrying **`TRADESYNC_MASTER_KEY`**: what the master EA posts trades
with. It is off the VPS, so these paths are published and guarded. (The dashboard key is
accepted here too, so `checks/` and `curl` can exercise the wire.)

`open` — the slave wire protocol, which takes no credential because the slaves call it
over loopback (see `auth.py`), and which **Caddy refuses from outside**. These endpoints
read `X-Node-Id` for identity, not for authentication.

### Telemetry Endpoints
| endpoint | auth | purpose |
|---|---|---|
| `POST /master/sync` | master | Master account equity + physical master trades |
| `POST /slaves/sync` | open | Slave account equity + all terminal trades |
| `GET /dashboard/data` | key | Hydrates the frontend UI (now also returns `risk`) |
| `GET /slaves/recovery/{slave_id}` | open | Ticket mapping, to survive an MT5 crash |

### Signal Endpoints

Note the split: the master **posts** and the slaves **read**, so `/trades/*` is two
different surfaces and Caddy treats them differently.

| endpoint | auth | purpose |
|---|---|---|
| `POST /trades/open` | master | Push new market execution |
| `POST /trades/modify` | master | Update sl/tp — replicated by every slave holding the position |
| `POST /trades/close` | master | Terminate active trades |
| `GET /trades/active` | open | Fetched by slaves to build processing queues |
| `/orders/place` · `/modify` · `/delete` · `/triggered` | master | Pending orders |
| `GET /orders/pending` | open | Pending orders for the slave queue |
| `GET /slaves/poll` | open | **Both of the above, in one request.** What the EA actually calls |

**`/slaves/poll` exists because the poll rate, not the trade rate, was sizing the
VPS.** The EA asked both questions on the same 500 ms timer, so five terminals
made twenty requests a second, every second, for a fleet that takes a handful of
trades a day. Each one opened a connection, ran the routing query and committed a
delivery mark — and in MT5 each one is a blocking `WebRequest`, which under Wine
is a wininet call round-tripping through `wineserver`. The box was spending more
CPU on the syscalls than on the copying: 55,000 context switches a second, system
time nearly equal to user time.

One request answers both, so the routing lookup runs once instead of twice and
the delivery mark is one commit over the union. **The timer is untouched** —
nothing about *when* a slave learns of a trade changes, so this costs no latency
at all, which is exactly why it was preferred to simply polling more slowly.

The two originals stay, and the EA falls back to them on a 404 — a terminal
running an older `Trade_S.ex5` must keep copying. The fallback is latched: a 404
disables the combined poll for the session rather than making it three requests
a tick instead of the two it set out to replace. A 503 or a timeout is the
opposite case and skips the tick entirely, because asking the same question two
more ways gets the same answer.

### Telegram Endpoints
`/telegram/signal` · `/pending` · `/trade_result` · `/close` · `/breakeven` ·
`/force_entry` · `/status` · `/reset_risk` are **open** and refused at Caddy — Telegram
is an on-box signal source, so like the slaves it never crosses the network.

### The trade record (Phase 1)
| endpoint | auth | purpose |
|---|---|---|
| `POST /executions/closed` | open | Exact close data from a terminal's deal history |
| `GET /executions/history` | key | Closed trades, newest first. `?slave_id=` `?limit=` |
| `GET /stats` | key | Live win rate, net P&L and R per trade, per account and fleet |
| `GET /control/trades` | key | **One master trade per row, with every account's verdict, fill and close hanging off it.** `?limit=` `?offset=` `?account_id=` `?symbol=` `?status=` |

**`/control/trades` is the operator's view of the record, and it exists because the tables
are shaped the other way round.** `execution` is per terminal and `routing_decision` is per
(signal × account), so "what happened to the trade I placed at 14:32" was three queries and
a join done by eye — which is how a trade that was copied and *won* sat on the calendar as
a skip for a day. It answers in one request, and it carries the accounts that **sat the
trade out** as well: an account resting is part of the record of that trade, not an absence
from it. It also returns `orphans` — executions matching no signal, which is exactly the
fault that makes a losing fleet and a working one look identical. `fleetctl.py trades`
prints the same structure.

**`slave_trades` is a cache; `execution` is the record.** The cache holds what is open right
now and is truncated and rewritten on every sync — correct for a cache, and what the
dashboard draws. The record is append-only and is what `/slaves/recovery` reads, which is
why a sync arriving during an MT5 reconnect can no longer destroy the ticket mapping.

**Closes are recorded two ways, and `close_source` says which.** `reported` means the
terminal sent us the deal, so the close price, commission and swap are exact. `inferred`
means the position stopped appearing in telemetry for `TRADESYNC_CLOSE_GRACE_SECONDS` (default
20) and the server closed it at its last known floating profit — approximate, with no
commission or swap. An exact report always upgrades an inference. `/stats` returns
`reported_share` so a figure built mostly from inferences reads as the estimate it is.

**Phase 1 needs no EA change to work.** The existing `/slaves/sync` payload already carries
everything an execution row needs, so an old fleet still produces a complete history — just
an approximate one. Updating `Trade_S.mq5` adds the exact numbers and the R multiple.

### Identity (Phase 2)
| endpoint | auth | purpose |
|---|---|---|
| `GET /fleet` | key | Every account with its firm, node, headroom and realised P&L. `?include_closed=true` |
| `GET /bankroll` | key | Fees out, payouts in, net, ROI |

`GET /fleet` is read-only. **Phase 4 is where anything acts on headroom** — nothing stops
routing to an account near its fail line yet.

`/bankroll` is deliberately not the simulator's `net_equity`, which double-counts every
payout (it lands in the bankroll *and* in the locked total) and is not a cash figure.

### Routing (Phase 3)
| endpoint | auth | purpose |
|---|---|---|
| `GET /routing/recent` | key | The last N signals with every account's verdict — skips included |
| `GET /routing/overlap` | key | Pairwise overlap, effective accounts, trades per account |
| `GET /nodes/{id}/instructions` | slave · dashboard | What one node was routed, and the reason |

**`GET /trades/active` is the endpoint whose meaning changed**, and it needed no EA update
to do it — the caller is authenticated, so the server knows which node is asking and which
account it is bound to. It returns only what that node was routed; resting accounts,
accounts still on the ladder and accounts near a fail line simply do not see the trade.
With no fleet policy loaded it returns **503**, because a router with no opinion must not
be read as clearance. `/orders/pending` follows the same rule.

Each row also carries **`risk_pct` — that node's own account's risk**, so the same master
trade goes out to two slaves as two different sizes. See "Sizing" below.

**A delivered instruction outlives the signal TTL.** `signal.expires_at` exists so a slave
back from an hour offline does not open everything it missed at prices an hour stale — it
gates *entry*. It must not retire an instruction the slave already acted on, because the
EA reads a ticket's absence from `/trades/active` as "the master closed it": at the default
120 seconds that closed every copied position about two minutes after it opened. Once
`routing_decision.delivered_at` is set, the ticket is served until the master's trade
actually closes. `checks/controlcheck.py` asserts both halves — the delivered one survives
expiry, the uncollected one still expires.

Skips carry a reason, and the order is the order they are checked in — the reason recorded
is the *first* thing that disqualified the account:

`halted` · `node_unbound` · `node_stale` · `account_closed` · `not_seated` ·
`pending_ladder` · `resting` · `daily_loss_lock` · `near_fail_line`

Two of those are ahead of Phase 4: `daily_loss_lock` and `near_fail_line` stop routing to
an account whose remaining room is under `daily_proximity_pct` / `fail_proximity_pct` of
its allowance. Phase 2 already computed the headroom, and leaving a known-unsafe route open
with the number sitting right there would be a choice rather than an omission.
**Reconciliation, orphan detection and alerting are still Phase 4.**

### Sizing: risk is a property of the account

**Each prop account carries `risk_pct` — what ONE trade on it may lose, as a percent of
its balance. The default is 1%.**

```bash
python fleetctl.py account add --firm reference --login 5100234 --server FTMO-Server --risk 0.5
python fleetctl.py account risk --account 3 --risk 2.0
python fleetctl.py account list          # the `risk` column
```
…and the **risk** button on each row of the fleet table, and
`POST /control/accounts/{id}/risk`. Every change goes to the audit log with its old value.

The split of work is the same one the rest of this file draws: **the server decides the
percent, the terminal turns it into lots**, because the symbol's contract specs live in
MetaTrader and nowhere else. `router.evaluate` clips the account's number by the policy's
`max_risk_pct`, records it on the routing decision, and ships it on `/trades/active`; the
slave computes `balance × risk% ÷ (stop distance × value per lot)`.

Three consequences:

- **It is the ONLY sizing rule.** `MASTER_ACCOUNT_SIZE` / `SLAVE_ACCOUNT_SIZE` used to
  scale a stopless trade by the ratio between them; both inputs are gone, because the
  master is a demo whose lot size says nothing about what a $100K evaluation should risk,
  and that fallback quietly turned an arbitrary demo volume into a real position. A trade
  with no stop is now **skipped** unless `NO_STOP_LOTS` names a fixed volume.
- **The risk is measured on the MASTER's entry and stop**, not on this account's jittered
  ones. Our fill is a few points away and the stop is nudged ±2 pips; sizing off those
  would make the position size depend on slippage.
- **A change applies to the next signal, not to open positions.** A routing decision
  records the risk it was made under, and re-sizing a position already in the market is a
  second trade wearing the first one's ticket.

Before this, the three `*_risk_pct` columns on `fleet_policy` were the only risk setting,
they were identical for every account at a level, and **they were never sent anywhere** —
the slave sized off the hand-typed account-size ratio, so those columns decided nothing.
They are still imported and still shown by `policy show`, because they are a faithful copy
of the simulator policy the fleet was built from, but `max_risk_pct` is now the only one
that affects a live order.

### Safety (Phase 4)
| endpoint | auth | purpose |
|---|---|---|
| `GET /alerts` | key | Live conditions, most severe first. `?severity=` `?include_cleared=` |
| `GET /reconciliation` | key | Broker versus our record, per account |
| `POST /admin/lock` · `/admin/unlock` | key | Stop / resume routing to **one** account |
| `GET /audit` | key | Every override, and who made it |

**The broker is truth, and every `/slaves/sync` is the comparison.** The post already
carries the broker's own balance and its open positions, so reconciliation needs no
separate polling loop. Verdicts are `match` · `drift` · `breach`.

**Drift is a quality metric before it is a fault.** Expected balance is built from the
trade record, and a close we only *inferred* carries no commission and no swap — so a
small persistent delta measures how much of the record is approximate.
`detail.inferred_closes` says how much; raise `recon_tolerance_abs` / `recon_tolerance_pct`
on the policy if it is noisy rather than wrong.

**Nothing is ever auto-closed.** A manual trade and a failed reconciliation look identical
from the server, and closing the wrong one is unrecoverable. Orphans are alerted and left
alone, in two kinds — `unmapped` (no signal has that ticket: somebody clicked Buy on the
slave) and `unrouted` (the signal exists and this account's verdict was `skip`).

**A breach locks one account, not the fleet.** Binning a loser is *normal* here — rule 02,
"bin losers, no recovery attempts" — so a fail-line or daily-loss breach sets
`routing_locked` and alerts. The account keeps its seat and its history; closing it is a
separate, deliberate `fleetctl.py account close`. Only genuinely systemic conditions halt
everything: an **unrouted** orphan (the router is being disobeyed) or three accounts
breaching within thirty minutes.

**A restart never re-opens.** On boot nothing is routed to an account until it has reported
again, so a backend returning from an outage cannot re-issue an hour of stale signals to a
terminal that was offline just as long. The skip reason is `awaiting_reconciliation`.

```bash
tradesync fleetctl alerts -v
tradesync fleetctl recon --account 1
tradesync fleetctl lock --account 3 --reason "firm emailed a warning"
tradesync fleetctl audit
```

#### Payouts are not money until they arrive

The simulator locks profit instantly and adds it to the bankroll on the same step. Reality
has a request, a wait of days, a fee and the possibility of denial — so the bankroll moves
only on receipt:

```bash
tradesync fleetctl payout request --account 1 --amount 3000
tradesync fleetctl payout receive --payout 1 --fee 25 --reference "wire 8812"
tradesync fleetctl payout deny    --payout 2 --reason "consistency rule"
```

#### Alerts to Telegram

Optional and fail-soft — unset, alerts are still recorded, just not pushed. Standard
library only, sent on a daemon thread with a 5-second timeout, and never able to raise into
a request.

```bash
# in /opt/tradesync/tradesync.env
TRADESYNC_TELEGRAM_BOT_TOKEN=123456:AA...
TRADESYNC_TELEGRAM_CHAT_ID=-1001234567890
TRADESYNC_NOTIFY_MIN_SEVERITY=warn      # info | warn | critical
```

Only the *first* sighting of a condition is pushed. A condition that persists for an hour
is one alert seen 720 times, not 720 alerts — re-notifying every five seconds is how a real
alert gets muted.

`GET /health` stays public for an uptime monitor and now reports `critical_alerts` and
`halted` — counts and a flag, never which account or why.

### Operations
| endpoint | auth | purpose |
|---|---|---|
| `GET /health` | *(public)* | Uptime probe. Says up/down and whether the dashboard key is set, nothing about the fleet. |
| `GET /admin/status` | key | Risk state, row counts, routing, seating source |
| `GET /control/halt` | key | The switch, plus what pressing it would stop and what it would leave open |
| `POST /control/halt` | key | Trip it (`{"on": true, "reason": …}`) or clear it (`{"on": false}`). `on` defaults to **true** — this route is the emergency stop, so a caller that says nothing must not be taken to have asked the fleet to start |
| `POST /admin/halt` | key | The older spelling of the same thing. It used to set the flag and nothing else, which left every decision already written to be collected on the next poll |
| `POST /admin/unhalt` | key | Clear it |

**`/admin/reset` and `/admin/db` are deleted.** The first truncated all six tables of a
live fleet on one unauthenticated POST; the second rendered the whole database to anyone
who asked, interpolating row values into HTML with no escaping. Use `sqlite3` over SSH.

---

## Troubleshooting

- **`REFUSED (HTTP 403)` in the MT5 log**
  The EA is calling the public domain, where Caddy refuses the wire endpoints. Those take
  no credential, so they are only reachable on loopback: set `API_URL` to
  `http://127.0.0.1:8080` and allow that URL in **Tools → Options → Expert Advisors →
  WebRequest**.
- **A slave polls happily but copies nothing**
  Its `SLAVE_ID` is not a node bound to an account, so it routes to nothing — which is the
  safe direction, and silent. Check `fleetctl nodes`; the id in `X-Node-Id` must match
  exactly. A 503 instead means there is no fleet policy at all: `fleetctl policy import`.
- **Dashboard shows "Auth failed"**
  The stored browser key is wrong; it has been cleared. Reload and paste the value of
  `TRADESYNC_DASHBOARD_KEY` from `/opt/tradesync/tradesync.env`.
- **`/health` says `degraded` with `dashboard_auth: "OPEN"`**
  `TRADESYNC_DASHBOARD_KEY` is unset, so the control centre has no credential at all. Set it in
  `/opt/tradesync/tradesync.env` and `systemctl restart tradesync`.
- **`database is locked` in the API log**
  Should no longer happen — SQLite runs in WAL with a 10 s busy timeout. If it does, a
  long-running external query (an open `sqlite3` shell, a stalled backup) is holding a
  write lock.
- **Dashboard is Offline / Showing Red Dot**
  The Python FastAPI `uvicorn` server is down. Restart it via your VPS terminal (`systemctl restart tradesync`). `systemctl reload tradesync` will not work because the service is not reloadable.
  Note the unit is now `Restart=on-failure` with a burst limit, so a service that cannot
  start will **stay** down and be visible rather than flapping in the background.
- **Trades aren't copying / "URL blocked" in MT5 Logs**
  You forgot to add your API base URL to MT5's Allowed WebRequest URLs. If you moved to
  HTTPS, the allow-list entry has to be the `https://` one.
- **My dashboard is showing a red "MANUAL / UNMAPPED ORPHANED" alert**
  A trade exists in a Slave Terminal that is NOT mapped to a Master trade. This usually means you manually clicked Buy/Sell inside the Slave MT5, or closed a Master trade while the Slave Terminal was offline. Manually close it in the MT5 terminal to clear the alert.

---
*Command Center Architecture updated March 2026.*
