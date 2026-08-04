# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Monte Carlo simulator for the "WWA" prop-firm account architecture. It does **not** replay market data — trade outcomes are drawn from a regime-conditioned probability model. The research question is whether the *structure* (staged evaluations → funded fleet → profit locking → fee recycling) can extract payouts even from a trader with weak or negative personal expectancy. See [docs/wwa_simulator_guide.md](docs/wwa_simulator_guide.md) for the full model rationale, parameter reference, and interpretation guidance.

## Running

There is no package manifest, no test suite, and no lint config. Dependencies are resolved from whatever interpreter is on PATH.

**Interpreter caveat:** the sibling `../.venv` is missing `plotly` and `streamlit`. The system Python 3.12 (`C:\Users\yoonus\AppData\Local\Programs\Python\Python312\python.exe`) has all five deps (`numpy`, `pandas`, `matplotlib`, `plotly`, `streamlit`). Use plain `python`, not the venv, unless you install the missing packages there.

Batch CLI (writes CSV/JSON/PNG artifacts to `--output-dir`):

```bash
python simulate_wwa_strategy.py --profile declining --cycles 12 --no-sweep --monte-carlo-runs 50
```

Start small — the sweep is `sweep_win_steps × sweep_rr_steps` (default 100) *full simulations*, and Monte Carlo defaults to 100 more. `--no-sweep` and a low `--monte-carlo-runs` make iteration tolerable.

Streamlit dashboard — runs from either directory; both `dashboard.py` and `simulate_wwa_strategy.py` put their own folder on `sys.path`, so the flat `from wwa_engine import ...` resolves regardless of cwd:

```bash
streamlit run dashboard.py                      # from wwa_simulator/
cd .. && streamlit run wwa_simulator/dashboard.py   # from Trading/
```

Verification scripts (no test runner; run them directly):

```bash
python check_parity.py   # CLI and dashboard must be the same model
python check_grid.py     # invariants: one trader one trade, cells, lanes, funnel
python check_store.py    # ledger round-trip and schema guards
python check_app.py      # exception sweep over dashboard states
```

## Architecture: one model, three drivers

**[wwa_engine.py](wwa_engine.py) is the only implementation of the model.** Everything else is a driver over it:

| | role |
|---|---|
| [wwa_engine.py](wwa_engine.py) | `SimulationConfig`, `AccountState`, `TradeEvent`, the regime table, the trade loop, and every `get_*` derivation |
| [dashboard.py](dashboard.py) | Streamlit widgets → `SimulationConfig` → `WWASimulator.step()` / `.run_all()` |
| [simulate_wwa_strategy.py](simulate_wwa_strategy.py) | argparse + `PROFILE_PRESETS` → the same config → `simulate_run()`, which is a thin adapter that shapes engine output into `RunResult` for the CSV/JSON/PNG artifacts, Monte Carlo and sweep |
| [store.py](store.py) | `RunView` subclasses `WWASimulator`, so a stored run answers the same `get_*` calls |

This was not always true. The model used to exist **twice**, and the copies drifted badly — the CLI's copy still drew an *independent outcome per account*, which manufactured the diversification the simulator exists to measure. `simulate_wwa_strategy.py` no longer defines `SimulationConfig`, `AccountState`, `TradeEvent`, `REGIME_PARAMS`, `_trade_outcome`, `_risk_for_account`, `_clip` or `_sigmoid`; it imports the engine.

**`check_parity.py` is what keeps it that way.** It asserts those names are gone, that `cli.SimulationConfig is engine.SimulationConfig`, and that for one config and seed the CLI and the dashboard produce byte-identical trade frames and identical metrics. Run it after any change that touches either file.

CLI flags now mirror the engine: `--initial-accounts`, `--max-concurrent-p1/-p2/-funded`, `--p2-buffer-cap`, `--funded-buffer-cap`, `--stagger-trades` / `--no-stagger`, `--rotation-on-trades` / `--rotation-off-trades` / `--no-rotation`, `--execution-noise-std`, and `--eval-p1-risk-pct` / `--eval-p2-risk-pct` (both falling back to the old `--base-risk-pct`). `--pipeline-depth` is gone; it had no engine equivalent. Defaults match the dashboard, `--rr-max` included.

## How the Revolving Door is modeled (engine only)

The engine implements the WWA time-diversification thesis directly, and this is the part to understand before changing anything in it.

