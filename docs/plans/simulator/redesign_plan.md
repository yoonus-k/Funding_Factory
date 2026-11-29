# Redesign Plan — align the simulator with the Revolving Door doctrine

**Status: implemented.** All seven steps in §7 are done and all five check suites
pass. The six questions in §6 were answered with the assumptions recorded below;
each is a one-line config change to revisit.

| §6 | assumption taken | how to change it |
|---|---|---|
| Q1 profit split | `funded_profit_split_pct: 100` — the guide's figures are gross | `firms/reference.yaml`, or the sidebar slider |
| Q2 trades/day | 5, so a week is 25 steps | `defaults.yaml: trades_per_day` |
| Q3 "max 3–4 active" | 5 owned seats; the duty cycle yields 4 active | `max_concurrent_funded` |
| Q4 one firm or many | one firm at a time | still open — see §3.6 |
| Q5 legacy profiles | kept loadable as `profiles/legacy/v1_*` | — |
| Q6 degenerate rotation | `offset = seat_index × off_steps` | `engine/seating.py:rotation_offset` |

Q1 remains the one that matters: the guide's own numbers (30 locks *and*
+$14,760) do not reconcile at $3,000 a lock under any split, so §5's payout
comparison is reported and not asserted.

**Source of truth:** [revolving_door_strategy_2026.pdf](../../reference/revolving_door_strategy_2026.pdf) (8 pages), the rotation-calendar image, and the hand sketch of the three-band grid.

This supersedes [visualization_plan.md](visualization_plan.md) and the tier-grid section of [platform_plan.md](../copier/platform_plan.md).

---

## 0. The short version

The chart is wrong because the **model** is wrong. The staircase you drew is not a
drawing convention — it is what a correctly phased 4-week-ON / 1-week-OFF rotation
*looks like*. Today the simulator runs a 4-**day** / 1-**day** cycle with every
account resting at nearly the same moment, so there is no staircase to draw, and I
papered over the missing cascade with grey "rail" bars that appear nowhere in your
sketch or in the source document.

Three findings, in order of severity:

1. **The revolving door does not revolve.** Measured, not inferred — see §2.1.
2. **The source document contains calibration targets that were never used.** Five
   named trader archetypes with exact win rates, net returns *and* expected payouts.
   These are the negative-EV profiles I previously reported as missing.
3. **The chart has no stable row identity.** Rows are a greedy-packing artefact, so
   an account moves rows between renders and the seat/occupant distinction the
   doctrine is built on cannot be expressed.

The fix for 1 and 3 is the same object: a **Slot** (a seat in a tier). Seats give the
chart stable rows *and* give the rotation a correct phase offset.

---

## 1. What the source document actually specifies

Extracted from the PDF, pages 3, 5, 6 and 8. This is the spec; everything in §2 is
measured against it.

| Rule | Value | PDF |
|---|---|---|
| Lock threshold | **+3%** → $3,000 per $100K, immediately | p3 §02, p8 |
| Bin threshold | **−6%** → discard, no recovery attempt | p3 §03, p8 |
| Funded risk | **1% fixed** | p6 rule 07 |
| Eval risk (Golden Bullet) | **4–4.5%** | p6 rule 06 |
| Duty cycle | **4 weeks ON / 1 week OFF** | p3 §01, p8 |
| Entry offset | **1 week per account** | p3 §01 |
| Max simultaneously active | **3–4** (of 5 owned) | p6 rule 08, p8 |
| Tier 1 — Active | 5 × $100K funded, trading now | p5 |
| Tier 2 — Backup ready | $500K in passed Phase 2 accounts, activate **within hours** | p5, p6 rule 03 |
| Tier 3 — Pipeline | $200–300K of Phase 1 evals, continuously feeding Tier 2 | p5, p6 rule 04 |
| Eval cost | ~$500; **1 lock covers 6 failed evals** | p6 |
| Payout reinvestment | **100%** of payouts fund new evals | p6 rule 05 |
| Initial capital | $5K–$10K → **15–20 evaluations** | p7 PH1 |
| Offline accounts | skip **all** P&L — "copy-trade active only" | p3 §02, p6 rule 10 |

### 1.1 The trader archetypes (p4) — the calibration targets

