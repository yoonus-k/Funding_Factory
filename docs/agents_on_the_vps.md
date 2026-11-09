# The agents on the fleet VPS

The two agents now run on the same box as the control host and the
copy-trading fleet, instead of on a PC that has to stay awake.

Install or update, from the directory holding `prop_hedge/`:

```bash
bash deploy/install_vps.sh
```

It is idempotent and never overwrites `agents/*.yaml` or the secrets file.

## Why it needs no extra terminal

Five of the six MT5 terminals already hold real prop accounts and already
report to the control host. So the prop side costs nothing: the agent attaches
to **MT5-4**, which is FTMO 100K #1, the only account currently sitting at its
starting balance and therefore the only one eligible to enter the factory. Its
trades arrive from the copy master, and those are exactly the trades the hedge
mirrors.

Only the hedge needs a terminal that does not exist yet. **MT5-5** is the one
to repurpose — FTMO 100k #2, furthest below its start and last in the migration
queue — which keeps the count at six and the load unchanged. Measured: the
agent's 50 ms poll loop costs **1.4% of one core**, p50 2 ms / p95 8 ms, against
the six terminals' combined ~45%.

## The pieces

| | |
|---|---|
| app | `C:\FundingFactory` = `/root/.wine/drive_c/FundingFactory` |
| interpreter (agents) | `C:\PyFactory\python.exe` — Windows Python 3.11.9 inside the prefix |
| interpreter (window) | the box's `python3` — native Tk, and it can drive systemd |
| secrets | `/opt/prop_hedge/prop_hedge.env`, 0600, outside the app tree so a redeploy cannot touch it |
| units | `prop-hedge-prop.service`, `prop-hedge-hedge.service`, `prop-hedge-heal.{service,timer}` |
| CLI | `/usr/local/bin/factory` |
| desktop | `Funding Factory`, `Factory Status`, `Factory Logs` — on `/root/Desktop` beside the MT5-N icons, and in the Applications menu |

**numpy is pinned to 1.26.4.** 2.x calls `ucrtbase.crealf`, which Wine 10 does
not implement, and the `MetaTrader5` import dies with an unimplemented-function
abort. tcl/tk is not in the embeddable or NuGet Python builds; it comes from
python.org's `tcltk.msi`, extracted with `msiextract`.

## attach_only

Six terminals share one Wine prefix and they belong to the fleet.
`mt5.initialize(login=...)` does not authenticate the caller — **it switches
the terminal's account**. An agent with credentials would therefore log one of
them out at boot, unattended.

So every config here sets `terminal.attach_only: true`. The agent attaches to
whatever account the terminal already holds, and `login` becomes an *assertion*:
`Mt5Session.connect` refuses to open if the account is not the configured one.
A config with `attach_only` and no `login` fails validation, because with
`execute: true` an agent that adopted whatever happened to be on the terminal
could place hedge orders on a prop account.

`HedgeRole._wrong_account` still refuses at order time. That is the right last
line of defence and the wrong first one — by then the agent has been reporting
heartbeats about the wrong account for however long it has been up.

## factory

```
factory status     enabled/active/exit for both units, terminals, control host
factory doctor     what is stopping them, in the order you would fix it
factory go         enable + start both, and at every boot after
factory off        disable + stop
factory start|stop|restart|logs [prop|hedge]
factory gui        the setup window on :20
factory heal       what the timer calls; see below
```

`factory go` is deliberately not part of the install. Enabling the units is
what makes them start at boot, and that should be a decision somebody made,
not a side effect of deploying code.

## Staying up

`Restart=on-failure` with a burst limit, not `always`: a role that cannot start
should stay down and be visible. `prop-hedge-heal.timer` runs every two minutes
and handles the two ways that is not enough:

* **dead** — enabled but not active, because `Restart=` gave up. Nobody else is
  coming, so heal resets the failure counter and starts it.
* **quiet** — the process is alive and has stopped talking to the control host.
  Every outward sign reads healthy while nothing is hedged. This is what
  happened to the terminals on 1–2 September, and it is why the check is on the
  heartbeat in `factory_heartbeat`, not on liveness.

Heal only ever touches an **enabled** unit, so an agent switched off on purpose
stays off, and it gives a freshly started agent twice the stale window to file
its first heartbeat so it cannot restart-loop.

## The setup window

`make_agent` returns a `SystemdAgent` on this host, so Start and Stop are
`systemctl` and the log pane follows journald. Closing the window leaves the
hedge running, which is the whole point. On a PC nothing changes: it still owns
the agents as child processes.

Probes still run as short-lived subprocesses — `MetaTrader5.initialize` binds a
process to one terminal for its lifetime — but through the Wine interpreter,
and in attach mode so a probe cannot sign a terminal out either.

## What is left

1. Put the Exness raw account on **MT5-5** and fill in `terminal.login` in
   `agents/hedge.yaml` (the window's Hedge page writes it).
2. Migrate **FTMO #1** into the factory as a lineage. Until then the prop agent
   must stay down: `factory._apply_event` binds every event to the *active*
   lineage, which today is a `demo` one, so a real FTMO trade would be recorded
   against it.
3. `factory go`.