**One trader, one trade. Every account live on a step gets THAT step's tick — same win, same R.** `_build_market_stream()` generates one continuous sequence of `MarketTick`s up front, and `_stream_index()` returns `step % stream_length` for *every* account. The trader's decision to skip a setup lives on the tick too (`MarketTick.taken`), so a skipped setup is skipped on every account.

> An earlier version gave each account its own `stream_offset` into the stream, so accounts live at the same moment got *different* outcomes. That is physically incoherent — one trader placing one trade cannot win it on A0 and lose it on A1 simultaneously — and it manufactured the diversification the simulator was built to test. Every correlation figure produced before that fix was an artefact. **`check_grid.py` §2b now asserts the invariant across 20 seeds**: no step may show two different `win` values, and on-duty accounts may not disagree about whether a setup was taken.

**Diversification can therefore only come from accounts NOT being alive together:**

- **Staggered deployment** — `stagger_trades` is the minimum gap before the next replacement evaluation is bought (`last_purchase_step` in `_manage_pipeline`), so new accounts start on a different stretch of the run. `0` means auto: one trading week.
- **`rotation_on_trades` / `rotation_off_trades`** — the "4 ON / 1 OFF" duty cycle, funded accounts only. `rotation_offset = account_id % (on + off)` **interleaves** the cycles; without that, accounts deployed together also rest together and stay perfect clones. This is the only thing separating co-live accounts, and it is visible in the grid as staggered orange cells.
- **`execution_noise_std`** — per-account fill slippage on a *shared* winner's R. It never changes win/loss.
- **`initial_accounts`** — evaluations **bought** together at step 0 but **started on a ladder**, one every `stagger` steps (`first_step = deployed * stagger` in `_manage_pipeline`). Owning five evaluations does not mean trading all five on day one, and starting them together would make them one account wearing five hats. **This ladder is the single highest-impact setting in the model** — see the table below. The dashboard ships 5 × $100k.

**`get_diagnostics()` returns two numbers doing two different jobs.** `avg_pairwise_correlation` is now an *invariant check*, not a diversification measure — it is ~1.0 by construction and the dashboard raises an error if it drops below 0.8. The real measure is **`avg_lifetime_overlap`**: for each pair, the share of the shorter account's trading life spent live alongside the other. `effective_accounts` is derived from it, not from correlation.

Measured over 20 seeds at dashboard defaults (5 × $100k upfront, caps 5/3, rr_max 5.0, noise 0.05):

| deployment | accounts | per trade | lifetime overlap | effective N | median payout | 5th pct | runs paying $0 |
|---|---|---|---|---|---|---|---|
| 5 bought, **laddered** 25 + rotation | 7 | 1.9 | 40% | 2.2 | $41,488 | $6,477 | **0 / 20** |
| 5 bought, laddered 25, no rotation | 7 | 1.9 | 36% | 2.4 | $42,783 | $5,249 | **0 / 20** |
| 5 bought, **all started at step 0** | 24 | 5.8 | 61% | 2.2 | $94,482 | $0 | **8 / 20** |
| 5 bought, laddered 50 | 5 | 1.2 | 29% | 2.1 | $19,990 | $0 | 4 / 20 |
| 1 bought, caps 1/1, stagger 25 | 7 | 1.9 | 39% | 2.3 | $40,042 | $6,477 | **0 / 20** |

**Rows 1 and 3 differ only in whether the five opening accounts start together or on a ladder, and that alone decides whether the strategy ever fails completely.** Started together they share every trade, overlap 61% of their lives, and **8 of 20 runs pay nothing at all** — the fleet blows as one. Laddered, the same five accounts pay out in 20 of 20.

Note what it costs: the simultaneous start has more than **twice the median** ($94k vs $41k), because five accounts trading at once compound faster when they survive. The ladder trades that median for a tail that is not zero. That is the entire thesis in one table, and it is a real trade-off, not a free lunch.

More stagger is not monotonically better — row 4 (ladder 50) over-thins the fleet: only 5 accounts ever deploy in 150 steps, and 4 of 20 runs still pay nothing. There is an optimum near one trading week.

Also note row 5's effective N (2.3) is among the highest while opening the fewest accounts. **Effective N is not account count.**

Two consequences to hold on to:

1. **Concurrency is the enemy, not the goal.** Widening `max_concurrent_p1/p2` raises the median (more accounts bought → more shots) while leaving the tail at zero, because the extra accounts are correlated. Any future work that "improves throughput" by adding parallelism is buying median with tail risk.
2. **`avg_lifetime_overlap` is what to watch.** If it climbs, the fleet is collapsing into one account regardless of how many are open.

`max_concurrent_p1` / `max_concurrent_p2` and `initial_accounts` default to **1** in the engine, reproducing the original sequential factory so old measurements stay reproducible; the dashboard ships 5 / 3 / 5. Raising them multiplies eval-fee burn, so at a low `initial_fee_bankroll` the `bankroll >= eval_fee` guard in `_manage_pipeline`, not the cap, is the binding constraint (2,500 bankroll ÷ 500 fee = exactly the 5 initial accounts).

`get_diagnostics()` also reports `realized_r_per_trade`, measured from executed trades — see the profile-calibration warning below.

## Visualization layer

[dashboard.py](dashboard.py) is a thin renderer; charts live in [viz.py](viz.py) and all data comes from engine methods (`get_tier_grid`, `get_step_slice`, `get_funnel`, `get_lifecycle`, `get_activity_blocks`, `get_account_trace`, `get_correlation_matrix`, `get_equity_by_account`, `get_trades`). Put new derivations in the engine, not the dashboard — that split is what keeps the two config paths from drifting. See [docs/visualization_plan.md](docs/visualization_plan.md) for the original design rationale and [docs/platform_plan.md](docs/platform_plan.md) for the tier-grid spec and the road to a live system.

**The lead chart is `grid.tier_grid`, and it is the one chart that is NOT Plotly.** It is built on Altair/Vega-Lite ([grid.py](grid.py)); everything else stays in [viz.py](viz.py) on Plotly, importing the same palette so the two stacks cannot drift. Bokeh is not an option — `st.bokeh_chart` on Streamlit 1.44 requires Bokeh 2.4 and the installed version is 3.7.

**It is a cell grid, not a Gantt chart.** This matters more than the library:

- **The atom is one account at one step, always the same size.** A stint is a solid run of cells. Bars sized by duration fail at both ends of the range — over 9 steps they stretch into slabs with a few dots floating in them, over 900 they collapse into hairlines. Uniform cells read the same at any run length, and the width already means duration because the x-axis says so.
- **`get_tier_grid()` returns `boxes` *and* `cells`.** Cells include the rests and skips *between* an account's trades, so a box is solid rather than a bar with dots in it. Events outside any box are the gaps and are deliberately excluded. `box_id` ties each cell to its box; join on it rather than re-deriving from overlapping step ranges.
- **The three bands are the pipeline tiers** (Phase 1 / Phase 2 / Funded), not row groups. An account that progresses appears as a *new box in the band below*, so you watch it fall down the page.
- **Lanes come from greedy first-fit interval packing** (`_pack_lanes`, `start > last_end + pad`). Fed spans sorted by start, first-fit is what turns the staggered deployment into the cascade. **A band's height is therefore how parallel that stage actually is** — with `max_concurrent_p1 = 1` the Phase 1 band collapses to one lane and the chart shows you the bottleneck.
- **Boxes over the lane cap are counted in `overflow`, never silently dropped** — the dashboard warns instead.
- **The stint backing dims at `DIM`; cells only dim to `CELL_DIM`.** Cells are the data — dimming them to match would cost the win/loss reading over most of the chart, which is the one thing that must stay legible.

Three Vega-Lite specifics that will bite:

- **Layered axes resolve as "shared" and merge, so a later layer carrying `axis=None` wins and the axes vanish entirely.** Exactly one layer declares them; every other layer omits `axis`. `check_grid.py` asserts precisely one axis-bearing layer.
- **The left gutter runs the x domain into negative step numbers.** Those are a layout artefact and must never reach the axis, so ticks are placed explicitly via `_step_ticks()`.
- **Streamlit 1.44 rejects `on_select` on a layered ("multi-view") Altair chart**, and this grid is necessarily layered — so the grid itself cannot be a click target. Drill-down runs off the step-slice table (`st.dataframe(on_select="rerun")`) and a selectbox instead, applied only on change via `grid_pick`. Separately, any two `st.plotly_chart` calls rendering identical figures need distinct `key=` values or Streamlit raises on the duplicate auto-generated ID.