| Archetype | Net return | Win rate | Risk | RD locked |
|---|---|---|---|---|
| ROCKET | −5% | 31% | 1% fixed | $6,000 |
| GRINDER | +2% | 39% | 1% fixed | $9,000 |
| FLATLINE | 0% | 37% | 1–1.5% | $15,000 |
| BLEEDER | −12% | 43% | 1% fixed | $9,000 |
| CLIMBER | +5% | 38% | 1% fixed | $18,000 |

And from p2, a second set over a 100-trade horizon:

| Profile | Copy-all net | RD net | Copy-all locks | RD locks |
|---|---|---|---|---|
| Professional (+30%, 61% WR) | +$24,197 | +$27,913 | 6 | 47 |
| Breakeven (0%, 51% WR) | +$2,000 | +$25,482 | 1 | 38 |
| Declining (−30%, 39% WR) | −$2,500 | +$14,760 | 0 | 30 |

**Four of the eight documented traders are net-negative.** The repo ships five
profiles, all positive-EV, none matching these names or numbers. The claim the
simulator exists to test has a published answer key that has never been checked.

> ⚠️ These numbers do not fully reconcile and I am not going to pretend otherwise.
> 30 locks × $3,000 = $90,000, not the +$14,760 stated. Either the accounts are
> smaller than $100K, "locks" counts something other than 3% events, or a **profit
> split** (80–90%, which the model does not implement at all) and the eval cost
> basis are netted somewhere unshown. See Q1 in §6.

---

## 2. Where the simulator diverges

### 2.1 The rotation is synchronised, not interleaved — **bug**

`rotation_on_trades: 20`, `rotation_off_trades: 5`. With `trades_per_day: 5` one
trading week is 25 steps, so the configured period is **1 week**, not 5. It is
4 days ON / 1 day OFF — five times too fast.

