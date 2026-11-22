# Adding an account to a box that is already running

For waking a parked terminal — `MT5-3`, say — and putting a new prop account
on it. Everything here is yours to run; none of it needs the author.

---

## 0. First: can this box afford another terminal?

**It is a CPU budget, not a preference.** Measured on the live 2 vCPU box:
**~0.35 of load per running terminal.** Three (one prop, one hedge, the
master) sit at ~1.05. Past **~2.0** the terminals start missing polls, and a
missed poll reads like a copier bug rather than like a full machine, which is
an afternoon you will not enjoy.

```bash
uptime                 # load average, right now
mt5 status             # which terminals are up
mt5 parked             # which are asleep
```

| terminals running | expected load on 2 vCPU | |
|---|---|---|
| 3 | ~1.05 | where the box sits today |
| 4 | ~1.40 | fine |
| 5 | ~1.75 | marginal |
| 6 | ~2.10 | **over** — resize the VPS first |

---

## 1. Decide what kind of account it is

This is the one genuine judgement call, and it changes step 4.

| | **a fleet account** | **a factory account** |
|---|---|---|
| what it is | one more seat in the copier's revolving ladder | a hedged lineage — the factory mirrors its risk onto the hedge account |
| gets a seat? | **yes** — `fleetctl seat`, or it is bound, online and silent | **no, never.** `router.evaluate` gives it a clause of its own that skips seating, the rung and the duty cycle, and `control.seat` refuses it |
| who drives it | the master's signals, routed | the same, but the prop agent watches it and the hedger sizes against it |
| opened with | `fleetctl seat` | the Factory tab / `fleetctl factory open` |

`bootstrap` works this out for you and says which it did.

---

## 2. Put it in `operator.yaml`

Add an entry to `fleet.accounts`:

```yaml
  accounts:
    - login: "14391326"        # the one you already have
      # ...
    - login: "90123456"        # the new one
      server: "FundedNext-Server 2"
      label: "FN #2"
      phase: eval1
      starting_balance: 100000
      risk_pct: 1.0
      node_id: Slave_FN_02     # UNIQUE. See the warning below.
      terminal: 3
```

> **`node_id` must be unique and a duplicate is worse than a mistake.** It
> travels as `X-Node-Id`. An *unknown* id is routed **nothing** — safe, and
> silent. A *shared* id is neither: the router hands both terminals the same
> decisions, and their telemetry overwrites one node row, so one account's
> balance and open positions are reported as the other's. `mt5 preset`
> refuses an id another terminal already uses.

---

## 3. Build the terminal

```bash
mt5 preset 3 --slave-id Slave_FN_02
mt5 writeini 3 --login 90123456 --server 'FundedNext-Server 2' \
               --expert Trade_S --params trade_slave.set
mt5 setpass 3                       # typed, never echoed, never an argument
```

**Check the EA is actually there and current.** A cloned terminal can carry an
old copy under a different folder:

```bash
find /root/.wine/drive_c/MT5-3/MQL5/Experts -name 'Trade_S.ex5'
```

`writeini` resolves `--expert Trade_S` against what it finds and writes the
real subdirectory — it will print `expert 'Trade_S' resolves to
'TradeSync\Trade_S'`. If nothing is found it says so loudly, because
`Expert=` pointing at a file that is not there gives you a terminal that
starts, logs in, draws its chart and **attaches nothing**.

If the copy is stale, compile on your PC and upload — **the box has no
MetaEditor**:

```bash
scp Trade_S.ex5 root@<box>:/tmp/
ssh root@<box> 'mt5 install-ea /tmp/Trade_S.ex5 3'
```

Then start it. **Naming a terminal is what releases it from the park list** —
`mt5 start 3` both unparks and starts, while a bare `mt5 start` (which is what
`mt5-fleet.service` runs at boot) leaves parking decisions alone, so one
survives a reboot:

```bash
mt5 start 3
mt5 ea 3            # did the expert attach?
```

---

## 4. Seed the database

```bash
cd /opt/tradesync
tradesync fleetctl bootstrap --dry-run      # read it first
tradesync fleetctl bootstrap
```

It is idempotent: the existing account reports `ok` and only the new one is
written. It adds the account, seats it (or explains why it must not be), and
binds the node.

> **The node row appears only after the EA has posted once.** If bootstrap
> says *"has never reported"*, the terminal has not started or the EA has not
> attached — go back to step 3, then re-run. This is a `WARN`, not a failure.

Or, if you would rather drive it from your PC:

```bash
python onboard.py --stage 4 --stage 6
```

---

## 5. Check it

```bash
tradesync fleetctl fleet            # bound? seated? online?
tradesync fleetctl firm list        # allocation against the firm's ceiling
tradesync fleetctl overlap          # ~10% is the Revolving Door; climbing is bad
mt5 ea                              # every expert on every terminal
```

Three ways a row can look healthy and copy nothing, all of which the fleet
table draws: **unseated**, **locked**, and **waiting for its ladder rung**.

**And watch the firm's ceiling.** `firm list` now prints
`funded X of Y (Z%) ... room R`. It warns and never refuses — the firm's own
allocation page is the authority and that column is a hand-typed copy of it.

---

## Parking one again

```bash
mt5 stop 3          # naming one PARKS it; `mt5 parked` lists them
```

There is no separate `park` command, and that is the design: **naming a
terminal in `stop` parks it, naming it in `start` releases it**, while the
bare forms systemd runs at boot and shutdown change nothing. So a parking
decision survives a reboot — which is the point, because before it existed
there was no way to take one terminal out of service: you stopped it and the
heal timer started it again within two minutes.

`mt5 unpark N` clears the marker without starting the terminal.

Parking frees the CPU and takes the terminal out of a bare `mt5 start`. It
changes nothing in the database: the account keeps its seat, its history and
its fee.
To stop routing to it as well, decide which you mean —

| | |
|---|---|
| `fleetctl lock` | stops routing, **keeps** the seat |
| `fleetctl unseat` | stops routing, **frees** the seat for someone else |
| `fleetctl account close` | ends the evaluation; keeps its trades and its fee |

A position already open is unaffected by any of the three: instructions
already written are still served, so a trade in the market still takes the
master's modifications and still closes with it.
