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

> **Status: all six phases of [../docs/production_plan.md](../docs/production_plan.md) are
> implemented.** Every endpoint requires an `X-API-Key`; the two `/admin` endpoints that
> could wipe or dump the database are gone; there is a durable, append-only trade record
> with real closed-trade P&L; accounts, firms and terminals have names; the **fleet
> manager** decides per signal per account who copies and who sits it out; every
> telemetry post is **reconciled against the broker**, with alerts, per-account locks and
> an audit trail; the simulator's dashboard draws this fleet; and `tools/calibrate_live.py`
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
> **💾 Runs → 📡 Live fleet**. Same charts, same derivations — see `wwa/store/live.py`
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
4. **Dashboard Visualization:** The `dashboard.html` single-page application aggregates this telemetry and visually links Master trades to all cloned Slave child trades in an accordion table.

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
│  (VPS, behind Caddy)     │       │ dashboard.html         │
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

**This is `wwa/live/` — part of the simulator's package, not a separate system.**
It was a `Master_Slave_Copy/` directory beside it that reached into `wwa/` by file
path for the three modules it needed, and the seam showed everywhere: two READMEs,
a chart you could only see by copying a database to another machine, and a fleet you
could only administer over SSH. One package removes all three.

```
wwa/live/
├── api.py               # FastAPI: the EA wire protocol (unchanged for the EAs)
├── control_api.py       # HTTP for every operator action — thin, no logic
├── control.py           # THE operations, once. api and fleetctl both call these
├── views.py             # the live rotation calendar, as a Vega-Lite spec
├── auth.py              # API keys, roles, the auth dependency
├── db.py                # SQLite connection (WAL) + persisted risk state
├── schema.py            # Table DDL + ordered, versioned migrations
├── executions.py        # The durable trade record: open, observe, close, recover
├── fleet.py             # Firms, accounts, nodes: identity, headroom, bankroll
├── router.py            # THE FLEET MANAGER: who takes this trade, and why not
├── safety.py            # Reconciliation, alerts, locks, the audit trail
├── notify.py            # Telegram push (stdlib only, fail-soft, optional)
├── seating_bridge.py    # re-exports the simulator's ladder/duty rules unmodified
├── keys.py              # CLI: mint / list / revoke API keys
├── fleetctl.py          # CLI: the same operations, formatted for a terminal
├── deploy.sh            # One-command VPS deployment script
├── requirements.txt     # fastapi, uvicorn, pydantic, pyyaml + numpy/pandas/altair
├── web/dashboard.html   # The control centre
└── ea/Trade_M.mq5, Trade_S.mq5    # Master and Slave EA source
```

From the repo root: `python serve.py` runs the service, `python fleetctl.py …` the CLI.
On the VPS they are `uvicorn wwa.live.api:app` and `python -m wwa.live.fleetctl`.

---

## Backend Setup (Command Center API)

### Prerequisites

- A VPS running **Ubuntu 24.04** (or similar Linux).
- SSH access to the VPS.
- Port **8080** must be open.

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

### Step 1: Upload Files to VPS

Copy the `wwa/` package. That is the whole upload — the service, the CLI, the seating
rules, the chart code and the YAML config are all inside it.

```powershell
$REPO = "<path-to>\wwa_simulator"
$VPS  = "root@<your-vps>"

scp -r "$REPO\wwa" "${VPS}:/root/"
ssh $VPS "cd /root && bash wwa/live/deploy.sh"
```

> **An earlier version copied twelve named files plus three more into a `wwa_src/`
> directory that `seating_bridge.py` loaded by path**, to keep numpy and pandas off the
> box. That bought a deployment step which could silently ship a *stale* copy of the duty
> rule — and it is moot now the control centre draws the real rotation calendar, which
> needs the chart code anyway. One package, one copy, no vendoring.

