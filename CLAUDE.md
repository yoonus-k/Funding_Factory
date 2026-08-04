# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Monte Carlo simulator for the "WWA" prop-firm account architecture. It does **not** replay market data — trade outcomes are drawn from a regime-conditioned probability model. The research question is whether the *structure* (staged evaluations → funded fleet → profit locking → fee recycling) can extract payouts even from a trader with weak or negative personal expectancy. See [docs/wwa_simulator_guide.md](docs/wwa_simulator_guide.md) for the model rationale and [docs/platform_plan.md](docs/platform_plan.md) for the tier-grid spec and the road to a live system.

## Layout

```
wwa/
  models/     data only — no behaviour that simulates anything
    enums.py      Phase, Status, Reason, Action, CashFlow, Source
    config.py     SimulationConfig + from_preset()
    account.py    AccountState
    events.py     MarketTick, TradeEvent, CashEvent, EquityEvent
    presets.py    TraderProfile, FirmRules, RegimeTable + the YAML loaders
  engine/     the model — the ONLY implementation
    market.py     MarketModel: the trader's single trade stream
    pipeline.py   Stage / Pipeline: buying, promoting, capping
    simulator.py  WWASimulator: state and the step loop
    views.py      DerivedViews: every get_* the charts read
  viz/        charts — Plotly (charts.py) + Vega-Lite (tier_grid.py), one palette
  store/      ledger.py — the SQLite run ledger
  app/        controls.py (sidebar → config) + dashboard.py (the page)
  cli/        main.py — argparse and batch orchestration
  config/     defaults.yaml, regimes.yaml, profiles/*.yaml, firms/*.yaml
checks/       parity, grid, store, app + run_all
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

python simulate.py --profile declining --cycles 12 --no-sweep --monte-carlo-runs 50

python checks/run_all.py     # all four suites
python checks/parity.py      # CLI and dashboard must be one model, one set of defaults
python checks/grid.py        # one trader/one trade, the ladder, cells, lanes, funnel
python checks/store.py       # ledger round-trip, migrations, schema guards
python checks/app.py         # exception sweep over ~45 dashboard states
```

Start small — the sweep is `sweep_win_steps × sweep_rr_steps` (default 100) *full simulations*, and Monte Carlo is another 100 on top.

## Parameters are data, not code

**Anything a person might want to change lives in [wwa/config/](wwa/config/), not in a Python literal.**

| file | owns |
|---|---|
| `defaults.yaml` | every field belonging to neither trader nor firm: horizon, capital, risk, pipeline width, deployment, sweep/MC settings |
| `profiles/*.yaml` | the trader: `win_prob`, `rr_mean`, `rr_std`, `trade_acceptance` — one file per profile |
| `firms/*.yaml` | the prop firm: fee, account sizes, targets, drawdown limits, lock threshold |
| `regimes.yaml` | the hidden market regime table and its draw order |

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

- **The deployment ladder** — `AccountState.purchased_step` and `.start_step` are separate fields. The opening batch pays every fee at step 0 but starts one account every `stagger` steps (`first_step = step + deployed * stagger` in `Pipeline._purchase`). Owning five evaluations does not mean trading all five on day one.
- **`stagger_trades`** — also the minimum gap before a replacement evaluation is bought. `0` means auto: one trading week.
- **`rotation_on_trades` / `rotation_off_trades`** — the "4 ON / 1 OFF" duty cycle, funded accounts only. `rotation_offset = account_id % (on + off)` **interleaves** the cycles; without it, accounts deployed together also rest together and stay perfect clones.
- **`execution_noise_std`** — per-account fill slippage on a *shared* winner's R. It never changes win/loss.

**The ladder is the single highest-impact setting in the model.** Measured over 20 seeds at dashboard defaults (5 × $100k upfront, caps 5/3, rr_max 5.0, noise 0.05):

| deployment | accounts | per trade | lifetime overlap | effective N | median payout | 5th pct | runs paying $0 |
|---|---|---|---|---|---|---|---|
| 5 bought, **laddered** 25 + rotation | 7 | 1.9 | 40% | 2.2 | $41,488 | $6,477 | **0 / 20** |
| 5 bought, laddered 25, no rotation | 7 | 1.9 | 36% | 2.4 | $42,783 | $5,249 | **0 / 20** |
| 5 bought, **all started at step 0** | 24 | 5.8 | 61% | 2.2 | $94,482 | $0 | **8 / 20** |
| 5 bought, laddered 50 | 5 | 1.2 | 29% | 2.1 | $19,990 | $0 | 4 / 20 |
| 1 bought, caps 1/1, stagger 25 | 7 | 1.9 | 39% | 2.3 | $40,042 | $6,477 | **0 / 20** |

