# Funding Factory

Mirrors prop-firm trades onto a personal account, so a failed challenge is paid
for by the hedge instead of out of pocket.

---

## Start here

**Standing this up on your own PC and your own VPS:**

```bash
git clone <this repo> && cd Funding_Factory
python onboard.py --dry-run     # the plan, changing nothing
python onboard.py               # the interview, then nine stages over SSH
```

Read **[docs/guide/install.md](docs/guide/install.md)** first — it lists the
seven things you must have before you start (a VPS, a domain with an A record,
a challenge, a **funded** hedge account, the firm's eight rule numbers, a
Telegram bot, your capital figure), none of which can be automated.

**It ends in shadow.** The factory computes every hedge and places nothing
until you deliberately arm it, and there is no flag on the installer that
changes that. The runbook has always said three to four weeks, and an installer
is exactly what makes skipping that easy.

**Adding an account to a box already running:**
[docs/guide/adding_an_account.md](docs/guide/adding_an_account.md) — waking a
parked terminal, and the CPU budget that decides whether you can.

**Handing it to someone else:** [docs/guide/handover.md](docs/guide/handover.md).
What they get, what they must bring, what you must not hand over, and what is
still yours to answer.

**Is it ready for that?**
[docs/reference/production_readiness.md](docs/reference/production_readiness.md)
is an honest review with the open gaps ranked.

---

**One repository, three parts, two Python runtimes.** They were two repositories
until they were merged; nothing had to be rewired, because neither half ever
imported the other — they talk over HTTP and always did.

| what | where | runs on |
|------|-------|---------|
| **the agents** — watch the prop terminal, mirror onto the hedge terminal | `src/prop_hedge/`, `agents/` | **Windows** Python + `MetaTrader5` (under Wine on the VPS) |
| **the control plane** — dashboard, router, hedger, SQLite | `src/tradesync/live/` | **Linux** venv: fastapi, numpy, pandas, altair |
| **the simulator** the model is derived from, and its checks | `src/tradesync/{models,engine,viz,store,app,cli}`, `checks/`, `ops/` | the same Linux venv |
| **the MQL5 code** | `mql5/copier/` (the live EAs), `mql5/tester/` (Strategy Tester) | MetaTrader 5; the tester is built by `mql5/build.sh` |

**The two runtimes are not an accident and must stay separate.** `MetaTrader5`
is Windows-only, so the agent host cannot be the control host. The packages are
discovered from `src/`, and `deploy/install_vps.sh` copies **only**
`src/prop_hedge` into its staging tree — so a build there finds one package and
installs one package. The heavy dependencies are the other half: numpy, pandas
and altair live behind the `control` extra, so `pip install -e ".[agent]"` on a
box that places real orders cannot drag the simulator's stack along with it.
**CI asserts both halves on every commit** — it installs the agent, checks numpy
is *absent*, then adds the control plane and checks `tradesync` imports.

Deployment is **per-part, never per-repository**: `src/tradesync/live/push.ps1`
ships the control plane, `deploy/install_vps.sh` ships the agent.

Two agent processes, always. The `MetaTrader5` package binds a process to
exactly one terminal for its lifetime, so one account cannot be watched while
another is traded from the same process:

```
┌─ AGENT HOST (Windows / Wine) ─────────────┐   ┌─ CONTROL HOST (Linux) ───────┐
│  MT5  prop terminal   (investor login)    │   │  sync.trading2030.online     │
│    └─ prop_hedge --role prop   READ ONLY ─┼──►│    dashboard + SQLite        │
│  MT5  hedge terminal  (personal login)    │   │    hedge/hedger.py — issues K│
│    └─ prop_hedge --role hedge  places it ◄┼───┤    /factory/*                │
└───────────────────────────────────────────┘   └──────────────────────────────┘
```

The prop side is **read-only by construction** — every write path raises
in-process before it can reach a broker. The control host owns sizing; the agent
applies the mandate it is given and never derives one.

