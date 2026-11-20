# The Funding Factory — architecture, money, and what the records say

*Verified 2026-10-18 against the live box. Every figure below was read out of
`/opt/tradesync/tradesync.db` or produced by running the live code against it,
not computed in a document.*

Two repositories, one machine each, one job:

> **Buy a prop-firm challenge. Mirror every prop trade onto a personal account,
> inverted and scaled, so that failing the challenge returns the fee instead of
> costing it. Repeat until one passes.**

This is the current reference for how that works, what the numbers actually
are, and which invariants must not be broken. For the day-to-day button-by-
button guide see
[`Prop_Hedge/docs/factory_operating_guide.md`](../../Prop_Hedge/docs/factory_operating_guide.md);
for the trade copier and the ladder — a separate system sharing this database —
see [`tradesync/live/README.md`](../tradesync/live/README.md).

---

## 1. The shape of it

```
┌─ YOUR PC (Windows) ────────────────────────┐   ┌─ VPS (Linux) ──────────────┐
│                                            │   │  sync.trading2030.online   │
│  MT5 · prop terminal   (INVESTOR login)    │   │                            │
│    └─ prop_hedge --role prop    read only ─┼──►│  FastAPI + SQLite          │
│         watches, diffs, emits events       │   │   hedger.py  issues K      │
│                                            │   │   factory.py ingests       │
│  MT5 · hedge terminal  (personal login)    │   │   fleet.py   the books     │
│    └─ prop_hedge --role hedge   places it ◄┼───┤   safety.py  alerts        │
│         mirrors, guards the pair           │   │   dashboard.html           │
│                                            │   │                            │
│  Funding Factory.bat → the setup window    │   │  Caddy → TLS               │
└────────────────────────────────────────────┘   └────────────────────────────┘
   prop_hedge/ + Include/ + Tools/                 tradesync/ + checks/ + ops/
            ONE REPOSITORY, TWO RUNTIMES: Wine+MetaTrader5 | Linux venv
```

**Two agent processes, always.** The `MetaTrader5` package binds a process to
exactly one terminal for its lifetime, so one account cannot be watched while
another is traded from the same process.

**The prop side is read-only by construction.** `mt5.ReadOnly` wraps the
session and every write path raises in-process before it can reach a broker.
The factory never sends an order to a prop account, under any circumstance.

**The control host owns sizing.** The agent applies the mandate it is given and
never derives one. K changes only at a stage boundary, and only on the server.

### Who decides what

| Decision | Who | Why |
|---|---|---|
| what K is | control host | it is the only thing that knows the sunk cost and the firm's terms |
| how many lots to place | agent, from `lots_per_prop_lot` | the price move cancels; no stop distance needed |
| when to close a hedge | agent (`PairGuard`) | the pairing invariant is a local, 50ms question |
| that a stage passed or blew | **you** | the firm decides it in its own dashboard |
| what a payout paid | **you** | you type the net that actually landed |
| what the challenge cost | **you** | the firm's list price is not what you paid |

---

## 2. The money model

### The one promise

```
hedge gain  =  K  x  (prop loss, in percentage points of the starting balance)
```

K is set so that a **full max-loss returns everything sunk into the lineage**:

```
K = sunk / (MLL% − friction allowance)
```

and the hedge is placed as

```
hedge_lots = prop_lots × lots_per_prop_lot        lots_per_prop_lot = K × 100 / starting_balance
```

The price move cancels on both sides, so this needs no stop distance, no point
size and no symbol digits. It is also **path-independent**: summed over any
number of trades at any sizes, total hedge gain = K × (total prop loss %), so a
full max-loss returns the sunk cost however the account got there.

### Three pots, and the fee only ever comes out of one

| Pot | What it is | Where it lives |
|---|---|---|
| **bankroll** | cash you can spend, in the bank or on a card | `cash_flow` |
| **hedge float** | capital sitting at the hedge broker | `cash_flow` + `hedge_position` |
| **prop accounts** | **not counted.** That money is the firm's until a payout clears | — |

```
available         = deposits − withdrawals + payouts + hedge withdrawals
                    − fees paid from the bankroll − hedge funding + adjustments
in_hedge_accounts = hedge funding − hedge withdrawals + realised hedge P&L
net               = payouts + hedge P&L − every fee
```