Rows 1 and 3 differ *only* in whether the same five accounts start together or on a ladder, and that alone decides whether the strategy ever fails completely. Started together they share every trade, overlap 61% of their lives, and **8 of 20 runs pay nothing**. Laddered, the same five pay out in 20 of 20.

Note what it costs: the simultaneous start has more than **twice the median** ($94k vs $41k), because five accounts trading at once compound faster when they survive. The ladder trades median for a tail that is not zero. That is the entire thesis in one table, and it is a real trade-off, not a free lunch.

More stagger is not monotonically better — row 4 over-thins the fleet (only 5 accounts deploy in 150 steps and 4 of 20 runs still pay nothing). There is an optimum near one trading week. Row 5's effective N (2.3) is among the highest while opening the fewest accounts: **effective N is not account count**.

Two things to hold on to:

1. **Concurrency is the enemy, not the goal.** Widening `max_concurrent_p1/p2` raises the median while leaving the tail at zero, because the extra accounts are correlated. Any future work that "improves throughput" by adding parallelism is buying median with tail risk.
2. **`avg_lifetime_overlap` is what to watch.** If it climbs, the fleet is collapsing into one account regardless of how many are open.

`get_diagnostics()` returns two numbers doing two different jobs. `avg_pairwise_correlation` is now an *invariant check*, not a diversification measure — it is ~1.0 by construction and the dashboard raises an error below 0.8. The real measure is **`avg_lifetime_overlap`**: for each pair, the share of the shorter account's trading life spent live alongside the other. `effective_accounts` derives from it.

## The pipeline

`wwa/engine/pipeline.py` describes the three tiers as `Stage` objects rather than three near-identical `while` blocks — which is why the buffer caps stayed hardcoded to 5 for so long; there was no object to hang them on. A `Stage` names its own concurrency cap, its inbox queue, and the downstream queue it must not overfill.

Order is fixed and load-bearing: **funded, then Phase 2, then Phase 1.** Draining downstream before filling upstream is what lets an account promoted this step free a buffer slot for the account behind it in the same step.

`max_concurrent_p1` / `max_concurrent_p2` / `initial_accounts` default to **1** in the dataclass (reproducing the original sequential factory), but `defaults.yaml` ships 5 / 3 / 5, so that is what both drivers actually run. Raising them multiplies eval-fee burn, so at a low `initial_fee_bankroll` the `bankroll >= eval_fee` guard in `_purchase`, not the cap, is the binding constraint (2,500 ÷ 500 = exactly the 5 initial accounts).

## Visualization layer

`wwa/app/dashboard.py` is a thin renderer; charts live in `wwa/viz/` and all data comes from engine methods (`get_tier_grid`, `get_pending`, `get_step_slice`, `get_funnel`, `get_lifecycle`, `get_activity_blocks`, `get_account_trace`, `get_correlation_matrix`, `get_equity_by_account`, `get_trades`). Put new derivations in `wwa/engine/views.py`, not the dashboard — that split is what keeps the two config paths from drifting.

**The lead chart is `wwa.viz.tier_grid`, and it is the one chart that is NOT Plotly.** It is Altair/Vega-Lite; everything else is Plotly in `wwa/viz/charts.py`, importing the same palette from `wwa/viz/palette.py` so the two stacks cannot drift. Bokeh is not an option — `st.bokeh_chart` on Streamlit 1.44 requires Bokeh 2.4 and the installed version is 3.7.

**It is a cell grid, not a Gantt chart.** This matters more than the library:

- **The atom is one account at one step, always the same size.** A stint is a solid run of cells. Bars sized by duration fail at both ends of the range — over 9 steps they stretch into slabs with a few dots floating in them, over 900 they collapse into hairlines.
- **The x-axis spans the whole configured run (`total_steps`), not the steps taken so far.** A two-step run drawn over a two-step domain turns two cells into two slabs; anchoring to the horizon keeps a cell a cell and lets the run fill a fixed canvas left to right as it goes.
- **`get_tier_grid()` returns `boxes`, `cells` *and* `rails`.** Cells include the rests and skips *between* an account's trades, so a box is solid rather than a bar with dots in it; `box_id` ties each cell to its box. Rails are the deployment ladder — bought, paid for, waiting for a scheduled start (▸ marks the moment it goes live).
- **Rails share a lane with their account's first box.** `DerivedViews._pack_band` merges a rail into that box's packing span, so the eye follows one horizontal line from purchase through to trading, and the opening batch occupies five lanes **from step 0** instead of appearing one at a time over the first 125 steps. Before this, a freshly started run showed a single row and the ladder was invisible until it had already happened.
- **The three bands are the pipeline tiers**, not row groups. An account that progresses appears as a *new box in the band below*, so you watch it fall down the page.
- **Lanes come from greedy first-fit interval packing** (`_pack_lanes`, `start > last_end + pad`). **A band's height is therefore how parallel that stage actually is.**
- **Runs over the lane cap are counted in `overflow`, never silently dropped** — the dashboard warns instead.
- **The stint backing dims at `DIM`; cells only dim to `CELL_DIM`.** Cells are the data — dimming them to match would cost the win/loss reading over most of the chart.

Four Vega-Lite / Streamlit specifics that will bite:

- **Layered axes resolve as "shared" and merge, so a later layer carrying `axis=None` wins and the axes vanish entirely.** Exactly one layer declares them. `checks/grid.py` asserts precisely one axis-bearing layer and at most one legend-bearing layer (the cells layer owns the legend when it exists; the rails layer takes it over when there are no cells yet).
- **The left gutter runs the x domain into negative step numbers.** Those are a layout artefact and must never reach the axis, so ticks are placed explicitly via `_step_ticks()`.
- **Streamlit 1.44 rejects `on_select` on a layered ("multi-view") Altair chart**, and this grid is necessarily layered — so the grid itself cannot be a click target. Drill-down runs off the step-slice table (`st.dataframe(on_select="rerun")`) and a selectbox, applied only on change via `grid_pick`.
- Any two `st.plotly_chart` calls rendering identical figures need distinct `key=` values or Streamlit raises on the duplicate auto-generated ID.

PNG export for Altair needs `vl-convert-python` (installed) — `checks/grid.py` writes `artifacts/tier_grid.png` and `artifacts/tier_grid_step1.png`. **Render and *look* before shipping a chart change**; every defect fixed in this rebuild was caught by looking, not by tests.

**The step cursor is a real control, not a live-edge marker.** `get_step_slice(step)` returns who was live at any step and what they did — `trade` / `rest` / `skip` read straight off the logged rows, `waiting` inferred from an account that traded both before and after the step, and `pending` read off the accounts themselves, since a bought-but-not-started account has no trade rows at all yet.

Invariants worth re-checking after any engine change (all verified over 20 seeds): every taken trade lands in exactly one box **and exactly one win/loss cell**; no account-step has two cells; no cell points at a box that was not drawn; no account's boxes go backwards through the tiers; no box starts after that account's blowout; every rail ends exactly where its account starts trading, on the same lane as its first box.

**`get_funnel()` self-checks.** Every purchased account must land on exactly one path, so inflow equals outflow at every node. It returns `conserved`; the dashboard renders a red banner if that ever goes False.

**Two TradeEvent fields exist specifically for charting:**
- `raw_balance_after` — the balance actually reached, *before* any pass/payout-lock reset. `balance_after` on those rows holds the post-reset value, so a curve plotted from it appears to pass below its own target. Always plot `raw_balance_after`.
- `phase_at_trade` — the phase the trade was taken in. Plain `phase` has already been advanced on a passing trade.

**Colours are validated, not chosen.** `wwa/viz/palette.py` uses an ordinal blue ramp for pipeline stages (ordered progression → ramp, never a rainbow), the fixed status palette for outcomes, and categorical slots for identity. All three were run through the palette validator against the Streamlit dark surface `#0E1117`. Re-run it before changing any hex.

## The run ledger (`wwa/store/ledger.py`)

SQLite sits **at the boundary, not in the hot loop**. The engine computes in memory (pandas over ~10k events beats a round trip through SQL); a finished run is persisted in one transaction on demand via the sidebar's Run Library, or per iteration if "Save each run to the ledger" is ticked before a Multi-Sim.