> **The whole system, drawn:** [`docs/reference/architecture.md`](docs/reference/architecture.md)
> — every component, every boundary and every data flow, as Mermaid diagrams.
> Start there if you are new to this repository.

---

## Layout

```
src/
  prop_hedge/              THE AGENT — Windows, one process per terminal
    __main__.py              --role prop | hedge, config precedence, the run loops
    setup_gui.py             the setup window (console script + what `factory gui` runs)
    core/                    the domain core: what it may do, and how it decides
      config.py                defaults <- YAML <- environment <- CLI; secrets from env only
      events.py                the one event shape, whatever the transport
      mandate.py               the sizing authority: cached, versioned PER LINEAGE
      sizing.py                hedge_lots = prop_lots x lots_per_prop_lot
      standing.py              say a standing condition once, not 20x a second
      store.py                 SQLite outbox; survives a restart mid-trade
      supervisor.py            process + terminal health, heartbeat, role facts
    bus/                     http (control host), direct (loopback), base
    roles/                   prop.py watches, hedge.py places and guards the pair
    mt5/                     session.py (+ ReadOnly), fakes.py for the suite
    gui/                     theme, widgets, system, app — the setup window

  tradesync/                 THE CONTROL PLANE + THE SIMULATOR — Linux
    paths.py                 the one place that knows where non-code files live
    live/                    the control plane
      api.py                   the FastAPI app — what systemd targets
      fleetctl.py              the CLI; every command is also a button on the page
      db.py  schema.py         the connection, and the migrations (schema v44)
      copier/                  router, control, fleet, executions, views,
                               rehearse, wiring, seating_bridge
      hedge/                   factory (the stage machine), hedger (K + friction)
      guards/                  safety (limits + alerts), news (blackout), notify (channel)
      routes/                  auth (the two keys), control_api, factory_api
      web/                     index.html + css/ + js/ — the control centre
      tools/                   ui_audit.py (headless render of the page)
      push.ps1 deploy.sh mt5.sh pull_db.ps1   the deploy and terminal scripts
    models/                  data only — enums, config, account, slot, events, presets
    engine/                  the model: market, seating, pipeline, simulator, views
    viz/                     calendar (Altair), charts (Plotly), palette
    store/                   ledger.py (the run ledger), live.py (the live fleet)
    app/                     controls.py (settings page) + dashboard.py (Streamlit)
    cli/                     main.py — argparse and batch orchestration
    config/                  defaults.yaml, regimes.yaml, profiles/*, firms/*

checks/     parity, grid, doctrine, store, app, css, livecheck, controlcheck,
            factorycheck, hedgeparity — all reached through pytest
tests/
  agent/    the agent suite, against mt5/fakes.py — no terminal needed
  suites/   the adopters that pull checks/ into pytest
ops/        calibrate_profiles, calibrate_live, audit_benchmark, firm_reset_hour,
            withdraw_stale_deadman  +  migrations/ (dated one-offs, already applied)
storage/    simulator.db, live/tradesync.db, snapshots/  — every database, one place
docs/       guide/ (runbooks)  plans/  audits/  reference/ (the field guide + this map)
mql5/       build.sh + tester/ (self-contained) + copier/ (Trade_M, Trade_S)
deploy/     install_vps.sh — ships the agent
desktop/    the .bat launchers, factory.ico, the shortcut installer
agents/     prop.yaml, hedge.yaml, run-*.bat  (machine state, not source)
```

Root files are entry points and nothing else — three lines of `sys.path` and a
call:

| file | what |
|---|---|
| `onboard.py` | **start here on a new box.** The interview + nine stages that stand the whole system up on your own PC and VPS. `--dry-run`, `--doctor`, `--resume`; it ends in shadow and has no flag that does otherwise. See [docs/guide/install.md](docs/guide/install.md) |
| `tasks.py` | **the one place that knows how to run things**: `lint`, `test`, `test-all`, `check`, `audit`, `deploy`, `clean` |
| `Makefile` | delegates to `tasks.py`, for machines that have `make` |
| `dashboard.py` | `streamlit run dashboard.py` — the simulator's page |
| `serve.py` | the control plane on a laptop, against a copy of `tradesync.db` |
| `simulate.py` | the batch CLI |
| `fleetctl.py` | the live fleet's CLI |
| `conftest.py` | puts `src/` on the path for a checkout that has not been installed |

**The dependency direction inside `tradesync` is one-way:** `models` imports
nothing of ours, `engine` imports `models`, and `viz` / `store` / `app` / `cli`
import both — **nothing in `engine` may import `viz`**, so the model stays
usable without Plotly, Altair or Streamlit. `prop_hedge` and `tradesync` must
not import each other at all; the one deliberate exception is
`live/copier/seating_bridge.py`, which reaches into the simulator core so the
live router cannot reimplement the seating rules.

---

## Fast setup — the agent

**Double-click `desktop\Funding Factory.bat`.** First run builds `.venv`,
installs the agent with `pip install -e ".[agent]"`, and opens the setup window.
Every run after that just opens it, with no console left behind.

For a desktop and Start-menu shortcut with the app's own icon, once:

```powershell
powershell -ExecutionPolicy Bypass -File desktop\install_shortcut.ps1
```

It points at the `.bat` inside the repository, so `git pull` keeps it working.
(`desktop\install_shortcut.ps1 -Remove` takes them away again.)

Then, in the window:

| Page | What it is for |
|---|---|
| **Cockpit** | *"If I place a prop trade right now, will it be hedged?"* — one verdict, and the rows behind it. This is the page to look at before you trade. |
| **Control host** | URL + master key. **Save** writes the two YAMLs and stores the secrets. |
| **Prop account** | The terminal you do **not** trade by hand, logged in with the **investor** password. |
| **Hedge account** | The personal terminal, the symbol map, and arming: **Shadow / Confirm / Live**. |
| **Logs** | Both agents' output, filterable. |

**Save, then Start.** Save is what writes `agents/prop.yaml`, `agents/hedge.yaml`
and the secrets; Start without it runs the previous config. The window asks if
you try.

### Manual setup

```powershell
py -3 -m venv .venv
.venv\Scripts\pip install -e ".[agent]"
.venv\Scripts\python -m prop_hedge.setup_gui
```

Note the `-m`: a module, not a file path. `python src\prop_hedge\setup_gui.py`
fails with *attempted relative import with no known parent package*, because a
file run directly has no package.

Python **3.11+** — and 3.11 is what CI holds that claim true on, alongside the
3.12 the control host runs. `MetaTrader5` is Windows-only: this is an edge-host
install, not something the Linux control host runs.

### The three secrets

Passwords never go in the YAML. They live in your user environment, and the
setup window writes them there for you (Control host → Save):

| Variable | What |
|---|---|
| `PH_MASTER_KEY` | the control host's master key |
| `PH_PROP_PASSWORD` | prop **investor** (read-only) password |
| `PH_HEDGE_PASSWORD` | personal account password |

A blank password box means *unchanged*, not *erase*. To set them by hand instead:

```powershell
[Environment]::SetEnvironmentVariable('PH_MASTER_KEY','<key>','User')
```

…then open a **new** terminal — a running process cannot see a variable set
after it started.

---

## Run — the agent

From the window: **Start** on Cockpit. Or directly:

```powershell
.venv\Scripts\python -m prop_hedge --role prop  --config agents\prop.yaml
.venv\Scripts\python -m prop_hedge --role hedge --config agents\hedge.yaml
```

`agents\run-prop.bat` and `agents\run-hedge.bat` are these two lines. Both
agents must be running — one without the other is an unhedged account.

