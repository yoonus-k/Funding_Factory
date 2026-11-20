# the reference architecture — From Simulator to Control Room

> **Status:** §2 (Tier Grid), §3 (data plumbing), §4 (SQLite ledger) and the two model
> decisions in §8 are **implemented**. §5's duplicate model is gone — the restructure into
> `tradesync/` did it, and `checks/parity.py` keeps it gone.
>
> **§5–§7 are superseded by [production_plan.md](production_plan.md).** They sketched a
> `live/` adapter before the trade copier existed and before the package layout settled;
> the live-readiness checklist in §6 survives intact inside the newer document.

Two things drove this document:

1. *"Why do we have the Phase 2 account here?"* — answered in §1. It is not a bug.
2. *"Where is the 3-tier phases big grid chart?"* — it does not exist. §2 designs it.

Then the wider ask: *this is not just a simulator, it will be used to set up and manage
real accounts.* §5–§7 cover what has to change structurally for that to be true, including
whether SQLite belongs here (short answer: yes, at the boundary — not in the hot loop).

---

## 1. Answering the screenshot

### 1.1 The Phase 2 block is real

A0 passed Phase 1 on two trades. That is arithmetically ordinary with the current defaults:

| setting | value | source |
|---|---|---|
| P1 risk | 2.0 % | [dashboard.py:38](../dashboard.py#L38) |
| P1 target | +10.0 % | [dashboard.py:92](../dashboard.py#L92) |
| R:R mean / std | 2.0 / 0.75 | [dashboard.py:35](../dashboard.py#L35), [96](../dashboard.py#L96) |

At 2 % risk on 100 k, clearing +10 % needs **5 R cumulative**. Two winners averaging 2.5 R
do it. With `rr_mean = 2.0, rr_std = 0.75` that is a routine draw, not a tail event.

So the pass is correct, the balance reset is correct, and `phase_at_trade` filed the trades
under the right stage. Nothing to fix in the engine.

What *is* worth flagging: `rr_max = 15.0` ([dashboard.py:96](../dashboard.py#L96)) means a
single winner can be +30 % on a 2 % risk — one trade can clear a whole evaluation. That is
a calibration decision, not a defect, but it makes short runs look implausible. See §8.

### 1.2 The chart is genuinely not what you drew

`viz.fleet_flow` puts **one account per row**. Its "bands" are cosmetic — a horizontal rule
every `band_size` rows ([viz.py:249-250](../viz.py#L249-L250)) — they group *accounts*, not
*phases*. So A0's Phase 1 and Phase 2 stints sit side by side in A0's own row, and there is
no place on the canvas that means "Phase 2".

Your drawing is the opposite decomposition:

- the three bands **are** the three tiers;
- a box is an account's stint **inside a tier**, and an account that progresses appears as a
  box in band 1, then a box in band 2, then a box in band 3 — you watch it fall down the page;
- the green vertical strip is **time**: the accounts taking a trade right now.

That is a different chart, not a restyle of the current one. §2 specifies it.

---

## 2. The Tier Grid

**Question the chart answers:** at any moment, who is in each tier, how long have they been
there, how are they doing, and who is trading *right now*?

```
        step →
        0        50       100      150      200      250      300
        ┃                        ┃ACTIVE┃
PHASE 1 ┃ [A0]  [A2]   [A5]      ┃ [A9] ┃   [A12]      [A16]
────────┃────────────────────────┃──────┃─────────────────────────
PHASE 2 ┃    [A0]    [A2]        ┃ [A5] ┃      [A9]
        ┃              [A3]      ┃      ┃ [A7]      [A11]
────────┃────────────────────────┃──────┃─────────────────────────
FUNDED  ┃        [A0 ▲▲ ]        ┃══════┃═══════════ ]
        ┃            [A2 ────✕]  ┃      ┃
        ┃                [A3 ▲]  ┃══════┃═════ ]
        ┃                        ┃ [A7 ]┃
                                 └ cursor
```

### 2.1 Geometry

- **x** — trade step, one continuous numeric axis shared by all three bands.
- **y** — three stacked bands in pipeline order: `Phase 1`, `Phase 2`, `Funded`.
- **Band height is proportional to its lane count**, not fixed. Phase 1 and Phase 2 are
  strictly sequential in the current engine (`_manage_pipeline` permits one active account
  each, [the guide's engine script:329-345](../the guide's engine script#L329-L345)), so they will pack into a single
  lane; Funded will need `max_concurrent_funded` lanes. The chart will therefore *show you
  the bottleneck* — see §8, decision 2.
- **A box** = one contiguous stint of active trading by one account within one tier. This is
  exactly what `get_activity_blocks()` already produces
  ([the guide's engine script:637](../the guide's engine script#L637)); it breaks on phase change and on any pause
  longer than `gap_threshold`, so buffer waits and rotation rests stay as real gaps.
- **No fourth band for blown/completed.** Failure is a *box terminator*, not a tier — a red
  border and a ✕ cap. Adding a "retired" band would double-draw accounts and break the
  read-down-the-page metaphor.

### 2.2 Lane packing — what makes the staircase

Inside each band, boxes are assigned sub-lanes by greedy first-fit on start time:

```python
def pack(blocks, pad):                 # blocks sorted by start step
    lane_last_end = []
    for b in blocks:
        lane = next((i for i, end in enumerate(lane_last_end)
                     if b.start > end + pad), None)
        if lane is None:
            lane = len(lane_last_end)
            lane_last_end.append(-1)
        lane_last_end[lane] = b.end
        b.lane = lane
```

First-fit-by-start is what turns the staggered deployment into the cascade in your sketch:
each new account starts later, finds every earlier lane still busy, and drops to a new one.
`pad` (default 2 steps) keeps neighbouring boxes from touching.

Lanes per band are capped (`max_lanes_per_band`, default 12) with an overflow strip reading
`+N more` rather than silently truncating — never hide accounts (existing principle 2).

### 2.3 The vertical highlight — the "active part"

A **step cursor** becomes a first-class control: a slider over `0 … current_step` plus
⏮ ◀ ▶ ⏭ buttons, defaulting to the end of the run. It works after a completed run too, so
you can scrub back through history rather than only watching the live edge.

Rendering:

| element | treatment |
|---|---|
| the column | `add_vrect` over `[cursor-0.5, cursor+0.5]`, full plot height, accent fill at 12 % opacity + 1 px bright edge |
| boxes crossing the cursor | full opacity, 2.5 px `#ffffff` outline |
| boxes not crossing it | opacity 0.55 |
| side rail | a table of exactly who is live at that step |

The side rail is fed by a new `get_step_slice(step)` returning one row per account that
existed at that step: `account_id · tier · action · pnl · balance · pct_of_target · regime`,
where `action ∈ {trade, rest, skip, waiting, idle}`. The engine already logs `rotation_rest`
and `skipped` rows, so `rest` and `skip` are recoverable exactly — no inference.

### 2.4 Inside a box

Each box carries three encodings beyond its position:

- **Fill** — tier, from the validated ordinal blue ramp (`STAGE` in [viz.py:28](../viz.py#L28)).
- **Border** — terminal event: `#d03b3b` blown, `#0ca30c` payout locked, none otherwise.
  Paired with a ✕ / ▲ glyph so hue never carries meaning alone.
- **Progress underline** — a thin inner bar showing fraction of that tier's target achieved
  (P1/P2: `(balance − start) / (start × target_pct)`; Funded: progress toward the next lock).
  This is what turns a box from a duration mark into a status widget you can read at a glance.

Individual trade ticks stay available (`show_trades`) but **degrade by density**: per-trade
marks under ~200 visible boxes, win-rate-shaded fill above that. Fixed-cost rendering matters
once runs get long.

### 2.5 Hover card

`hovertemplate` over `customdata`, one card per box:

```
A7 · Phase 2 · steps 118 → 164 (46 steps)
─────────────────────────────────────────
Trades      23   (14W / 9L, 61 %)
Realised    +0.42 R / trade
Balance     100,000 → 104,910   (+4.9 %)
Target      +5.0 %  →  98 % of the way there
Max DD      3.1 %   (fail line 10 %)
Payout      $0 locked in this stint
Window      stream offset 175, indices 293 → 339
Regime      chop 52 % · trend 31 % · volatile 17 %
Ended       passed to Funded
```

Every field already exists on `TradeEvent` or `AccountState`; this is aggregation, not new
simulation state.

### 2.6 Click-through

`st.plotly_chart(..., on_select="rerun")` is available on the pinned Streamlit 1.44.1.
Clicking a box sets the Account Inspector selection and switches tabs — closing the loop from
"see the whole machine" to "trace one account to the trade that killed it".

### 2.7 What replaces what

| now | after |
|---|---|
| `viz.fleet_flow` | `viz.tier_grid` (delete `fleet_flow`, do not leave dead code) |
| `band_size` slider | removed — bands are tiers now |
| `max_lanes` slider | `max_lanes_per_band` |
| `gap_threshold` slider | kept, it defines what a box is |
| — | step cursor + transport buttons |
| — | `max_boxes` density control |

---

## 3. Data plumbing

Per the existing rule — derivations live in the engine, the dashboard is a thin renderer —
two new methods on `Simulator`:

| method | returns | feeds |
|---|---|---|
| `get_tier_grid(gap_threshold, pad, max_lanes_per_band)` | one row per box: `account_id, tier, lane, start, end, trades, wins, losses, r_sum, balance_start, balance_end, pct_of_target, max_dd, payout, regime_mix, ended` + per-band lane counts | the grid |
| `get_step_slice(step)` | one row per account alive at `step`: `account_id, tier, action, pnl, balance, pct_of_target, regime` | highlight + side rail |

Both are pure functions of `trade_events`; `get_tier_grid` builds on `get_activity_blocks`.
Both get the same `len(trade_events)` cache guard `_trade_frame()` already uses.

---

## 4. Does this need SQLite?

**For the chart: no.** The engine holds ~10 k events per run in memory and pandas aggregates
them faster than a round trip through SQL would. Putting the working set behind a database
would add latency and a schema burden to buy nothing.

**For the system you actually described: yes** — as a *ledger at the boundary*, written once
per run (or incrementally in live mode), never in the hot loop.

What it buys, in order of value:

1. **One schema for simulated and live rows.** A `source` column of `'sim' | 'live'` and the
   same tables underneath means the same dashboard renders a backtest and a real fleet. This
   is the single highest-leverage structural decision in this document.
2. **Run history.** Today every Streamlit rerun destroys the previous run. Comparing two
   parameter sets means re-running both and eyeballing screenshots.
3. **Reproducibility artifacts.** Config + seed + every event in one portable file.
4. **Audit trail.** Non-negotiable once real money and a prop firm's rules are involved.

### 4.1 Schema

One file, `simulator.db`, `PRAGMA journal_mode=WAL`.

```sql
CREATE TABLE run (
  run_id      TEXT PRIMARY KEY,          -- uuid4
  created_at  TEXT NOT NULL,             -- ISO-8601 UTC
  source      TEXT NOT NULL CHECK (source IN ('sim','live')),
  label       TEXT,
  seed        INTEGER,
  config_json TEXT NOT NULL,             -- full SimulationConfig
  steps       INTEGER,
  status      TEXT NOT NULL CHECK (status IN ('running','complete','aborted'))
);

CREATE TABLE account (
  run_id        TEXT    NOT NULL REFERENCES run(run_id) ON DELETE CASCADE,
  account_id    INTEGER NOT NULL,
  external_ref  TEXT,                    -- prop-firm login; live only
  created_step  INTEGER NOT NULL,
  rotation_offset INTEGER NOT NULL,   -- schema v2; was stream_offset in v1
  final_phase   TEXT,
  final_status  TEXT,
  total_payout  REAL,
  max_drawdown_pct REAL,
  PRIMARY KEY (run_id, account_id)
);

CREATE TABLE trade_event (
  run_id     TEXT    NOT NULL,
  seq        INTEGER NOT NULL,           -- append order, the event-log identity
  step       INTEGER NOT NULL,
  day        INTEGER NOT NULL,
  account_id INTEGER NOT NULL,
  phase_at_trade TEXT NOT NULL,          -- the tier the trade was TAKEN in
  phase          TEXT NOT NULL,          -- post-transition tier
  status_before  TEXT,
  status_after   TEXT,
  was_trade_taken INTEGER NOT NULL,      -- 0 = skipped / rotation_rest
  reason     TEXT NOT NULL,
  win        INTEGER,
  risk_pct   REAL, risk_amount REAL, rr REAL, pnl REAL,
  balance_before REAL,
  raw_balance_after REAL,                -- pre-reset; the value charts must use
  balance_after     REAL,                -- post-reset
  locked_payout REAL,
  regime     TEXT,
  stream_index INTEGER,
  PRIMARY KEY (run_id, seq),
  FOREIGN KEY (run_id) REFERENCES run(run_id) ON DELETE CASCADE
);
CREATE INDEX ix_trade_run_step    ON trade_event(run_id, step);
CREATE INDEX ix_trade_run_account ON trade_event(run_id, account_id, step);

CREATE TABLE cash_event   (run_id TEXT, seq INTEGER, step INTEGER, day INTEGER,
                           event TEXT, amount REAL, bankroll REAL,
                           PRIMARY KEY (run_id, seq));
CREATE TABLE equity_event (run_id TEXT, step INTEGER, day INTEGER, bankroll REAL,
                           locked_payout_total REAL, active_balance_total REAL,
                           net_equity REAL, PRIMARY KEY (run_id, step));
CREATE TABLE run_metric   (run_id TEXT, name TEXT, value REAL,
                           PRIMARY KEY (run_id, name));
```

`schema_version` lives in `PRAGMA user_version`, with ordered migration scripts in
`store/migrations/`. Cheap to add now; expensive to retrofit once there is data worth keeping.

### 4.2 Access shape

```python
store.save_run(sim, label="stagger-25 baseline")   # one transaction, executemany
store.list_runs(source="sim", limit=50)            # -> DataFrame for a run picker
store.load_run(run_id)                             # -> RunView
```

`RunView` exposes **the same method names and DataFrame shapes** as `Simulator`
(`get_tier_grid`, `get_funnel`, `get_trades`, …). `viz` then cannot tell whether it is
drawing a live simulator, a saved run, or a real fleet — which is the whole point.

---

## 5. Architecture — what "not just a simulator" requires

The model is currently written **twice** ([the guide's strategy script](../the guide's strategy script)
and [the guide's engine script](../the guide's engine script)) with drifted rules. Adding a third consumer (live)
against that is not viable. Proposed layout:

```
tradesync/
  core/     rules.py     phase transitions, risk sizing, payout locking, fail thresholds
            model.py     Account, TradeEvent, CashEvent, EquityEvent
            config.py    one SimulationConfig + presets
  sim/      engine.py    generates events by applying core.rules to a market stream
            market.py    _build_market_stream, regimes, stagger/rotation
  live/     adapter.py   receives fills from the real world, applies the SAME core.rules
  store/    schema.sql   repository.py   migrations/
  views/    derivations.py   get_tier_grid, get_step_slice, get_funnel, ...
  ui/       dashboard.py  viz.py
  cli/      batch.py     sweep + Monte Carlo
```

The load-bearing idea: **`core/rules.py` is the only place a the reference architecture rule exists.** Simulation
and live trading differ only in where the fill comes from — a random draw or a broker. Every
rule CLAUDE.md currently warns you to edit in two files becomes a single function.

---

## 6. Live-readiness checklist (what changes when it is real money)

Not in scope now; recorded so the design does not preclude it.

- **Idempotent ingest.** A broker will resend fills. `(run_id, external_trade_id)` unique
  constraint, upsert semantics.
- **Reconciliation.** A daily job comparing engine-computed balances to broker-reported
  balances; any drift is an alert, not a silent overwrite.
- **Clock.** Sim steps are ordinal; live needs real timestamps. Add `ts` alongside `step`
  now (nullable in sim) rather than retrofitting.
- **Rule versioning.** Prop-firm rules change. `run.config_json` pins what was in force.
- **Read-only by default.** Nothing in this system should place orders without an explicit,
  separately-authorised execution path.

---

## 7. Implementation phases

| Phase | Scope | Value | Risk |
|---|---|---|---|
| ~~**1**~~ | ~~`get_tier_grid` + `get_step_slice` + `viz.tier_grid` + step cursor + hover card; retire `fleet_flow`~~ **DONE** | **Highest — this is the ask** | Low |
| ~~**2**~~ | ~~Click-to-inspect, side rail, density degradation, band-height sizing~~ **DONE** | High | Low |
| ~~**3**~~ | ~~SQLite ledger, save/load runs~~ **DONE** ([store.py](../store.py)) — run *comparison* UI still outstanding | High | Medium |
| **4** | `core/rules.py` extraction; repoint CLI + engine; delete the duplicate model | High — kills the #1 debt | Medium-High |
| **5** | Calibration: `rr_max`, a genuinely zero-EV profile, presets as data | Medium | Low |
| **6** | `live/` adapter skeleton + reconciliation | Future | — |

Phase 1 alone answers the screenshot. Phases 3–4 are what make it a system rather than a toy.

**Phase 4 is now the binding constraint.** With the ledger in place, `RunView` proved the
pattern works — it subclasses `Simulator`, so a stored run and a live one share one
implementation of every derivation. The model *rules* have no such single home:
[the guide's strategy script](../the guide's strategy script) still carries its own copy, and it did
not get `max_concurrent_p1/p2` or the `rr_max` change. Until `core/rules.py` exists, a live
adapter would be the third divergent copy rather than the second consumer.

---

## 8. Decisions — settled

1. **Three bands.** Failure is a box terminator (red border + ✕), not a fourth tier.
2. **Widen the pipeline. — DECIDED, and it is a model change.** See §8.1.
3. **Clamp `rr_max` to 5.0.** See §8.2.
4. **Persist on demand.** Explicit "Save run" in Phase 3; auto-save only on the Monte Carlo
   batch path.

### 8.1 Parallel evaluations (`max_concurrent_p1` / `max_concurrent_p2`)

`_manage_pipeline` currently gates on *"is any P1 active?"*
([the guide's engine script:339-345](../the guide's engine script#L339-L345)) and the same for P2
([329-336](../the guide's engine script#L329-L336)). The change is to gate on a count instead, and to
buy/promote up to the cap each step:

```python
# P1: fill to capacity rather than "one at a time"
active_p1 = [a for a in self.accounts if a.phase == "eval1" and a.status == "eval1"]
while (len(active_p1) < self.config.max_concurrent_p1
       and self.bankroll >= self.config.eval_fee
       and len(self.p2_waiting) < self.config.p2_buffer_cap):
    ...  # existing purchase body, appended to active_p1
```

Consequences that must be re-checked, not assumed:

- **Eval-fee burn rises with the cap.** N concurrent P1s spend N × `eval_fee` per rotation.
  With a starting bankroll of 2,500 and a 500 fee, the bankroll gates the cap harder than the
  cap does — the `self.bankroll >= eval_fee` guard becomes the real constraint. Expect the
  flywheel to look very different at low bankrolls.
- **Throughput rises, so does variance.** More accounts in flight means more simultaneous
  exposure to the same stretch of stream unless the stagger keeps up. **Re-run the correlation
  check** (`get_diagnostics()`): if `avg_pairwise_correlation` climbs toward 1.0, the widened
  pipeline has quietly re-created the copy-trading failure mode. The CLAUDE.md baselines
  (+0.007 staggered vs +0.964 unstaggered) are the reference.
- ~~**`stream_offset` assignment needs review.**~~ **Superseded — per-account stream offsets
  were removed entirely.** They let one trader win a trade on one account and lose it on
  another at the same instant. Every account live on a step now takes that step's trade, and
  `stagger_trades` spaces out *deployments* instead. This makes the concern below far more
  serious than originally written: accounts bought on the same step are exact clones, so a
  wide pipeline does not just risk correlation — it guarantees it.
- **Funnel conservation must be re-verified.** `get_funnel()`'s `conserved` flag is the check
  ([the guide's engine script](../the guide's engine script)); run it across ≥20 seeds after the change.
- **The hardcoded buffer depth of 5** (`len(self.p2_waiting) < 5`, `len(self.funded_waiting)
  < 5`) becomes config: `p2_buffer_cap`, `funded_buffer_cap`. Leaving it hardcoded while the
  pipeline widens turns it into a silent bottleneck.
- **Existing numbers stop being comparable.** Every figure in CLAUDE.md was measured on the
  sequential pipeline. Defaulting `max_concurrent_p1 = max_concurrent_p2 = 1` preserves
  today's behaviour exactly, so the change is opt-in and the old baselines stay reproducible.
  Recommended: ship with default 1, then re-measure at 3 and document both.
- **`the guide's strategy script` does not share this code.** Its `pipeline_depth` is a different
  mechanism. Either port the change or accept that the CLI and dashboard diverge further —
  which is the argument for doing Phase 4 (`core/rules.py`) before, not after, this.

### 8.2 `rr_max` 15.0 → 5.0

Set in [dashboard.py:96](../dashboard.py#L96); the CLI default is 2.0
([the guide's strategy script](../the guide's strategy script)) — a third divergence.

At 5.0 the best single trade at 2 % risk is +10 %, so it can still *just* clear a P1 target
but no longer overshoots it; P2 (+5 %) remains clearable in one trade at 2 % risk, which is
intrinsic to a 5 % target and not something `rr_max` can fix.

Re-check after changing it:

- **Realised R per trade falls** for every profile. CLAUDE.md's calibration table was measured
  with the CLI's `rr_max = 2.0`, so those numbers are not the right comparison — re-measure
  the dashboard path at 5.0 and record it.
- **`rocket`'s `rr_mean` is 2.60**, so a 5.0 ceiling no longer erases its identity the way 2.0
  did. This partly fixes the calibration complaint rather than deepening it.
- **Pass rates drop and time-in-evaluation rises**, which is exactly what makes the tier grid
  legible — boxes become sequences of trades instead of single ticks.
- Pick one ceiling and use it in **both** implementations, or the CLI/dashboard mismatch that
  CLAUDE.md warns about gets worse.
