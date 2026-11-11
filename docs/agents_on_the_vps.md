# The agents on the fleet VPS

The two agents now run on the same box as the control host and the
copy-trading fleet, instead of on a PC that has to stay awake.

Install or update, from the directory holding `prop_hedge/`:

```bash
bash deploy/install_vps.sh
```

It is idempotent and never overwrites `agents/*.yaml` or the secrets file.

## Which terminal is which

Since 11 November 2026 the box runs **three** terminals, not six, and two of
them belong to the factory:

| | account | chart | EA | role |
|---|---|---|---|---|
| **MT5-M** | MetaQuotes-Demo 112809239 | XAUUSD H1 | `Trade_M` as `Master_VPS` | the signal source |
| **MT5-1** | FundedNext STLR 2-Step **Phase 2**, 14390230, 100,000.00 | XAUUSD H1 | `Trade_S` as `Slave_FN_P2` | the prop account: the copier fills it, the prop agent watches it read-only |
| **MT5-2** | Exness-MT5Real33 252899743 "Prop-Hedge", hedging, 1:2000 | XAUUSD H1 | none | the hedge account, the only one written to |

MT5-3, MT5-4 and MT5-5 are **parked** (`mt5 parked`): stopped, and stopped in a
way `mt5 heal` will not undo. Their accounts — FundedNext #3, FTMO #1, FTMO #2 —
keep their balances at the broker and their rows on the control host; they are
simply no longer running on this box, which is what took the load off it after
Hostinger capped the machine at 30% CPU.

**Every one of those three lines is in a `startup.ini`, not in a saved
profile.** `clean_profile()` wipes the charts before every launch precisely so
that the file, and not whatever was last on screen, decides what a terminal
comes back as. An EA attached by hand in the GUI is lost the moment the process
is killed, and a terminal that comes back without it looks perfectly healthy
while copying nothing.

MT5-2's `[StartUp]` has **no `Expert=` line**, and that is the point of that
terminal: its orders come from the hedge agent, which mirrors the prop account.
A `Trade_S` there would also copy the master down onto it -- the same
direction, not the opposite -- and cancel out the thing it is meant to hedge.

**`Slave_FN_P2`, not `Slave_01`.** That id is FundedNext 100k #1 (account 3)
and every execution and snapshot it has ever filed is keyed to it; pointing it
at a different broker account would merge two accounts' histories.

The node starts **unbound**, which means `SKIP_NODE_UNBOUND`: it reports and
receives nothing. Binding it is what turns copying on -- see
`fleet.bind_node`, which allows a slave on a factory account exactly when the
prop agent is watching that account, and refuses otherwise.

Measured: the agent's 50 ms poll loop costs **1.4% of one core**, p50 2 ms /
p95 8 ms.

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

Both agents are enabled and running. Two things still block a real hedge, and
neither of them is on this box.

1. **Exness has the hedge account disabled.** The terminal authorises fine and
   then the journal says `trading has been disabled - disabled on server` and
   `balance management has been disabled`. `account_info` agrees: balance 0.00,
   `trade_allowed=False`, `limit_orders=0` — while the terminal's own
   AutoTrading toggle is on, so this is Exness's side, not MT5's. It needs
   funding or reactivating in the Personal Area. Until then the hedge agent
   loops on `connect failed: hedge terminal reports trade_allowed=False`, which
   is the correct refusal: it will not run while hedging nothing.
2. **No lineage is open.** `active_lineage` finds none (account 36 is open but
   its ledger is retired), so the prop agent reports
   `the control host has no lineage to hedge` and keeps watching. **Open the
   lineage before trading the phase 2 account**: with no active lineage
   `_apply_event` still records a `hedge_position`, with a NULL `account_id`.
   The lineage is `fundednext-100k`, phase `eval2`, starting 100,000 — and the
   stake is the Phase 1 fee already paid, so `fee: 0` with the sunk cost
   *carried*, not charged to the bankroll again.