Worse is the phase. [`simulator.py:81-89`](../tradesync/engine/simulator.py#L81-L89) sets
`rotation_offset = account_id % (on + off)` → offsets 0,1,2,3,4 inside a 25-step
period. Measured duty table for the five opening accounts:

```
step  0 .. 15   ON = [0,1,2,3,4]     <- all five trading together
step 16         ON = [0,1,2,3]
step 17         ON = [0,1,2]
step 18         ON = [0,1]
step 19         ON = [0]
step 20         ON = []               <- all five resting together
step 21 .. 24   ON = [4] [3,4] [2,3,4] [1,2,3,4]
```

For **16 of every 25 steps all five accounts take the identical trade**, and there
is one step where the entire fleet is idle. The doctrine wants exactly one account
off at any moment and four trading. The single mechanism the Revolving Door is
named for is inverted.

`checks/grid.py` did not catch this because it asserts *one trader / one trade*
(co-live accounts must agree), which this passes trivially — the more co-live
accounts the better it passes. There is no invariant on the *duty phase*.

### 2.2 Thresholds and risk

| Field | Now | Doctrine | File |
|---|---|---|---|
| `funded_fail_pct` | 5.0 | **6.0** | `config/firms/reference.yaml` |
| `funded_lock_pct` | 3.0 | 3.0 ✓ | |
| `eval_p1_risk_pct` | 2.0 | **4.0–4.5** | `config/defaults.yaml` |
| `max_risk_pct` | 3.5 | **≥ 4.5** | (currently clips the Golden Bullet below its own floor) |
| `initial_fee_bankroll` | 2500 | **5000–10000** | |
| `initial_accounts` | 5 | **15–20** | |

`max_risk_pct: 3.5` under a 4–4.5% doctrine risk means the aggressive eval risk is
mathematically unreachable — the clip fires on every eval trade.

### 2.3 Horizon

Default is 150 steps = 6 weeks. The doctrine's own calendar is 10 weeks and the
flywheel narrative spans a year. Six weeks is not long enough for Tier 2 or Tier 3
to fill, which is the other reason your screenshot showed two empty bands.

### 2.4 Tier occupancy

At current defaults a whole run buys **7 accounts**, of which 5 reach funded — a 71%
evaluation pass rate. The doctrine implies roughly 15–20 evals producing 6–12 funded
(~50%), and real prop pass rates are nearer 10%. The tiers are not standing
populations of 5 / 5 / 5; they are a trickle.

### 2.5 Chart

Three separate defects, all mine:

- **Rows are greedy first-fit lane packing.** Row position is an artefact. The
  doctrine's calendar has a permanent row per seat with the occupant named in it.
- **"Rails" are an invention.** The purchase→start wait is drawn as a long grey bar.
  It appears in neither your sketch nor the source calendar — both show *nothing*
  before an account's first cell, and the staircase of first-cells **is** the ladder.
  The rails now dominate the canvas and hide the data.
- **The x-domain spans the whole configured run.** Correct for cell sizing, but with
  a 150-step horizon and a 2-step run it rendered two cells as slabs.

---

## 3. The redesign — model

### 3.1 `Slot` — the object that fixes both problems

New model in `tradesync/models/slot.py`; seating logic in `tradesync/engine/seating.py`.

```python
@dataclass(frozen=True)
class Occupancy:
    account_id: int
    from_step: int
    to_step: int | None      # None = still seated
    exit_reason: str | None  # promoted / binned / completed

@dataclass
class Slot:
    tier: str                # Phase.EVAL1 | EVAL2 | FUNDED
    index: int               # 0-based seat number within the tier
    history: list[Occupancy]
```

A tier owns `cap` seats (Tier 1 = `max_concurrent_funded`, etc). The pipeline seats
an incoming account in the **lowest free seat**; on bin or promotion the seat frees
and the row shows empty until a replacement is seated. An account promoted P1→P2
vacates its Tier-3 seat and takes a Tier-2 one, so it visibly moves between bands.

Two things fall out of this for free:

- **Chart rows become seats.** Bounded count, stable identity, `S2 · A7` labels
  exactly like `Acc 2 · Alpha`.
- **Rotation phase becomes a property of the seat**, not the account id.

### 3.2 The rotation fix

```python
def rotation_offset(seat_index: int, on_steps: int, off_steps: int) -> int:
    period = on_steps + off_steps
    return (seat_index * off_steps) % period
```

At the doctrine's settings (5 seats, 100 ON / 25 OFF) this gives offsets
0, 25, 50, 75, 100 — **exactly one seat resting each week, four trading**, and a
replacement inherits the seat's rhythm rather than restarting it. That is the
calendar on p3.

New invariant for `checks/grid.py`, asserted over 20 seeds:

- on-duty count is never 0 and never equals the full seat count (for a fleet at
  capacity with `off > 0`);
- no two seats in a tier share a rest window;
- the number resting at any step is `floor(seats × off / period)` ± 1.

### 3.3 Weeks become the unit of configuration

`cycles: 10, trades_per_cycle: 25` → 250 steps, and **one cycle is exactly one
trading week**. The horizon then reads as "10 weeks", matching the source calendar.

YAML gains week-denominated keys; `SimulationConfig` keeps storing steps, so **the
ledger schema does not change**:

```yaml
rotation_on_weeks: 4      # -> rotation_on_trades  = 4 * trades_per_day * 5
rotation_off_weeks: 1     # -> rotation_off_trades = 1 * trades_per_day * 5
stagger_weeks: 1          # -> stagger_trades
```

Conversion happens in `SimulationConfig.from_preset()` (it needs `trades_per_day`,
which is itself config). CLI gains `--rotation-on-weeks` etc.

### 3.4 Config changes

| Field | From | To | Why |
|---|---|---|---|
| `funded_fail_pct` | 5.0 | 6.0 | doctrine |
| `eval_p1_risk_pct` | 2.0 | 4.5 | Golden Bullet |
| `max_risk_pct` | 3.5 | 5.0 | stop clipping it |
| `initial_fee_bankroll` | 2500 | 7500 | $5–10K → 15–20 evals |
| `initial_accounts` | 5 | 15 | Tier 3 standing population |
| `cycles` / `trades_per_cycle` | 3 / 50 | 10 / 25 | cycle = week, 10-week horizon |
| `rotation_*` | 20 / 5 steps | 4 / 1 **weeks** | doctrine |
| `max_concurrent_p2` | 3 | 5 | Tier 2 = $500K = 5 × $100K |

Every table in CLAUDE.md was measured at the old values and will have to be
re-measured. I will not edit them in place; the old block gets marked superseded and
a new one appended, so the regression is visible.

### 3.5 Profiles — replace with the documented archetypes

New files `config/profiles/{rocket,grinder,flatline,bleeder,climber}.yaml`, each
tuned until the *realized* win rate and net personal return land on p4's numbers.
The current five move to `config/profiles/legacy/` and stay loadable so historical
runs in the ledger still resolve.

This requires solving the sigmoid inflation documented in CLAUDE.md — nominal
`win_prob` is not realized `win_prob` (declining 0.43 → 0.466). Calibration means
searching the nominal parameter that produces the target realized value, then
recording both in the YAML. `calibrated: true` finally means something.

### 3.6 Not in scope unless you say so

- **Profit split.** Prop firms pay 80–90% of locked profit. The model pays 100%.
  This is a real omission and probably part of why §1.1 doesn't reconcile. (Q1)
- **Per-firm accounts.** The doctrine spreads across 3–5 firms (FTMO, Alpha,
  FundedNext…) with different rules. The model has one firm at a time. (Q4)

---

## 4. The redesign — chart

### 4.1 What it becomes

The rotation calendar from p3, at **trade grain** (your choice): three bands, one
row per seat, one cell per trade step, a green cursor column.

```
                W1        W2        W3        W4        W5
  TIER 1 · ACTIVE
   S1 · A0   ■■□■■■□■  ■□■■■■□■  ■■■□■■■◆  ▪▪▪▪▪▪▪▪  ■■□■■■□■
   S2 · A1   ········  ■■□■■□■■  ■□■■■■■■  ■■□■□■■■  ▪▪▪▪▪▪▪▪
   S3 · A2   ········  ········  ■□■■■□■■  ■■■□■■■■  ■□■■■■□✕
   S4 · A3   ········  ········  ········  ■■□■■■□■  ■■□■■□■■
   S5 · A4   ········  ········  ········  ········  ■□■■■■□■
  TIER 2 · BACKUP READY
   S1 · A5   ...
  TIER 3 · PIPELINE
   S1 · A9   ...

   ■ win   □ loss   ▪ off-duty (rotation rest)   · seat empty
   ◆ payout locked   ✕ binned   ▲ passed to next tier
```

The staircase is the 1-week entry offset. The `▪▪▪` blocks are the OFF week, and
because seats are phased, each row's OFF block sits one week right of the row above
— which is what makes the whole thing read as a revolving door instead of a block.

### 4.2 Decisions

- **Rails: deleted.** An unoccupied seat draws nothing. The staircase is the ladder.
- **Band order: Tier 1 on top**, matching the PDF and putting the money first.
  Display toggle to flip to pipeline-first for the "fall down the page" reading.
- **Lock and bin are markers overlaid on the cell**, not replacement colours — a
  lock happens *on* a winning trade and a bin *on* a losing one, so replacing the
  colour would destroy the win/loss reading. (CLAUDE.md: "cells are the data".)
- **Row label carries the occupant** (`S2 · A7`), and changes when the seat is
  re-occupied — the source calendar's `Acc 2 · Alpha`.

### 4.3 Readability at trade grain

You chose "always one cell per trade", so width is a hard constraint: at ~1400px a
cell needs ≥ 4px, giving **~350 steps ≈ 14 weeks** on screen. The new 10-week
default (250 steps) fits comfortably, so the **whole run is visible by default** and
the green cursor is a narrow band inside it — exactly your sketch.

For longer runs, a **viewport**: the grid draws `[window_start, window_start + window_steps)`
with the cursor as anchor, plus a one-row **minimap** above showing the full run
compressed with lock/bin marks, so you keep the whole-machine glance. The chart
warns rather than silently rendering hairlines when a window exceeds the readable
width. No automatic roll-up to week grain — you ruled that out.

### 4.4 Engine surface

Replaces `get_tier_grid` / `get_pending` / `_pack_lanes` / `_pack_band`:

| Method | Returns |
|---|---|
| `get_seating()` | one row per `Occupancy`: tier, seat, account, from/to step, exit reason |
| `get_calendar(window=None)` | one row per **occupied seat-step**: tier, seat, step, state, marker |
| `get_duty(step)` | which seats are ON / OFF right now — the health readout for §3.2 |

`get_step_slice` stays. `_pack_lanes` and the `overflow` machinery are deleted;
`max_lanes_per_band` becomes meaningless once rows are seats.

---

## 5. Acceptance tests — `checks/doctrine.py`

New suite. The point is that the source document has published numbers, so model
fidelity stops being a matter of opinion.

1. Exactly one seat resting per week at 5 seats / 4-ON-1-OFF; never zero, never all.
2. Entry offsets are one week apart for the opening batch.
3. A funded account crossing +3% locks $3,000 per $100K and (with reset) keeps trading.
4. A funded account crossing −6% is binned and a Tier-2 backup is seated within one step.
5. One lock funds ≥ 6 evaluations at $500.
6. Each archetype's realized win rate and net personal return land on p4 ±1pp / ±2pp.
7. Each archetype's locked payout lands within a stated tolerance of p4's figure —
   **or the gap is printed and explained.** I expect this one to fail initially; it
   is a measurement, not a pass/fail gate, until §6 Q1 is settled.
8. Copy-all vs Revolving Door on the same seed and the same trade stream reproduces
   the p2 direction of effect (RD locks ≫ copy-all locks for a breakeven trader).

Test 8 needs a **copy-all comparison mode** — all accounts started together, no
rotation — which the config can already express (`stagger_enabled: false`,
`rotation_off_trades: 0`). It becomes the control arm the whole thesis is measured
against, and it is the honest version of the CLAUDE.md ladder table.

---

## 6. Questions I need answered

**Q1 — the reconciliation.** p2 says the declining trader nets **+$14,760** with
**30 locks**. At $3,000 per lock that is $90,000. What closes the gap — smaller
accounts, a profit split, eval costs, or is "locks" counting something else? Related:
**should I model the 80–90% profit split?** It is currently absent and it changes
every payout figure.

**Q2 — trades per day.** Everything week-denominated depends on it. `trades_per_day: 5`
gives a 25-step week. The doctrine calls the ideal fit a *scalper* (high frequency).
Is 5 trades/day right, or should the default be higher?

**Q3 — what does "max 3–4 active" cap?** With 5 seats and 4-ON/1-OFF, exactly 4 are
active automatically. So is `max_concurrent_funded: 5` the *owned* fleet (my reading),
or should there also be a hard cap of 4 on top?

**Q4 — one firm or many?** The doctrine spreads across 3–5 firms with different
rules and the calendar names them per account. Model one firm for now, or make the
firm a per-account property? The latter is a bigger change and I would do it after
everything else.

**Q5 — the legacy profiles.** Keep the current five loadable under
`profiles/legacy/` (my proposal, so stored runs still open), or delete them?

**Q6 — degenerate rotation.** `offset = seat_index × off_steps` is doctrine-exact at
5 seats / 5-week period. With 3 seats it gives rests at weeks 0,1,2 and nobody
resting in weeks 3,4. Acceptable, or should offsets spread evenly across the period
regardless of seat count?

---

## 7. Order of work

You chose model-then-chart. The chart cannot look right until the rotation does.

| # | Scope | Gate |
|---|---|---|
| **1** | Weeks as config unit; horizon, risk, threshold and bankroll defaults | `checks/parity.py` green; CLAUDE.md tables re-measured |
| **2** | `Slot` + `seating.py`; rotation phase from seat index | new duty invariants in `checks/grid.py` |
| **3** | `get_seating` / `get_calendar` / `get_duty`; delete lane packing | `checks/store.py` round-trip on the new frames |
| **4** | Rebuild `viz/tier_grid.py` as the calendar; delete rails | render and **look** at the PNG before shipping |
| **5** | Viewport + minimap for long runs | `checks/app.py` sweep |
| **6** | Archetype profiles, calibrated | `checks/doctrine.py` tests 6–7 |
| **7** | Copy-all control arm + the p2 comparison | `checks/doctrine.py` test 8 |

Ledger schema: steps 1–5 change no dataclass fields, so **no migration**. Step 2
adds seat/tier to `AccountState`, which is a v3→v4 `ADD COLUMN` migration.

---

## 8. What this still will not prove

Recalibrating to negative-EV archetypes makes the central claim *testable*, not
true. If the archetypes reproduce p4's payouts, that is evidence the structure
extracts value from a losing trader **under this model's assumptions** — a
regime-conditioned probability draw with no spreads, no slippage, no news gaps, no
broker rule enforcement, and no correlation between the trader's edge and the
regime. The doctrine's own claim is stronger than anything this simulator can
settle, and the report should keep saying so.
