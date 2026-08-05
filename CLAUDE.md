# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Monte Carlo simulator for the "WWA" prop-firm account architecture. It does **not** replay market data — trade outcomes are drawn from a regime-conditioned probability model. The research question is whether the *structure* (staged evaluations → funded fleet → profit locking → fee recycling) can extract payouts even from a trader with weak or negative personal expectancy.

**The specification is [docs/Revolving Door Strategy WWA Trading 2026.pdf](docs/) — the field guide.** Everything in `wwa/config/` traces to a page of it, and `checks/doctrine.py` measures the model against its published numbers. When the guide and this codebase disagree, the guide wins and the code is wrong. [docs/redesign_plan.md](docs/redesign_plan.md) records the audit that produced the current design; [docs/wwa_simulator_guide.md](docs/wwa_simulator_guide.md) has the model rationale (its §4/§5/§9 predate the buffered pipeline and are stale).

## Layout

```
wwa/
  models/     data only — no behaviour that simulates anything
    enums.py      Phase, Status, Reason, Action, Marker, CashFlow, Source
    config.py     SimulationConfig + from_preset() + WEEK_FIELDS
    account.py    AccountState
    slot.py       Slot / Occupancy — a seat in a tier and who has sat in it
    events.py     MarketTick, TradeEvent, CashEvent, EquityEvent
    presets.py    TraderProfile, FirmRules, RegimeTable + the YAML loaders
  engine/     the model — the ONLY implementation
    market.py     MarketModel: the trader's single trade stream
    seating.py    SeatingChart: who sits where, and therefore who rests when
    pipeline.py   Stage / Pipeline: buying, promoting, seating
    simulator.py  WWASimulator: state and the step loop
    views.py      DerivedViews: every get_* the charts read
  viz/        charts — Plotly (charts.py) + Vega-Lite (calendar.py), one palette
  store/      ledger.py — the SQLite run ledger
  app/        controls.py (sidebar → config) + dashboard.py (the page)
  cli/        main.py — argparse and batch orchestration
  config/     defaults.yaml, regimes.yaml, profiles/*.yaml, firms/*.yaml
checks/       parity, grid, doctrine, store, app + run_all
tools/        calibrate_profiles.py — solves the archetypes, rewrites their YAML
dashboard.py  streamlit entry point (3 lines)
simulate.py   CLI entry point (3 lines)
```

The dependency direction is one-way: `models` imports nothing of ours; `engine` imports `models`; `viz`, `store`, `app`, `cli` import `engine` and `models`; **nothing in `engine` may import `viz`**, so the model stays usable without Plotly, Altair or Streamlit.

## Running

There is no package manifest and no test runner. Dependencies come from whatever interpreter is on PATH.

**Interpreter caveat:** the sibling `../.venv` is missing `plotly` and `streamlit`. The system Python 3.12 (`C:\Users\yoonus\AppData\Local\Programs\Python\Python312\python.exe`) has all six deps (`numpy`, `pandas`, `matplotlib`, `plotly`, `streamlit`, `pyyaml`). Use plain `python`, not the venv.

```bash
streamlit run dashboard.py                          # from wwa_simulator/
cd .. && streamlit run wwa_simulator/dashboard.py   # from Trading/

python simulate.py --profile bleeder --cycles 12 --no-sweep --monte-carlo-runs 50

python checks/run_all.py     # all five suites (~50s)
python checks/parity.py      # CLI and dashboard must be one model, one set of defaults
python checks/grid.py        # the fleet revolves, one trader/one trade, the ladder, cells
python checks/doctrine.py    # the field guide's own numbers: thresholds, rotation, archetypes
python checks/store.py       # ledger round-trip, migrations, schema guards
python checks/app.py         # exception sweep over ~55 dashboard states

python tools/calibrate_profiles.py           # report the archetype solve
python tools/calibrate_profiles.py --write   # and rewrite wwa/config/profiles/*.yaml
```

Start small — the sweep is `sweep_win_steps × sweep_rr_steps` (default 100) *full simulations*, and Monte Carlo is another 100 on top.

## Parameters are data, not code

**Anything a person might want to change lives in [wwa/config/](wwa/config/), not in a Python literal.**

| file | owns |
|---|---|
| `defaults.yaml` | every field belonging to neither trader nor firm: horizon, capital, risk, seat counts, deployment, sweep/MC settings |
| `profiles/*.yaml` | the trader: `win_prob`, `rr_mean`, `rr_std`, `trade_acceptance` + the guide's calibration targets — one file per archetype |
| `firms/*.yaml` | the prop firm: fee, account sizes, targets, drawdown limits, lock threshold, profit split |
| `regimes.yaml` | the hidden market regime table and its draw order |

