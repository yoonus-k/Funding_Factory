# Funding Factory

Mirrors prop-firm trades onto a personal account, so a failed challenge is paid
for by the hedge instead of out of pocket.

**One repository, three parts, two runtimes.** They were two repositories until
they were merged; nothing had to be rewired, because neither half ever imported
the other — they talk over HTTP and always did.

| what | where | runs on |
|------|-------|---------|
| the agents — watch the prop terminal, mirror onto the hedge terminal | `prop_hedge/`, `agents/` | **Windows** Python + `MetaTrader5` (under Wine on the VPS) |
| the control plane — dashboard, router, hedger, SQLite | `tradesync/live/` | **Linux** venv: fastapi, numpy, pandas, altair |
| the simulator the model is derived from, and its checks | `tradesync/engine`, `tradesync/models`, `tradesync/store`, `tradesync/viz`, `checks/`, `ops/` | the same Linux venv |
| the MQL5 code | `mql5/tester/` (Strategy Tester EA), `mql5/copier/` (the live EAs) | MetaTrader 5; the tester is built by `mql5/build.sh` |

**The two runtimes are not an accident and must stay separate.** `MetaTrader5`
is Windows-only, so the agent host cannot be the control host. `pyproject.toml`
lists its packages explicitly, so `pip install .` on an edge host installs
`prop_hedge` and nothing else — no numpy, no fastapi. `tradesync/live/push.ps1` ships
the `tradesync` directory by name for the same reason: deployment is per-part, not
per-repository.

Two processes, always. The `MetaTrader5` package binds a process to exactly one
terminal for its lifetime, so one account cannot be watched while another is
traded from the same process:

```
┌─ THIS PC (Windows) ───────────────────────┐   ┌─ CONTROL HOST (Linux) ──────┐
│  MT5  prop terminal   (investor login)    │   │  sync.trading2030.online    │
│    └─ prop_hedge --role prop   READ ONLY ─┼──►│    dashboard + SQLite       │
│  MT5  hedge terminal  (personal login)    │   │    hedger.py — issues K     │
│    └─ prop_hedge --role hedge  places it ◄┼───┤    /factory/*               │
└───────────────────────────────────────────┘   └─────────────────────────────┘
```

The prop side is **read-only by construction** — every write path raises
in-process before it can reach a broker. The control host owns sizing; the agent
applies the mandate it is given and never derives one.

---

## Fast setup

**Double-click `desktop\Funding Factory.bat`.** First run builds `.venv`,
installs the agent with `pip install -e ".[agent]"`, and opens the setup window. Every run after that
just opens it, with no console left behind.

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

Note the `-m`: a module, not a file path. `python prop_hedge\setup_gui.py` used
to fail with *attempted relative import with no known parent package*, because a
file run directly has no package. It now re-enters through the package — and
through `.venv`, which is the interpreter that has `MetaTrader5` — but the `-m`
form is the real one.

Python **3.11+**. `MetaTrader5` is Windows-only — this is an edge-host install,
not something the Linux control host runs.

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

## Run

From the window: **Start** on Cockpit. Or directly:

```powershell
.venv\Scripts\python -m prop_hedge --role prop  --config agents\prop.yaml
.venv\Scripts\python -m prop_hedge --role hedge --config agents\hedge.yaml
```

`agents\run-prop.bat` and `agents\run-hedge.bat` are these two lines. Both
agents must be running — one without the other is an unhedged account.

Useful flags: `--execute` (off by default: shadow mode), `--no-confirm`,
`--lineage-id`, `--log-level DEBUG`.

### Arming

Three states, and the **cautious side wins** — the dashboard's switch and
`hedge.yaml` must both say execute before anything is placed:

| | `execute` | `require_confirm` | |
|---|---|---|---|
| **Shadow** | false | false | logs the hedge it would place |
| **Confirm** | true | true | waits for you per trade |
| **Live** | true | false | places it |

### Local mode

When both terminals are on this PC, `bus: direct` sends the fill prop → hedge
over loopback: ~700 ms → ~80 ms. The control host still issues every mandate and
receives every event — only the hot path changes.

---

## When the market is shut

A hedge the broker will not close is **waited out, not escalated**. The pair
stays in `closing` -- which survives a restart -- `PairGuard` spaces the retry
out from a floor to a minute, and the hedge closes itself the moment the venue
takes it. You will see one amber `WAITING` line and a reminder every five
minutes, not a wall of criticals.

This is the general rule everywhere in the agent, and it is
[`prop_hedge/standing.py`](prop_hedge/standing.py): **a line that repeats is a
condition, not news.** Both roles poll 20 times a second in local mode, so a
condition that simply holds -- a shut venue, a terminal that will not answer, a
tick that raises -- would otherwise be twenty events a second. On 18 Oct one
of them produced 288,000 identical ERROR lines in four hours, buried every
other line in the log, and left the window in Not Responding.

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
  challenge settles and the next one opens. The agent survives it: `mandate
  .refresh` asks for the pinned id, gets nothing, falls back to whichever lineage
  is active and logs the substitution at WARNING. But the fallback is not meant
  to be the normal path, and the warning is the only sign it happened.
  **`auto`** says so outright — Control host page, *"Follow whatever is open
  (auto)"*.

---

## Tests

```powershell
pip install -e ".[dev]"
python -m pytest -q        # 331 passed

python ops/audit_benchmark.py                        # 83 claims
```

No terminal and no MT5 install needed — everything runs against
`prop_hedge/mt5/fakes.py`. `tests/test_setup_gui.py` builds the real window
offscreen, so it needs a desktop session.

`audit_benchmark.py` is a second, different net. Each of its claims restates
the BROKEN behaviour one of the edge-case audit's sixteen findings described
and asserts the code no longer does it — so the tests prove behaviour and that
proves the **wiring** is still there: a fix removed, a condition quietly
loosened, a guard left computing the right answer with nothing acting on it.
Run it before touching any of the code it names. See
`docs/audits/edge_case_audit_2026-10-27_resolution.md`.

---

## Layout

```
prop_hedge/
  __main__.py      --role prop | hedge, config precedence, the two run loops
  config.py        defaults <- YAML <- environment <- CLI; secrets from env only
  events.py        the one event shape, whatever the transport
  mandate.py       the sizing authority: cached, versioned PER LINEAGE
  sizing.py        hedge_lots = prop_lots x lots_per_prop_lot
  standing.py      say a standing condition once, not twenty times a second
  supervisor.py    process + terminal health, heartbeat, role facts
  store.py         SQLite outbox; survives a restart mid-trade
  bus/             http (control host), direct (loopback), base (local)
  roles/           prop.py watches, hedge.py places and guards the pair
  mt5/             session.py (+ ReadOnly), fakes.py for the suite
  gui/             theme, widgets, system, app — the setup window
agents/            prop.yaml, hedge.yaml, run-*.bat  (machine state, not source)
docs/              plans and the setup runbook
```

Design rationale: [`docs/plans/funding_factory_plan.md`](docs/plans/funding_factory_plan.md).
Step-by-step first-time setup, including the prop-firm side:
[`docs/guide/funding_factory_setup.md`](docs/guide/funding_factory_setup.md). The window's
before/after: [`docs/plans/gui_refactor_plan.md`](docs/plans/gui_refactor_plan.md).
