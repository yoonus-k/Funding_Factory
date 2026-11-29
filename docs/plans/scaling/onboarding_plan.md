# Onboarding — a second operator, on their own PC and their own VPS

> **Status: BUILT, 2026-11-22. Phases 0–5 are in.** Phase 6 (master fan-out) is
> parked — see [`profile_layer_plan.md` §2.1](profile_layer_plan.md), where the
> decision that each operator trades their own accounts retired it.
>
> | phase | shipped as |
> |---|---|
> | **0** de-personalise | `operator.yaml` + `src/tradesync/operator.py` + `checks/operator.py`; `agents/*.yaml` untracked with `.example` files |
> | **1** provision | `deploy/provision_vps.sh` — `--doctor` reports **0 findings** against the live box |
> | **2** seed | `fleetctl bootstrap` — idempotent, policy first, opens no lineage |
> | **3** terminals | `mt5 writeini` (no `Expert=` unless asked) and `mt5 install-ea` |
> | **4** the wizard | `onboard.py` — nine stages, `--dry-run` / `--doctor` / `--resume` |
> | **5** one runbook | [`docs/guide/install.md`](../../guide/install.md); the three old guides become reference |
>
> The sections below are the design and the reasoning, kept as written. Where
> the implementation departed from them it is noted inline — §5's step 7 is the
> main one: the hedge account row is **discovered** from the agent's first
> heartbeat (`factory._discover_hedge_account`), so `bootstrap` must not create
> it and does not.
>
> It answers one question: *can a second person be handed this system and get it
> running on their own machines, prompted for what only they know, without coming
> back to the author?*
>
> **When this was written: no.** The gap was smaller than it looked, and not
> evenly distributed — the agent half was already close to one-click and the VPS
> half had no installer at all. The shape of the work was **de-personalise, then
> provision, then seed, then wrap**, in that order, and that is the order it was
> built in.
>
> This is the sequel to [`profiles_plan.md`](profiles_plan.md), which already
> settled the architecture question: **one deployment per trader, because the prop
> firms forbid two traders on one device or IP.** That is assumed here and not
> re-argued. This document is about the *installation*, not the topology.

---

## 1. The direct answer

| | |
|---|---|
| Is there a one-click installer? | **No.** |
| Is there most of one? | **Yes — for the agents.** `desktop\Funding Factory.bat` genuinely is one double-click, and the setup window does the rest. |
| What has no installer at all? | **The VPS base layer.** Wine, the Windows Python, the MT5 terminals, the display stack. `install_vps.sh` *checks* for them and exits if missing. |
| Biggest single blocker? | **The repo is hardcoded to the current operator**, including two tracked YAML files holding real broker logins. |
| Can it ever be fully hands-off? | **No, and it should not be** — see §7. Roughly eight things can only be done by a human with a payment method and a phone. |

A fair estimate: **~70% of the machinery exists**, and what is missing is
concentrated in one place (the VPS bootstrap) plus one cross-cutting cleanup
(operator identity).

---

## 2. What already exists, and is good

Worth stating plainly, because the temptation with "build an installer" is to
rewrite things that already work.

### The agent on a PC — already essentially one-click

| | |
|---|---|
| `desktop\Funding Factory.bat` | First run builds `.venv`, runs `pip install -e ".[agent]"`, opens the window. Every run after just opens it, no console left behind. |
| `desktop\install_shortcut.ps1` | Desktop + Start-menu shortcut with the app's icon, pointed at the `.bat` inside the repo so `git pull` keeps it working. |
| `prop_hedge.setup_gui` — five pages | Cockpit (one verdict: *will my next prop trade be hedged?*), Control host, Prop account, Hedge account, Logs. |
| `gui/system.py` | `find_terminals()` discovers MT5 installs; `probe()` logs into one and reports back; `store_secret()` writes the three secrets to the **user environment**, never to a file; `write_configs()` writes both YAMLs; `api()` tests the control host; the GUI can open the first lineage and start/stop both agents. |
| `ON_FLEET_HOST` | The same window drives **systemd units** on the VPS and **subprocesses** on a PC. One GUI, two hosts. |