**Time is written in weeks, stored in steps.** The guide states rotation in weeks ("4 weeks ON, 1 week OFF, each offset by 1 week"), so the YAML does too — `rotation_on_weeks`, `rotation_off_weeks`, `stagger_weeks`. `SimulationConfig.from_preset` multiplies by `steps_per_week` on the way in; the engine only ever counts steps, and the ledger schema is untouched. `WEEK_FIELDS` is the mapping, and the CLI accepts both denominations (`--rotation-on-weeks` and `--rotation-on-trades`), with the step form winning as the more specific instruction. **One cycle is one trading week** at the shipped `trades_per_cycle: 25`, so `cycles` reads as weeks and the default horizon is the guide's own 10-week calendar.

`SimulationConfig.from_preset(profile=..., firm=..., **overrides)` composes them in that order and is **the only supported way to build a config**. Both drivers call it, which is why `checks/parity.py` can assert that a bare CLI invocation lands on byte-identical fields to a bare preset.

Three consequences worth knowing:

- **The CLI's argparse defaults are all `None`.** An unset flag falls through to the YAML; `--help` prints the YAML value. Adding a config field means one row in `FLAGS`, not a new literal.
- **The dashboard's profile selector now actually changes the trader.** It used to pass a label into `config.profile` while win rate and R:R came from sliders that ignored it. Those sliders now sit behind an explicit "Override the profile's trader parameters" checkbox.
- **`regimes.yaml: order` is load-bearing.** Regime selection is an RNG draw over that sequence; reordering it changes every seeded result. Append, never reorder.

`wwa/models/enums.py` holds the string vocabulary (`Phase.EVAL1`, `Status.FAILED`, `Reason.BLOWN`, `Action.PENDING`, …). They are plain constant classes rather than `enum.Enum` because the values travel through pandas frames, JSON blobs and SQLite columns, and a bare `str` is the one type all three handle without an adapter.

## The model: one trader, one trade

**Every account live on a step gets THAT step's tick — same win, same R, same skip decision.** `MarketModel.build()` generates one continuous `MarketTick` sequence up front and `stream_index()` returns `step % stream_length` for *every* account. The trader's decision to pass on a setup lives on the tick (`MarketTick.taken`), so a skipped setup is skipped everywhere.

> An earlier version gave each account its own offset into the stream, so accounts live at the same moment got *different* outcomes. That is physically incoherent — one trader placing one trade cannot win it on A0 and lose it on A1 — and it manufactured the diversification the simulator was built to test. Every correlation figure produced before that fix was an artefact. **`checks/grid.py` §2b asserts the invariant across 20 seeds**: no step may show two different `win` values, and on-duty accounts may not disagree about whether a setup was taken.

Diversification can therefore only come from accounts **not being alive together**:

- **The deployment ladder** — `AccountState.purchased_step` and `.start_step` are separate fields. The opening batch pays every fee at step 0 but starts one account every `stagger` steps (`first_step = step + deployed * stagger` in `Pipeline._purchase`). Owning several evaluations does not mean trading them all on day one.
- **The duty cycle** — 4 weeks ON / 1 week OFF, funded accounts only, and **its phase comes from the account's SEAT** (`engine/seating.py`), not from its id. Seats rest in turn: at the shipped 5 seats and a 5-week period the offsets are 0/25/50/75/100 steps, so exactly one seat rests each week and four trade. A replacement inherits its seat's rhythm rather than restarting the cycle.
- **`execution_noise_std`** — per-account fill slippage on a *shared* winner's R. It never changes win/loss.

> **The rotation used to be inverted, and no test caught it.** `rotation_offset` was `account_id % (on + off)`, which with 20/5 gave offsets 0,1,2,3,4 inside a **one-week** period. Measured: for 16 of every 25 steps all five accounts took the identical trade, and at step 20 the entire fleet was idle. The mechanism the strategy is named after was synchronising the fleet rather than interleaving it. `checks/grid.py` §1 now asserts the duty phase directly — the old "one trader, one trade" check passed this *better* the more synchronised the fleet was, which is why it survived so long.

**Deployment timing is the single highest-impact setting in the model.** The control arm is `checks/doctrine.py` §5: same seed, same trader, same trade stream, the only difference being whether the fleet is laddered and rotated. Over 25 seeds at the shipped defaults, 10 weeks:

| trader | copy-all median | copy-all $0 runs | overlap | **RD** median | **RD** $0 runs | overlap |
|---|---|---|---|---|---|---|
| bleeder (−12%) | $0 | 16 / 25 | 20% | **$3,499** | **12 / 25** | 16% |
| rocket (−5%) | $0 | 17 / 25 | 24% | $0 | **13 / 25** | 11% |
| flatline (0%) | $67,861 | 9 / 25 | 20% | **$68,839** | **4 / 25** | 11% |
| grinder (+2%) | $21,171 | 10 / 25 | 20% | **$75,764** | **1 / 25** | 13% |
| climber (+5%) | $136,708 | 9 / 25 | 21% | **$143,405** | **3 / 25** | 13% |

Every archetype improves on **both** the median and the frequency of paying nothing — which is the field guide's p2 claim, now reproducible against genuinely negative-expectancy traders. Mean lifetime overlap falls from 21% to 13%.

> **This table replaces an earlier one measured at the pre-doctrine defaults** (150 steps, a broken 4-day/1-day rotation, 2% eval risk, a −5% bin). That table showed the ladder *costing* median to buy the tail. It no longer does, and the reason is §1's bug: with the fleet resting in lockstep, "rotation on" was not buying decorrelation, only downtime. `checks/common.run_legacy()` still reproduces the old settings if you want to see the old numbers.

Two things to hold on to:

1. **Concurrency is the enemy, not the goal.** Widening `max_concurrent_p1/p2` raises the median while leaving the tail at zero, because the extra accounts are correlated. Any future work that "improves throughput" by adding parallelism is buying median with tail risk.
2. **`avg_lifetime_overlap` is what to watch.** If it climbs, the fleet is collapsing into one account regardless of how many are open.

`get_diagnostics()` returns two numbers doing two different jobs. `avg_pairwise_correlation` is now an *invariant check*, not a diversification measure — it is ~1.0 by construction and the dashboard raises an error below 0.8. The real measure is **`avg_lifetime_overlap`**: for each pair, the share of the shorter account's trading life spent live alongside the other. `effective_accounts` derives from it.

## The pipeline

`wwa/engine/pipeline.py` describes the three tiers as `Stage` objects rather than three near-identical `while` blocks. Order is fixed and load-bearing: **funded, then Phase 2, then Phase 1.** Draining downstream before filling upstream is what lets an account promoted this step free a seat for the account behind it in the same step.

**Capacity is seats, not a headcount.** `SeatingChart` owns `config.seats_for(tier)` rows per tier; the pipeline seats an incoming account or leaves it in its buffer. A `Stage` therefore no longer names a cap — there was one source of truth for "how many fit here" and it is the seating chart.

Three rules in `engine/seating.py`, each of which was a bug before it was a rule:

- **A seat is vacated only when the account actually leaves the tier**, not when it passes. An account that has cleared Phase 2 keeps its Tier 2 seat, showing as `READY`, until a funded seat frees — the guide's "Tier 2 backup ready, activate immediately, zero downtime".
- **`to_step` is the last step the account actually held the seat.** `manage()` runs at the end of `step - 1`, so a promotion vacates at `step - 1` while a blow-up vacates at `step`. Getting this wrong overlaps two tenancies on one seat and puts two accounts on one calendar row.
- **Least-recently-used seat wins, not lowest index.** Lowest-index put every replacement back in seat 0: one row became a conveyor belt of nine short tenancies while the rows beside it stayed empty, and every funded replacement inherited seat 0's duty phase.

`defaults.yaml` ships 3 / 5 / 5 seats — the guide's capital sizing (Tier 3 $200–300K, Tier 2 and Tier 1 $500K each). **Replacement purchases are not rate-limited**; they used to be throttled to one per `stagger` steps, which starved the tiers so badly the funded fleet never filled more than two of its five seats. That throttle existed because deployment timing was then the only decorrelator. It is not any more — the seat is — so `stagger_trades` now governs the opening ladder only.

## Visualization layer

`wwa/app/dashboard.py` is a thin renderer; charts live in `wwa/viz/` and all data comes from engine methods (`get_calendar`, `get_seating`, `get_duty`, `get_step_slice`, `get_funnel`, `get_lifecycle`, `get_activity_blocks`, `get_account_trace`, `get_correlation_matrix`, `get_equity_by_account`, `get_trades`). Put new derivations in `wwa/engine/views.py`, not the dashboard — that split is what keeps the two config paths from drifting.

