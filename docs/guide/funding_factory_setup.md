# Funding Factory — setup runbook

> **STILL THE RUNBOOK, but the schema version below is from the first deploy.**
> The live box is on **v28** as of 2026-10-18; everything else here holds. The
> steps are what you follow on a fresh machine.

> **DEPLOYED 2026-10-05.** `sync.trading2030.online` (31.97.125.105) is on schema
> **v20** with the factory code live, the ladder untouched (5 accounts, 7 nodes,
> 102 executions, 26 signals all intact), and factory policy **v1** written in
> shadow mode. Pre-migration backup:
> `/var/backups/tradesync/pre-v20-2026-10-05-1909.db` (v19, integrity ok).
>
> **Steps 1, 2, 6 and 7 are still yours** — the prop/Exness accounts, the two
> agents on their hosts, and opening the first lineage. Steps 3-5 are done and
> are kept below as the record of how, and for the next redeploy.
>
> Design rationale: [funding_factory_plan.md](../plans/funding_factory_plan.md).
> The ladder's own runbooks — which still apply and are *not* repeated here —
> are `tradesync/live/README.md` steps 0–7 and
> `docs/guide/deploy_hostinger.md`.

**Do the whole thing on DEMO accounts first.** Every step below works identically
on demo, and the one thing you cannot test any other way is whether your real
fills land close enough to each other for the model's numbers to be achievable.

---

## The shape of it

```
┌─ YOUR PC ─────────────────────────┐   ┌─ VPS ──────────────────────────┐
│ FundedNext terminal  (you trade)  │   │ tradesync.live.api  + dashboard      │
│ FundedNext terminal  (investor)   │   │   hedger.py  — K, sunk ledger  │
│   └─ prop_hedge --role prop ──────┼──►│   SQLite     — the record      │
└───────────────────────────────────┘   │                                 │
┌─ VPS or PC ───────────────────────┐   │                                 │
│ Exness terminal                   │◄──┤   /factory/*                    │
│   └─ prop_hedge --role hedge      │   └─────────────────────────────────┘
└───────────────────────────────────┘
```

Two agent processes, always — the `MetaTrader5` Python package binds a process to
exactly one terminal, so watching one account while trading another cannot be done
in one.

---

## Step 1 — the prop account (FundedNext)

**1.1 Buy the challenge.** Note what you actually **paid**, not the list price —
discounts and resets make them differ, and the bankroll is measured against your
card statement.

**1.2 Get the investor (read-only) password.** FundedNext's dashboard → the
account → credentials. This is the one credential the factory needs there.

**1.3 Confirm their automation policy in writing.** Open a ticket and ask
specifically: *"May I connect a second terminal with the INVESTOR password and
read my own positions programmatically? No orders are placed by software."* The
answer is almost certainly yes — an investor connection physically cannot send an
order — but get it on record before Phase 2.

**1.4 Install a SECOND MT5 terminal** for the investor login, separate from the
one you trade. Two installs, not two profiles:

```
C:\MT5-FundedNext-Trade     ← you, by hand
C:\MT5-FundedNext-Read      ← investor login, the prop agent
```

Log the second one in with the **investor** password and leave it running.

**1.5 Every prop trade must carry a stop loss.** Hedge lots come from the stop
distance (`hedge_lots = Hedge/Trade ÷ stop_points`), so a trade without one cannot
be sized and the agent will refuse it and alert. This is not optional.

---

## Step 2 — the hedge account (Exness)

**2.1 Raw Spread account**, the type whose commission you quoted at $3.50 per lot
per side.

**2.2 Leverage 1:500 minimum.** Measured peak hedge position in backtest was
**5.00 lots** of gold (~$1.33M notional) — about $2,652 of margin at 1:500 and
**impossible at 1:200**.

**2.3 Note the exact symbol name.** Exness usually suffixes: `XAUUSDm`, not
`XAUUSD`. You need the string the terminal shows in Market Watch.

**2.4 Enable Algo Trading** in that terminal (Tools → Options → Expert Advisors,
and the toolbar button). The hedge agent refuses to start without it rather than
run and silently hedge nothing.

**2.5 Decide where it runs.** The VPS is better — it survives your PC dying, and
it sits closer to the broker. The agent is the same either way.

---

## Step 3 — deploy the dashboard

**3.1 Back up the live database first.** This deploy carries a schema migration
(v19 → v20) and migrations do not run backwards.