PNG export for Altair needs `vl-convert-python` (installed). Render and *look* before shipping a chart change — every defect fixed in this rebuild was caught by looking, not by tests.

**The step cursor is a real control, not a live-edge marker.** `get_step_slice(step)` returns who was live at any step and what they did — `trade` / `rest` / `skip` read straight off the logged rows, `waiting` inferred from an account that traded both before and after the step but was silent during it (i.e. sitting in a buffer). It drives both the highlighted column and its table.

Invariants worth re-checking after any engine change (all verified over 20 seeds): every taken trade lands in exactly one box **and exactly one win/loss cell**; no account-step has two cells; no cell points at a box that was not drawn; no account's boxes go backwards through the tiers; no box starts after that account's blowout.

**`get_funnel()` self-checks.** Every purchased account must land on exactly one path, so inflow equals outflow at every node. It returns `conserved`; the dashboard renders a red banner if that ever goes False. Verified across 20 seeds. If you change phase transitions, re-run that check — a non-conserving funnel is a lying chart.

**Two TradeEvent fields exist specifically for charting:**
- `raw_balance_after` — the balance actually reached, *before* any pass/payout-lock reset. `balance_after` on those rows holds the post-reset value, so a curve plotted from it appears to pass below its own target. Always plot `raw_balance_after`.
- `phase_at_trade` — the phase the trade was taken in. Plain `phase` has already been advanced on a passing trade, which files that trade under the next stage.

**Colours are validated, not chosen.** `viz.py` uses an ordinal blue ramp for pipeline stages (ordered progression → ramp, never a rainbow), the fixed status palette for outcomes, and categorical slots for identity. All three were run through the palette validator against the Streamlit dark surface `#0E1117`. Re-run it before changing any hex.

## The run ledger ([store.py](store.py))

SQLite sits **at the boundary, not in the hot loop**. The engine computes in memory (pandas over ~10k events beats a round trip through SQL); a finished run is persisted in one transaction on demand via the sidebar's Run Library, or automatically per iteration if "Save each run to the ledger" is ticked before a Multi-Sim.

**The reason it exists is `run.source` (`'sim' | 'live'`).** One schema for simulated and real rows means the same charts render either, so a live fleet can start writing here without changing anything downstream. Everything else — run history, reproducibility, an audit trail — follows from that.

- **Column DDL is generated from the engine's dataclasses** (`_columns()`), so the tables cannot drift from the model. `trade_event`, `cash_event`, `equity_event` and `account` all carry a nullable `ts` the simulator never fills; a live feed has real timestamps and adding the column now avoids a migration later.
- **`PRAGMA user_version` holds the schema version; `RunStore.MIGRATIONS` upgrades in order and an unbridgeable gap raises `SchemaVersionError`** rather than writing mixed-shape rows into an old file. Currently v2 — v1 → v2 renames `account.stream_offset` to `rotation_offset`, since the model no longer has per-account stream offsets. Add a migration whenever the dataclasses change.
- **`RunView` subclasses `WWASimulator` deliberately.** Every `get_*` derivation then works on a stored run *exactly* as on a live one, with no second implementation to drift — verified byte-identical for the trade frame, tier grid payload, funnel, step slice and diagnostics. It has no market stream or RNG, so `step()` / `run_all()` raise, and it carries `read_only = True`.
- **Guard on `getattr(sim, "read_only", False)`, never `isinstance`.** The dashboard imports the engine flat and tests import it as a package; under some entry points the module loads twice and an isinstance check silently returns False for a genuine `RunView`. `store.py` tries the flat import first for the same reason.
- The DB path is `wwa_simulator/wwa.db`, overridable with the `WWA_DB` env var (which is how the test harness keeps it out of the repo). It is gitignored.

## The profiles are not calibrated to their names

**Every `PROFILE_PRESETS` entry is positive-EV, and the gap got worse.** Re-measured over 10 seeds × 10 cycles through the unified engine at the current defaults (`rr_max` 5.0, 5 upfront):

| profile | nominal EV | realized EV | lifetime overlap | median payout | p10 |
|---|---|---|---|---|---|
| breakeven | +0.326 R | **+0.477 R** | 47% | $409,621 | $269,007 |
| profitable | +0.740 R | +0.747 R | 55% | $749,148 | $577,833 |
| declining | +0.032 R | **+0.304 R** | 28% | $184,964 | $72,378 |
| rocket | +0.116 R | **+0.413 R** | 27% | $143,269 | $89,675 |
| flatline | +0.147 R | **+0.479 R** | 34% | $319,012 | $138,814 |