> **Those three `wwa/` files are not optional and must not be retyped.** The ladder,
> the duty cycle and the collision push are the same bytes the simulator and
> `checks/grid.py` run. `seating_bridge.py` refuses to start rather than fall back to a
> local copy — one rule, one implementation. See §13 of the production plan.

### Step 2: Run the Deployment Script

```bash
ssh root@<your-vps>

# With a domain pointed at this box -- Caddy gets a Let's Encrypt certificate,
# uvicorn binds to localhost, and 8080 stops being reachable from outside.
DOMAIN=sync.example.com bash deploy.sh

# Without one (NOT recommended: API keys travel in cleartext):
bash deploy.sh
```

The script will:
1. Install Python 3, pip and sqlite3.
2. Create the project at `/opt/tradesync/` (mode 700) with all Python files.
3. Create a virtualenv and install dependencies.
4. Write `/opt/tradesync/tradesync.env` (mode 600) with the auth mode and DB path.
5. Create a **systemd service** with `Restart=on-failure` and a burst limit.
6. With `DOMAIN` set: install Caddy, get a certificate, close port 8080.
7. Install a **backup timer** — `sqlite3 .backup` every 15 minutes into
   `/var/backups/tradesync`, kept 7 days.

`LimitNOFILE=65535` is still set, which prevents the "Too many open files" failure seen
under heavy polling load.

### Step 3: Mint API keys

Every endpoint requires an `X-API-Key` header. Keys are per-node and role-scoped
(`master` · `slave` · `dashboard` · `admin`); they are stored only as a SHA-256 hash, so a
key is **shown once** and a lost one is replaced rather than recovered.

```bash
cd /opt/tradesync   # commands below: A=./venv/bin/python; or use the web UI at /
./venv/bin/python -m wwa.live.keys add --node Master_01 --role master
./venv/bin/python -m wwa.live.keys add --node Slv_1     --role slave
./venv/bin/python -m wwa.live.keys add --node Slv_2     --role slave
./venv/bin/python -m wwa.live.keys add --node browser   --role dashboard
./venv/bin/python -m wwa.live.keys list
```

On a first install the server mints a bootstrap **admin** key and writes it to
`/opt/tradesync/bootstrap_admin_key.txt`. Revoke it once the real keys work:

```bash
./venv/bin/python -m wwa.live.keys revoke --node bootstrap
```

Revocation takes effect within ~5 seconds (`auth.CACHE_TTL`), because key lookups are
cached to keep 500 ms polling off the database.

### Step 4: Migrating a fleet that is already running

Auth is fail-closed, so flipping it on before the EAs send a key stops every copy. Do it
in this order and there is no window where trades are missed:

1. **Recompile and re-attach the EAs first**, with `API_KEY` filled in. Old backends
   ignore the extra header, so the fleet keeps working exactly as before.
2. **Then deploy this backend** with `WWA_AUTH_MODE=enforce` (the default).

If you must deploy the backend first, set `WWA_AUTH_MODE=warn` in
`/opt/tradesync/tradesync.env` and restart. Unauthenticated requests are then allowed and
logged loudly — watch `journalctl -u tradesync -f` until nothing warns, then flip back to
`enforce`. `warn` is a migration setting, not a resting state; `/health` reports the
service as `degraded` while it is on.

### Step 5: Verify

```bash
curl https://sync.example.com/health
# {"status":"ok","database":"ok","auth_mode":"enforce"}

curl -H "X-API-Key: <admin key>" https://sync.example.com/admin/status
```

Then open `https://sync.example.com/` in a browser. The page will prompt once for the
`dashboard` key and remember it; click the **Live Sync** indicator to forget it.

### Step 6: Name the fleet

Until this is done the system knows `Slv_3` and nothing else — not which firm, not which
login, not which rules apply. **Nodes register themselves the first time they sync**, so
you bind an already-listed node rather than typing its name in.

