# Terminal control from the dashboard

> **Status: plan only.** Nothing here is built.
>
> The ask: see all six terminals with their state, and operate them by
> clicking — wake a parked one onto an account whose login you type, park a
> running one — instead of running `mt5` over SSH.
>
> **It is buildable, and most of the work is not the buttons.** The commands
> already exist and are already idempotent; `mt5.sh` has `start stop unpark
> parked restart writeini preset install-ea setpass ea status heal`. What is
> missing is that the control plane has never known what a *terminal* is, and
> that three of these actions can stop a live account trading.

---

## 1. The one thing the page cannot see today

**The dashboard knows about NODES. It does not know about TERMINALS.** They
are different objects and the difference is the whole feature:

| | a node | a terminal |
|---|---|---|
| is | `Slave_FN_P2` — an EA identity that has **posted telemetry** | `MT5-3` — a directory on the box with a `startup.ini` |
| lives in | the `node` table | `/root/.wine/drive_c/MT5-N/` |
| exists when | the EA has run at least once | the directory exists |
| the page shows it | yes, in the terminals table | **never** |

So a parked `MT5-4` has no node row and is invisible. The current *"terminals
table"* is really a nodes table — which is why it cannot answer *"what is on
this box and what state is it in"*, the question the tab is being asked for.

**Nothing writes terminal state into the database and nothing should.** It is
not a record of what happened, it is the current state of the filesystem, and
a cached copy would be one more thing to go stale. Read it live.

---

## 2. What makes this cheap: the API already runs as root

Checked on the live box: `tradesync.service` has `User=root`. So the API can
read the terminal tree and run `/usr/local/bin/mt5` directly. No agent, no
message queue, no second service.

That is the difference between this being a week and an afternoon, and it is
worth stating because the obvious assumption — that the control plane is
sandboxed away from the terminal layer — is false here.

**But reading and acting are split deliberately:**

| | how | why |
|---|---|---|
| **state** | read the filesystem and `/proc` directly, in-process | cheap, no subprocess per poll, cannot hang |
| **actions** | shell out to `mt5` | that script is the one place that knows how to launch into `:20`, wait for a window, label it, and honour the park list. A second implementation in Python would be the duplicated-model mistake this repo has removed twice |

---

## 3. The read side — `GET /terminals`

One endpoint, dashboard key, no new credential. It composes four sources that
already exist:

```python
{"terminals": [{
    "n": "3",
    "dir": "C:/MT5-3",
    "state": "parked",            # running | stopped | parked
    "pid": None,
    "login": "90123456",          # from startup.ini -- NEVER the password
    "server": "FundedNext-Server 2",
    "symbol": "XAUUSD", "period": "H1",
    "expert": "TradeSync\\Trade_S",
    "expert_present": True,       # does that .ex5 actually exist?
    "params": "trade_slave.set",
    "slave_id": "Slave_FN_02",    # read out of the preset
    "node": {"node_id": "Slave_FN_02", "account_id": 4, "last_ping": "..."},
    "account": {"id": 4, "label": "FN #2", "phase": "eval1",
                "open_positions": 0, "seated": True},
    "warnings": ["..."]
}],
 "load": [1.05, 1.10, 1.13], "cores": 2, "budget": {"running": 3, "max": 4}}
```

| field | source |
|---|---|
| the directory list, `login`/`server`/`expert`/`params` | `startup.ini`, parsed for **key names and non-secret values only** |
| `state` | `/opt/tradesync/parked/<n>` exists ⇒ parked; else a process match ⇒ running |
| `slave_id` | `MQL5/Presets/<params>` |
| `expert_present` | `find MQL5/Experts -name <expert>.ex5` |
| `node`, `account`, `open_positions`, `seated` | the database, as the fleet table already does |

**`Password=` is never read, never returned, never logged.** The parser skips
that key by name. This is the same file `mt5 setpass` goes to lengths to keep
out of `ps`, and a JSON endpoint that merely *could* return it is a worse
mistake than any convenience it buys.

### The warnings are the point

`expert_present: False` is the headline one — `Expert=` pointing at a file
that is not there gives a terminal that starts, logs in, draws its chart and
attaches **nothing**, with every outward sign healthy. The page should draw
that in red before anyone clicks anything. (This exact state was created on
the live box on 2026-11-22 by `onboard.py` and would have surfaced on the
next restart.)

Also worth a warning each: a `slave_id` shared with another terminal; a
running terminal whose `startup.ini` has changed since it booted (the latent
case — see §6); no `params` on a terminal carrying the slave EA.

---

## 4. The write side — four actions

```
POST /control/terminals/{n}/start     wake it
POST /control/terminals/{n}/stop      stop and park it
POST /control/terminals/{n}/configure {login, server, slave_id, expert?}
POST /control/terminals/{n}/install-ea {source}
```

All behind the dashboard key, all audited through `safety.audit` like every
other control operation — which also means they announce themselves on
Telegram for free, because `notify.AUDIT_EVENTS` hangs off that chokepoint.

**`configure` is `mt5 preset` then `mt5 writeini`, in that order**, because
`writeini --params` has to name a file that exists. Both are idempotent and
both already refuse the dangerous cases: `preset` refuses a `slave_id`
another terminal uses, and `writeini` resolves the expert against the
filesystem and warns when it cannot find it.

### They run in a thread and the page polls

`mt5 start 3` waits for a window and can take 10–30 seconds. The endpoints
are `def`, not `async def`, so a blocking call holds a worker thread — and
the page polls `/dashboard/data` every 2 seconds anyway.

