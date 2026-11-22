# Production readiness — an honest review

> **Reviewed 2026-11-22**, against the live box and the repository as it stands.
> Written to be acted on, so it leads with what is wrong rather than with what
> works.

**The short answer: it is already in production, and it is not yet ready to be
handed to someone who cannot read the code.** Those are different bars and the
gap between them is the list below. Nothing here is a design flaw; it is six
loose ends, two of which are live on the current box right now.

---

## The verdict in one table

| | |
|---|---|
| **Correctness** | **Strong.** 466 pytest items, 417 control-centre checks over HTTP, 83 audit claims, 72 factory/parity scenarios, a stylesheet check and a page-parse guard. Schema at v45 with 45 ordered migrations and a version gate that refuses mixed-shape rows. |
| **Operability** | **Strong.** Every `fleetctl` command is also a button. A kill switch with three doors. Auto-heal with four guards. A watchdog on a one-second loop. Nightly backups, running and verified below. |
| **Installability** | **Good, newly.** `onboard.py` + `provision_vps.sh` + `fleetctl bootstrap` land this month. The detection half is proven against a known-good box; **the install half has never run on a bare VPS** — see gap 4. |
| **Security posture** | **The weakest axis, and gap 1 is why.** |
| **Recoverability** | **Adequate, with one real hole** — gap 6. |
| **Commercial readiness** | **Not there.** No licence, no support boundary, no statement of what it does not promise. See [`handover.md` §5](../guide/handover.md). |

---

## Gap 1 — RDP and VNC are open to the internet. **Live, now.**

Measured on the box on 2026-11-22:

```
3389/tcp   ALLOW   Anywhere        <- RDP
5900/tcp   ALLOW   Anywhere        <- VNC
```

This is the largest attack surface the system has, on a machine holding live
broker credentials in root-owned ini files, and `tasks.py deploy` passes
`-AllowPorts "3389/tcp,5900/tcp"` on **every** deploy, so it is actively
maintained rather than left over.

It is also already fixed for anyone installing *next*: `provision_vps.sh`
writes `x11vnc ... -localhost`, so a new box's VNC is loopback-only and reached
with `ssh -L 5901:localhost:5901 root@<box>`.

**What to do, in order:**

1. confirm the tunnel works: `ssh -L 5901:localhost:5901 root@<box>`, then
   point a VNC client at `localhost:5901`;
2. bind the existing `mt5-view` to loopback (`-localhost`) and restart it;
3. drop the ports — `ufw delete allow 3389/tcp`, `ufw delete allow 5900/tcp`;
4. **and change `VPS_ALLOW_PORTS` in `tasks.py` to `""`**, or the next deploy
   puts them straight back. This is the step that makes it stick.

Severity: **high**. Effort: an hour, including proving the tunnel first.

---

## Gap 2 — `mt5 ea` is blind to yesterday. **Live, now.**

`mt5 ea` exists to catch the one failure where every outward sign reads
healthy: the process is up, the broker is connected, the window is there, and
**the expert was dropped and never re-attached.** It happened twice in two
days (1 and 2 September), both times after `apt-daily-upgrade` restarted the
display out from under Wine.

The command reads the terminal's log — and **the log it reads is *today's***,
`logs/YYYYMMDD.log`. So:

- an expert dropped **this morning** is caught;
- an expert dropped **yesterday**, on a terminal that has been up since, reads
  *"no expert has been loaded today"* — which is exactly what a healthy
  long-running terminal also reports.

The two states are indistinguishable, and the second one is the silent failure
the command was written for.

**Why it is not fixed here:** this is a watchdog on live trading terminals and
the fix is a design call, not a patch. The candidates are to walk back through
logs until the most recent `loaded successfully` / `removed` pair is found, or
to stop reading logs and ask the terminal what is attached. Both change what
"healthy" means.

Severity: **high**. Effort: half a day, plus a decision.

---

## Gap 3 — a doctrine check that cannot see the shipped configuration

`checks/doctrine.py:104` asserts:

```python
config.stagger_for(phase) >= on + off        # the ladder rung is >= one duty period
```

`defaults.yaml` ships `stagger_trades: 1` against a `4/1` duty cycle, so the
shipped configuration **does not satisfy it** — and the check never notices,
because it only ever runs against `common.DOCTRINE_BASELINE`, which injects
`stagger_trades=5` before asserting it.

CLAUDE.md states the shipped rung both ways in the same section.

A check that passes by not looking at the shipped configuration is a failure
mode this repository has documented several times over. Either the default or
the floor is wrong; measurement says a rung of 5 is *worse* at these settings
(ROI 746% → 327% at five seats, [`profile_layer_plan.md` §4](../plans/profile_layer_plan.md)),
which suggests the floor is the thing to revisit.