```bash
cd /opt/tradesync   # commands below: A=./venv/bin/python; or use the web UI at /

# 1. Firms. Import the shared numbers straight from the simulator's own YAML so
#    the live rules and the model's cannot drift.
./venv/bin/python -m wwa.live.fleetctl firm import --dir ./wwa/config/firms      # scp wwa/config/firms/*.yaml here

# 2. The rules that actually fail evaluations, none of which are in that YAML.
./venv/bin/python -m wwa.live.fleetctl firm set --firm wwa \
        --daily-loss-pct 5 --min-trading-days 3 --drawdown-is-trailing 0 \
        --eval-fee-refundable 1 --copy-trading-allowed 0 --terms-reviewed-at 2026-08-07
./venv/bin/python -m wwa.live.fleetctl firm list      # prints what is still unset

# 3. Accounts. --charge-fee also books the eval fee into the cash ledger.
./venv/bin/python -m wwa.live.fleetctl account add --firm wwa --login 5100234 \
        --server FTMO-Server --label "FTMO 100k #1" --phase eval1 --charge-fee

# 4. Bind terminal to account. Backfills that node's existing executions and
#    snapshots, and seeds the account's balance from its latest telemetry.
./venv/bin/python -m wwa.live.fleetctl node list
./venv/bin/python -m wwa.live.fleetctl node bind --node Slv_1 --account 1

# 5. The bankroll. It does NOT come from MT5 -- fees and payouts are card and
#    bank movement, and they are the denominator of every ROI figure.
./venv/bin/python -m wwa.live.fleetctl cash add --kind payout --amount 3000 --account 1 --reference "wire 8812"
./venv/bin/python -m wwa.live.fleetctl bankroll
./venv/bin/python -m wwa.live.fleetctl account list
```

`account list` shows, per account, the distance in dollars to its **target**, its **fail
line** and its **daily loss limit**, computed from that firm's own numbers:

```
id  label            firm   phase     balance   to target    to fail   to daily  node    status
1   FTMO 100k #1     wwa    eval1     100,120      +9,880    +10,120     +5,120  Slv_1   online  days 1/3
```

A `-` in those columns means the firm has not declared that rule — which is not the same
as no room left, and is why it is not rendered as zero.

> **Binding refuses a second terminal on one account** unless you pass `--force`. Two
> terminals on one account double every trade.

> **The live-only firm rules cannot go in `wwa/config/firms/*.yaml`.** `presets._build`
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
./venv/bin/python -m wwa.live.fleetctl policy import --file ./wwa/config/defaults.yaml

# 2. Seat the accounts. Each gets the longest-empty seat, that seat's duty
#    offset, and a first-trade sequence one ladder rung per seat index.
for i in 1 2 3 4 5; do ./venv/bin/python -m wwa.live.fleetctl seat --account $i --phase eval1; done
./venv/bin/python -m wwa.live.fleetctl policy show

# 3. From the first signal on, the slaves get only what the router gives them.
#    This is how you check it is giving them the right thing: ~10% is the
#    Revolving Door, ~23% means the fleet has collapsed into one account.
./venv/bin/python -m wwa.live.fleetctl overlap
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
./venv/bin/python -m wwa.live.fleetctl promote --account 2 --to eval2 --evidence "email 2026-08-09"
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

**Open `https://<your-box>/` and paste a `dashboard`-role key.** Everything below can
be done from there — the CLI and the page call the same functions in `control.py`, so
neither is "the real one".

| tab | what it is for |
|---|---|
| 🏦 **Fleet** | every account with its distance to target, fail line and daily limit; the forms that **add an account you bought**, **bind a terminal** to it and **give it a seat**; promote and close |
| 🪜 **Pipeline & Ladder** | the **live rotation calendar** — one row per seat, one cell per trade, three level bands — the seats/rung/duty editor, **Simulate trades**, and the overlap metrics |
| 🛡 **Safety** | open alerts and reconciliation drift — broker balance against ours |
| 💵 **Money** | bankroll, and payouts from request to received |
| 🖥 **Terminals & Trades** | the original per-terminal view: balances, equity, and which slave copied which master ticket |