**A challenge fee is always a bankroll expense.** Never the float, never
refused for being short (it simply goes negative), never refunded by deleting
the lineage — deleting detaches the fee rather than destroying it, because the
money left your pocket whatever the books now say about the attempt. A
`paid_from` naming a float is refused outright.

To move money out of a hedge float, record the withdrawal itself from the Hedge
tab. That is a real transfer at the broker and it belongs on its own row.

### Friction, and the thing that was wrong

The friction allowance is what makes the promise true in the real world, and
until 18 Oct 2026 it was built from a parts list:

- `lambda_exec` — commission and swap, read off `exec_cost`
- `lambda_basis` — the gap between the two **entry** fills, as a RATIO of the
  stop distance. Computed from `prop_entry`/`hedge_entry`/`prop_sl` in **price
  units on both sides**, which is why it survived the points-unit error that
  put the stored `basis_points` column out by 10x: a ratio needs no unit, only
  the same one twice. K and the friction allowance were never affected by it —
  three comments in `factory.py` claimed otherwise and have been corrected.

Neither prices **the exit**, which crosses the spread a second time, nor either
leg filling away from the quote it was sized against. Measured over the six
stages settled 12–16 Oct, the model allowed **0.23 points of the 9** and the
hedge in fact paid **0.53**:

| stage | acct | prop move% | K | K × move | gross | cost | net | ratio |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2 | 13 | −9.829 | 66.67 | 655.27 | 632.51 | 4.62 | 627.89 | 0.965 |
| 3 | 14 | −9.162 | 68.79 | 630.23 | 583.50 | 9.52 | 573.98 | 0.926 |
| 4 | 15 | −8.896 | 68.58 | 610.01 | 577.96 | 9.52 | 568.44 | 0.947 |
| 5 | 16 | +10.188 | 68.42 | −697.05 | −699.15 | 4.76 | −703.91 | 1.003 |
| 6 | 16 | −8.942 | 148.20 | 1325.22 | 1257.92 | 10.36 | 1247.56 | 0.949 |
| 8 | 18 | −8.944 | 68.38 | 611.56 | 593.34 | 4.76 | 588.58 | 0.970 |
| | | | | **3135.24** | **2946.08** | **43.54** | **2902.54** | **0.940** |

**94% of an arithmetic that promises exactly 100%.** In money: 3,600.00 of fees
paid, 3,121.12 returned, −478.88 — about −20 per attempt. The dashboard had been
reporting it the whole time as `mean_blown_hedged −19.49` on the Economics tab;
nothing connected that number to K's denominator.

`Friction.observe_stage_result` now asks the **outcome** rather than the parts:
`−moved% × K` is the promise and `hedge_pnl − exec_cost` is what came back, and
the gap is every cost there is, whether or not it was separately itemisable.
The allowance becomes `shortfall × MLL`, which is exactly the value that makes
`K × MLL × (1 − shortfall) = sunk`. Live today:

```
shortfall   5.21%  from 5 stages        allowance  0.1987 → 0.4685 points
K           68.03 → 70.33  (+3.2%)      a full max-loss returns 600.00 of 600.00
```

Two rules on the measurement, both of which cost real money when missing:

- **A stage with a refusal is not admissible.** A prop trade that was never
  hedged moved the balance in the denominator with nothing opposite it. Stage 5
  is the proof — 1.003 where every neighbour reads 0.95.
- **A stage that barely moved is not a measurement.** A few dollars of spread
  against a twenty-dollar promise reads as 30% friction.

`per_unit_k` takes the **larger** of the parts estimate and the measured one, so
a fleet with no stage history behaves exactly as it did before, and one with
history is never sized below what it has actually been charged. Both are capped
at `max_friction_share` (0.5) of the max-loss line.

### Where the money actually is

Read live, 18 Oct 2026, scoped to the factory's own firm:

```
deposited          3,600.00      fees paid          3,600.00   (6 attempts)
hedge funded       3,000.00      hedge withdrawn    2,902.54
hedge P&L          3,121.12      net                 −478.88
available            −97.46      in hedge accounts  3,218.58
```