**This is the part not to rebuild.** It already asks for what it needs and acts
on the answers.

### The control plane — a good idempotent deployer

| | |
|---|---|
| `push.ps1` | Packs `tradesync/`, **refuses to upload** an archive containing `tradesync.db`, a `.env` or `bootstrap_admin_key.txt`, uploads, runs `deploy.sh`, then verifies reachability *from the client side* — a different question from the server's own curl. Takes `-VpsHost -Domain -AllowPorts -DashboardKey -MasterKey -SkipDnsCheck`. |
| `deploy.sh` | venv, systemd, Caddy + TLS, ufw, backups, four timers, `mt5.sh` into `/usr/local/bin`, the `needrestart` guard. **Mints both keys on first install and never touches them again**; `tradesync.env` survives a redeploy. Parameterised by `DOMAIN`, `LOCAL_ONLY`, `TRADESYNC_ALLOW_PORTS`. |
| `install_vps.sh` | Stages and **swaps** the agent tree (never copies over the top), writes the two systemd units, `/usr/local/bin/factory`, desktop entries — and **never overwrites the agent YAML or the secrets** once they exist. Has a `doctor`. |
| `mt5.sh` → `/usr/local/bin/mt5` | `launch status ea heal savetemplate setpass`. `setpass` reads without echo and writes into a root-owned 0600 ini, never as an argument. |
| `fleetctl` | Full CRUD for firms, accounts, nodes, seats, policy, factory policy, cash — every command also a button on the page. |

So: **two of the three hosts are solved.** The missing one is the VPS *below*
`install_vps.sh`.

---

## 3. Gap 1 — the repo is personalised to the current operator

This is the cheapest gap to close and the one that blocks everything else,
because a second operator's first `git clone` currently hands them someone
else's trading accounts.

### 3.1 Tracked files holding real account identity

```
agents/prop.yaml     login: 472872008   server: Exness-MT5Trial16
agents/hedge.yaml    login: 474724154   server: Exness-MT5Trial15
                     control_url: https://sync.trading2030.online   (both)
```

**Both are tracked in git.** `agents/.setup.json` and `local.env` are correctly
ignored; these two are not. Two consequences, and the second is worse than the
first:

1. A new operator's agents start pointed at **another person's broker accounts
   and another person's control host**. The setup window overwrites them on
   Save — but only on Save, and `run-prop.bat` works without it.
2. The current operator's account numbers are **published in the repository
   history**. Untracking them now does not remove them from history; that is a
   separate decision (see §8).

### 3.2 Every other hardcoded operator value

| where | value | matters because |
|---|---|---|
| `src/prop_hedge/gui/system.py` | `DEFAULT_CONTROL = "https://sync.trading2030.online"` | the new operator's setup window defaults to the wrong box |
| `tasks.py` | `VPS_HOST`, `VPS_DOMAIN`, `VPS_ALLOW_PORTS` | `tasks.py deploy` would deploy **to the author's VPS** |
| `src/tradesync/live/pull_db.ps1` | the IP | pulls the wrong database |
| `mql5/copier/Trade_M.mq5` | `input API_URL = "https://sync.trading2030.online"` | the new master EA **posts live trades to the author's fleet** unless the input is changed |
| `deploy/install_vps.sh` | logins `14390230` / `252899743`, `C:\MT5-1` / `C:\MT5-2`, node ids `prop-vps-fn-p2` / `hedge-vps-exness`, `starting_balance: 100000`, `watch_symbol: XAUUSD` | seeds the VPS agents with the author's accounts |
| `docs/guide/*.md` | the IP and domain inline | a new operator following the runbook pastes the wrong host |

`Trade_S.mq5` is already generic (`127.0.0.1:8080`, `Slave_01`) — correct, since
the slaves are always loopback.