Two things worth knowing about that page:

- **The rotation calendar is not a second chart.** The server builds the Vega-Lite spec
  with the same `wwa.viz.calendar.rotation_calendar` the simulator's own dashboard uses,
  over `LiveView`, and the browser only renders it. A change to the model's chart changes
  this one. It needs Vega from a CDN, so the *browser* needs outbound internet; if it
  cannot reach it the tab says so instead of showing an empty panel.
- **It redraws on events, not on a timer.** `/live/version` is three counters — signals,
  executions and closes, open alerts — and the page refetches only when one moves. An
  open position's floating P&L updates on the fast 2-second poll; an SL or TP hit changes
  a close count, so the calendar and the balances redraw then.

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

$A -m wwa.live.fleetctl alerts          # anything the reconciler found, most severe first
$A -m wwa.live.fleetctl account list    # distance to target / fail line / daily limit, per account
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
| you buy an evaluation | `fleetctl.py account add --firm wwa --login … --charge-fee` | `--charge-fee` books the fee, which is the ROI denominator |
| one account must stop | `fleetctl.py lock --account 3 --reason "firm review"` | Routing skips it; the rest of the fleet is untouched |
| everything must stop | `POST /admin/halt` | Persisted — survives a restart, and only you clear it |

### Each week

```bash
$A -m wwa.live.fleetctl overlap          # is the fleet still revolving, or collapsing into one account
$A -m wwa.live.fleetctl recon --limit 20 # broker versus our record, worst drift first
$A -m wwa.live.fleetctl bankroll         # fees out, payouts in — the only real money figure
$A -m wwa.live.fleetctl audit --limit 20 # every override, and who made it
```

**`overlap` is the one to watch.** It is the number the whole architecture exists to hold
down; if it climbs toward 1.0 you are running one account with extra fees.

### Each month, or after ~200 trades

Feed the record back into the model, so the trader it simulates is *you* rather than one of
the field guide's five illustrations:

```bash
# on your machine, with tradesync.db copied down from /var/backups/tradesync
python tools/calibrate_live.py                # report + Wilson 95% interval
python tools/calibrate_live.py --write        # writes wwa/config/profiles/live.yaml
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

### Step 1: Allow WebRequest
1. In MT5, go to **Tools → Options → Expert Advisors**.
2. Check **"Allow WebRequest for listed URL"**.
3. Add your API base URL, e.g. `https://sync.example.com`.

### Step 2: Attach to Chart
1. Drag `Trade_Copier\Trade_M` onto **any chart**.
2. Set the inputs:
   - `MASTER_ID`: Unique name for the dashboard (e.g., `Master_FTMO`).
   - `API_URL`: your API base URL.
   - `API_KEY`: **required** — the `master`-role key from `keys.py add`.
     The `node` you pass to `keys.py` should match `MASTER_ID` so the logs line up.
3. Check **"Allow Algo Trading"** and click OK.

---

## Slave EA Setup

### Step 1: Configuration
Just like the Master, drag `Trade_S` onto any chart and allow WebRequests to the API URL.

### Slave EA Inputs
| Input | Default | Description |
|-------|---------|-------------|
| `API_URL` | `https://sync.example.com` | Command Center URL |
| `SLAVE_ID` | `Slave_01` | **CRITICAL:** Unique ID for the dashboard |
| `API_KEY` | *(empty)* | **REQUIRED:** this node's `slave`-role key. One key per slave — a shared key cannot be revoked for one terminal. |
| `POLL_INTERVAL_MS` | `500` | How often to check for signals |
| `MASTER_ACCOUNT_SIZE`| `200000`| Used to calculate base lot scaling |
| `SLAVE_ACCOUNT_SIZE` | `100000`| Used to calculate base lot scaling and sent as dashboard initial balance baseline |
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
- **Lot Scaling:** `(Slave Size / Master Size) * Master Lots * Random(1 ± LotVariance)`
- **Delays:** Randomly queues entry between Min and Max ms inputs.
- **Stop Levels:** SL and TP are randomly offset by up to `VARIANCE_PIPS`.

