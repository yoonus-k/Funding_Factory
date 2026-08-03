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

Streamlit dashboard — **must be launched from the parent `Trading/` directory**, because [dashboard.py:10](dashboard.py#L10) imports the absolute path `wwa_simulator.wwa_engine`:

```bash
cd .. && streamlit run wwa_simulator/dashboard.py
```

## Architecture: two diverged implementations of the same model

This is the single most important thing to know. The model exists **twice**, and the copies have drifted apart. Neither imports the other; each defines its own `SimulationConfig`, `AccountState`, `TradeEvent`, `REGIME_PARAMS`, `_clip`, and `_sigmoid`.

| | [simulate_wwa_strategy.py](simulate_wwa_strategy.py) | [wwa_engine.py](wwa_engine.py) + [dashboard.py](dashboard.py) |
|---|---|---|
| Shape | One-shot `simulate_run()` → `RunResult` | `WWASimulator` class with `.step()` / `.run_all()` / `.get_state()` |
| Driver | argparse CLI + `PROFILE_PRESETS` | Streamlit sidebar widgets (presets are **not** applied; sliders supply the values) |
| Trade outcomes | Independent per account (`_trade_outcome` with idiosyncratic shock) | **One shared trade stream, read at a per-account offset** (see below) |
| `trade_acceptance` | Applied; skipped trades logged with `reason="skipped"` | Applied; skipped trades logged with `reason="skipped"` |
| Pipeline | `pipeline_depth` eval accounts created up front, staggered by `trades_per_cycle // pipeline_depth`; total accounts capped by `accounts_per_rotation` | P1 → P2 → funded factory; each stage fills to its own cap (`max_concurrent_p1` / `max_concurrent_p2` / `max_concurrent_funded`) through the `p2_waiting` / `funded_waiting` buffers (`p2_buffer_cap` / `funded_buffer_cap`) |
| Eval risk | Single `base_risk_pct` | Separate `eval_p1_risk_pct` / `eval_p2_risk_pct` |
| Statuses | `eval1`, `eval2`, `funded`, `failed`, `completed` | Adds `waiting_p2`, `waiting_funded` (buffered accounts live outside `self.accounts`) |

The two `SimulationConfig` dataclasses have **different fields** and are not interchangeable (`pipeline_depth` vs `max_concurrent_funded`, `base_risk_pct` vs the two eval risk fields).

**Any change to model rules — phase transitions, risk sizing, payout locking, failure thresholds — must be made in both files or the dashboard and the CLI will report different answers for the same scenario.**

## How the Revolving Door is modeled (engine only)

The engine implements the WWA time-diversification thesis directly, and this is the part to understand before changing anything in it.

**One trader, one trade stream.** `_build_market_stream()` generates a single continuous sequence of `MarketTick`s (regime, win, rr, shock) up front — the trader's own process, independent of any account. Accounts do not each get their own market.

**Diversification comes from *where* each account reads that stream.** Every `AccountState` carries a fixed `stream_offset`, assigned at creation as `(account_id % MAX_WINDOWS) * stagger`, and at step `t` it reads `market_stream[(t + offset) % stream_length]`. Two accounts live on the same step therefore face different stretches of market. The offset is fixed for the account's whole life, so it carries its market window through P1 → P2 → funded. `stagger_trades=0` means auto: one trading week (`trades_per_day * 5`).

Layered on top:
- `rotation_on_trades` / `rotation_off_trades` — "4 ON / 1 OFF" duty cycle, applied to **funded accounts only** (evals are meant to be cleared fast, not rotated). Resting accounts log `reason="rotation_rest"`.
- `execution_noise_std` — multiplicative jitter on realized R for winners, so co-live accounts aren't bit-identical.
- `stagger_enabled=False` reproduces the old fully-correlated behavior for comparison.

**`get_diagnostics()` is the check that this is working.** It returns the mean pairwise Pearson correlation of per-step returns across accounts, plus an equicorrelated effective-N. Verified behavior over 20 seeds:

| deployment | avg correlation | median payout | 5th percentile |
|---|---|---|---|
| `stagger_enabled=False` (copy-trade) | **+0.964** | $467,059 | $118,266 |
| stagger 25 | +0.007 | $461,960 | **$271,888** |
| stagger 25 + 4 ON/1 OFF + noise | +0.002 | $378,501 | $255,235 |

Note the shape of the result: staggering barely moves the **median** — it compresses the **downside tail** (p05 more than doubles). That is the actual mechanism of the Revolving Door, and any change to the engine should be re-checked against these numbers. If correlation climbs back toward 1.0, the fleet has collapsed into a single effective account and the whole thesis is void.

**Widening the pipeline does not break the diversification, but removing the stagger does — harder than before.** Measured over 20 seeds at dashboard defaults (rr_max 5.0, stagger 25, 4 ON/1 OFF, noise 0.15):

| deployment | accounts bought | avg correlation | effective N | median payout | 5th percentile |
|---|---|---|---|---|---|
| P1/P2 caps 1/1 | 17 | +0.015 | 10.6 | $97,343 | $45,233 |
| P1/P2 caps 3/3 | 38 | +0.010 | 23.8 | $169,091 | $109,277 |
| P1/P2 caps 5/5 | 44 | +0.009 | 26.4 | $181,679 | $131,922 |
| caps 3/3, **no stagger** | 26 | **+0.963** | 1.0 | $139,365 | **$0** |

The last row is the one to remember: a wide pipeline with correlated accounts has a **5th percentile of zero**. Width multiplies whatever the fleet already is — diversified or a single account wearing 26 hats.

`max_concurrent_p1` / `max_concurrent_p2` default to **1**, which reproduces the original strictly-sequential factory exactly, so every pre-existing measurement stays reproducible. The dashboard ships them at 3. Raising them also multiplies eval-fee burn (1/1 → 3/3 roughly doubles fees), so at a low `initial_fee_bankroll` the `bankroll >= eval_fee` guard in `_manage_pipeline`, not the cap, is the binding constraint.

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
- **`PRAGMA user_version` holds the schema version and a mismatch raises `SchemaVersionError`** rather than writing mixed-shape rows into an old file. Add a migration when the dataclasses change.
- **`RunView` subclasses `WWASimulator` deliberately.** Every `get_*` derivation then works on a stored run *exactly* as on a live one, with no second implementation to drift — verified byte-identical for the trade frame, tier grid payload, funnel, step slice and diagnostics. It has no market stream or RNG, so `step()` / `run_all()` raise, and it carries `read_only = True`.
- **Guard on `getattr(sim, "read_only", False)`, never `isinstance`.** The dashboard imports the engine flat and tests import it as a package; under some entry points the module loads twice and an isinstance check silently returns False for a genuine `RunView`. `store.py` tries the flat import first for the same reason.
- The DB path is `wwa_simulator/wwa.db`, overridable with the `WWA_DB` env var (which is how the test harness keeps it out of the repo). It is gitignored.

## The profiles are not calibrated to their names

**Every `PROFILE_PRESETS` entry is positive-EV.** Measured realized expectancy (10 cycles each, from executed trades):

| profile | nominal EV | realized EV |
|---|---|---|
| breakeven | +0.326 R | +0.318 R |
| profitable | +0.740 R | +0.399 R |
| declining | +0.032 R | +0.108 R |
| rocket | +0.116 R | +0.090 R |
| flatline | +0.147 R | +0.179 R |

"breakeven" earns +0.33 R per trade — an excellent trader. "declining," which [the guide](docs/wwa_simulator_guide.md) §14 calls the losing profile, realizes **+0.11 R**. So the simulator currently has **no zero-EV or negative-EV profile**, and no run of it can support the "zero EV is sufficient" claim — a positive-EV trader making money proves nothing about structure.

Two mechanical causes: the sigmoid in `_trade_outcome` pulls realized win rates above nominal (declining 0.43 → 0.466), and the CLI's `--rr-max` default of `2.0` clips `rocket`'s 2.60 mean down to 1.62, erasing its high-R:R identity and putting the HTML's 1:5 range out of reach.

**`rr_max` is a third place the two implementations disagree** — the CLI defaults to `2.0`, the dashboard now to `5.0` (it was `15.0`, where a single 2%-risk winner is +30% and clears a whole +10% evaluation on one trade). The table above was measured at the CLI's 2.0 and is *not* the right comparison for a dashboard run. Pick one ceiling and set it in both.

The dashboard now surfaces `realized_r_per_trade` in the health check and warns when it is meaningfully positive. Presets were left unchanged so existing numbers stay comparable — fix by adding genuinely calibrated profiles rather than silently editing these.

## Model mechanics that are easy to get wrong

- **Percent vs fraction.** Every `*_pct` config field is a whole-number percent (`2.0` = 2%) and is divided by 100 at the point of use. `max_drawdown_pct` on `AccountState` is the exception — it's a fraction, and the dashboard multiplies by 100 for display.
- **`loss_risk_multiplier` applies to eval phases only.** Funded accounts always use flat `funded_risk_pct`. Both are then clipped to `max_risk_pct`.
- **Balance resets on every phase transition.** Passing P1 resets balance to `starting_balance`; passing P2 resets `starting_balance` *and* balance to `funded_start_balance`. Peak/trough reset too, so drawdown is measured per-phase, not lifetime.
- **Payout locking is the compounding mechanic.** When a funded balance exceeds `starting_balance * (1 + funded_lock_pct/100)`, the excess is added to `locked_payout_total` **and** to `bankroll` (which then funds more eval fees). Under `profit_reset_after_lock=True` (the default) the account resets and keeps trading; otherwise it moves to `completed`.
- **`net_equity = bankroll + locked_payout_total` double-counts each payout**, since the payout was already added to `bankroll`. Both implementations do this consistently, so cross-run comparisons stay valid, but the headline number is not a real cash figure. Don't "fix" this without checking downstream metrics (`roi_pct`, the MC distributions, the equity plots).
- **Reproducibility.** The CLI seeds off `--seed`; Monte Carlo uses `seed_offset=10_000 + run_idx` and the sweep derives offsets from the grid point. The dashboard's `init_simulator()` deliberately uses `random.randint(1, 999999)`, so interactive runs are *not* reproducible — only its "Run Multi-Sim" path uses the deterministic `mc_seed_base + i`.

## Known path debt

- [simulate_wwa_strategy.py:14](simulate_wwa_strategy.py#L14) sets `PROJECT_ROOT = Path(__file__).resolve().parents[3]`, which resolves to `documents/` — a leftover from when this script lived under `RSI_Pro/scripts/`. Nothing is actually imported from it.
- **Streamlit version pin.** The installed Streamlit is 1.44.1, where `st.dataframe`/`st.plotly_chart` take `width` as an **integer pixel count**. Passing `width='stretch'` (1.49+ syntax) raises `TypeError: 'str' object cannot be interpreted as an integer`. Use `use_container_width=True` on this version.
- To smoke-test the dashboard without a browser, use Streamlit's own harness — it executes the script and surfaces exceptions, which `curl`ing the port does not:
  ```python
  from streamlit.testing.v1 import AppTest
  at = AppTest.from_file('dashboard.py', default_timeout=300); at.run()
  [b for b in at.button if 'Run Complete' in b.label][0].click().run()
  print(at.exception)
  ```
- The guide's code links (`scripts/simulate_wwa_strategy.py`) and CLI examples point at the old location. Its parameter reference also describes only the CLI script — it predates `wwa_engine.py`, so sections 4, 5, and 9 do not describe the dashboard's buffered pipeline.