```bash
ssh 31.97.125.105 "systemctl stop tradesync && cp /opt/tradesync/tradesync.db \
    /var/backups/tradesync/pre-v20-$(date +%F).db"
```

**3.2 Push.** Same command as every other deploy; it ships a tarball, stages and
swaps, and preserves `tradesync.env`:

```powershell
cd D:\Users\yoonus\documents\GitHub\Trading\Prop_Hedge
.\tradesync\live\push.ps1 -VpsHost 31.97.125.105 -Domain sync.trading2030.online
```

**Do not append `2>&1` to that command.** Windows PowerShell wraps a native exe's
stderr in an ErrorRecord, so `ssh` writing one ordinary line to stderr aborts the
script at step 3 of 4 — the upload lands and `deploy.sh` never runs. It fails safe
(nothing is half-applied) but it reads like a deploy failure when it is a shell
artefact. The Git Bash equivalent, which does not have the problem:

```bash
cd /d/Users/yoonus/documents/GitHub/Trading/Prop_Hedge
tar -czf /tmp/tradesync-deploy.tgz --exclude='__pycache__' --exclude='*.pyc' \
    --exclude='tradesync.db*' --exclude='*.env' --exclude='.stage' reference
tar -tzf /tmp/tradesync-deploy.tgz | grep -E 'tradesync.db|[.]env$|__pycache__' \
    && echo 'LEAK - do not upload'
scp /tmp/tradesync-deploy.tgz 31.97.125.105:/tmp/
ssh 31.97.125.105 'set -e
  rm -rf /root/tradesync-deploy && mkdir -p /root/tradesync-deploy
  tar -xzf /tmp/tradesync-deploy.tgz -C /root/tradesync-deploy && rm -f /tmp/tradesync-deploy.tgz
  cd /root/tradesync-deploy && DOMAIN=sync.trading2030.online bash tradesync/live/deploy.sh'
```

**3.3 Confirm the migration landed.**

```bash
ssh 31.97.125.105 "cd /opt/tradesync && python -c \"
import sqlite3; c=sqlite3.connect('tradesync.db')
print('schema v', c.execute('PRAGMA user_version').fetchone()[0])
print([r[0] for r in c.execute(
  \\\"SELECT name FROM sqlite_master WHERE name LIKE 'hedge%' OR name LIKE 'factory%'\\\")])\""
```

Expect `schema v 20` and the six new tables (`hedge_ledger`, `hedge_position`,
`factory_policy`, `factory_event`, `factory_friction`, `factory_heartbeat`).
Verified against your real `tradesync.db`: v18 → v20 with all node rows intact.

**3.4 Open the dashboard** and check the **🏭 Factory** tab renders. It will say
*nothing on the line* — correct, you have not opened a lineage yet.

---

## Step 4 — tell the system about the firm  &#9989; already true

`fundednext-100k` was already registered with exactly the right numbers: 8% P1,
5% P2, 10% max loss, 5% funded lock, 80% split, $550 fee. Nothing to do unless
you buy a challenge with DIFFERENT numbers — which is a new firm row, never a
per-account override.

<details><summary>how it was registered</summary>

The firm row's numbers **are** the stage parameters. Every target, fail line and K
is computed from it, so a guess here reads healthy right up until the account is
closed. Take these from FundedNext's own page, not from this file.

```bash
ssh 31.97.125.105
cd /opt/tradesync && set -a && . ./tradesync.env && set +a

./venv/bin/python -m tradesync.live.fleetctl firm add \
    --firm fundednext-100k --label "FundedNext Stellar 2-Step 100k" \
    --eval-fee 600 --eval-start-balance 100000 \
    --eval-p1-target-pct 8 --eval-p2-target-pct 5 --eval-fail-pct 10 \
    --funded-start-balance 100000 --funded-lock-pct 5 --funded-fail-pct 10 \
    --funded-profit-split-pct 80 --daily-loss-pct 5 \
    --payout-cycle-days 14
```

Percentages are **whole numbers** (10 = 10%). `--funded-lock-pct` is how much
profit you accumulate before taking a payout — the simulator's "funded target".

**A challenge with different numbers is a different firm row**, not a per-account
override.

---

</details>

## Step 5 — the factory policy  &#9989; v1 written (shadow)

One field is still blank and it matters: **`symbol_map`**. Until it is set the
agent assumes the prop and hedge brokers use identical symbol names, which Exness
does not:

```bash
ssh 31.97.125.105
cd /opt/tradesync && set -a && . ./tradesync.env && set +a
./venv/bin/./venv/bin/python -m tradesync.live.fleetctl factory policy --symbol-map "XAUUSD:XAUUSDm"
```

<details><summary>how v1 was written</summary>

This is where every moving part lives. One row, versioned, audited.

```bash
./venv/bin/python -m tradesync.live.fleetctl factory policy \
    --symbol-map "XAUUSD:XAUUSDm" \
    --n-eval1 3 --n-eval2 3 --n-funded 5 \
    --ratio 0.5 \
    --execute 0 --confirm 1 \
    --note "initial, shadow mode"
```

| flag | why that value |
|---|---|
| `--symbol-map` | prop symbol → hedge symbol. Without it the agent assumes identical names, which Exness is not. |
| `--n-*` | trades-to-fail. `risk% = MLL%/N` and `RR = target%/risk%`, so these three numbers **are** the trading plan. N=5 on funded gives 2.0% risk, inside FundedNext's 3% cap. |
| `--ratio 0.5` | hedge ratio. The measured balance point: full cover is EV-negative at the observed 30.4% pass rate, zero cover leaves a 22.4% chance of ruining $3,000. |
| `--execute 0` | **shadow.** Computes everything, places nothing. |
| `--confirm 1` | holds every hedge for a dashboard click once execute goes on. |

There are deliberately **no spread/slippage/commission flags**. Live friction is
*measured* from real fills (`lambda_exec`, `lambda_basis`) and fed into K's
denominator. Those three numbers are inputs to the MQL5 **backtest**, where there
are no real fills to measure.

`./venv/bin/python -m tradesync.live.fleetctl factory policy` with no flags prints the current one.

---

</details>

## Step 6 — install the agents

On **each** host (the PC for `prop`, wherever you chose for `hedge`):

```powershell
cd D:\Users\yoonus\documents\GitHub\Trading\Prop_Hedge
py -3.11 -m venv .venv            # 3.11+
.\.venv\Scripts\pip install MetaTrader5
.\.venv\Scripts\pip install -e .
```

### `prop.yaml` — on the PC

```yaml
role: prop
node_id: prop-pc-1
lineage_id: "1"                 # the account_id from step 7
control_url: https://sync.trading2030.online
dashboard_key_env: PH_MASTER_KEY
bus: http
poll_interval_ms: 250
watch_symbol: XAUUSD
starting_balance: 100000
max_loss_pct: 0.10              # announce a breach rather than infer it
state_dir: C:\ProgramData\prop_hedge
terminal:
  terminal_path: C:\MT5-FundedNext-Read\terminal64.exe
  login: 123456789              # the INVESTOR login
  password_env: PH_PROP_PASSWORD
  server: FundedNext-Server
```

### `hedge.yaml` — wherever the Exness terminal runs

```yaml
role: hedge
node_id: hedge-vps-1
lineage_id: "1"
control_url: https://sync.trading2030.online
dashboard_key_env: PH_MASTER_KEY
bus: http
execute: false                  # shadow until step 9
require_confirm: true
symbol_map: "XAUUSD:XAUUSDm"
max_hedge_lots: 6.0
state_dir: C:\ProgramData\prop_hedge
terminal:
  terminal_path: C:\MT5-Exness\terminal64.exe
  login: 987654321
  password_env: PH_HEDGE_PASSWORD
  server: Exness-MT5Real8
```

**Secrets come from the environment, never the YAML** — a terminal password in a
file ends up in a git history eventually:

```powershell
[Environment]::SetEnvironmentVariable('PH_MASTER_KEY',     '<TRADESYNC_MASTER_KEY from the VPS>', 'Machine')
[Environment]::SetEnvironmentVariable('PH_PROP_PASSWORD',  '<investor password>',           'Machine')
[Environment]::SetEnvironmentVariable('PH_HEDGE_PASSWORD', '<exness password>',             'Machine')
```

### Run one by hand first

```powershell
.\.venv\Scripts\python -m prop_hedge --role prop --config prop.yaml --log-level DEBUG
```

A bad config prints **every** problem at once, not just the first. Expect:

```
prop: connected
prop role adopted 0 live item(s) without emitting
```

That second line matters: everything already open is **adopted**, not announced,
so a restart mid-trade cannot look like a burst of new fills.

### Then install both as services