---

## API Reference

Every endpoint below requires `X-API-Key`. The **role** column is the minimum role;
`admin` may call anything, so a locked-out operator can always drive the system by hand.

### Telemetry Endpoints
| endpoint | role | purpose |
|---|---|---|
| `POST /master/sync` | master | Master account equity + physical master trades |
| `POST /slaves/sync` | slave | Slave account equity + all terminal trades |
| `GET /dashboard/data` | dashboard | Hydrates the frontend UI (now also returns `risk`) |
| `GET /slaves/recovery/{slave_id}` | slave | Ticket mapping, to survive an MT5 crash |

### Signal Endpoints
| endpoint | role | purpose |
|---|---|---|
| `POST /trades/open` | master | Push new market execution |
| `POST /trades/modify` | master | Update sl/tp |
| `POST /trades/close` | master | Terminate active trades |
| `GET /trades/active` | slave | Fetched by slaves to build processing queues |
| `/orders/place` · `/modify` · `/delete` · `/triggered` | master | Pending orders |
| `GET /orders/pending` | slave | Pending orders for the slave queue |

### Telegram Endpoints
`/telegram/signal` · `/pending` · `/trade_result` · `/close` · `/breakeven` ·
`/force_entry` require **master**. `/telegram/status` accepts master or dashboard.
**`/telegram/reset_risk` requires admin** — it is the one call that can un-stop a stopped
system, and it used to be open to the internet.

### The trade record (Phase 1)
| endpoint | role | purpose |
|---|---|---|
| `POST /executions/closed` | slave | Exact close data from a terminal's deal history |
| `GET /executions/history` | dashboard | Closed trades, newest first. `?slave_id=` `?limit=` |
| `GET /stats` | dashboard | Live win rate, net P&L and R per trade, per account and fleet |

**`slave_trades` is a cache; `execution` is the record.** The cache holds what is open right
now and is truncated and rewritten on every sync — correct for a cache, and what the
dashboard draws. The record is append-only and is what `/slaves/recovery` reads, which is
why a sync arriving during an MT5 reconnect can no longer destroy the ticket mapping.

**Closes are recorded two ways, and `close_source` says which.** `reported` means the
terminal sent us the deal, so the close price, commission and swap are exact. `inferred`
means the position stopped appearing in telemetry for `WWA_CLOSE_GRACE_SECONDS` (default
20) and the server closed it at its last known floating profit — approximate, with no
commission or swap. An exact report always upgrades an inference. `/stats` returns
`reported_share` so a figure built mostly from inferences reads as the estimate it is.

**Phase 1 needs no EA change to work.** The existing `/slaves/sync` payload already carries
everything an execution row needs, so an old fleet still produces a complete history — just
an approximate one. Updating `Trade_S.mq5` adds the exact numbers and the R multiple.

### Identity (Phase 2)
| endpoint | role | purpose |
|---|---|---|
| `GET /fleet` | dashboard | Every account with its firm, node, headroom and realised P&L. `?include_closed=true` |
| `GET /bankroll` | dashboard | Fees out, payouts in, net, ROI |

`GET /fleet` is read-only. **Phase 4 is where anything acts on headroom** — nothing stops
routing to an account near its fail line yet.

`/bankroll` is deliberately not the simulator's `net_equity`, which double-counts every
payout (it lands in the bankroll *and* in the locked total) and is not a cash figure.

### Routing (Phase 3)
| endpoint | role | purpose |
|---|---|---|
| `GET /routing/recent` | dashboard | The last N signals with every account's verdict — skips included |
| `GET /routing/overlap` | dashboard | Pairwise overlap, effective accounts, trades per account |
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
python fleetctl.py account add --firm wwa --login 5100234 --server FTMO-Server --risk 0.5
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