**The lead chart is `wwa.viz.calendar.rotation_calendar`, and it is the one chart that is NOT Plotly.** It is Altair/Vega-Lite; everything else is Plotly in `wwa/viz/charts.py`, importing the same palette from `wwa/viz/palette.py` so the two stacks cannot drift. Bokeh is not an option — `st.bokeh_chart` on Streamlit 1.44 requires Bokeh 2.4 and the installed version is 3.7.

**It is the field guide's rotation calendar (p3), at trade grain instead of week grain.** Three things it is, each of which was wrong in the version before it:

- **A row is a SEAT, not an account and not a packed interval.** The previous grid assigned rows by greedy first-fit packing, so a row meant nothing, an account jumped rows between renders, and there was no way to express the distinction the guide's calendar makes on every line: the row is the seat, the account is whoever is sitting in it. A tier draws exactly `seats_for(tier)` rows whether or not they are occupied — an empty row is information.
- **The staircase IS the ladder.** Nothing is drawn before an account's first cell. The cascade at the top-left of each band is the one-week entry offset, and it is data. An earlier version drew the purchase-to-start wait as a long grey "rail" bar with a ▸ marker; that appears nowhere in the guide, dominated the canvas, and was really an apology for the ladder not being visible in the *model* at all.
- **A cell is one trade, always the same size.** Bars sized by duration fail at both ends: over 9 steps they stretch into slabs, over 900 they collapse into hairlines.

Consequences worth knowing:

- **A reserved seat is drawn to its scheduled start even past the current step.** That is a schedule, not a forecast — the fee is paid and the rung is fixed — and it is what makes the ladder a visible staircase at step 1 rather than something you notice after it has happened.
- **Because a cell is one trade, a long run scrolls rather than squashing.** `readable_window()` gives the widest range that still draws ≥ 4px cells (~275 steps at 1100px) and follows the cursor. The 10-week default fits whole, so the green cursor is a narrow band inside a full run.
- **Markers overlay a cell, they never replace it.** A lock lands on a winning trade and a bin on a losing one, so recolouring would destroy the win/loss reading. ◆ lock, ✕ bin, ▲ promotion.
- **`ACTION_EMPHASIS` decides what recedes.** Wins and losses are the data and stay at full strength; `READY` and `SKIP` are context and drop to 0.3–0.45. Without this a saturated pipeline drew as a wall of "backup ready" with the trades lost inside it — true, and useless. `PENDING` is the exception at 0.60: it is the ladder.
- **Band order is Tier 1 first**, matching the guide and putting the money where the eye lands. The "Pipeline at the top" toggle flips it for the "watch an account fall down the page" reading.

Four Vega-Lite / Streamlit specifics that will bite:

- **Layered axes resolve as "shared" and merge, so a later layer carrying `axis=None` wins and the axes vanish entirely.** Exactly one layer declares them. `checks/grid.py` asserts precisely one axis-bearing layer and at most one legend-bearing layer.
- **The left gutter runs the x domain into negative step numbers.** Those are a layout artefact and must never reach the axis, so ticks are placed explicitly at week boundaries via `_week_ticks()`.
- **Streamlit 1.44 rejects `on_select` on a layered ("multi-view") Altair chart**, and this calendar is necessarily layered — so the chart itself cannot be a click target. Drill-down runs off the step-slice table (`st.dataframe(on_select="rerun")`) and a selectbox, applied only on change via `grid_pick`.
- Any two `st.plotly_chart` calls rendering identical figures need distinct `key=` values or Streamlit raises on the duplicate auto-generated ID.

PNG export for Altair needs `vl-convert-python` (installed) — `checks/grid.py` writes `artifacts/rotation_calendar.png` and `artifacts/rotation_calendar_step1.png`. **Render and *look* before shipping a chart change**; every defect fixed in this rebuild was caught by looking, not by tests.

**The step cursor is a real control, not a live-edge marker.** `get_step_slice(step)` returns who was live at any step and what they did — `trade` / `rest` / `skip` read straight off the logged rows, `waiting` inferred from an account that traded both before and after the step, and `pending` read off the accounts themselves, since a bought-but-not-started account has no trade rows at all yet.

Invariants worth re-checking after any engine change (all verified over 20+ seeds): every taken trade is exactly one win/loss cell; no account-step has two cells; every cell sits inside a drawn tenancy on that tenancy's seat; no seat holds two accounts at once; no account goes backwards through the tiers or is seated after blowing out; every rest falls inside its seat's off phase and every trade inside its on phase.

