# Install — standing this system up on your own machines

**Start here.** This replaces three runbooks for the job of getting running:
[`deploy_hostinger.md`](deploy_hostinger.md) (the VPS),
[`agents_on_the_vps.md`](agents_on_the_vps.md) (the agents) and
[`funding_factory_setup.md`](funding_factory_setup.md) (the factory). Those
three are still correct and are now **reference** — go to them when something
here does not behave, because they explain *why* each piece is shaped the way
it is. This one is the order of operations.

It assumes nothing about you except that you can open a terminal and have an
SSH key on the box.

---

## 0. The one command

```bash
git clone <this repo>
cd Funding_Factory
python onboard.py
```

It interviews you, writes `operator.yaml`, and then runs nine stages over SSH
against your VPS. Before anything else:

```bash
python onboard.py --dry-run     # prints the plan, changes nothing
python onboard.py --doctor      # reports every stage against what exists
```

If a stage fails, fix the thing it names and `python onboard.py --resume`. It
does not start over.

**It installs its own dependencies.** On the first run it works out everything
this machine is missing, installs the whole set in one `pip install -e`, and
carries on; a second run finds nothing to do and goes straight to stage 0. pip
skips what is already there, which is why this is unconditional rather than
clever.

That it has to is not an oversight in the packaging: `pyproject.toml` keeps the
base dependency list **empty** on purpose, so that an edge host whose job is
running a trading terminal cannot drag a library stack along with it. The
packages live in extras, and this reads the extras rather than keeping a second
list of its own.

`--no-install` prints what is missing and stops, for anyone managing their own
environment.

**It ends in shadow and there is no flag that changes that.** See §6.

---

## 1. What you must have before you start

Seven things, and **none of them can be automated** — each needs a payment
method, a phone, or a legal identity. An installer that pretended otherwise
would fail in the middle, which is worse than one that says so here:

| # | what | notes |
|---|---|---|
| 1 | **A VPS.** 2 vCPU, 4GB+, Ubuntu 24.04, and an SSH key on it as root | 2 vCPU runs **two** terminals comfortably. See §2. |
| 2 | **A domain, with an A record pointing at that box** | Not optional — see §3. `onboard.py` resolves it while you are typing it. |
| 3 | **A prop firm challenge.** Login, server and the **investor password** | The prop side is read-only by construction *and* logged in read-only. Only you can get the second. |
| 4 | **A funded hedge account** at a retail broker | **Funded, not just open.** An unfunded one authorises and then reports `trade_allowed=False` with balance 0.00, and the hedge agent correctly refuses to run while hedging nothing. |
| 5 | **The firm's eight rule numbers**, read off their own terms | They have **no defaults**, deliberately: a fail line guessed on your behalf reads healthy right up until the firm closes the account. |
| 6 | **A Telegram bot and a supergroup** (optional, but you want it) | `@BotFather`, Topics **on**, bot as admin with post/edit/pin, then read off the two thread ids. |
| 7 | **Your capital figure** | `fleetctl cash add --kind deposit --amount N`. Without it every ROI figure has no denominator. |

---

## 2. How many terminals — it is a CPU budget

**Start at two: one prop terminal and one hedge terminal.** That is everything
the Funding Factory needs.

Measured on the live box: **2 vCPU with only two terminals up sat at load
~1.0** — half the machine for two of them. Above ~2.0 the terminals start
missing polls, and that reads as a copier bug rather than as a full CPU, which
is a bad afternoon.

The five-seat ladder you will see in the simulator and on the rotation calendar
is the *model's* default and the copier's capability. It is not a starting
requirement, and widening it is measurably **not** free: doubling the accounts
raises the median payout and leaves `effective_accounts` where it was, while
ROI against fees falls — see
[`profile_layer_plan.md` §4](../plans/profile_layer_plan.md).

---

## 3. The domain is not optional, and leaving it blank is not neutral

`deploy.sh` reads an unset `DOMAIN` as "no TLS in front" and does three things:

1. binds uvicorn to **`0.0.0.0`** instead of `127.0.0.1`,
2. runs **`ufw allow 8080/tcp`**,
3. writes **no Caddyfile**.

**Caddy is where the authentication boundary lives.** It is the matcher that
answers 403 to `/trades/active`, `/slaves/sync`, `/executions/closed` and
`/telegram/*`. Those endpoints take **no key by design** — the slave terminals
reach them over loopback — so a no-domain deploy does not merely skip TLS. It
publishes a keyless trade-injection surface, and `/telegram/signal` feeds
trades *into* the copier.

This was found in exactly that state on 2026-11-22, with only the hosting
provider's upstream firewall between the two — and nothing in this repository
manages or asserts that.

---

## 4. The stages, and what each one is for

| stage | what it does | if it fails |
|---|---|---|
| **0 preflight** | ssh answers; the domain resolves **to this box**; vCPU, RAM, disk | Fix the A record or the key. Nothing has been changed. |
| **1 interview** | writes `operator.yaml`, validating each field as you type | — |
| **2 provision** | `deploy/provision_vps.sh`: Wine, the Windows Python, the terminals, the display stack | Run `bash deploy/provision_vps.sh --doctor` on the box; it names every step. |
| **3 control** | `push.ps1` → `deploy.sh`: venv, systemd, Caddy + TLS, ufw, backups, timers | `deploy_hostinger.md` is the reference. |
| **4 seed** | `fleetctl bootstrap`: the database, **policy first** | It names the one value it would not guess. |
| **5 agents** | `install_vps.sh`, then `factory doctor` | The agents can be installed later; nothing above depends on them. |
| **6 terminals** | `mt5 writeini`, `mt5 install-ea`, `mt5 setpass` | §5 below. |
| **7 verify** | the matrix, as pass/fail | Each row names what it wanted and what it got. |
| **8 handover** | what is shadow, what to watch, what is still yours | — |

