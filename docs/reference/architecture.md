# Architecture

Every component of the Funding Factory, every boundary between them, and every
flow that crosses one — drawn.

This is the map, not the rationale. **[`CLAUDE.md`](../../CLAUDE.md) is the
long-form why** behind each decision here, and where the two disagree, that
file is the one kept current against the live box. Each section below ends with
a pointer to the code that implements it, so a diagram can always be checked
against the thing it describes.

**Contents**

1. [System context](#1-system-context) — the hosts, the runtimes, the wire
2. [Repository map](#2-repository-map) — the packages, and which may import which
3. [Deployment topology](#3-deployment-topology) — what ships where
4. [The auth boundary](#4-the-auth-boundary) — two credentials, split by owner
5. [Copier: one master trade, end to end](#5-copier-one-master-trade-end-to-end)
6. [The router's gate order](#6-the-routers-gate-order)
7. [Hedge factory: one stage](#7-hedge-factory-one-stage)
8. [The two state machines](#8-the-two-state-machines)
9. [The guards](#9-the-guards) — what stops the fleet, and what tells you
10. [The database](#10-the-database) — 36 tables, four families
11. [The simulator](#11-the-simulator) — and how it draws the live fleet
12. [Tests and checks](#12-tests-and-checks)

---

## 1. System context

Three hosts, four runtimes. The one thing to hold on to: **`MetaTrader5` is a
Windows-only package that binds a process to exactly one terminal for its
lifetime.** Every structural decision below follows from that sentence.

```mermaid
flowchart TB
    subgraph TRADER["THE TRADER"]
        laptop["Master MT5 terminal<br/>wherever the trader is<br/><b>Trade_M.mq5</b>"]
    end

    subgraph VPS["CONTROL HOST — Linux, Python 3.12"]
        direction TB
        caddy["Caddy<br/>TLS + the auth boundary"]
        api["<b>tradesync.live.api</b><br/>FastAPI under uvicorn<br/>systemd: tradesync.service"]
        db[("<b>tradesync.db</b><br/>SQLite, WAL, schema v44")]
        timers["systemd timers<br/>news · digest · backup · heal"]
        page["Control centre<br/>live/web/index.html"]
        caddy --> api
        api <--> db
        timers --> db
        caddy --> page
        page -. "polls every 2s" .-> api
    end

    subgraph WINE["AGENT HOST — same box, Wine, Windows Python 3.11"]
        direction TB
        mtm["MT5-M · master<br/>Trade_M + SessionsStrategy"]
        mt1["MT5-1 · FundedNext prop<br/><b>Trade_S.mq5</b>"]
        mt2["MT5-2 · Exness hedge<br/><b>NO EA — by design</b>"]
        aprop["prop_hedge --role prop<br/>READ ONLY"]
        ahedge["prop_hedge --role hedge<br/>places the mirror"]
        mt1 --- aprop
        mt2 --- ahedge
    end

    laptop -- "POST /trades/* /orders/* /master/sync<br/>master key, over TLS" --> caddy
    mtm -- "same routes, loopback" --> api
    mt1 -- "GET /trades/active /orders/pending<br/>POST /slaves/sync — loopback only" --> api
    aprop -- "POST /factory/heartbeat, prop facts" --> api
    api -- "the mandate: K, lots_per_prop_lot" --> ahedge
    aprop == "the fill, over the direct bus<br/>~80ms in local mode" ==> ahedge

    classDef ro fill:#e8f0fe,stroke:#4a6fa5
    classDef danger fill:#fdecea,stroke:#b3261e
    class aprop,mt1 ro
    class mt2 danger
```

Two things this diagram is asserting, both of which were bugs first:

- **The prop side is read-only by construction**, not by convention. Every
  write path in `mt5/session.py`'s `ReadOnly` session raises in-process before
  it can reach a broker, and the terminal is logged in with the firm's
  **investor** password as the second layer.
- **MT5-2 carries no EA and that is correct.** The hedge agent is Python
  driving MT5 through the `MetaTrader5` package, not an expert on a chart. A
  missing `Expert=` line in its `startup.ini` has been read as a fault once, on
  2026-11-20, and "fixing" it attached `Trade_S` to the hedge broker. There are
  six `MT5-*` directories on the box and only three terminals in use; `MT5-3`,
  `MT5-4` and `MT5-5` are parked leftovers from when the ladder ran five
  evaluations.

> Code: [`src/tradesync/live/api.py`](../../src/tradesync/live/api.py),
> [`src/prop_hedge/__main__.py`](../../src/prop_hedge/__main__.py),
> [`src/tradesync/live/mt5.sh`](../../src/tradesync/live/mt5.sh)

---

## 2. Repository map

One repository, three parts. The arrows are **import direction**, and three of
them are rules rather than observations.

```mermaid
flowchart TB
    subgraph AGENT["src/prop_hedge — THE AGENT · Windows"]
        direction TB
        pmain["__main__.py<br/>setup_gui.py"]
        pcore["<b>core/</b><br/>config · events · mandate<br/>sizing · standing · store<br/>supervisor"]
        pbus["bus/<br/>http · direct · base"]
        proles["roles/<br/>prop · hedge"]
        pmt5["mt5/<br/>session · fakes"]
        pgui["gui/<br/>theme · widgets<br/>system · app"]
        pmain --> pcore
        pmain --> proles
        proles --> pcore
        proles --> pmt5
        proles --> pbus
        pbus --> pcore
        pgui --> pcore
    end

    subgraph CONTROL["src/tradesync/live — THE CONTROL PLANE · Linux"]
        direction TB
        entry["<b>api.py</b> · fleetctl.py<br/>db.py · schema.py"]
        copier["<b>copier/</b><br/>router · control · fleet<br/>executions · views · rehearse<br/>wiring · seating_bridge"]
        hedge["<b>hedge/</b><br/>factory · hedger"]
        guards["<b>guards/</b><br/>safety · news · notify"]
        routes["<b>routes/</b><br/>auth · control_api<br/>factory_api"]
        web["web/<br/>index.html · css/ · js/"]
        entry --> copier
        entry --> hedge
        entry --> guards
        entry --> routes
        routes --> copier
        routes --> hedge
        copier --> guards
        hedge --> guards
        entry -.serves.-> web
    end

    subgraph SIM["src/tradesync — THE SIMULATOR · Linux"]
        direction TB
        models["<b>models/</b><br/>enums · config · account<br/>slot · events · presets"]
        engine["<b>engine/</b><br/>market · seating · pipeline<br/>simulator · views"]
        store["store/<br/>ledger · live"]
        viz["viz/<br/>calendar · charts · palette"]
        app["app/<br/>controls · dashboard"]
        cli["cli/main.py"]
        cfg["config/<br/>defaults · regimes<br/>profiles/ · firms/"]
        cfg --> models
        engine --> models
        store --> engine
        viz --> models
        app --> engine
        app --> viz
        app --> store
        cli --> engine
    end

    paths["tradesync/paths.py<br/>where non-code files live"]
    storage[("storage/<br/>simulator.db<br/>live/tradesync.db<br/>snapshots/")]
    paths --> storage
    store --> paths
    entry --> paths

    copier -. "THE ONE CROSSING<br/>seating_bridge.py" .-> engine
    AGENT x-. "MUST NOT IMPORT<br/>— they talk over HTTP" .-x CONTROL
    engine x-. "MUST NOT IMPORT viz" .-x viz
```

The three rules, and what each buys:

| rule | why | enforced by |
|---|---|---|
| `prop_hedge` and `tradesync` **never import each other** | `MetaTrader5` is Windows-only and numpy has no business on a box that places orders. They talk over HTTP and always did — which is why merging two repositories into one rewired nothing. | CI installs the agent alone and asserts numpy, pandas and altair are **absent** |
| **nothing in `engine` may import `viz`** | the model stays usable without Plotly, Altair or Streamlit | `checks/parity.py`, and the direction is one-way all the way down: `models` imports nothing of ours |
| `copier/seating_bridge.py` is the **only** crossing | so the live router cannot reimplement the seating rules — one set of rules, one implementation | the file's own docstring, and `checks/livecheck.py` |

Around the two packages:

```mermaid
flowchart LR
    root["<b>root</b><br/>tasks.py · Makefile<br/>dashboard.py · serve.py<br/>simulate.py · fleetctl.py<br/>conftest.py"]
    checks["<b>checks/</b> — 10 suites<br/>parity · grid · doctrine · store<br/>app · css · livecheck<br/>controlcheck · factorycheck<br/>hedgeparity"]
    tests["<b>tests/</b><br/>agent/ — 15 files vs fakes<br/>suites/ — the adopters"]
    ops["<b>ops/</b><br/>5 recurring tools<br/>+ migrations/ — 15 spent one-offs"]
    mql5["<b>mql5/</b><br/>copier/ — Trade_M, Trade_S<br/>tester/ — self-contained"]
    docs["<b>docs/</b><br/>guide/ plans/<br/>audits/ reference/"]
    deploy["<b>deploy/</b> install_vps.sh<br/><b>desktop/</b> the .bat launchers<br/><b>agents/</b> prop.yaml, hedge.yaml"]
    src["<b>src/</b><br/>prop_hedge + tradesync"]

    root --> src
    tests --> checks
    tests --> src
    checks --> src
    ops --> src
    deploy --> src
    mql5 -. "no Python imports —<br/>compiled by MetaEditor" .-> src
    docs -. describes .-> src
```

Two notes on this half:

- **`mql5/tester/` is one self-contained unit and must stay siblings.**
  `PropHedgeSimulator.mq5` includes `"Include/..."` relative to itself and
  `Scripts/Validate_PortfolioMath.mq5` includes `"../Include/..."` — that is the
  compiler's requirement, which is why this is *not* the
  `{experts,include,scripts}` split MT5's own data folder uses.
  `mql5/copier/` includes nothing and so moved freely.
- **`ops/` is three kinds of thing and says which.** Five recurring tools at the
  top; `ops/migrations/` holds fifteen dated one-offs already applied to the
  live database, kept as the record of what was done to the money rather than as
  anything to run again.

> Code: [`pyproject.toml`](../../pyproject.toml) (package discovery from `src/`,
> and the `agent` / `control` / `dev` extras),
> [`src/tradesync/paths.py`](../../src/tradesync/paths.py)

---

## 3. Deployment topology

**Deployment is per-part, never per-repository.** Two scripts, two trees, and
neither one ships the checkout.

```mermaid
flowchart TB
    subgraph DEV["DEV BOX — Windows"]
        repo["the checkout"]
        push["src/tradesync/live/<b>push.ps1</b><br/>pack · upload · verify<br/>refuses an archive holding<br/>tradesync.db or a .env"]
        inst["<b>deploy/install_vps.sh</b><br/>copies ONLY src/prop_hedge"]
        repo --> push
        repo --> inst
    end

    subgraph HOST["CONTROL HOST — one Linux box"]
        direction TB

        subgraph CP["the control plane"]
            opt["/opt/tradesync/<br/>tradesync/ · venv/<br/><b>tradesync.env</b> — survives a redeploy"]
            dsh["live/<b>deploy.sh</b><br/>venv · systemd · Caddy · ufw · backups"]
            units1["tradesync.service<br/>tradesync-news.timer · 30min<br/>tradesync-digest.timer · hourly<br/>tradesync-backup.timer<br/>tradesync-heal.timer · 2min"]
            dsh --> opt
            dsh --> units1
        end

        subgraph AG["the agent, inside the Wine prefix"]
            app["drive_c/FundingFactory in the Wine prefix<br/>= C: FundingFactory to the agent<br/><b>no src/ level here</b>"]
            secret["/opt/prop_hedge/prop_hedge.env<br/>OUTSIDE the app tree,<br/>so a redeploy cannot take it"]
            units2["prop-hedge-prop.service<br/>prop-hedge-hedge.service<br/>prop-hedge-heal.timer"]
            fcli["/usr/local/bin/<b>factory</b><br/>status start stop logs<br/>go off heal doctor gui"]
            fcli --> units2
        end

        subgraph TERM["the terminals"]
            msh["live/<b>mt5.sh</b> → /usr/local/bin/mt5<br/>launch · status · ea · heal<br/>savetemplate · setpass"]
            units3["mt5-display.service — Xvfb<br/>mt5-fleet.service — ALL='1 2 3 4 5 M'"]
            tmpl["/opt/tradesync/mt5-templates/N/*.chr<br/>outside the package, so a<br/>redeploy cannot take it"]
            msh --> units3
            msh --> tmpl
        end

        nr["/etc/needrestart/conf.d/<br/>90-tradesync-fleet.conf<br/><b>nothing bounces itself</b>"]
    end

    push -- "tar the tradesync dir by name" --> dsh
    inst --> app
    inst --> secret
    inst --> units2
    inst --> fcli
    dsh --> msh
    dsh --> nr
    dsh --> units1
```

Three details that are each a scar:

- **`C:\FundingFactory` must not gain a `src/` level.** Only the repository has
  one; `install_vps.sh` flattens it on the way in.
- **Secrets live outside the tree they serve.** `tradesync.env` survives a
  control-plane redeploy, `prop_hedge.env` sits in `/opt/prop_hedge`, and the
  chart templates sit in `/opt/tradesync/mt5-templates` — all three for the same
  reason: a redeploy stages and swaps a tree, so anything inside it is
  replaceable by definition.
- **`needrestart` may no longer restart anything here.**
  `apt-daily-upgrade.timer` is Ubuntu stock with a 60-minute random delay; on
  1 and 2 September it swept up `mt5-display` / `mt5-fleet` / `mt5-view` at
  06:03 and 06:53 respectively, the terminals came back and dropped their
  experts, and **a removed expert never retries**. Upgrades still install;
  nothing bounces itself.

> Code: [`src/tradesync/live/push.ps1`](../../src/tradesync/live/push.ps1),
> [`src/tradesync/live/deploy.sh`](../../src/tradesync/live/deploy.sh),
> [`src/tradesync/live/mt5.sh`](../../src/tradesync/live/mt5.sh),
> [`deploy/install_vps.sh`](../../deploy/install_vps.sh).
> Runbooks: [`deploy_hostinger.md`](../guide/deploy_hostinger.md),
> [`agents_on_the_vps.md`](../guide/agents_on_the_vps.md)

---

## 4. The auth boundary

**Two credentials, one per thing reachable from off the box** — and the matcher
in Caddy is split **by owner, not by prefix**, because `/trades/*` cannot be one
rule: the master POSTs `/trades/open` while the slaves GET `/trades/active`.

```mermaid
flowchart LR
    subgraph OUT["off the box"]
        master["the master terminal<br/>wherever the trader is"]
        browser["a browser"]
        world["everything else"]
    end

    caddy{"<b>Caddy</b><br/>TLS + the matcher"}

    subgraph PUB1["master key — TRADESYNC_MASTER_KEY"]
        r1["POST /trades/open · /trades/modify · /trades/close<br/>POST /orders/* · /master/sync"]
    end
    subgraph PUB2["dashboard key — TRADESYNC_DASHBOARD_KEY"]
        r2["the page · /control/* · /factory/*<br/>/admin/* · /live/* · /dashboard/data"]
    end
    subgraph LOOP["403 through the domain — LOOPBACK ONLY"]
        r3["GET /trades/active · /orders/pending<br/>POST /slaves/sync · /executions/closed<br/>/telegram/* — an INBOUND signal source"]
    end

    master --> caddy
    browser --> caddy
    world --> caddy
    caddy --> PUB1
    caddy --> PUB2
    caddy -- "403" --x LOOP

    slaves["the slave terminals<br/>and the agents<br/>on this same box"] -- "http://127.0.0.1:8080" --> LOOP

    classDef no fill:#fdecea,stroke:#b3261e
    class LOOP no
```

Why two and not one:

- The slave terminals run on the **same box** as the API, so a per-node key
  would authenticate a loopback call to itself. The old per-node key table —
  four roles, SHA-256 hashes, a bootstrap key on disk, an `API_KEY` input on
  every EA — cost six secrets to mint and re-issue on every rebuild and bought
  nothing. Schema **v9** drops it.
- The **master moved off the VPS**, so its routes have to answer the public
  domain. It is deliberately *not* the dashboard key: that one halts the fleet,
  promotes accounts and resets the database, and it has no business in an MT5
  input on a laptop. The dashboard key *is* accepted on the master routes, so
  `checks/`, the rehearsal and `curl` can exercise the wire without the master
  key spreading further than the terminal that needs it.
- **An EA still says who it is, in `X-Node-Id` — that is identity, not
  authentication.** `/trades/active` routes per account, so removing keys
  without replacing that would have silently turned the fleet back into
  `copy-all`. An unknown node id routes to *nothing*, which is the safe
  direction.

A new endpoint therefore has to be **classified deliberately** instead of
inheriting a prefix's answer by accident. `/health` reports `dashboard_auth`
and `master_auth`, and goes `degraded` when either is unset.

> Code: [`src/tradesync/live/routes/auth.py`](../../src/tradesync/live/routes/auth.py),
> the matcher in [`deploy.sh`](../../src/tradesync/live/deploy.sh).
> Asserted by `checks/controlcheck.py` — including that a slave endpoint answers
> with **no key at all**: a fleet "secured" into refusing its own slaves raises
> nothing and simply stops copying.

---

## 5. Copier: one master trade, end to end

The trader places one trade. Here is everything that happens.

```mermaid
sequenceDiagram
    autonumber
    participant M as Master EA<br/>Trade_M
    participant A as api.py
    participant R as copier/router
    participant D as tradesync.db
    participant S as Slave EA<br/>Trade_S
    participant N as guards/notify

    M->>A: POST /trades/open<br/>symbol, side, entry, SL, TP
    A->>D: INSERT signal · seq = next
    A->>R: evaluate(seq, policy, halted, guard)
    Note over R: one verdict per SEATED account,<br/>stopping at the FIRST skip
    R->>D: INSERT routing_decision × N<br/>copy | skip + reason + risk_pct + tp_override
    A->>N: enqueue signal:{id}

    loop every 500 ms
        S->>A: GET /trades/active  (X-Node-Id)
        A->>R: routed_instructions(node)
        R-->>A: {ticket: {risk_pct, tp}}
        A-->>S: only this node's tickets,<br/>tp overwritten if trimmed
    end

    Note over S: sizes from risk_pct and the<br/>stop distance — the master's<br/>lot size is NEVER copied
    S->>S: apply jitter, place the order
    S->>A: POST /slaves/sync  (telemetry, every 5 s)
    A->>D: executions.observe → INSERT execution<br/>backfills master_ticket 0 → real
    A->>A: safety.check_limits + reconcile

    M->>A: POST /trades/close
    A->>D: close the signal
    S->>A: POST /executions/closed  (deal history)
    A->>D: INSERT execution_close · realised P&L
    A->>N: enqueue close:{id}
```

Five things in that sequence are load-bearing, and each was a live incident:

| | |
|---|---|
| **the master's lot size is never copied** | each slave sizes from its own `prop_account.risk_pct` applied to the *master's* entry and stop distance. What crosses the wire is intent. **A trade with no stop loss cannot be sized and is skipped** — the old `SLAVE_ACCOUNT_SIZE / MASTER_ACCOUNT_SIZE` fallback quietly turned an arbitrary demo volume into a real position on a funded account. |
| **`signal.seq` is the keystone, and it is nullable** | the live system counts *signals*, so `on_duty`, `first_activation` and `start_step_for` run live and unmodified. A **pending order takes its seq when it fills** — merely placing a stop order used to consume a step, and cancelling it left that step spent on something that never happened. |
| **a close is absence from BOTH lists, twice running** | a ticket is also absent because it is still a pending *order*. Slave jitter means roughly half the fleet fills **before** the master does, and in that window the EA was killing a position the master had not entered yet — then reopening it. One signal, two entries. |
| **`execution.master_ticket` is the ONLY join** | miss it and the account draws as a *skip on a trade it took and won*. It is backfilled `0 → real`; `real → different-real` is **refused and printed**. |
| **the TTL gates ENTRY, not continued existence** | `routed_instructions` serves a decision once `delivered_at` is set regardless of expiry. Dropping the ticket at TTL told every terminal to flatten a position the master still held. |

> Code: [`src/tradesync/live/api.py`](../../src/tradesync/live/api.py),
> [`copier/router.py`](../../src/tradesync/live/copier/router.py),
> [`copier/executions.py`](../../src/tradesync/live/copier/executions.py),
> [`mql5/copier/Trade_S.mq5`](../../mql5/copier/Trade_S.mq5)

---

## 6. The router's gate order

`evaluate()` returns **one verdict per seated account** and **stops at the first
skip**, so the reason recorded is the first thing that disqualified the account
rather than whichever check happened to run last.

```mermaid
flowchart TD
    start(["a signal at seq N<br/>one pass per seated account"]) --> pol

    pol{"a fleet policy<br/>exists?"} -->|no| nopolicy["<b>NoPolicy</b><br/>/trades/active → 503<br/>fails CLOSED and LOUDLY"]
    pol -->|yes| halted

    halted{"fleet halted?"} -->|yes| s1["skip · halted"]
    halted --> news
    news{"news blackout?"} -->|yes| s2["skip · news_blackout"]
    news --> unbound
    unbound{"a terminal bound?"} -->|no| s3["skip · node_unbound"]
    unbound --> stale
    stale{"terminal reporting?"} -->|no| s4["skip · node_stale"]
    stale --> closed
    closed{"account closed?"} -->|yes| s5["skip · account_closed"]
    closed --> locked
    locked{"routing locked?"} -->|yes| s6["skip · account_locked"]
    locked --> recon
    recon{"reconciled<br/>since boot?"} -->|no| s7["skip · awaiting_reconciliation"]
    recon --> watched
    watched{"a factory lineage<br/>with no prop agent<br/>watching it?"} -->|yes| s8["skip · factory_unwatched"]
    watched --> seated
    seated{"holds a seat?"} -->|no| s9["skip · not_seated"]
    seated --> rung
    rung{"its ladder rung<br/>has come up?"} -->|no| s10["skip · pending_ladder"]
    rung --> duty
    duty{"on duty this seq?<br/>4 ON / 1 OFF per seat"} -->|no| s11["skip · resting"]
    duty --> vol

    vol["<b>computed_volume</b><br/>risk_pct × balance → risk_amount"] --> daily
    daily{"<b>daily_floor</b><br/>room > risk_amount + buffer,<br/>AND above the proximity floor?"} -->|no| s12["skip · daily_loss_lock"]
    daily --> fail
    fail{"room to the fail line?<br/>trim first, then refuse"} -->|no| s13["skip · near_fail_line"]
    fail --> cap
    cap{"fleet risk cap?"} -->|no| s14["skip · fleet_risk_cap"]
    cap --> tp

    tp["<b>trimmed_tp</b><br/>an eval past its target keeps<br/>nothing it wins — cut to the line.<br/>FUNDED IS EXEMPT"] --> copy

    copy(["<b>copy</b> · on_duty<br/>+ risk_pct + tp_override"])

    classDef skipbox fill:#f4f4f4,stroke:#8a8a8a,color:#444
    classDef bad fill:#fdecea,stroke:#b3261e
    classDef good fill:#e6f4ea,stroke:#137333
    class s1,s2,s3,s4,s5,s6,s7,s8,s9,s10,s11,s12,s13,s14 skipbox
    class nopolicy bad
    class copy good
```

Three properties of this chain worth knowing:

- **`computed_volume` sits ABOVE the daily check, and that is a fix.** The
  proximity floor alone was the entire gate and it is blind to size: at 0.95%
  risk against a $1,000 floor it held by $50, and at the policy's 4.5% ceiling
  it would have waved a trade risking $4,500 through with $1,000 of room. The
  gate needs to know how big the next loss can be before deciding whether to
  send it.
- **The daily leg is measured on the WORSE of balance and equity.** Every firm
  that publishes a daily rule counts floating P&L against it; on balance alone
  our figure read healthier than the firm's for exactly as long as a position
  stayed open — which is the whole window in which the decision to send another
  one gets made.
- **There is no `shadow` mode and no switch.** Routing is unconditional. It
  shipped behind a `dispatch_mode` meta key defaulting to `shadow`, which meant
  a fleet nobody switched over was running `copy-all` while the operator read
  "Revolving Door" on every other screen. **A default is a decision.** Schema
  **v7** deletes the row, and `checks/controlcheck.py` asserts nothing
  downstream reports a `mode` — a `mode` field is how a switch grows back.

`forecast()` is `route()` **without the INSERT** — same policy, same `evaluate`,
same fleet cap — which is what feeds the calendar's ghost column and is why the
ghost cannot drift from the real decision.

> Code: [`copier/router.py`](../../src/tradesync/live/copier/router.py)
> (`evaluate`, `daily_floor`, `trimmed_tp`, `routed_instructions`)

---

## 7. Hedge factory: one stage

The other half of `live/`, sharing the database and nothing else. The question
it answers: *a prop challenge costs money and most of them fail — can the
failure be paid for by a mirror position on a personal account?*

```mermaid
sequenceDiagram
    autonumber
    participant O as operator
    participant H as hedge/hedger<br/>on the control host
    participant D as tradesync.db
    participant P as agent · role prop<br/>MT5-1, READ ONLY
    participant G as agent · role hedge<br/>MT5-2, Exness

    O->>H: start_stage(account, eval1, sunk)
    Note over H: K = sunk ÷ (MLL% − friction allowance)<br/>FROZEN for the stage
    H->>D: INSERT hedge_stage · K, lots_per_prop_lot, entry_balance

    G->>H: GET /factory/mandate
    H-->>G: lineage, stage, lots_per_prop_lot, version
    Note over G: the agent APPLIES the mandate<br/>and never derives one

    loop every 50 ms in local mode
        P->>P: diff the WHOLE position set
        P->>G: the fill, over the direct bus
        G->>G: hedge_lots = prop_lots × lots_per_prop_lot
        G->>G: place the mirror on Exness
        G->>H: POST /factory/events · the pair
        H->>D: INSERT hedge_position · pending → open
    end

    P->>G: the prop position closed
    G->>G: close the mirror
    G->>H: the round turn
    H->>D: UPDATE hedge_position · closed, realised_pnl, exec_cost

    O->>H: close_stage — passed | failed
    H->>D: settle hedge_stage, book the fee to bankroll
    H->>H: <b>Friction.observe_stage_result</b><br/>what the hedge ACTUALLY returned<br/>vs what K promised
    Note over H: the next stage's K is sized<br/>from the measurement, not a parts list
```

Four rules that must not be relaxed:

- **K is frozen for a stage, and it is the server's.** `K = sunk / (MLL% −
  friction allowance)`, recomputed only at a stage boundary. The agent applies
  `lots_per_prop_lot = K × 100 / starting_balance` and never derives a size.
  **Over-hedging is the dangerous direction**: a full max-loss would then pay
  out *more* than was sunk, which makes failing the challenge profitable.
- **The friction allowance is measured from the OUTCOME, not from the parts.**
  `lambda_exec` is commission and swap, `lambda_basis` is the gap between the
  two entry fills — and neither prices the *exit*, which crosses the spread
  again. Over six live stages the parts model allowed 0.23 points of the 9 and
  the hedge paid 0.53: a 94% recovery of an arithmetic that promises 100%, and
  −$478.88 of real money. A stage with a REFUSAL is inadmissible, because
  unhedged prop movement sits in the denominator.
- **Never pin a lineage.** A pinned `lineage_id` goes stale the moment a
  challenge settles and the next one opens. `mandate.refresh` falls back to
  whichever lineage is active and logs the substitution at WARNING — but the
  fallback is not meant to be the normal path, and that warning is the only sign
  it happened. `auto` says so outright.
- **A fee is a bankroll expense, always.** Never the float, never refused for
  being short, never refunded by deleting the lineage — a delete *detaches* the
  fee rather than destroying it.

And one thing the diagram makes easy to misread: **`hedge_stage.hedge_pnl` is
GROSS**, with `exec_cost` a separate column on the same row.
`fleet.bankroll` and `hedge_position` work in NET. Mixing the two conventions is
a silent few percent.

> Code: [`hedge/hedger.py`](../../src/tradesync/live/hedge/hedger.py),
> [`hedge/factory.py`](../../src/tradesync/live/hedge/factory.py),
> [`routes/factory_api.py`](../../src/tradesync/live/routes/factory_api.py),
> [`src/prop_hedge/core/mandate.py`](../../src/prop_hedge/core/mandate.py).
> Reference: [`funding_factory_reference.md`](../guide/funding_factory_reference.md)

---

## 8. The two state machines

### A lineage walks the ladder

```mermaid
stateDiagram-v2
    [*] --> eval1 : the fee is paid
    eval1 --> eval2 : passed — K recomputed
    eval1 --> [*] : failed — the hedge pays the sunk cost
    eval2 --> funded : passed — K recomputed
    eval2 --> [*] : failed
    funded --> funded : payout locked, balance resets,<br/>keeps trading
    funded --> [*] : failed

    note right of eval1
        K is frozen WITHIN a stage
        and recomputed only here,
        at a boundary.
    end note
    note right of funded
        funded_lock_pct is claimed
        REPEATEDLY, not cleared once
        — so a funded account is
        exempt from the TP trim.
    end note
```

### A hedge position, paired to a prop position

```mermaid
stateDiagram-v2
    [*] --> pending : the prop order is resting —<br/>mirrored as a pending order
    pending --> open : filled
    pending --> closed : prop order pulled unfilled
    open --> closing : the prop side closed —<br/>close the mirror
    closing --> closed : the venue took it
    closing --> closing : <b>the venue is SHUT</b><br/>PairGuard backs off,<br/>floor → one minute
    open --> held : a dead-man — the prop side<br/>stopped answering
    held --> open : the prop side returned —<br/><b>the dead-man is WITHDRAWN</b>
    held --> closing : the evidence says it really closed
    closed --> [*]

    note right of closing
        A hedge the broker will not close
        is WAITED OUT, not escalated.
        `closing` survives a restart.
        One amber WAITING line and a
        reminder every five minutes —
        not a wall of criticals.
    end note
```

**A dead-man is provisional.** The prop agent going quiet is not evidence that a
prop position closed, so `held` is a question and not a verdict: it is withdrawn
the moment the prop side returns. The other routes into `closing` carry actual
evidence.

> Code: [`src/prop_hedge/roles/hedge.py`](../../src/prop_hedge/roles/hedge.py)
> (`PairGuard`), [`core/standing.py`](../../src/prop_hedge/core/standing.py),
> [`hedge/hedger.py`](../../src/tradesync/live/hedge/hedger.py) (`STAGES`)

---

## 9. The guards

**What stops the fleet, and what tells you.** Three modules, grouped because
they are cross-cutting: every one of them is reached from the request path *and*
from the clock, and none of them owns a domain.

```mermaid
flowchart TB
    subgraph TRIG["what triggers them"]
        req["the request path<br/>api._routed_or_503<br/>— the chokepoint all three<br/>poll endpoints pass through"]
        clk["notify._loop<br/>one tick a second"]
        tim["systemd timers<br/>news · digest · heal"]
        op["the operator<br/>page · fleetctl · HTTP"]
    end

    subgraph G["guards/"]
        safety["<b>safety.py</b><br/>account limits, the alert lifecycle,<br/>reconciliation, stale nodes"]
        news["<b>news.py</b><br/>the release blackout"]
        notify["<b>notify.py</b><br/>the channel + the watchdog"]
    end

    subgraph EFF["what they do"]
        gate["router.evaluate<br/>gates 1 and 2"]
        lock["prop_account.routing_lock_reason<br/>stops routing, KEEPS the seat"]
        wd["routing_decision.withdrawn_at<br/>drops the instruction —<br/>the whole flatten mechanism"]
        halt["db.set_halt<br/>the kill switch"]
        tg["Telegram: 2 topics<br/>alerts · activity"]
    end

    req --> news
    req --> safety
    clk --> notify
    clk --> safety
    tim --> news
    tim --> notify
    op --> halt
    op --> news

    news --> gate
    news --> wd
    safety --> lock
    safety --> gate
    safety --> notify
    notify --> tg
    halt --> gate
    halt --> wd

    news x-. "MUST NEVER call set_halt —<br/>a halt that clears itself is<br/>worse than no halt" .-x halt

    classDef no stroke:#b3261e,stroke-width:2px
    class halt no
```

### Three gates, three different words

| | stops entry | flattens | clears itself | word on the record |
|---|---|---|---|---|
| **kill switch** — `⏻ STOP` | yes, fleet-wide | uncollected + **unfilled pending** | no — a human presses resume | `kill_switch` |
| **news blackout** | yes, fleet-wide | uncollected + **unfilled pending** | **yes**, by design | `news_blackout` |
| **a lock** — `safety` | one account | nothing | only `promote`, or a human | the lock reason |

**All three gate ENTRY and never an EXIT.** A master close, a master SL/TP
change, a stop-out and a closed-deal report all pass untouched. This repository
has shipped the opposite three times — the signal TTL dropping delivered
tickets, the pending-order race reading absence as a close, and the kill switch
withdrawing under an open position — and each time the lesson was that *"do not
start"* and *"do not continue"* are different questions.

A **filled position is left alone**, and the discriminator is `order_type`:
`executions.observe` rewrites it to 0/1 the instant a position answers to the
ticket, which can only happen on a fill. Withdrawing a decision under an open
position drops its ticket from both poll lists, and the slave reads that as *"the
master closed it"* — the switch would flatten five funded evaluations at market.

**"The system is halted" must never be read as "I am flat."** That is why the
stop's report has two lists, why there is a page-wide band and not just a pill
in the corner, and why `halt` is deliberately absent from `notify.AUDIT_EVENTS`
— it posts its own format, carrying both lists, from `control.halt`.

### The watchdog, and why it exists

`safety.check_stale_nodes` had exactly one caller: inside `/slaves/sync`. **So
the check that notices terminals going quiet was driven by terminals not being
quiet.** When all six stopped on 1 September, nothing called it, and the page
read `critical_alerts: 0` with an empty alert list while the fleet was dead.
It now rides `notify._loop` — one indexed query a minute, no new thread. Two
rules it keeps: the worker **starts even with no bot token** (the fleet's only
heartbeat check must not be a feature of the notifier), and only **pure
observation** belongs there — `systemic_halt_check` can trip the fleet halt, and
a halt fired at three in the morning because the terminals are legitimately off
is not a decision that loop is entitled to make.

### The channel

```mermaid
flowchart LR
    hooks["<b>safety.audit</b><br/>the ONE chokepoint —<br/>14 call sites would be<br/>14 chances to forget"]
    cash["control.cash_add<br/>— writes no audit row,<br/>so it is hooked directly"]
    halt2["control.halt<br/>— its own format,<br/>BOTH lists"]
    ob[("notification<br/>dedupe_key UNIQUE<br/>bounded at 500 rows")]
    w["one worker thread<br/>drains at 15/min"]
    t1["topic: <b>alerts</b><br/>not muted"]
    t2["topic: <b>activity</b><br/>designed to be muted"]
    dg["tradesync-digest.timer<br/>hourly → notify.digest_due"]

    hooks --> ob
    cash --> ob
    halt2 --> ob
    dg --> ob
    ob --> w
    w --> t1
    w --> t2

    note1["a second enqueue on a live key is an EDIT —<br/>Telegram does not re-notify, so one buzz per<br/>trade and the message becomes its live record"]
    ob -.- note1
```

**The request path only ENQUEUES.** Five terminals polling every 500 ms is ten
calls a second and nothing on that path may make an outbound HTTPS call — the
same rule `news.py` follows. One worker, not one thread per push: the version
this replaces spawned a thread per message, which with three alerts a year is
fine and with a trade feed delivers *out of order*.

**Two processes drain this outbox** — the API's worker and
`fleetctl notify digest` — so `_claim` is a compare-and-swap on `queued_at`,
which already means *"do not send before this time"* in both of its jobs. On
31 August, without it, a delivered message was reported as a failure and put
DEGRADED on the page at the moment the channel was working fine.

**It is outbound only, and that is a boundary rather than an omission.** No
webhook, no bot commands, no `/halt` from your phone: a bot that can act on the
fleet is a fourth control surface with the weakest auth model in the system —
group membership — sitting beside three that took real thought.

> Code: [`guards/safety.py`](../../src/tradesync/live/guards/safety.py),
> [`guards/news.py`](../../src/tradesync/live/guards/news.py),
> [`guards/notify.py`](../../src/tradesync/live/guards/notify.py)

---

## 10. The database

One SQLite file, **36 tables, schema v44**, WAL, one connection per thread for
the life of the process. Four families, and the family an table belongs to is
the same question as *who is allowed to write it*.

```mermaid
flowchart TB
    subgraph C["THE COPIER — the Revolving Door fleet"]
        direction TB
        c1["<b>what the master did</b><br/>signal · signal_event · pending_orders"]
        c2["<b>who was told to copy</b><br/>routing_decision<br/>+ withdrawn_at, tp_override"]
        c3["<b>what actually happened</b><br/>execution · execution_close"]
        c4["<b>the fleet</b><br/>prop_account · firm · node<br/>occupancy · seat · phase_transition<br/>payout_request"]
        c5["<b>the settings</b><br/>fleet_policy"]
        c6["<b>the series</b> — change-gated<br/>account_snapshot · reconciliation"]
        c7["<b>the money</b><br/>cash_flow"]
        c1 --> c2 --> c3
        c4 --> c2
        c5 --> c2
    end

    subgraph H["THE HEDGE FACTORY"]
        direction TB
        h1["hedge_account · hedge_stage<br/>hedge_position · hedge_ledger"]
        h2["factory_policy · factory_friction<br/>factory_event · factory_heartbeat<br/>agent_equity"]
        h1 --- h2
    end

    subgraph X["CROSS-CUTTING"]
        x1["alert · audit_log<br/>notification · news_event · meta"]
    end

    subgraph L["v1 LEGACY — kept so the migration chain<br/>can still run on a fresh file"]
        l1["active_trades · master_accounts<br/>slave_accounts · slave_trades<br/>master_live_trades"]
    end

    C -. "shares the file and<br/>nothing else" .- H
    X -.- C
    X -.- H
```

### The three joins that carry everything

```mermaid
erDiagram
    signal ||--o{ routing_decision : "seq - the KEYSTONE, nullable since v11"
    prop_account ||--o{ routing_decision : account_id
    routing_decision |o--o| execution : "account_id + master_ticket - THE ONLY JOIN"
    execution ||--o| execution_close : "absent for a cancelled row - v14"
    prop_account ||--o{ occupancy : "a seat, a tenancy - at_seq and to_seq are INCLUSIVE"
    firm ||--o{ prop_account : "the target, the fail line, the daily limit, the list fee"
    node |o--o| prop_account : "bind_node - REFUSES a master"
```

| join | what breaks without it |
|---|---|
| `signal.seq` | the whole model. Live counts **signals**, so `on_duty`, `first_activation` and `start_step_for` run unmodified. `routing_decision.seq` is a **denormalised copy** for one index and moves with it on promotion. |
| `execution.master_ticket` | the account draws as a **skip on a trade it took and won** — a losing fleet and a working one look identical. |
| `execution_close` | the only source of realised P&L. `execution.volume` is restored to the size the trade was **opened** at, because telemetry leaves the remnant of a partial close there. |

### Where the files live

```mermaid
flowchart LR
    paths["<b>tradesync/paths.py</b><br/>finds the CHECKOUT by its marker<br/>pyproject.toml — never parents[n]"]
    subgraph SRCMODE["from source"]
        s1["storage/simulator.db"]
        s2["storage/live/tradesync.db"]
        s3["storage/snapshots/"]
    end
    subgraph DEPLOYED["deployed"]
        d1["TRADESYNC_DB, set by systemd<br/>/opt/tradesync/tradesync.db"]
        d2["the fallback each caller<br/>ALREADY had"]
    end
    paths -->|"checkout() finds a marker"| SRCMODE
    paths -->|"env_or_storage: the env wins"| d1
    paths -->|"checkout() is None"| d2
```

Two rules in that one small module:

- **It finds the checkout rather than counting parents**, because this package
  lives at two different depths: `src/tradesync/` in the repository and a flat
  `/opt/tradesync/tradesync/` on the control host. A literal `parents[n]` is
  wrong in one of them whichever `n` is chosen — a mistake this repository has
  now made three times.
- **`fallback` is a required argument.** Every caller has to state what it did
  before `storage/` existed, so moving this can never silently change where a
  deployed process writes.

What that replaced: the databases used to live wherever the module that opened
them happened to sit, and the worst of them was a **50 MB copy of the live
fleet inside the Python package** — `push.ps1` still carries an explicit
exclusion for exactly that file, a guard that only ever existed because the
file was in the wrong place.

> Code: [`live/schema.py`](../../src/tradesync/live/schema.py) (the 44
> migrations, in order), [`live/db.py`](../../src/tradesync/live/db.py),
> [`tradesync/paths.py`](../../src/tradesync/paths.py)

---

## 11. The simulator

A Monte Carlo simulator for the architecture the live fleet implements. It does
**not** replay market data — trade outcomes are drawn from a regime-conditioned
probability model. The research question: can the *structure* extract payouts
even from a trader with weak or negative personal expectancy?

```mermaid
flowchart TB
    subgraph IN["parameters are DATA, not code"]
        y1["config/defaults.yaml<br/>horizon, capital, risk, seats"]
        y2["config/profiles/*.yaml<br/>the TRADER — 5 archetypes"]
        y3["config/firms/*.yaml<br/>the FIRM — fee, targets, limits"]
        y4["config/regimes.yaml<br/><b>order: is load-bearing.</b><br/>Append, never reorder."]
    end

    comp["<b>SimulationConfig.from_preset</b><br/>profile → firm → overrides<br/>THE ONLY supported way<br/>to build a config"]
    y1 --> comp
    y2 --> comp
    y3 --> comp
    y4 --> comp

    subgraph ENG["engine/ — the ONLY implementation"]
        mk["market.py<br/><b>ONE trade stream.</b> Every account<br/>live on a step gets THAT step's<br/>tick — same win, same R."]
        st["seating.py<br/>who sits where, therefore<br/>who RESTS when"]
        pl["pipeline.py<br/>funded → P2 → P1<br/>order is load-bearing"]
        sm["simulator.py<br/>state + the step loop"]
        vw["views.py<br/>every get_* the charts read"]
        mk --> sm
        st --> sm
        pl --> sm
        sm --> vw
    end
    comp --> ENG

    subgraph OUT["the readers"]
        viz2["viz/<br/>calendar — Altair<br/>charts — Plotly<br/>ONE palette"]
        app2["app/<br/>one header, three views,<br/><b>no sidebar</b>"]
        cli2["cli/main.py<br/>argparse defaults are all None<br/>→ an unset flag falls to the YAML"]
        led[("store/ledger.py<br/>simulator.db<br/>run.source = 'sim'")]
    end
    vw --> viz2
    vw --> cli2
    viz2 --> app2
    sm --> led

    live[("store/live.py<br/><b>LiveView</b> ⊂ RunView ⊂ Simulator<br/>run.source = 'live'")]
    tdb[("tradesync.db<br/>the real fleet")]
    tdb --> live
    live --> vw

    bridge["copier/seating_bridge.py<br/>the live router reads the<br/>SAME seating rules"]
    st --> bridge

    classDef key fill:#e6f4ea,stroke:#137333
    class live,bridge key
```

**`LiveView` subclasses `RunView` subclasses `Simulator`, so the rotation
calendar draws a real fleet with no second implementation.** That was the stated
point of `run.source` from the day the ledger was written and it is now
load-bearing: the page calls `get_calendar`, `get_seating`, `get_duty`,
`get_funnel`, `get_diagnostics` and the rest without asking what it is looking
at. `checks/livecheck.py` asserts all eleven answer and that the frames come
back with identical columns.

Three invariants the engine exists to test, each of which was inverted before it
was a rule:

| | |
|---|---|
| **one trader, one trade** | every account live on a step gets that step's tick. An earlier version gave each account its own offset into the stream, so accounts alive at the same moment got *different* outcomes — physically incoherent, and it manufactured the diversification the simulator was built to measure. Every correlation figure produced before that fix was an artefact. |
| **the duty phase comes from the SEAT** | and the offset is **negated**: `(-k × off) % period`. Seat *k* opens *k* rungs late, so it has to rest *k* rungs late or it gets cut short. `rotation_offset` was once `account_id % (on + off)` inside a one-week period — which **synchronised** the fleet rather than interleaving it, and at step 20 the entire fleet was idle. |
| **concurrency is the enemy, not the goal** | widening `<phase>_seats` raises the median while leaving the tail at zero, because the extra accounts are correlated. Any future work that "improves throughput" by adding parallelism is **buying median with tail risk**. Watch `avg_lifetime_overlap`: ~10% is the Revolving Door, ~23% is copy-all wearing its clothes. |

> Code: [`engine/`](../../src/tradesync/engine/),
> [`store/live.py`](../../src/tradesync/store/live.py),
> [`models/presets.py`](../../src/tradesync/models/presets.py).
> Model rationale: [`simulator_guide.md`](../guide/simulator_guide.md)

---

## 12. Tests and checks

**One runner, and it is pytest.** 465 items, and the list that could go stale
does not exist any more.

```mermaid
flowchart TB
    tasks["<b>tasks.py</b><br/>the one place that knows<br/>how to run things"]
    mk["Makefile<br/>— delegates"]
    ci["<b>.github/workflows/ci.yml</b><br/>3.11 and 3.12"]
    mk --> tasks
    ci --> tasks

    subgraph PT["python -m pytest tests"]
        direction TB
        ta["<b>tests/agent/</b> — 15 files<br/>entirely against mt5/fakes.py<br/>+ fakehttp.py as a SIBLING"]
        ts["<b>tests/suites/</b><br/>test_check_suites.py — parametrize<br/>test_factory_invariants.py<br/>test_hedge_parity.py<br/>+ _check_bridge.py"]
    end
    tasks --> PT

    ck["<b>checks/</b> — 10 suites<br/>parity · grid · doctrine · store<br/>app · css · livecheck<br/>controlcheck · factorycheck · hedgeparity<br/>+ common.py · page.py · pagerender.js"]
    ts -->|"adopt(): re-binds test_* functions"| ck

    aud["<b>ops/audit_benchmark.py</b><br/>83 claims — A SECOND, DIFFERENT NET<br/>each restates the BROKEN behaviour<br/>of an audit finding and asserts<br/>the code no longer does it"]
    tasks --> aud

    mark["markers: <b>slow</b> · <b>live</b> · <b>gui</b><br/>excluded from CI — a CI that<br/>pretends otherwise is permanently<br/>red and therefore ignored"]
    PT -.- mark

    classDef gate fill:#e6f4ea,stroke:#137333
    class aud gate
```

### What CI proves that nothing else does

```mermaid
flowchart TB
    a["pip install -e '.[dev]'<br/>— the AGENT host"] --> b{"import prop_hedge,<br/>prop_hedge.roles.hedge,<br/>prop_hedge.core.sizing"}
    b --> c{"<b>numpy, pandas, altair<br/>are find_spec None?</b>"}
    c -->|no| f1["FAIL — the simulator's stack<br/>reached an agent-only install.<br/>Putting numpy on a box that<br/>places real orders is the failure<br/>this separation exists to prevent."]
    c -->|yes| d["pip install -e '.[dev,control]'<br/>— add the CONTROL plane"]
    d --> e{"import tradesync.live.fleetctl,<br/>tradesync.engine.seating"}
    e --> g["tasks.py lint → test → typecheck"]

    classDef bad fill:#fdecea,stroke:#b3261e
    class f1 bad
```

**Merging the two installs would throw away the one thing this file proves.**
Written the other way round, the workflow failed every run from the day it was
added: it installed `.[dev]` alone and then asked `tradesync` to import, which
reaches `tradesync.engine.market` and numpy. Eight red runs against a repository
whose own design said numpy should not be there. Typecheck is
`continue-on-error` — a report, not a gate, until the annotations are there to
make it meaningful.

### Two nets, on purpose

The suites prove **behaviour**. `audit_benchmark.py` proves the **wiring** is
still there — a fix removed, a condition quietly loosened, a guard left
computing the right answer with nothing acting on it. It reads five modules
*and* a test file **by path**, so moving any of them moves it too. Run it before
touching any of the code it names.

Three mechanics in `tests/` that will bite:

- **pytest imports a module to read its markers**, so a *deselected* test still
  has to IMPORT. That is why CI needs the `control` extra installed before
  `tasks.py test`: `tests/suites/` adopts the check suites.
- **There is no `tests/__init__.py`.** Adding one makes `tests` a package, which
  stops pytest inserting the directory on `sys.path` — and that breaks the
  sibling imports of `fakehttp.py` and `_check_bridge.py`.
- **The soft-assertion pattern.** `_check_bridge.failure_guard` returns an
  autouse fixture asserting the adopted module's `FAILURES` list did not grow,
  so a suite that accumulates findings and reports at the end still fails the
  run.

> Code: [`tasks.py`](../../tasks.py),
> [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml),
> [`tests/suites/_check_bridge.py`](../../tests/suites/_check_bridge.py),
> [`ops/audit_benchmark.py`](../../ops/audit_benchmark.py)

---

## Keeping this file honest

Every diagram above describes code that exists in this checkout, and each
section names the files it was drawn from. When they disagree, **the code
wins and this file is wrong** — the same rule the field guide gets in reverse.
The fastest ways to check a claim here:

```powershell
python tasks.py check      # lint + every suite + the audit
python ops/audit_benchmark.py
python fleetctl.py overlap      # ~10% Revolving Door, ~23% copy-all
curl -s https://sync.trading2030.online/health | python -m json.tool
```