`checks/factorycheck.py` also carries `474724154` and `hedge-pc-1`, but those are
**test fixtures**, not configuration. They are not a personalisation blocker.
They are a mild privacy smell and can be renamed opportunistically.

### 3.3 The fix: one file is the operator

Follow the rule this repo already follows for the simulator — **parameters are
data, not code** — and the discipline of `tradesync/paths.py`, where `fallback`
is a *required* argument so that moving something can never silently change
where a deployed process writes.

```
operator.yaml          gitignored, like local.env
operator.yaml.example  tracked, every field documented, no real values
```

```yaml
# Who this installation belongs to. Nothing here is secret -- secrets live in
# the environment and in root-owned 0600 files. This is identity and topology.
operator:
  handle: bob                      # used in node ids, so they are unique per box
control_host:
  vps_ip: 203.0.113.9
  domain: sync.bobs-domain.example
  allow_ports: "3389/tcp,5900/tcp" # ufw turns ON; RDP and VNC need naming
prop:
  firm: fundednext                 # which config/firms/*.yaml to seed from
  terminal: 'C:\MT5-1\terminal64.exe'
  login: 11111111
  server: FundedNext-Server
  watch_symbol: XAUUSD
  starting_balance: 100000
  max_loss_pct: 0.10
hedge:
  broker: exness
  terminal: 'C:\MT5-2\terminal64.exe'
  login: 22222222
  server: Exness-Real
  symbol_map: XAUUSD:XAUUSDm       # the two brokers rarely name symbols alike
fleet:
  terminals: 2                     # how many MT5-N to provision. SEE SIZING.
```

A loader, `src/prop_hedge/core/operator.py` (agent side) or
`src/tradesync/operator.py` (control side), with the same shape as `paths.py`:
resolve the checkout by marker, read the file if present, and **require an
explicit fallback from every caller** so a missing `operator.yaml` cannot
silently change a deployed box's behaviour.

### 3.4 The guard that keeps it true

This repo's pattern is that a rule without a check decays. So:

**`checks/operator.py`** — asserts that no tracked source file outside
`operator.yaml.example`, `docs/` and `checks/` contains an operator-specific
literal: an IPv4 that is not loopback or RFC-5737, a real domain, or a 7–9 digit
broker login. Same job `checks/parity.py` does for config fields.

Without it, the next hardcode goes in within a month. With it, re-personalising
is a test failure rather than an archaeology exercise.

---

## 4. Gap 2 — nothing provisions the VPS base layer

**This is the actual new work.** `install_vps.sh` line 48:

```bash
[ -f "$WINE_PY_UNIX" ] || { echo "!! no Wine python at $WINE_PY_UNIX" >&2; exit 1; }
```

It checks, and exits. Nothing in the repository creates any of this:

| missing | notes |
|---|---|
| Wine + the prefix at `/root/.wine` | `WINEPREFIX`, `WINEDEBUG=-all`, 64-bit prefix |
| **Windows** Python 3.11 at `C:\PyFactory\python.exe` | came from a NuGet zip; needs `MetaTrader5` and a numpy wheel that works under Wine — `numpy 1.26.4` is the version in service, and that pin is load-bearing |
| N × MT5 **portable** installs at `C:\MT5-N` | portable is mandatory: without `/portable` MT5 keeps data in an AppData tree where the distributed EA is not |
| the display stack | Xvfb (`mt5-display.service`), XFCE, xrdp, VNC — a terminal draws into the X session that started it and **cannot be moved later** |
| compiled `.ex5` into each `C:\MT5-N\MQL5\Experts\` | neither copier EA has an `#include`, so each builds standalone with the box's own MetaEditor |
| each terminal's `startup.ini` | `mt5 setpass` fills the password; the file itself must exist first, with `Login`/`Server`/`Symbol`/`Period`/`Profile`/`AllowLiveTrading` — and **no `Expert=` on the hedge terminal** |
| chart templates | `mt5 savetemplate N`, for the master's second expert that `[StartUp]` cannot express |