- **`MASTER_ACCOUNT_SIZE` / `SLAVE_ACCOUNT_SIZE` on the slave EA are now a fallback only.**
  A trade with no stop loss cannot be sized from risk — there is no distance to divide by —
  so those two still scale it. Every other trade ignores them.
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
| endpoint | role | purpose |
|---|---|---|
| `GET /alerts` | dashboard | Live conditions, most severe first. `?severity=` `?include_cleared=` |
| `GET /reconciliation` | dashboard | Broker versus our record, per account |
| `POST /admin/lock` · `/admin/unlock` | admin | Stop / resume routing to **one** account |
| `GET /audit` | admin | Every override, and who made it |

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
./venv/bin/python -m wwa.live.fleetctl alerts -v
./venv/bin/python -m wwa.live.fleetctl recon --account 1
./venv/bin/python -m wwa.live.fleetctl lock --account 3 --reason "firm emailed a warning"
./venv/bin/python -m wwa.live.fleetctl audit
```

#### Payouts are not money until they arrive

The simulator locks profit instantly and adds it to the bankroll on the same step. Reality
has a request, a wait of days, a fee and the possibility of denial — so the bankroll moves
only on receipt:

```bash
./venv/bin/python -m wwa.live.fleetctl payout request --account 1 --amount 3000
./venv/bin/python -m wwa.live.fleetctl payout receive --payout 1 --fee 25 --reference "wire 8812"
./venv/bin/python -m wwa.live.fleetctl payout deny    --payout 2 --reason "consistency rule"
```

#### Alerts to Telegram

Optional and fail-soft — unset, alerts are still recorded, just not pushed. Standard
library only, sent on a daemon thread with a 5-second timeout, and never able to raise into
a request.

```bash
# in /opt/tradesync/tradesync.env
WWA_TELEGRAM_BOT_TOKEN=123456:AA...
WWA_TELEGRAM_CHAT_ID=-1001234567890
WWA_NOTIFY_MIN_SEVERITY=warn      # info | warn | critical
```

Only the *first* sighting of a condition is pushed. A condition that persists for an hour
is one alert seen 720 times, not 720 alerts — re-notifying every five seconds is how a real
alert gets muted.

`GET /health` stays public for an uptime monitor and now reports `critical_alerts` and
`halted` — counts and a flag, never which account or why.

### Operations
| endpoint | role | purpose |
|---|---|---|
| `GET /health` | *(public)* | Uptime probe. Says up/down and the auth mode, nothing about the fleet. |
| `GET /admin/status` | admin | Risk state, row counts, live keys |
| `POST /admin/halt` | admin | Trip the kill switch. **Persisted — survives a restart.** |
| `POST /admin/unhalt` | admin | Clear it |

**`/admin/reset` and `/admin/db` are deleted.** The first truncated all six tables of a
live fleet on one unauthenticated POST; the second rendered the whole database to anyone
who asked, interpolating row values into HTML with no escaping. Use `sqlite3` over SSH.

---

## Troubleshooting

- **`AUTH FAILED (HTTP 401)` in the MT5 log**
  The EA's `API_KEY` input is empty or the key was revoked. Mint a new one
  (`python -m wwa.live.keys add --node <ID> --role <master|slave>`) and paste it into the input.
  401 means the key was not recognised; **403** means it was, but the role is wrong — a
  `slave` key cannot post signals and a `master` key cannot poll them.
- **Dashboard shows "Auth failed"**
  The stored browser key is wrong or revoked; it has been cleared. Reload and paste a
  valid `dashboard`-role key.
- **Everything 401s right after a deploy**
  The EAs have not been updated with keys yet. Set `WWA_AUTH_MODE=warn` in
  `/opt/tradesync/tradesync.env`, `systemctl restart tradesync`, update the EAs, then set
  it back to `enforce`. See [Step 4](#step-4-migrating-a-fleet-that-is-already-running).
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