`available` is negative because deposits were set to the fees exactly; the
float carries the difference. The five hedge withdrawals are each **exactly one
stage's net profit** (627.89, 573.98, 568.44, 543.65, 588.58) — the operator
takes the profit off the float after every attempt, and the books say so to the
cent.

---

## 3. The lineage, stage by stage

**One lineage = one challenge attempt**, from paying for it to settling it: a
`prop_account` row plus its `hedge_ledger` row. It ends exactly one of three
ways — **blown**, **paid out**, or **deleted** (never existed). A new lineage
starts its sunk cost over from its own fee. Nothing carries across.

Within a lineage, up to three **stages** — `eval1`, `eval2`, `funded` — each
with its own row in `hedge_stage`, and **K is frozen for the whole of each
one**. On a pass, what the hedge *actually* paid for that stage is added to
sunk, so the next K is sized against what really happened rather than the
theoretical premium.

`FTMO-100k-Hedge`: $600 fee, $100k, +10%/+5% targets, −9% eval max loss, −10%
funded, 80% split. With the measured 5.21% friction now priced in:

| stage | sunk | K | lots per prop lot | a FAIL returns | a PASS costs |
|---|---:|---:|---:|---:|---:|
| eval1 | 600.00 | **70.33** | 0.0703 | 600.00 | ~703 |
| eval2 | ~1,303 | ~152.7 | 0.1527 | ~1,303 | ~764 |
| funded | ~2,067 | ~230.5 | 0.2305 | ~2,067 | ~1,153 |

The eval1 row is exact; the two below it depend on what the hedge really spends
on the way through, which is the point of booking the actual rather than the
theoretical. The frictionless ideal (K = 600/9 = 66.67) is what the earlier
version of the operating guide printed, and it is the number that under-sized
every hedge by about 5%.

**Why only one lineage at a time.** The premiums one *winning* journey asks of
the personal account total roughly 2,600 — around 85% of a $3,000 float, at its
deepest, on a journey that is going well. Two concurrent lineages would ask for
more than the float holds. That, and not the sequential rule, is the binding
constraint.

---

## 4. The invariants

These are the things that must not break. Each one is a check group in
`checks/factorycheck.py` (and `tests/` in the agent repo), and each one is
there because it was once wrong.

### The pairing invariant

> **A prop position and its hedge are ONE position. Never hold one leg.**

Asymmetric by construction, because the factory may never touch a prop account:

```
prop leg gone   →  close the hedge.           Automatic.
hedge leg gone  →  the prop trade is naked.   Alert. We cannot fix it.
```

A hedge whose prop trade has closed is not reduced risk — it is a naked
directional position, strictly worse than never having hedged.

`PairGuard` runs on every poll (50ms in local mode) and reconciles three
sources: the pair map, the hedge terminal's actual positions, and the prop
terminal's last reported tickets. It is the only component allowed to close a
position without being asked.

### The daily reset hour is the FIRM's server midnight, not Riyadh's

`firm.daily_reset_hour_utc` is when the firm's Maximum Daily Loss resets —
midnight on the firm's own server — expressed in UTC:

```
server GMT+3  ->  00:00 server = 21:00 UTC  ->  the column is 21
server GMT+2  ->  00:00 server = 22:00 UTC  ->  the column is 22
```

**A coincidence hid the meaning for months.** `retire_n_2026-10-22.py`
justified 21 as *"21:00 UTC is midnight in Riyadh, which is where this fleet
trades"*, and `daily_room`'s docstring repeats the parenthetical. Saudi Arabia
keeps no daylight saving, so Riyadh midnight is 21:00 UTC **always** — and
FundedNext's GMT+3 server midnight was *also* 21:00 UTC. Two numbers, equal
for unrelated reasons.

They came apart on 1 Nov 2026, when FundedNext moved its servers to GMT+2 at
the end of US DST. **Do not read this column as the trader's local midnight**
— it would hold at 21 all winter, and an hour-early boundary reports a fresh
allowance before the firm grants one: 4% down at 20:00, we roll at 21:15 and
show the full 5% again, three more percent taken, and the firm sees 7% in one
day. K is sized so that failing *at the max loss* returns the sunk cost, so an
account killed by a **daily** breach at 7% against a 9% line settles below
zero.