So: the POST starts the work, records `{terminal, action, started_at, state}`
in memory, and returns at once. `GET /terminals` reports `busy: "starting"`,
the button disables, and the row settles by itself. **No new table** — an
in-flight action is not a record, and a process restart losing it is correct.

---

## 5. What the page must NOT do: the password

**`mt5 setpass` stays on the box, and the tab tells you so.**

The whole design of that command is that the password is read without echo,
written straight into a root-owned `chmod 600` file, and **never passed as an
argument, because arguments are visible in `ps`**. A web form would put the
single most sensitive value in the system into a POST body, a browser's form
state, and whatever the request log keeps.

So the flow ends one step short, on purpose:

> **MT5-3 is configured and has no password yet.** Run this on the box:
> `ssh root@<host> 'mt5 setpass 3'` **[copy]**

That is one command instead of eight, which is the win the tab is actually
for. If this later feels wrong, the right answer is a one-shot token that
lets the *browser* open a terminal session — not an endpoint that accepts a
broker password.

---

## 6. The guards, which are most of the work

Each of these is a way for a click to stop live trading. None is hypothetical;
each matches a rule the system already enforces somewhere else.

| action | refuse / warn when | why |
|---|---|---|
| **stop** | the account holds an **open position** | `mt5 heal` already refuses exactly this. Reconnecting is cheap when flat and is not when it is not. **Refuse**, with an override that names what is open |
| **stop** | it is the **master** | nothing is copied at all, and every slave below goes on looking perfectly healthy. **Confirm**, loudly |
| **stop** | it is the **hedge** terminal with hedge positions open | the hedger cannot manage what it cannot reach. **Refuse** |
| **start** | the box is at its **CPU budget** | ~0.35 load per terminal on 2 vCPU; past ~2.0 terminals miss polls, which reads as a copier bug. **Warn** with the measured numbers |
| **configure** | the terminal is **running** | the new `startup.ini` is latent until restart, so the UI must say "nothing has changed yet" and offer the restart as a separate, guarded click |
| **configure** | `slave_id` is already in use | the router hands both terminals the same decisions and their telemetry overwrites one node row. **Refuse** — `mt5 preset` already does |
| **configure** | the expert cannot be found | **Warn**, and link the install-ea action |

**Refuse, not silently skip.** And the refusal names the thing to do about it —
the house rule that *"no" without "go there instead"* is how an operator ends
up editing the database by hand.

---

## 7. The UI

Extend **🖥 Terminals & Trades**, which already exists (`panel-terminals`),
with a terminals panel **above** the current slaves table. They answer
different questions and both are wanted: *what is on this box* above, *what is
reporting* below.

One row per `MT5-N`, in the order `mt5.sh`'s `ALL` lists them so the page and
the launcher cannot disagree:

```
 terminal  state     account            node          expert           load
 MT5-M     running   (master)           Master_VPS    TradeSync\Trade_M   ⋯
 MT5-1     running   FN P2  eval2 S1    Slave_FN_P2   TradeSync\Trade_S   ⋯
 MT5-2     running   hedge 252899743    —             (none — correct)    ⋯
 MT5-3     parked    —                  —             TradeSync\Trade_S   ⋯
 MT5-4     parked    —                  —             ⚠ not installed     ⋯
```

- **`⋯` per row, not a strip of glyphs.** The fleet table already learned
  this: seven unlabelled squares read as seven equal actions when the first
  edits a label and the last erases 61,118 rows. One menu, grouped *what it
  is* / *what it runs* / *stopping it*, each item carrying the value it would
  change.
- **"(none — correct)"** on the hedge terminal, spelled out. A blank cell
  there invites exactly the 20 Nov 2026 fix that attached `Trade_S` to the
  hedge broker.
- **Wake** opens a dialog asking login, server and `slave_id`, pre-filled from
  `operator.yaml` when an entry names that terminal — so the ordinary case is
  confirm-and-click.
- **The CPU budget is a line above the table**, not a surprise in a dialog:
  *"3 of 4 terminals, load 1.05 — one more is fine"*.
- **Do not redraw while a menu is open.** The 2-second poll destroys the
  button the menu is anchored to; `renderFleet` already returns early for
  this reason.

---

## 8. Phases

| # | what | size |
|---|---|---|
| **1** | `GET /terminals` + the read-only panel. No buttons | **M** — this alone answers *"what is on this box"*, which nothing does today |
| **2** | start / stop, with the §6 guards and the busy state | **M** |
| **3** | configure (preset + writeini), with the `operator.yaml` pre-fill | **M** |
| **4** | install-ea from an uploaded `.ex5` | **S**, and it needs an upload path that does not exist yet |

**Phase 1 is worth shipping on its own**, and it is the half that catches
faults rather than causing them: `expert_present: False`, a duplicated
`slave_id`, a terminal whose ini has drifted from what it booted with. None of
those is visible anywhere today, and two of them were live on this box
yesterday.

---

## 9. What this does not replace

`mt5` over SSH stays, and the tab is a convenience over it rather than a
replacement:

- **`mt5 setpass`** — §5, and permanently.
- **`mt5 savetemplate`** — it has to stop the terminal to read what MT5 wrote
  on exit, which is a worse thing to do from a web button than from a prompt.
- **`mt5 heal` / the heal timer** — a watchdog must not depend on a browser.
- **compiling the EA** — the box has no MetaEditor; it is built on a PC and
  uploaded. Phase 4 moves the *upload*, not the compile.