Severity: **medium** — it misleads rather than breaks. Effort: a decision, then
an hour.

---

## Gap 4 — the provisioner's install path has never run

`provision_vps.sh --doctor` reports **0 findings** against the live box, which
proves every *detection* branch. No step has ever actually installed anything,
because the only box available already had all of it.

The three steps most likely to need a human the first time:

- the **MT5 installer** under Wine (`/auto /portable`) — it needs an X display
  even unattended, and silent-install flags change between builds;
- the **NuGet Python unpack** — the layout under `tools/` is assumed;
- **`pip install` inside the prefix** — the numpy 1.26.4 wheel is the pin that
  matters and pip will happily offer 2.x.

The script is written to fail loudly and resumably at each, and says of the MT5
step that it is "the step most likely to need a human". That is honest, not a
substitute for running it.

Severity: **medium**. Effort: one throwaway VPS for an afternoon. **This is the
single highest-value thing on the list**, because it converts the whole
onboarding claim from "written" to "proven".

---

## Gap 5 — git history still holds the old broker logins

Untracking `agents/*.yaml` on 2026-11-22 removed them from the working tree.
Anyone given a clone still gets the history.

Leave it / rotate / rewrite — see [`handover.md` §3](../guide/handover.md).
Not a default, and nothing here chooses.

Severity: **medium**, and entirely dependent on whether those accounts still
exist. Effort: minutes to decide, an afternoon to rewrite.

---

## Gap 6 — the backups are on the box they protect

Verified healthy: `tradesync-backup.timer` fires nightly at 21:55, the last
seven dailies are present, and the most recent run exited clean.

They are all in `/var/backups/tradesync/` **on the same VPS**. A provider
incident, a disk failure or a compromise takes the database and its backups
together.

The runbook already says *"rehearse a restore before trading this"* and gives
the commands — but nothing asserts that it was ever done, and nothing copies a
backup off the machine.

**What to do:** one `scp` in a timer to anywhere else (a second VPS, object
storage, your PC), and a quarterly restore rehearsal:

```bash
zcat /var/backups/tradesync/<file>.db.gz > /tmp/restore-test.db
sqlite3 /tmp/restore-test.db "PRAGMA integrity_check;"
```

Severity: **medium**. Effort: an hour.

---

## What is genuinely strong, and should not be re-litigated

Listed because a review that only names faults gives a false picture, and
because each of these is the thing that would otherwise be rebuilt by someone
who did not know it was already handled:

- **The auth boundary is split by owner, not by prefix.** `/trades/open` is the
  master's and `/trades/active` is the slaves'; they cannot be one rule. A new
  endpoint has to be classified deliberately instead of inheriting an answer.
- **Failing closed is the default and it is loud.** No fleet policy ⇒ 503 to
  every slave, `routing: "no policy -- slaves are being refused"` on
  `/admin/status`. Serving everything instead would silently be `copy-all`.
- **The kill switch takes back only what has not reached the market.** A filled
  position is left alone, because withdrawing its instruction would make every
  slave read the absence as "the master closed it" and flatten the fleet.
- **"Do not start" and "do not continue" are kept distinct**, in the signal
  TTL, the news guard and the kill switch. This repository shipped the
  confusion twice and now has three separate guards that each refuse to make it
  again.
- **Money is conservative by construction.** A fee is always a bankroll
  expense; `system_reset` keeps the cash ledger by default; `account_delete` is
  not `account_close`; a reset seats nobody.
- **The simulator and the live fleet are one model.** `LiveView ⊂ RunView ⊂
  Simulator`, and `checks/parity.py` asserts the two config paths cannot drift.
- **Over-hedging is the guarded direction.** K is frozen per stage and the
  friction allowance is measured from settled outcomes, not from a parts list.

---

## The order I would work in

| | | why |
|---|---|---|
| 1 | **Gap 4** — run the provisioner on a throwaway VPS | converts the onboarding claim from written to proven, and everything in the handover rests on it |
| 2 | **Gap 1** — close 3389/5900, blank `VPS_ALLOW_PORTS` | live exposure, and an hour |
| 3 | **Gap 6** — one off-box backup copy | an hour, and it is the difference between an incident and a loss |
| 4 | **Gap 2** — decide what `mt5 ea` should read | needs a decision first |
| 5 | **Gap 5** — decide about the history | a decision, then minutes or an afternoon |
| 6 | **Gap 3** — reconcile the rung against the floor | a correctness-of-documentation issue, not an operational one |

Then, and only then, the commercial items in
[`handover.md` §5](../guide/handover.md): a licence, a support boundary, and a
plain statement of what the system does not promise.