```powershell
nssm install prop_hedge_prop  "D:\...\Prop_Hedge\.venv\Scripts\python.exe" `
    "-m prop_hedge --role prop --config D:\...\prop.yaml"
nssm set prop_hedge_prop AppDirectory D:\...\Prop_Hedge
nssm set prop_hedge_prop AppStdout C:\ProgramData\prop_hedge\prop.log
nssm set prop_hedge_prop AppStderr C:\ProgramData\prop_hedge\prop.log
nssm start prop_hedge_prop
```

Same for `--role hedge`. Never a console window someone can close — Python is an
external process over IPC and nothing reloads it for you.

---

## Step 7 — open the first lineage

```bash
./venv/bin/python -m tradesync.live.fleetctl factory open --firm fundednext-100k --fee 600
```

```
lineage 1 open on fundednext-100k
  fee 600.00  ->  sunk 600.00
  K 60.00 $/1%   a full max-loss returns 600.00
  passing this stage costs 480.00
```

`a full max-loss returns 600.00` equalling the fee **is** the model. If it does
not, the firm row is wrong.

Put that `account_id` into both YAMLs as `lineage_id` and restart the agents.
Credentials can arrive later — `fleetctl.py account credentials` fills them in.

Seed the bankroll if you have not:

```bash
./venv/bin/python -m tradesync.live.fleetctl cash add --kind deposit --amount 3000 --note "factory capital"
```

---

## Step 8 — shadow mode, 3–4 weeks. Do not skip it.

Trade the prop account normally. The agents compute every hedge, log it, mark it
to market, and **send nothing**.

```bash
./venv/bin/python -m tradesync.live.fleetctl factory status
```

What you are actually measuring:

| number | where | why it decides everything |
|---|---|---|
| **median basis** | Factory tab / `status` | how far apart the two legs open, in the HEDGE broker's points. On a $3.15 stop, **$0.30 is ~10% of the hedge's whole value — which is 300 points on a three-decimal symbol, not 30.** Measured median: 160 pts = $0.16 = 5.1% of the stop. |
| `lambda_exec` | ledger strip | real spread + slippage + commission per round turn |
| `lambda_basis` | ledger strip | entry slippage as a RATIO of the stop distance. Computed from price units on both sides, so it is immune to the points-unit error that hit `basis_points` — K and the friction allowance were never affected by it. |
| detect / fill latency | ledger strip | whether 250 ms polling is enough for your entry style |
| reconnects per day | `prop.log` | MT5 session stability |

Tell the agents the stage outcomes as they happen:

```bash
./venv/bin/python -m tradesync.live.fleetctl factory advance passed --login <new> --server <new>
./venv/bin/python -m tradesync.live.fleetctl factory advance blown
./venv/bin/python -m tradesync.live.fleetctl factory graduate --net 4000
```

**Phase 0 is over when the readiness badge goes green**, which needs three things
true at once — not a judgement call:

1. ≥ 20 hedge pairs observed
2. median basis ≤ `basis_ready_points` (**300 pts = $0.30**, ~10% of a median
   stop). Its own column since schema v33 — this read `basis_alert_points`,
   which is the per-fill alarm, so the gate was satisfied by anything at all.
   And 300 rather than 30: one point of `XAUUSDr` is $0.001, not $0.01.
3. ≥ 1 lineage settled end to end

As of 1 Nov 2026 all three hold: **88 pairs, median basis 160/300, 17 settled.**

And run the parity check against the backtest:

```bash
python checks/hedgeparity.py     # live ledger + agent vs the MQL5 oracle
python checks/factorycheck.py    # the invariants
```

---

## Step 9 — going live

**Phase 1 — confirm each hedge by hand.**

```bash
./venv/bin/python -m tradesync.live.fleetctl factory policy --execute 1 --confirm 1 \
    --note "phase 1: manual confirm"
```

Restart the hedge agent. Each prop trade now shows as a `pending` pair on the
Factory tab with a **✔ send** button.

> **Known gap:** the agent does not yet act on the `confirmed` state the ✔ sets —
> it needs a poll that picks those up and sends them. Shadow and full-auto both
> work as they are. Tell me when you want Phase 1 and I will wire it.

**Phase 2 — automatic.**

```bash
./venv/bin/python -m tradesync.live.fleetctl factory policy --execute 1 --confirm 0 --ratio 0.5 \
    --note "phase 2: automatic"