"declining," which [the guide](docs/wwa_simulator_guide.md) §14 calls the losing profile, realizes **+0.30 R per trade** — nearly ten times its nominal edge. The simulator still has **no zero-EV or negative-EV profile**, so no run of it can support the "zero EV is sufficient" claim: a profitable trader making money proves nothing about structure.

Two mechanical causes, and note the second is now *larger* than before:

1. The sigmoid in `_build_market_stream` pulls realized win rates above nominal (declining 0.43 → 0.466).
2. **Raising `rr_max` from 2.0 to 5.0 removed a clip that was accidentally suppressing the presets.** The old CLI default of 2.0 truncated the right tail of every R:R draw; at 5.0 the full lognormal comes through and realized EV roughly triples for the weak profiles. The earlier version of this table was measured under that clip and is not comparable.

Fix by adding genuinely calibrated profiles rather than editing these — the existing numbers are the baseline everything else was measured against. The dashboard surfaces `realized_r_per_trade` in the health check and warns when it is meaningfully positive; `simulate_run` now puts it in `metrics` too, so a CLI run reports it alongside the payout.

The dashboard now surfaces `realized_r_per_trade` in the health check and warns when it is meaningfully positive. Presets were left unchanged so existing numbers stay comparable — fix by adding genuinely calibrated profiles rather than silently editing these.

## Model mechanics that are easy to get wrong

- **Percent vs fraction.** Every `*_pct` config field is a whole-number percent (`2.0` = 2%) and is divided by 100 at the point of use. `max_drawdown_pct` on `AccountState` is the exception — it's a fraction, and the dashboard multiplies by 100 for display.
- **`loss_risk_multiplier` applies to eval phases only.** Funded accounts always use flat `funded_risk_pct`. Both are then clipped to `max_risk_pct`.
- **Balance resets on every phase transition.** Passing P1 resets balance to `starting_balance`; passing P2 resets `starting_balance` *and* balance to `funded_start_balance`. Peak/trough reset too, so drawdown is measured per-phase, not lifetime.
- **Payout locking is the compounding mechanic.** When a funded balance exceeds `starting_balance * (1 + funded_lock_pct/100)`, the excess is added to `locked_payout_total` **and** to `bankroll` (which then funds more eval fees). Under `profit_reset_after_lock=True` (the default) the account resets and keeps trading; otherwise it moves to `completed`.
- **`net_equity = bankroll + locked_payout_total` double-counts each payout**, since the payout was already added to `bankroll`. Both implementations do this consistently, so cross-run comparisons stay valid, but the headline number is not a real cash figure. Don't "fix" this without checking downstream metrics (`roi_pct`, the MC distributions, the equity plots).
- **Reproducibility.** The CLI seeds off `--seed`; Monte Carlo uses `seed_offset=10_000 + run_idx` and the sweep derives offsets from the grid point. The dashboard's `init_simulator()` deliberately uses `random.randint(1, 999999)`, so interactive runs are *not* reproducible — only its "Run Multi-Sim" path uses the deterministic `mc_seed_base + i`.

## Known path debt

- **Streamlit version pin.** The installed Streamlit is 1.44.1, where `st.dataframe`/`st.plotly_chart` take `width` as an **integer pixel count**. Passing `width='stretch'` (1.49+ syntax) raises `TypeError: 'str' object cannot be interpreted as an integer`. Use `use_container_width=True` on this version.
- To smoke-test the dashboard without a browser, use Streamlit's own harness — it executes the script and surfaces exceptions, which `curl`ing the port does not:
  ```python
  from streamlit.testing.v1 import AppTest
  at = AppTest.from_file('dashboard.py', default_timeout=300); at.run()
  [b for b in at.button if 'Run Complete' in b.label][0].click().run()
  print(at.exception)
  ```
- The guide's code links (`scripts/simulate_wwa_strategy.py`) and CLI examples point at the old location. Its parameter reference also describes only the CLI script — it predates `wwa_engine.py`, so sections 4, 5, and 9 do not describe the dashboard's buffered pipeline.