### The deliverable: `deploy/provision_vps.sh`

Idempotent and **resumable**, in the same style as `deploy.sh`: every step
checks before it acts and says what it found. Driven by `operator.yaml`.

```bash
bash deploy/provision_vps.sh            # everything missing, nothing else
bash deploy/provision_vps.sh --doctor   # report only, change nothing
bash deploy/provision_vps.sh --step wine
```

Two rules it must keep, both learned the hard way on the current box:

- **`ALL` must include the master.** `mt5.sh` had `ALL='1 2 3 4 5'` and systemd
  therefore never managed `MT5-M`; a package upgrade restarted the five slaves
  and not the thing that feeds them, leaving a fleet that read perfectly healthy
  with nothing to copy. The provisioner generates that list from
  `fleet.terminals`, so it cannot be written by hand and get this wrong.
- **The hedge terminal gets no `Expert=` line.** A missing one there is
  *correct*. It was read as a fault on 20 Nov 2026 and "fixed", which attached
  `Trade_S` to the hedge broker. The provisioner must never write one, and
  `--doctor` must report its absence as **ok**, not as a finding.

### Sizing is a real input, not a detail

Measured on the current box: **2 vCPU with only two terminals up sat at load
~1.0** — half the machine for 40% of the fleet. Above ~2.0 terminals start
missing polls, which looks like a copier bug rather than a full CPU.

So `fleet.terminals` is a budget, and the wizard should say so: **a new operator
should start at 1 prop terminal + 1 hedge terminal**, which is all the Funding
Factory needs. The five-seat ladder is the *simulator's* default and the copier's
capability, not a starting requirement.

---

## 5. Gap 3 — the database seeding is manual and order-dependent

Eight steps spread across three runbooks (~1200 lines), and **the order is
load-bearing**: until a `fleet_policy` row exists the router has no opinion and
every slave is refused with a 503. That is deliberate — serving everything
instead would silently be `copy-all`, which `checks/doctrine.py` §5 measures as
paying a losing trader nothing in 19 runs out of 25.

### The deliverable: `fleetctl bootstrap --from operator.yaml`

One idempotent command that does, in this order:

1. `policy import` from `config/defaults.yaml` — **first, always**
2. `firm import` the chosen firm, then `firm set` the eight required live rules
   — these have **no defaults by design**, because a fail line guessed on your
   behalf reads healthy right up until the firm closes the account
3. `account add` the prop account, `account risk` it
4. `seat` it
5. `node bind` each terminal to the account it trades — the node id must match
   the EA's `X-Node-Id` **exactly**, and an unknown id routes to nothing
6. `factory policy` — ratio, symbol map, and **`execute 0` / `confirm 1`**
7. the hedge account row
8. print what is still missing, and **do not open a lineage** — see §7

It must be safe to re-run, and it must **refuse** rather than guess: a missing
firm number is a prompt, not a default.

---

## 6. Gap 4 — the wizard

With §3–§5 done, the wrapper is small. `python onboard.py`:

```
Stage 0  preflight    ssh reachable, DNS A record resolves to the box, disk, vCPU
Stage 1  interview    everything in operator.yaml, each field validated as typed
Stage 2  provision    provision_vps.sh          (Wine, python, terminals, display)
Stage 3  control       push.ps1 -Domain ...      (deploy.sh: systemd, Caddy, ufw, timers)
Stage 4  seed          fleetctl bootstrap
Stage 5  agents        install_vps.sh  +  factory doctor
Stage 6  terminals     startup.ini per terminal, EAs compiled and distributed,
                       mt5 setpass (typed, never echoed, never an argument)
Stage 7  verify        the §5 verification matrix, as a pass/fail table
Stage 8  handover      what is SHADOW, what to watch, what you must do yourself
```