**`get_funnel()` self-checks.** Every purchased account must land on exactly one path, so inflow equals outflow at every node. It returns `conserved`; the dashboard renders a red banner if that ever goes False.

**Two TradeEvent fields exist specifically for charting:**
- `raw_balance_after` — the balance actually reached, *before* any pass/payout-lock reset. `balance_after` on those rows holds the post-reset value, so a curve plotted from it appears to pass below its own target. Always plot `raw_balance_after`.
- `phase_at_trade` — the phase the trade was taken in. Plain `phase` has already been advanced on a passing trade.

**Colours are validated, not chosen.** `wwa/viz/palette.py` uses an ordinal blue ramp for pipeline stages (ordered progression → ramp, never a rainbow), the fixed status palette for outcomes, and categorical slots for identity. All three were run through the palette validator against the Streamlit dark surface `#0E1117`. Re-run it before changing any hex.

## The run ledger (`wwa/store/ledger.py`)

SQLite sits **at the boundary, not in the hot loop**. The engine computes in memory (pandas over ~10k events beats a round trip through SQL); a finished run is persisted in one transaction on demand via the sidebar's Run Library, or per iteration if "Save each run to the ledger" is ticked before a Multi-Sim.

**The reason it exists is `run.source` (`'sim' | 'live'`).** One schema for simulated and real rows means the same charts render either, so a live fleet can start writing here without changing anything downstream.

- **Column DDL is generated from the models' dataclasses** (`_columns()`), so the tables cannot drift from the model. `trade_event`, `cash_event`, `equity_event` and `account` all carry a nullable `ts` the simulator never fills; a live feed has real timestamps and adding it now avoids a migration later.
- **`PRAGMA user_version` holds the schema version; `RunStore.MIGRATIONS` upgrades in order** and an unbridgeable gap raises `SchemaVersionError` rather than writing mixed-shape rows. Currently **v4**: v1→v2 renamed `account.stream_offset` to `rotation_offset`; v2→v3 added `account.purchased_step`; v3→v4 adds `account.seat` and the `occupancy` table. Add a migration whenever the dataclasses change.
- **Occupancy is stored, not re-derived.** A seat's history across tiers cannot be recovered from the trade log, and the calendar draws one row per seat, so a run loaded from SQLite would otherwise render a different chart than the live one. `checks/store.py` asserts the calendar frames come back byte-identical. A run stored before v4 has no occupancy rows and degrades to an empty calendar — its trade log, funnel and equity views are unaffected.
- **`_config_from_json` fills fields the model has gained since the run was stored** rather than raising, and reports them as `<name> (defaulted)` in `meta["unknown_config_fields"]`. Refusing to open an older run teaches nobody anything; silently pretending it was run at today's defaults would be worse.
- **`RunView` subclasses `WWASimulator` deliberately.** Every `get_*` derivation then works on a stored run *exactly* as on a live one — verified byte-identical for the trade frame, tier grid (boxes, cells and rails), funnel, step slice, pending frame and diagnostics. It has no market stream and no pipeline, so `step()` / `run_all()` raise, and it carries `read_only = True`.
- **Guard on `getattr(sim, "read_only", False)`, never `isinstance`.** Under some entry points the engine module can load twice and an isinstance check silently returns False for a genuine `RunView`.
- The DB path is `wwa_simulator/wwa.db`, overridable with `WWA_DB` (which is how the check harness keeps it out of the repo). It is gitignored.

## The profiles are the field guide's five archetypes

`wwa/config/profiles/` holds the guide's p4 traders, **calibrated by search rather than by hand**. `checks/doctrine.py` §3 asserts the measurement on every run:

| profile | guide WR | measured WR | guide net | measured R/trade | nominal `win_prob` |
|---|---|---|---|---|---|
| rocket | 31% | 0.310 | −5% | **−0.049** | 0.2813 |
| grinder | 39% | 0.389 | +2% | +0.019 | 0.3661 |
| flatline | 37% | 0.369 | 0% | **−0.002** | 0.3453 |
| bleeder | 43% | 0.429 | −12% | **−0.123** | 0.4068 |
| climber | 38% | 0.380 | +5% | +0.049 | 0.3573 |

**Three of the five are genuinely negative-expectancy**, which is what makes the central claim testable at all. The default profile is `bleeder` — the guide's losing trader.