Useful flags: `--execute` (off by default: shadow mode), `--no-confirm`,
`--lineage-id`, `--log-level DEBUG`.

On the VPS the two are systemd units and `/usr/local/bin/factory` is the front
door: `factory status | start | stop | restart | logs | go | off | heal | doctor
| gui`. See [`docs/guide/agents_on_the_vps.md`](docs/guide/agents_on_the_vps.md).

### Arming

Three states, and the **cautious side wins** — the dashboard's switch and
`hedge.yaml` must both say execute before anything is placed:

| | `execute` | `require_confirm` | |
|---|---|---|---|
| **Shadow** | false | false | logs the hedge it would place |
| **Confirm** | true | true | waits for you per trade |
| **Live** | true | false | places it |

### Local mode

When both terminals are on one machine, `bus: direct` sends the fill
prop → hedge over loopback: ~700 ms → ~80 ms. The control host still issues
every mandate and receives every event — only the hot path changes.

---

## Run — the control plane

```powershell
python serve.py                        # http://127.0.0.1:8080, reads local.env
python serve.py --host 0.0.0.0 --reload
python fleetctl.py account list
```

Point it at a database with `TRADESYNC_DB=/path/to/tradesync.db`. On the VPS
this file is not what runs: systemd runs uvicorn against
`tradesync.live.api:app` behind Caddy. Deploy with
`src/tradesync/live/push.ps1` (Windows side: pack, upload, verify) driving
`deploy.sh` (server side: venv, systemd, Caddy, ufw, backups) — the runbook is
[`docs/guide/deploy_hostinger.md`](docs/guide/deploy_hostinger.md), and running
it on this PC against a copy of the live database is in
[`docs/guide/factory_operating_guide.md`](docs/guide/factory_operating_guide.md).

```powershell
streamlit run dashboard.py                     # the simulator's page
python simulate.py --profile bleeder --cycles 12 --no-sweep
```

---

## When the market is shut

A hedge the broker will not close is **waited out, not escalated**. The pair
stays in `closing` — which survives a restart — `PairGuard` spaces the retry
out from a floor to a minute, and the hedge closes itself the moment the venue
takes it. You will see one amber `WAITING` line and a reminder every five
minutes, not a wall of criticals.

This is the general rule everywhere in the agent, and it is
[`src/prop_hedge/core/standing.py`](src/prop_hedge/core/standing.py): **a line
that repeats is a condition, not news.** Both roles poll 20 times a second in
local mode, so a condition that simply holds — a shut venue, a terminal that
will not answer, a tick that raises — would otherwise be twenty events a
second. On 18 Oct one of them produced 288,000 identical ERROR lines in four
hours, buried every other line in the log, and left the window in Not
Responding.

What reaches the control host is never throttled.

---

## Check it is actually working

Cockpit's verdict, refreshed every 6 s (**F5** to force), is the whole answer.
Two rows are worth understanding because they are how this system fails quietly:

- **`mandate lineage`** — the lineage the agent's K actually belongs to, versus
  the live one. If they disagree the hedge is the wrong size. **Over-hedging is
  the dangerous direction**: a full max-loss then pays out *more* than the sunk
  cost, which makes failing the challenge profitable.
- **`lineage_id` in the YAML** — a **pinned** id goes stale the moment a
  challenge settles and the next one opens. The agent survives it:
  `mandate.refresh` asks for the pinned id, gets nothing, falls back to
  whichever lineage is active and logs the substitution at WARNING. But the
  fallback is not meant to be the normal path, and the warning is the only sign
  it happened. **`auto`** says so outright — Control host page, *"Follow
  whatever is open (auto)"*.

---

## Installing, by role

The base dependency list is **empty on purpose**, so an edge host whose job is
running a trading terminal cannot drag a library stack along with it.
Everything is an extra, and you install the one for what you are doing:

| extra | for | brings |
|---|---|---|
| `agent` | the PC or VPS that drives MT5 terminals | `MetaTrader5` (Windows only) |
| `control` | the control host, and a laptop running `serve.py` | fastapi, uvicorn, pydantic, numpy, pandas, altair |
| `sim` | `dashboard.py`, `simulate.py`, `checks/` | streamlit (**capped below 1.49**), plotly, matplotlib, altair, vl-convert |
| `yaml` | anything that reads `operator.yaml` | PyYAML |
| `dev` | running the tests | pytest, ruff, mypy |

```powershell
pip install -e ".[sim,dev]"     # the simulator and its page, plus the tests
pip install -e ".[agent,yaml]"  # an agent host. onboard.py installs this itself
```

`python onboard.py` works this out and installs what is missing, so on a new
machine you do not have to.

## Tests

```powershell
python tasks.py install     # pip install -e ".[dev]"
python tasks.py test        # the fast suite — no terminal, no VPS, no desktop
python tasks.py test-all    # everything pytest can see, GUI window tests included
python tasks.py audit       # the 83 wiring claims
python tasks.py check       # lint + EVERY suite + the audit. Minutes.
```

**465 pytest items** collect from two folders:

- `tests/agent/` — the agent, entirely against
  [`src/prop_hedge/mt5/fakes.py`](src/prop_hedge/mt5/fakes.py), so no MT5
  install is needed. `test_setup_gui.py` builds the real window offscreen and
  so needs a desktop session (marker: `gui`).
- `tests/suites/` — the adopters that pull `checks/` into pytest.
  `test_check_suites.py` reaches the eight flow suites by parametrize;
  `test_factory_invariants.py` and `test_hedge_parity.py` adopt the 72
  scenarios of the two that were already pytest-shaped. **There is no second
  list** — `checks/run_all.py` is gone, and with it the hand-written roster
  that could drift from the suites it was meant to name.

Three markers keep CI honest about what it can run: `slow`, `live` (needs the
VPS or a terminal) and `gui`. A CI that pretends otherwise is a CI that is
permanently red and therefore ignored.

`ops/audit_benchmark.py` is a second, different net. Each of its **83 claims**
restates the BROKEN behaviour one of the edge-case audit's sixteen findings
described and asserts the code no longer does it — so the tests prove behaviour
and that proves the **wiring** is still there: a fix removed, a condition
quietly loosened, a guard left computing the right answer with nothing acting
on it. Run it before touching any of the code it names. See
[`docs/audits/edge_case_audit_2026-10-27_resolution.md`](docs/audits/edge_case_audit_2026-10-27_resolution.md).

---

## Where to read next

| | |
|---|---|
| **the whole system, drawn** | [`docs/reference/architecture.md`](docs/reference/architecture.md) |
| **the rules that bite** | [`CLAUDE.md`](CLAUDE.md) — the long-form why behind every decision here |
| **operating the factory** | [`docs/guide/factory_operating_guide.md`](docs/guide/factory_operating_guide.md) |
| **the factory's reference** | [`docs/guide/funding_factory_reference.md`](docs/guide/funding_factory_reference.md) |
| **first-time setup, incl. the prop-firm side** | [`docs/guide/funding_factory_setup.md`](docs/guide/funding_factory_setup.md) |
| **the agents on the VPS** | [`docs/guide/agents_on_the_vps.md`](docs/guide/agents_on_the_vps.md) |
| **deploying the control plane** | [`docs/guide/deploy_hostinger.md`](docs/guide/deploy_hostinger.md) |
| **the copier, end to end** | [`src/tradesync/live/README.md`](src/tradesync/live/README.md) |
| **the simulator's model** | [`docs/guide/simulator_guide.md`](docs/guide/simulator_guide.md) |
| **design rationale** | [`docs/plans/factory/funding_factory_plan.md`](docs/plans/factory/funding_factory_plan.md) |
| **the specification** | `docs/reference/revolving_door_strategy_2026.pdf` — when it and the code disagree, the guide wins |