```

Raise `--ratio` only against your own measured numbers, not the backtest's.

---

## Day to day

**Each trading session**

```bash
./venv/bin/python -m tradesync.live.fleetctl factory status
```

Three things to actually look at:
- both agents **online** *and* **linked** — a role heartbeating through a dead MT5
  link looks perfectly healthy while hedging nothing
- `NET if it fails now` ≈ 0
- no `critical` alerts

**On a stage change** — `factory advance passed|blown`, or `factory graduate`.

**On graduation** the account is risk-free capital and has left the factory. Seat
it on the ladder when you want:

```bash
./venv/bin/python -m tradesync.live.fleetctl seat --account <id> --phase funded
./venv/bin/python -m tradesync.live.fleetctl factory open --firm fundednext-100k   # next challenge
```

**Weekly** — check `factory status`'s effectiveness block. If the verdict says the
hedge is costing more than it saves at your pass rate, that is a real finding and
the lever is `--ratio`.

---

## Troubleshooting

| symptom | cause and fix |
|---|---|
| agent logs `mandate unusable: no mandate received yet` | `lineage_id` in the YAML does not match an open lineage. `fleetctl.py factory mandate` shows what the server would send. |
| `hedge terminal reports trade_allowed=False` | Algo Trading is off in that terminal. The agent refuses rather than silently not hedging. |
| `prop terminal reports trade_allowed=True` | you logged in with the MASTER password. Use the investor one — read-only by construction beats read-only by intention. |
| `the prop trade has NO STOP, so the mirror is going on with no TP and no SL` | **It still hedges.** Sizing is lot-proportional, so a stop is not needed to size — the price move cancels. What a missing stop costs is exit PARITY: `hedge_tp = prop_sl` is what lets the hedge self-terminate at the broker if the agent dies, and there is nothing to mirror. Said once per pair, and the control host raises `hedge_unbracketed` until a stop appears. The older message, "cannot size a hedge", is gone: it was the stop-distance fallback failing, and that path no longer exists. |
| `sized N lots, over ceiling C with X already open - R lots of room left` | The ceiling is on the **whole book**, not per trade (audit F8 — it was per trade until 30 Oct, so three concurrent positions made a 6.00 limit permit 18 lots). It refuses rather than place a position that does not cover the sunk cost while reporting success. |
| `N hedge lots would be open against a float that carries C` | A *second*, separate ceiling, derived from the hedge account's own equity rather than typed (audit F1). A **warning** by default, not a refusal: `capacity_action` is `warn`, because refusing turns a thin float into no insurance at all and which is worse is the operator's call. Set it to `refuse` on the policy form to make it a hard no. |
| basis consistently > 300 pts | place prop entries as **pendings** — the mirror then rests at the prop order's own price and both fill at the same number by construction, so the basis is zero rather than small. (300, not 30: see the median-basis row above.) |
| `PROP TRADE IS UNHEDGED` (critical) | the hedge leg closed first (its SL, or margin). The factory cannot close a prop trade by design — **close it by hand.** |
| `this process is already bound to terminal '...'` | you ran both roles in one process. They must be two. |
| agent runs, dashboard shows nothing | wrong `control_url`, or `PH_MASTER_KEY` ≠ the VPS's `TRADESYNC_MASTER_KEY`. 401s do not stop the heartbeat, so it can look healthy. |
| `outbox_unsent` climbing | control host unreachable. The agent keeps hedging off its cached mandate and catches up — by design. |

### Rollback

```bash
ssh 31.97.125.105 "systemctl stop tradesync \
  && rm -rf /opt/tradesync/tradesync && mv /opt/tradesync/tradesync.old /opt/tradesync/tradesync \
  && cp /var/backups/tradesync/pre-v20-<date>.db /opt/tradesync/tradesync.db \
  && systemctl start tradesync"
```

The code rolls back in one line; the **database does not** — v20 is not reversible,
which is why step 3.1 is a backup and not a suggestion.

---

## Before you risk real money

- [ ] demo end to end, through at least one blown lineage **and** one graduation
- [ ] `factory status` showed a blown lineage settling at ≈ **$0.00**
- [ ] `checks/hedgeparity.py` green against the live database
- [ ] readiness badge green
- [ ] FundedNext's automation answer in writing
- [ ] Exness leverage confirmed ≥ 1:500
- [ ] both agents as services, surviving a reboot
- [ ] a VPS backup restored once — an untested backup is not a backup