**The reason it exists is `run.source` (`'sim' | 'live'`).** One schema for simulated and real rows means the same charts render either, so a live fleet can start writing here without changing anything downstream.

- **Column DDL is generated from the models' dataclasses** (`_columns()`), so the tables cannot drift from the model. `trade_event`, `cash_event`, `equity_event` and `account` all carry a nullable `ts` the simulator never fills; a live feed has real timestamps and adding it now avoids a migration later.
- **`PRAGMA user_version` holds the schema version; `RunStore.MIGRATIONS` upgrades in order** and an unbridgeable gap raises `SchemaVersionError` rather than writing mixed-shape rows. Currently **v3**: v1→v2 renamed `account.stream_offset` to `rotation_offset`; v2→v3 adds `account.purchased_step`. Add a migration whenever the dataclasses change.
- **`RunView` subclasses `WWASimulator` deliberately.** Every `get_*` derivation then works on a stored run *exactly* as on a live one — verified byte-identical for the trade frame, tier grid (boxes, cells and rails), funnel, step slice, pending frame and diagnostics. It has no market stream and no pipeline, so `step()` / `run_all()` raise, and it carries `read_only = True`.
- **Guard on `getattr(sim, "read_only", False)`, never `isinstance`.** Under some entry points the engine module can load twice and an isinstance check silently returns False for a genuine `RunView`.
- The DB path is `wwa_simulator/wwa.db`, overridable with `WWA_DB` (which is how the check harness keeps it out of the repo). It is gitignored.

## The profiles are not calibrated to their names

**Every profile in `wwa/config/profiles/` is positive-EV.** Each YAML records its own measured `realized_r_per_trade` alongside a `calibrated` flag, and `checks/parity.py` §6 prints the table on every run:

| profile | nominal EV | realized EV | gap |
|---|---|---|---|
| breakeven | +0.326 R | **+0.477 R** | +0.151 |
| profitable | +0.740 R | +0.747 R | +0.007 |
| declining | +0.032 R | **+0.304 R** | +0.272 |
| rocket | +0.116 R | **+0.413 R** | +0.297 |
| flatline | +0.147 R | **+0.479 R** | +0.332 |

"declining," which [the guide](docs/wwa_simulator_guide.md) §14 calls the losing profile, realizes **+0.30 R per trade** — nearly ten times its nominal edge. There is still **no zero-EV or negative-EV profile**, so no run of this simulator can support the "zero EV is sufficient" claim: a profitable trader making money proves nothing about structure.

Two mechanical causes:

1. The sigmoid in `MarketModel.build` pulls realized win rates above nominal (declining 0.43 → 0.466).
2. **Raising `rr_max` from 2.0 to 5.0 removed a clip that was accidentally suppressing the presets.** The old CLI default of 2.0 truncated the right tail of every R:R draw; at 5.0 the full lognormal comes through and realized EV roughly triples for the weak profiles.

Fix by **adding** a calibrated profile YAML rather than editing these — the existing numbers are the baseline everything else was measured against, and `checks/common.py` pins them explicitly as `BASELINE` for exactly that reason. Both drivers surface `realized_r_per_trade` and warn when it is meaningfully positive.

## Model mechanics that are easy to get wrong

- **Percent vs fraction.** Every `*_pct` config field is a whole-number percent (`2.0` = 2%) and is divided by 100 at the point of use. `AccountState.max_drawdown_pct` is the exception — it's a fraction, and the dashboard multiplies by 100 for display.
- **`loss_risk_multiplier` applies to eval phases only.** Funded accounts always use flat `funded_risk_pct`. Both are then clipped to `max_risk_pct`.
- **Balance resets on every phase transition.** Passing P1 resets balance to `starting_balance`; passing P2 resets `starting_balance` *and* balance to `funded_start_balance`. Peak/trough reset too, so drawdown is measured per-phase, not lifetime.
- **Payout locking is the compounding mechanic.** When a funded balance exceeds `starting_balance * (1 + funded_lock_pct/100)`, the excess is added to `locked_payout_total` **and** to `bankroll` (which then funds more eval fees). Under `profit_reset_after_lock=True` (the default) the account resets and keeps trading; otherwise it moves to `completed`.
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