**The hour is not derived from a timezone, on purpose.** Brokers differ on
which rule they follow — US DST ended 1 Nov 2026 and EU DST on 25 Oct, a week
apart in autumn and three in spring — so a derived offset is a guess, and
silently re-deriving the one line that fails an account in a session is how a
breach gets erased. `rekey_the_day` already refuses to guess in exactly this
situation.

So the system **asks**. `_check_the_firms_clock` raises `firm_clock_review`
(warn) when a changeover has passed without the firm's hour being confirmed,
naming the server offset the stored hour implies. Confirming it clears the
alert **even if the number does not change** — the question is whether anybody
looked, and `firm_set` stamps `updated_at`, so the one path that re-keys the
day safely is also the one that clears this. The changeover dates are computed
rather than tabulated, so they do not expire.

It is an alert and **not** a preflight row: the hedge gate answers *will the
next prop trade be hedged*, and an unconfirmed reset hour does not bear on it.
Degrading that light for this is the same fault as lighting the header amber
because `margin_source` fell back to the local formula.

### The daily line is a price, not a distance

The firm's floor is `day_open − allowance` and it is **fixed when the day
opens**. Room is therefore `mark − floor`, where `mark = min(balance, equity)`.

A **banked gain is extra room**: close +4% in the morning and the day's limit
becomes 9.08%, because the floor has not moved. A *floating* gain buys nothing —
only a closed gain lifts the mark. The warn/danger thresholds stay shares of
the firm's own allowance, because a day that has spent 4 of its 5 is nearly
over whatever it banked in the morning.

The day rolls at the firm's own hour (21:00 UTC for FTMO), not midnight.

### A balance cannot move without a trade

A freshly stated set of books is at the account's starting balance **by
definition**. So a snapshot that disagrees with books nothing could have changed
is not about this account — it is the terminal still showing the previous one,
in the minutes between buying a challenge and switching the terminal over.

`books_opened_at` records when the books were last stated; `books_are_unproven`
asks whether any fill has landed since. While they are unproven and the reading
disagrees, **the whole tick is ignored** — not just the anchor, because
`peak_balance` and `max_drawdown_pct` are MAX accumulators and one wrong tick is
permanent. The ignored figure is written to `unproven_reading` and shown on the
card in amber, because a silent freeze is indistinguishable from a healthy
account.

`bind_node` clears the stamp: binding a terminal *is* the operator asserting
that this terminal is this account.

### Monitoring only

The daily-loss guard never locks, closes or revokes anything. It raises, it
colours a card, it posts to the channel. Every action on a prop account is the
firm's or yours.

### An alert does not outlive its condition

- `hedge_refused` clears on the prop ticket closing, **or** on a late
  `HEDGE_PLACED`. A refused pair never receives a `HEDGE_CLOSED`, because there
  is no hedge to close, so nothing else would ever clear it. Since 30 Oct a
  late `HEDGE_PLACED` is the *expected* sequence rather than a rarity: a
  transient refusal now leaves the agent's pair in **`unhedged`**, which is a
  LIVE state the guard retries on a 0.25s→60s ladder, so "refused then placed
  three seconds later" is ordinary. `refused` is reserved for answers that
  will not change — no mandate, the wrong account, an unmapped symbol, a size
  over the ceiling. See audit F2.
- `hedge_unbracketed` (warn) is raised for a live pair whose **prop leg has no
  stop**, so there is no exit for the mirror to copy, and cleared the moment
  one appears. It asks `prop_sl IS NULL` and not `hedge_tp IS NULL`: the
  second measured this host's own column, which is written only from
  `PROP_MODIFIED`, and fired on a perfectly bracketed pair four minutes after
  it shipped.
- `hedge_float_thin` (warn) and `hedge_margin_level` (critical) watch the
  hedge account itself — the book against what the float can carry, and the
  number the broker liquidates on. Both go quiet when the hedge heartbeat is
  stale: a dead agent's last words are not the present tense.
- `basis_unmeasured` (warn) is raised when a pair has both entry prices and no
  basis measurement from the agent. This host cannot derive one — the divisor
  is the hedge broker's point and it has no connection to that broker — so the
  column stays NULL rather than carrying a guess.
