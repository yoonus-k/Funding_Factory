# Testing the factory across two machines, locally

*PC acts as the VPS. Laptop runs the prop terminals. Written 1 Dec 2026, after
the multi-hedge agent work landed.*

The point of this rehearsal is the one thing a single machine cannot prove:
that a prop role on a **different box** reaches the control host, stamps its
fills with **its own lineage**, and that the hedge role sizes each fill from
**that lineage's K** rather than from whichever mandate happened to arrive
last.

---

## 0 · Demo accounts, real terminals

This rehearsal runs the system **exactly as it runs live** — real MT5
terminals, real connections, real orders — on **demo** accounts. The only
things isolated are the database (`storage\test\tradesync.db`) and the port
(8082), so nothing here can reach the live record or the VPS.

Two launchers do the work:

| | |
|---|---|
| `desktop\Test Dashboard (new DB).bat` | the control host, new empty DB, port 8082 |
| `desktop\Test Agents.bat` | the agents, from `agents\test\*.yaml` |

**`agents\test\README.md` is the one to read first.** The fact that will
cost you an evening otherwise: `mt5.initialize(login=...)` **switches the
terminal's account**, so every agent needs its **own MT5 installation**, not
just its own login. Two agents on one `terminal_path` log each other out,
repeatedly, and it looks like a flaky connection.

**Start with `execute: false`** on the hedge config — it ships that way. The
agent computes and reports every hedge without sending one. Watch a full prop
trade arrive on the page first, then turn it on.

## 0b · What must be true before you start

- `max_lineages` is **1** by default. Everything below works at 1, and one
  lineage is the right way to do the first run — if the wire does not work
  with one account it will not work with three.
- The agents need **Windows Python + the `MetaTrader5` package**. The control
  host needs the **Linux-or-Windows venv** with fastapi. They are two
  runtimes and this is the commonest mistake in this repository.
- Nothing here touches the live VPS. Use a **separate database file**.

---

## 1 · The PC: be the VPS

```powershell
# a database of its own -- NEVER the live one
$env:TRADESYNC_DB = "D:\factory-test\tradesync.db"
$env:TRADESYNC_DASHBOARD_KEY = "pick-something-long"
$env:TRADESYNC_MASTER_KEY    = "pick-something-else"

python serve.py --host 0.0.0.0 --port 8080
```

**`--host 0.0.0.0` is the whole point** and is also the risk. On the VPS,
Caddy stands in front and refuses the slave endpoints from outside; here
there is no Caddy, so the port is open to your LAN. Do this on a network you
control, and close it afterwards.

Find the PC's LAN address — the laptop needs it:

```powershell
ipconfig | findstr /i "IPv4"
```

Windows Firewall will block the port until you allow it:

```powershell
New-NetFirewallRule -DisplayName "factory-test" -Direction Inbound `
    -LocalPort 8080 -Protocol TCP -Action Allow -Profile Private
```

Check from the laptop's browser: `http://<pc-ip>:8080/health` should answer
`{"status":"ok",...}`.

---

## 2 · The PC: seed a firm, a policy and a lineage

```powershell
$env:TRADESYNC_DB = "D:\factory-test\tradesync.db"
python -m tradesync.live.fleetctl factory status      # creates the schema
```

Then open `http://localhost:8080`, paste the dashboard key once, and on the
**Factory** tab:

1. **🏛 Firms** → add the firm you are rehearsing (target, fail line, fee).
2. **Buy a challenge** → the lineage opens and K is frozen for phase 1.

K is `sunk / (max-loss% − friction)`, so a lineage with no fee has no K and
hedges nothing. Put the real fee in, even for a rehearsal.

---

## 3 · The laptop: one prop role per prop account

One process per account, each with its **own `node_id`** and its **own
`lineage_id`**. Write a config per account:

```yaml
# prop-A.yaml
role: prop
node_id: prop-A                 # how the dashboard names this host
lineage_id: "2"                 # THE ACCOUNT ID, not `auto` -- see below
bus:
  kind: http
  base_url: http://<pc-ip>:8080
terminal:
  terminal_path: C:\MT5-prop-1\terminal64.exe
  login: 12345678               # the DEMO account
  server: Exness-MT5Trial
  password_env: PH_TEST_PROP_1_PASSWORD
```

```powershell
python -m prop_hedge --config prop-A.yaml
```

> **Do not leave `lineage_id: auto` once you run more than one.** `auto`
> means *follow whatever is open*, which is one answer while one challenge
> is running and a coin toss the moment two are. The agent now **refuses**
> rather than picking — it stands down and tells you to pin it — because a
> fill stamped with the wrong lineage is hedged from another account's K and
> the pair looks perfectly normal while it happens.

Repeat for `prop-B.yaml`, `prop-C.yaml` — different `node_id`, different
`lineage_id`, different terminal.

---

## 4 · The hedge role: one process, however many prop accounts

```yaml
# hedge.yaml
role: hedge
node_id: hedge-1
bus:
  kind: http
  base_url: http://<pc-ip>:8080
terminal:
  terminal_path: C:\MT5-hedge\terminal64.exe
  login: 87654321
  server: Exness-MT5Trial
  password_env: PH_TEST_HEDGE_PASSWORD
```

It needs **no `lineage_id`**, and that is the design: it serves all of them.
On every refresh it pulls `GET /factory/mandates` — the whole set — and keeps
one mandate per lineage. Each incoming fill is handled under the mandate for
**its own** lineage, and a fill it has no mandate for is **not handled at
all** rather than sized from somebody else's K.

Run it on the PC or the laptop; it only needs to reach the control host and
its own broker terminal.

---

## 5 · What to watch, and what proves it worked

On the **Factory** tab:

| | |
|---|---|
| **🏭 roles** | both prop roles and the hedge role online, each by its own `node_id` |
| **⚖ The float, shared** | one row per lineage, each with its own K and reservation |
| **the switcher** | appears above the cards once two lineages are open |
| **pairs** | each pair's `account_id` is the lineage that actually traded |

The one that matters: place a trade on prop account A and check the pair's
`k_at_open` equals **A's** K, not B's. That is F3, and it is the fault this
whole build exists to make impossible.

Then run the reconciliation by hand and read it:

```powershell
python -m tradesync.live.fleetctl factory recon
```

`I6` is the check that says every pair belongs to its own stage's lineage.
On a two-machine rehearsal it is the proof the wiring is right.

---

## 6 · Going to two lineages

Only after one works end to end:

1. **Factory → policy →** `Lineages at once` = 2.
2. **Allocator enforces** = `enforce`. A second lineage is refused while the
   allocator is in shadow, deliberately: two lineages sharing a float with
   nothing deciding between them is the one fault in this design with no
   rollback.
3. Buy the second challenge. It is refused if the float is already
   over-committed, and the refusal says by how much.
4. Pin the second prop role to the new account id.

**Size the float for it.** With a symbol mix the hedges do not net, so the
broker holds margin on the full sum. The measured daily adverse excursion on
this record is **1.45% mean, 3.47% worst**, and the reservation already
carries a 1.5× multiplier for it — but the float has to be able to pay.

---

## 7 · Tearing it down

```powershell
Remove-NetFirewallRule -DisplayName "factory-test"
```

and delete `D:\factory-test\`. The rehearsal database is not the live one and
nothing here ever touched the VPS.