**Nominal is not realized, and that is the whole reason `tools/calibrate_profiles.py` exists.** `win_prob` passes through a regime shift, a shared shock and a sigmoid before it becomes an outcome (bleeder: nominal 0.407 → realized 0.430), and `rr_mean` is the centre of a clipped lognormal, not the mean of the winners it produces. Feeding the guide's numbers in *directly* gives something else entirely — which is exactly how the previous five profiles ended up positive-EV while calling themselves losers. Re-run the tool rather than editing the YAML by hand; `calibrated: true` is meant to mean a measurement.

The superseded profiles live in `wwa/config/profiles/legacy/` as `v1_*`. They still load — a stored run naming one must still open — but `presets.profile_names()` hides them unless asked. `checks/common.run_legacy()` reproduces the old settings wholesale.

**A note on which "realized R" you are reading.** Calibration measures the *trade stream*: one account, every trade, no rotation — the trader's own record, which is what the guide's "net return" describes. `get_diagnostics()["realized_r_per_trade"]` is *fleet-weighted* and will differ, because accounts are promoted out of winning streaks and blow out of losing ones. Neither is wrong; they answer different questions.

## Model mechanics that are easy to get wrong

- **Percent vs fraction.** Every `*_pct` config field is a whole-number percent (`2.0` = 2%) and is divided by 100 at the point of use. `AccountState.max_drawdown_pct` is the exception — it's a fraction, and the dashboard multiplies by 100 for display.
- **`loss_risk_multiplier` applies to eval phases only.** Funded accounts always use flat `funded_risk_pct`. Both are then clipped to `max_risk_pct`.
- **Balance resets on every phase transition.** Passing P1 resets balance to `starting_balance`; passing P2 resets `starting_balance` *and* balance to `funded_start_balance`. Peak/trough reset too, so drawdown is measured per-phase, not lifetime.
- **Payout locking is the compounding mechanic.** When a funded balance exceeds `starting_balance * (1 + funded_lock_pct/100)`, the excess — times `funded_profit_split_pct/100` — is added to `locked_payout_total` **and** to `bankroll` (which then funds more eval fees). Under `profit_reset_after_lock=True` (the default) the account resets and keeps trading; otherwise it moves to `completed`.
- **`funded_profit_split_pct` defaults to 100, which is not realistic and is deliberate.** Real firms pay 80–90%, but the guide's headline figures ($3,000 per 3% lock on $100K) are gross, so 100 is what reproduces them. Set it to 80–90 to see the architecture net of the split. This is the largest single unmodelled term in the guide's own arithmetic — its declining trader is quoted at 30 locks *and* +$14,760, which do not reconcile at $3,000 a lock under any split.
- **`net_equity = bankroll + locked_payout_total` double-counts each payout**, since the payout was already added to `bankroll`. Both drivers do this consistently so cross-run comparisons stay valid, but the headline number is not a real cash figure. Don't "fix" this without checking downstream metrics (`roi_pct`, the MC distributions, the equity plots).
- **Reproducibility.** The CLI seeds off `--seed`; Monte Carlo uses `seed_offset=10_000 + run_idx` and the sweep derives offsets from the grid point. The dashboard's reset deliberately uses `random.randint(1, 999999)`, so interactive runs are *not* reproducible — only its "Run Multi-Sim" path uses the deterministic `seed_base + i`.

## Known path debt

- **Streamlit version pin.** The installed Streamlit is 1.44.1, where `st.dataframe`/`st.plotly_chart` take `width` as an **integer pixel count**. Passing `width='stretch'` (1.49+ syntax) raises `TypeError: 'str' object cannot be interpreted as an integer`. Use `use_container_width=True` on this version.
- To smoke-test the dashboard without a browser, use `checks/app.py`, or Streamlit's harness directly — it executes the script and surfaces exceptions, which `curl`ing the port does not:
  ```python
  from streamlit.testing.v1 import AppTest
  at = AppTest.from_file('dashboard.py', default_timeout=300); at.run()
  [b for b in at.button if 'Run Complete' in b.label][0].click().run()
  print(at.exception)
  ```
  Note `st.caption` output lands in `at.caption`, not `at.markdown`, and `at.selectbox` is ordered main-area-first — look widgets up by `label`, never by index.
- The guide's code links (`scripts/simulate_wwa_strategy.py`) and CLI examples point at a location that has now moved twice. Its parameter reference predates the engine, so sections 4, 5 and 9 do not describe the buffered pipeline.