Design rules, each of which this repo has already paid for once:

- **Validate at the prompt, not at the end.** Probe the MT5 login while they are
  sitting there; resolve the domain before deploying against it.
- **Resumable.** `--resume` from the last completed stage. A 40-minute install
  that fails at stage 6 must not restart at stage 0.
- **`--dry-run` prints the plan and changes nothing.** A provisioner for live
  trading terminals has to be provable without touching one — the same argument
  `HEAL_DRY=1 mt5 heal` already makes.
- **It ends in SHADOW and cannot be told otherwise.** There is no
  `--go-live` flag. See §7.
- **Secrets are prompted without echo and written to the environment or to
  root-owned 0600 files — never to `operator.yaml`, never to a repo file,
  never printed back.**

### Where it runs, and the one awkwardness

Stages 2–6 are SSH work; stage 1 is an interview. The PC-side agent install is
already the `.bat` + GUI. So `onboard.py` runs **on the new operator's PC** and
drives their VPS, exactly as `push.ps1` already does.

> The repo has a rule against CLI-only half-shipping — every `fleetctl` command
> is also a button. A provisioning wizard is the one place that rule should bend
> **for now**: it runs once per box, before any browser can reach it, and a Tk
> wizard over SSH is more machinery and less testable than a prompt loop. If it
> earns a GUI later it becomes a sixth page in the window that calls the same
> module. Noting the exception rather than pretending the rule does not exist.

---

## 7. What can never be automated, and must be in the handover

Eight things need a human with a payment method, a phone, or a legal identity.
An installer that pretends otherwise fails in the middle and is worse than one
that says so up front:

1. **Buying the VPS.** (The Hostinger MCP plugin could, in principle, order one
   — but that is a purchase, so it needs the operator's explicit go-ahead every
   time. The wizard should ask for an IP, not spend money.)
2. **Registering a domain and pointing an A record at the box.** Automatable via
   a DNS API; still their domain and their account.
3. **Buying the prop firm challenge.** A purchase, and the account credentials
   arrive by email.
4. **Opening and funding the hedge account.** The current box has already hit
   the failure where Exness had the hedge account disabled — the terminal
   authorises, then reports `trade_allowed=False` with balance 0.00, and the
   hedge agent correctly refuses to run while hedging nothing.
5. **Creating the Telegram bot** with `@BotFather`, making the supergroup,
   enabling Topics, adding the bot as admin with post/edit/pin, and reading off
   the two `message_thread_id`s.
6. **The firm's eight rule numbers.** No defaults, deliberately.
7. **The investor password** for the prop terminal. The prop side is read-only
   by construction *and* logged in with the firm's investor password — two
   layers, and only the operator can get the second.
8. **Shadow mode: 3–4 weeks, and it must not be skipped.** This is the one that
   an installer makes dangerously easy to skip, so the installer must refuse to
   be the thing that skips it. It ends with `execute 0`, `confirm 1`, no lineage
   open, and a handover that says what to watch and for how long. Going live is
   a separate, deliberate act by someone who has read the numbers.

---

## 8. Decisions to make before any of this is built

These are the user's calls, not implementation details:

| | |
|---|---|
| **Git history** | Untracking `agents/*.yaml` does not remove the logins from history. Options: leave it (they are trial accounts), rotate the accounts, or rewrite history (breaks every clone). Needs a decision, not a default. |
| **Is the second operator a separate legal person?** | If so, the firms' rules on account sharing, copy-trading terms and who owns the payout are a real question, and they are the *firm's* rules, not a technical constraint. Worth an explicit answer before the system is handed over. One box each satisfies the device/IP rule; it does not settle the rest. |
| **One master or two?** | `profiles_plan.md` already has the fan-out design for N=2 and the relay for N≥3. If the second operator trades their **own** master, neither is needed and nothing changes. If they are to follow *your* master, the fan-out is a prerequisite and this plan grows a phase. **Assumed here: their own master.** |
| **Support model** | "Without coming back to you" is the stated goal, and §7 means it cannot be absolute. A `factory doctor` that produces a pasteable report is the cheap middle ground. |
| **RDP/VNC open to the internet** | Already recorded as the largest attack surface on a box holding live credentials, accepting the root password. Handing this shape to someone else propagates it. `ssh -L` and dropping the ports is the fix, and the wizard is the natural place to default to the safe version. |