### Why stage 4 is in that order and not another

Until a `fleet_policy` row exists, `router.routed_instructions` raises
`NoPolicy` and **every slave is refused with a 503**. That is deliberate:
serving everything instead would silently be `copy-all`, which
`checks/doctrine.py` §5 measures as paying a losing trader **nothing in 19 runs
out of 25**.

So `bootstrap` imports the policy **first, always**. Seeding in the obvious
order — buy an account, add it, wonder why nothing copies — is an evening lost.

---

## 5. The terminals, and the one thing not to "fix"

**MT5-1 is the prop terminal and carries the slave EA. MT5-2 is the hedge
terminal and MUST CARRY NO EXPERT AT ALL.**

The hedge side is Python driving MT5 over the `MetaTrader5` package, not an
expert on a chart. So **a missing `Expert=` line in `MT5-2/startup.ini` is
CORRECT and is not a fault.** It was read as one on 20 Nov 2026 and "fixed",
which attached `Trade_S` to the hedge broker's terminal; the heal timer then
restarted that terminal and loaded it. No harm came of it only because the node
was unbound — but the EA's duplicate-guard adopts positions it believes it
opened, and the hedge agent's own XAU positions were sitting right there.

`mt5 writeini` therefore **defaults to writing no expert**, so the dangerous
direction has to be typed out:

```bash
mt5 writeini 1 --login 1234567 --server 'FundedNext-Server 2' --expert Trade_S
mt5 writeini 2 --login 7654321 --server 'Exness-MT5Real33'      # NO --expert
```

Then the password, which **you type on the box**:

```bash
mt5 setpass 1
```

It reads without echo and writes straight into a root-owned `chmod 600`
`startup.ini`. It is never passed as an argument, because arguments are visible
in `ps`, and `onboard.py` opens an interactive SSH session for exactly this
reason — the password never exists in the installer's memory at all.

**Why the login lives in the ini rather than being typed at the terminal:** MT5
persists credentials only on a *clean* exit, and the X server being pulled out
from under Wine is not one. `[Common] Login/Password/Server` removes the
dependency on a graceful shutdown entirely — without it, an upgrade that
restarts the display brings every terminal back sitting on a password dialog.

### The EA

Neither copier EA has an `#include`, so each compiles standalone with the box's
own MetaEditor. Compile, then distribute:

```bash
mt5 install-ea /path/to/Trade_S.ex5 1
mt5 restart 1
```

A running terminal keeps the copy it loaded at start, so the restart is the
half that matters.

---

## 6. It ends in shadow, and that is the point

The factory ships `execute=0` / `require_confirm=1`. It computes every hedge,
freezes K, records every mandate — and **places nothing.**

`onboard.py` has no `--go-live` flag and `fleetctl bootstrap` never sets one.
That is deliberate: the runbook has always said three to four weeks of shadow
and "do not skip it", and **an installer is precisely what makes skipping
easy** — so the installer has to be the thing that refuses.

Watch these for three weeks:

```bash
tradesync fleetctl factory status   # the lineage, K, what a failure would pay
tradesync fleetctl overlap          # ~10% is the Revolving Door; climbing is bad
tradesync fleetctl alerts           # anything uncleared
tradesync fleetctl bankroll         # fees are the denominator of every ROI figure
```

Going live is a separate, deliberate act by someone who has read the numbers:

```bash
tradesync fleetctl factory policy --execute 1 --require-confirm 1
```

---

## 7. Remote desktop: use `ssh -L`, not an open port

`provision_vps.sh` binds VNC to **loopback** (`x11vnc -localhost`). Reach it
with a tunnel:

```bash
ssh -L 5901:localhost:5901 root@<box>
# then point a VNC client at localhost:5901
```

RDP and VNC open to the internet, on a box holding live broker credentials and
accepting a root password, is the largest attack surface this system has. The
installer defaults to the safe shape rather than propagating the other one. If
you deliberately want the ports open, that is what
`deploy.sh`'s `TRADESYNC_ALLOW_PORTS` is for — and `-AllowPorts` must travel
with every deploy afterwards, or ufw takes remote desktop down with it.

---

## 8. When something is wrong

| symptom | look here |
|---|---|
| every slave gets a 503 | no `fleet_policy` row. `fleetctl bootstrap`. |
| the terminals are up and nothing is copied | `mt5 ea` — an expert that was **removed** never retries, and the process, the login and the window all still read healthy. |
| a terminal is up but reports nothing | `fleetctl recon`, then `mt5 heal` (it refuses to restart a terminal holding a position — that case is a human's). |
| the account is bound and online and copies nothing | it may be unseated, locked, or waiting for its ladder rung. The fleet table draws all three. |
| `factory status` says the prop agent is watching another login | the agent's `agents/prop.yaml` and the account row disagree. |
| anything at all | `factory doctor` produces a pasteable report. |

Three reference guides, now that you are running:
[`deploy_hostinger.md`](deploy_hostinger.md) for the control host,
[`agents_on_the_vps.md`](agents_on_the_vps.md) for the agents, and
[`factory_operating_guide.md`](factory_operating_guide.md) for running the
factory day to day.