- `hedge_ledger_drift` is **raised** only when the hedge balance moved — the
  ledger moves on ingest and the balance a few seconds later, so any other
  trigger fires spuriously on every settled trade. It is **cleared** on any
  hedge heartbeat, because the race can make the two disagree, never agree.
- `account_close` clears every open alert on the account it closes.

### A shut market is a condition, not an error

A close the broker refuses with "Market closed" leaves the pair in `closing`,
which is durable, and `PairGuard` spaces the retry out — doubling to a minute
from a floor that depends on why it was refused. Four hours of a shut market is
243 requests instead of 288,000, one log line instead of 288,000, and the hedge
closes itself the moment the venue takes it.

See [the agent's own note](../../Prop_Hedge/prop_hedge/standing.py) for the
general rule: **a line that repeats is a condition, not news.**

---

## 5. Running it

### Day to day

1. **Open the window** (`Funding Factory.bat`), press **Start**. Both agents
   must be running — one without the other is an unhedged account.
2. **Look at Preflight before you place a prop trade.** That is the only
   pre-trade question: *will the next prop trade be hedged?* A red row means no.
3. **Trade the prop account by hand.** The agent mirrors every fill.
4. **Press ▲ PASSED or ▼ BLOWN** when the firm says so. Then reset the broker
   account yourself if you are rehearsing — the system resets its own books; the
   broker is yours.
5. **On a payout: withdraw at the firm first**, wait for it to land, then press
   💰 and type the **net** that actually arrived.

### Deploying the control host

```powershell
Set-Location "D:\...\Prop_Hedge"          # the one repository
$out = .\tradesync\live\push.ps1 -VpsHost 31.97.125.105 -Domain sync.trading2030.online 2>&1
$out | Select-String -Pattern "\[4/4\]|health ->|Done\." | Select-Object -Last 4
```

Never pipe `push.ps1` through `Select-Object -First N` — it closes the pipeline
early, kills the ssh mid-deploy and exits 255.

### Changing live data

Every repair goes through a tool in `tools/` that **rehearses on a copy first**
and commits nothing unless every check holds. Take a backup before `--apply`:

```bash
ssh <vps> "cd /opt/tradesync && sqlite3 tradesync.db '.backup /root/pre-<name>.db' && gzip -f /root/pre-<name>.db"
ssh <vps> "cd /opt/tradesync && venv/bin/python /tmp/<tool>.py /opt/tradesync/tradesync.db"          # rehearse
ssh <vps> "cd /opt/tradesync && venv/bin/python /tmp/<tool>.py /opt/tradesync/tradesync.db --apply"  # commit
```

The rehearsal copy is made with `sqlite3.Connection.backup`, never
`shutil.copy` — the latter takes the main file and leaves the `-wal` behind, so
the rehearsal runs against a database missing every write since the last
checkpoint. `VACUUM INTO '<path>'` does the same job in one statement and is
what the 30 Oct backups used.

**Set a busy timeout or the write fails instantly.** The service writes every
few seconds — heartbeats, snapshots — and the `sqlite3` CLI defaults to a
busy timeout of **zero**, so an `UPDATE` against the live file comes straight
back with `Error: stepping, database is locked (5)`. It is not a stuck lock
and waiting does not help; the statement simply never retried. Put the pragma
first, in the same invocation:

```bash
ssh <vps> "sqlite3 /opt/tradesync/tradesync.db \"
  PRAGMA busy_timeout=30000;
  UPDATE ... ;
  SELECT 'rows: ' || changes();\""
```

**And make the WHERE clause prove what it is correcting.** The 30 Oct basis
backfill multiplied 87 rows by ten, and the clause it used was
`ABS(basis_points - ABS(prop_entry-hedge_entry)*100.0) < 0.01` — i.e. *only
rows that match the formula being replaced*. That way a row already correct, or
written by the fixed code, cannot be touched twice, and the result is
verifiable afterwards against the formula that should hold:

```sql
SELECT COUNT(*), SUM(ABS(basis_points - ABS(prop_entry-hedge_entry)*1000.0) < 0.02)
  FROM hedge_position WHERE basis_points IS NOT NULL;   -- must be equal
```

### Checking it

```bash
python -m checks.run_all            # TEN suites, in the order a failure is cheapest to diagnose
python -m checks.factorycheck       # the factory alone: ledger, K, the daily line, alerts
python -m pytest -q                 # the agents: 385 tests, no MT5 needed
python Tools/audit_benchmark.py .   # 83 claims; one repo, so one path now
```

`audit_benchmark.py` is a different kind of net and worth knowing about: each of
its 83 claims restates the BROKEN behaviour one of the edge-case audit's
sixteen findings described and asserts the code no longer does it. The unit
tests prove behaviour; that one proves the **wiring** is still there — a fix
removed, a condition quietly loosened, a guard left computing the right answer
with nothing acting on it. It caught two bugs in the fixes themselves.

`run_all` must exit 0. If a suite is failing for a known, deliberate reason,
that is not a reason to leave it failing — it is a reason to make it ask a
question that is still worth answering. `checks/doctrine.py` spent two months in
that state and told nobody anything; it now runs against
`checks.common.DOCTRINE_BASELINE`, the field guide's own terms, so the shipped
defaults can diverge on purpose without the suite going blind.

---

## 6. The audit, and how to repeat it

Everything in §2 was produced by reading the live database. To do it again:

```bash
ssh <vps> "cd /opt/tradesync && sqlite3 tradesync.db '.backup /tmp/audit.db'"
scp <vps>:/tmp/audit.db ./audit.db
python checks/livecheck.py ./audit.db      # the fleet renders through the simulator's derivations
python ops/seed_friction_shortfall_2026-10-18.py ./audit.db   # replays every settled stage
```

What the 18 Oct audit checked and found holding:

- every cash flow's sign matches its kind; no unknown kinds
- `fleet.bankroll` reproduces a by-hand walk of `cash_flow` to the cent
- every foreign key resolves — flows, ledgers, stages, pairs, alerts, seats
- peak ≥ starting ≥ trough; the drawdown matches peak and trough; the day's low
  is never above the day's opening
- each account has exactly one fee; no fee was ever charged to a float
- each account has at most one unsettled stage, and no stage is out of sequence
- `hedge_stage.hedge_pnl` is **gross**, with `exec_cost` carried separately, and
  it agrees with the pairs filed under the stage
- nothing is dated impossibly — closed before opened, dated in the future
- no open alert on a closed account; no two accounts share a broker login
- the float's book agrees with Exness within tolerance; the −2.38 residual is
  the unbooked commission on the one position still open

Four things did not hold, and all four are fixed: the friction shortfall above,
the drift alert that could not clear, a live funnel that could not see a pass,
and a doctrine suite that had failed every run since August.

---

## 7. Open, and deliberately not changed

> Re-read 1 Nov 2026 after the edge-case audit. The four items below still
> stand as written. What changed since: sixteen findings closed (see
> `../../Prop_Hedge/docs/edge_case_audit_2026-10-27_resolution.md`), schema
> **v34**, and the model's core claim measured on real settlements for the
> first time — 17 settled lineages, **mean blown settlement -$24.72 against
> -$600 unhedged**, pass rate 0.12 against a 0.18 break-even, verdict "hedge
> is earning its keep".

- **The daily allowance is `daily_start_balance × pct`.** FTMO publishes it as a
  percent of the **initial** balance, with the day's opening balance as the
  reference level only. They agree whenever the day opens at the starting
  balance, which is every case so far. A funded account whose day opens at
  110,000 would get 5,500 from us and 5,000 from FTMO — **we would report 500
  more room than the firm grants.** One firm column would fix it, per firm.
- **`eval_fee_refundable` is 0 for `FTMO-100k-Hedge` and 1 for `ftmo-100k`** —
  the same broker, two answers. One of them is wrong about FTMO's terms.
- **A hedge stuck in `closing` produces no event**, so the control host never
  hears about it. `/health` read `ok` with zero criticals for two days while the
  hedge agent was unable to close a position. The right fix is an event and an
  alert, not a louder log. **Still open as of 1 Nov 2026**, and `_check_naked`
  does not cover it: that check treats `closing` as live, so a hedge stuck
  there with its prop leg already gone is invisible on this side.
- **The `reference` firm's shipped numbers are not the field guide's**, deliberately
  (145424c). `DOCTRINE_BASELINE` holds the guide's, so both stay checked.