---

## 9. Phasing, in dependency order

Phase 0 is independently worth doing even if no second operator ever appears —
it is the one that makes the repo honest about what is configuration.

| phase | what | size | lands |
|---|---|---|---|
| **0** | **De-personalise.** `operator.yaml` + loader, untrack the two YAMLs, ship `.example`s, replace every hardcode in §3.2, add `checks/operator.py` | **S** | the repo stops being one person's |
| **1** | **`provision_vps.sh`** + `--doctor` + `--dry-run`. Wine, Wine python, N portable terminals, display stack, ufw baseline | **L** | a bare VPS becomes one `install_vps.sh` can run on |
| **2** | **`fleetctl bootstrap --from operator.yaml`**, order-correct and idempotent | **M** | the database stops being eight manual steps |
| **3** | **Terminal + EA distribution**: generated `startup.ini` per terminal, `mt5 install-ea`, templates | **M** | the terminals stop being hand-built |
| **4** | **`onboard.py`** — the interview and the orchestration over 0–3 | **M** | the one command |
| **5** | **One runbook** replacing the three, written for someone who is not the author; the three current guides become reference | **S** | it can be handed over |
| **6** | *(only if needed)* master fan-out, per `profiles_plan.md` | **L** | two fleets, one master |

**Build 0 first and separately.** It is small, it is useful on its own, and
every later phase reads `operator.yaml`. Phase 1 is the long pole and the only
one with real unknowns — the Wine + Windows-Python + numpy combination is
version-sensitive, and the current box's working set (`MT5 5.0.6231`,
`numpy 1.26.4`) is the specification to reproduce.

---

## 10. Alternatives considered and rejected

Kept because the reasoning is the valuable part.

| | why not |
|---|---|
| **A Docker image for the whole box** | MT5 under Wine with a GUI, an X session, RDP and persistent per-terminal state is the opposite of what containers are good at. It would hide the one layer that actually breaks. Rejected. |
| **An Ansible/Terraform rewrite** | Correct for ten boxes. For two, it adds a toolchain and a language to a repo whose stated rule is that recipes live in `tasks.py` because Python is the one interpreter present on every host here. Revisit at N≥3. |
| **A hosted multi-tenant service** | Already rejected in `profiles_plan.md`, and for a better reason than cost: the firms forbid two traders on one device or IP, so the separation is mandatory rather than chosen. |
| **Ship a prebuilt VPS image/snapshot** | Tempting and genuinely faster. But an image carries the author's keys, database and broker credentials unless scrubbed, and "unless scrubbed" is exactly the kind of guarantee that fails silently. If pursued, the scrub needs the same leak-guard `push.ps1` already has. |
| **Extend the Tk setup window to do everything** | See §6. It is the right *eventual* home for stage 1, and the wrong first implementation for stages 2–6. |

---

## 11. What "done" looks like

A single acceptance test, and it is the only one that matters:

> Hand someone a clone of this repository, a fresh VPS IP, a domain, a prop
> challenge, a funded hedge account and a Telegram bot. They run one command,
> answer the questions, and end with: both agents running in **shadow**, the
> control centre reachable over TLS on **their** domain, the loopback-only
> endpoints answering **403** through it, their fleet seated and revolving, and
> a handover note telling them what to watch for three weeks — **without
> reading any of the three current runbooks and without asking the author
> anything.**

Measured honestly, that is Phases 0–5. Phase 0 alone is what stops the next
person's first `git clone` pointing at someone else's money.
