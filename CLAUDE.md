# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

**One repository, three parts, two Python runtimes.** This file was written
when the simulator lived in a repository of its own; the agents have joined it.
Read this first, because the commonest mistake here is assuming one runtime:

| part | directories | runtime |
|------|-------------|---------|
| the agents | `prop_hedge/`, `agents/`, `tests/` | **Windows** Python + `MetaTrader5`, under Wine on the VPS |
| the control plane | `src/tradesync/live/` — `copier/` the fleet, `hedge/` the factory, `guards/` safety+news+notify, `routes/` the HTTP surface, with `api`, `fleetctl`, `db`, `schema` at the top as the entry points | **Linux** venv: fastapi, numpy, pandas, altair |
| the simulator + checks | `tradesync/engine`, `tradesync/models`, `tradesync/store`, `tradesync/viz`, `tradesync/app`, `checks/`, `ops/` | the same Linux venv |
| the MQL5 code | `mql5/tester/` (Strategy Tester EA), `mql5/copier/` (the live EAs) | MetaTrader 5; the tester is built by `mql5/build.sh` |

Things that follow from that, and are easy to get wrong:

* **Do not add `tradesync` to `pyproject.toml`'s `packages`.** It lists them
  explicitly so `pip install .` on an edge host installs the agent and nothing
  else. Putting numpy on a trading host is the failure that list prevents.
* **`prop_hedge` must not import `tradesync`, and `tradesync` must not import
  `prop_hedge`.** They talk over HTTP (`prop_hedge/bus/http.py`). The only
  cross-boundary import in the tree is `tradesync/live/seating_bridge.py` reaching
  into the simulator core, which exists so the live router cannot reimplement
  the seating rules -- see the file's own docstring.
* **Deployment is per-part.** `tradesync/live/push.ps1` tars the `tradesync` directory by
  name and `deploy/install_vps.sh` ships the agent; neither deploys the
  repository.
* **THERE ARE SIX TERMINAL DIRECTORIES AND ONLY THREE TERMINALS IN USE.**
  `MT5-M` is the master and carries `Trade_M`. ONE slave terminal carries
  `Trade_S` -- currently `MT5-1`, the FundedNext account, reporting as
  `Slave_FN_P2`. **`MT5-2` IS THE EXNESS TERMINAL AND MUST CARRY NO EA AT
  ALL**: it exists for the hedge agent, which is Python driving MT5 over the
  `MetaTrader5` package, not an expert on a chart. `MT5-3/4/5` are parked
  leftovers from when the ladder ran five evaluations.
  So **a missing `Expert=` line in `MT5-2/startup.ini` is CORRECT and is not a
  fault.** It was read as one on 20 Nov 2026 and "fixed", which attached
  `Trade_S` to the hedge broker's terminal; the heal timer then restarted that
  terminal and loaded it. No harm came of it -- the node was unbound, so
  `routed_instructions` had nothing for it and it held no mappings -- but the
  EA's heuristic duplicate-guard adopts positions it believes it opened, and
  the hedge agent's own XAU positions were sitting right there. Check which
  terminal is which BEFORE reading its configuration as broken.
* **All MQL5 is under `mql5/`, and `mql5/tester/` is one self-contained
  unit.** `PropHedgeSimulator.mq5` includes `"Include/..."` relative to
  itself and `Scripts/Validate_PortfolioMath.mq5` includes
  `"../Include/..."`, so the EA, `Include/` and `Scripts/` are siblings
  there exactly as they are in `Experts\Prop_Hedge\` on the terminal.
  That is the compiler's requirement, and it is why this is NOT the
  `{experts,include,scripts}` split MT5's own data folder uses: that shape
  needs every include path rewritten, and no MQL5 compiler is reachable
  from this repo to prove such a change. `mql5/copier/` holds `Trade_M.mq5`
  and `Trade_S.mq5`, which include nothing and so moved freely.
* **`Tools/` is gone, and it took two passes to actually be gone.** It held
  the MQL5 validator, `audit_benchmark.py`, two Windows-desktop helpers and a
  shortcut installer -- which are not the same kind of thing at all. The first
  pass moved the validator to `mql5/tester/Scripts/` and the benchmark to
  `ops/`, and claimed the directory was gone while three scripts were still
  sitting in it. `withdraw_stale_deadman.py` is in `ops/` now, the two
  Windows-desktop helpers (`make_icon.py`, `install_shortcut.ps1`) are in
  `desktop/` beside the launcher and the icon they build and install, and the
  capitalised directory is empty.
* **`ops/` is three kinds of thing and says which.** Five RECURRING tools sit
  at the top -- `calibrate_profiles`, `calibrate_live`, `audit_benchmark`,
  `firm_reset_hour`, `withdraw_stale_deadman` -- and `ops/migrations/` holds
  the fifteen dated one-offs that have already been applied to the live
  database. Those are spent, and kept as the record of what was done to the
  money rather than as anything to run again; they are still correct, so
  their `sys.path` depth was fixed when they moved rather than left to rot.
  `ops/` itself used to be `tools/`, renamed because Windows cannot tell
  `Tools` from `tools` -- with the capitalised one dissolved that collision
  is gone rather than merely avoided. Note `deploy/install_vps.sh` ships
  `ops/` for the two tests that read those helpers, behind a `[ -d ]` guard
  that fails silently, so a move here is a move there.

The rest of this file is about the simulator and the control plane. For the
agents, start at `README.md` and `docs/guide/factory_operating_guide.md`.

---

A Monte Carlo simulator for the "the reference architecture" prop-firm account architecture. It does **not** replay market data — trade outcomes are drawn from a regime-conditioned probability model. The research question is whether the *structure* (staged evaluations → funded fleet → profit locking → fee recycling) can extract payouts even from a trader with weak or negative personal expectancy.

**The specification is [docs/reference/revolving_door_strategy_2026.pdf](docs/) — the field guide.** Everything in `tradesync/config/` traces to a page of it, and `checks/doctrine.py` measures the model against its published numbers. When the guide and this codebase disagree, the guide wins and the code is wrong. [docs/plans/simulator/redesign_plan.md](docs/plans/simulator/redesign_plan.md) records the audit that produced the current design; [docs/guide/simulator_guide.md](docs/guide/simulator_guide.md) has the model rationale (its §4/§5/§9 predate the buffered pipeline and are stale).

## Layout

```
tradesync/
  models/     data only — no behaviour that simulates anything
    enums.py      Phase, Status, Reason, Action, Marker, CashFlow, Source
    config.py     SimulationConfig + from_preset() + the per-level accessors
    account.py    AccountState
    slot.py       Slot / Occupancy — a seat at a level, who sat in it, and when it was due to start
    events.py     MarketTick, TradeEvent, CashEvent, EquityEvent
    presets.py    TraderProfile, FirmRules, RegimeTable + the YAML loaders
  engine/     the model — the ONLY implementation
    market.py     MarketModel: the trader's single trade stream
    seating.py    SeatingChart: who sits where, and therefore who rests when
    pipeline.py   Stage / Pipeline: buying, promoting, seating
    simulator.py  Simulator: state and the step loop
    views.py      DerivedViews: every get_* the charts read
  viz/        charts — Plotly (charts.py) + Vega-Lite (calendar.py), one palette
  store/      ledger.py — the SQLite run ledger
              live.py   — the LIVE fleet, read out of the trade copier's database
  app/        controls.py (the settings page → config) + dashboard.py (header + three views)
  cli/        main.py — argparse and batch orchestration
  config/     defaults.yaml, regimes.yaml, profiles/*.yaml, firms/*.yaml
checks/       parity, grid, doctrine, store, app, css, livecheck,
              controlcheck, factorycheck, hedgeparity -- all reached by
              pytest through tests/test_check_suites.py and the two
              adopter modules beside it; `run_all.py` is gone
ops/          calibrate_profiles.py — solves the archetypes, rewrites their YAML
              plus the Windows-desktop helpers and the audit benchmark
desktop/      the .bat launchers and factory.ico — what a double-click runs
mql5/         build.sh + tester/ (Strategy Tester) + copier/ (the live EAs)
dashboard.py  streamlit entry point (3 lines)
simulate.py   CLI entry point (3 lines)
```

The dependency direction is one-way: `models` imports nothing of ours; `engine` imports `models`; `viz`, `store`, `app`, `cli` import `engine` and `models`; **nothing in `engine` may import `viz`**, so the model stays usable without Plotly, Altair or Streamlit.

## Running

There is no package manifest and no test runner. Dependencies come from whatever interpreter is on PATH.

**Interpreter caveat:** the sibling `../.venv` is missing `plotly` and `streamlit`. The system Python 3.12 (`C:\Users\yoonus\AppData\Local\Programs\Python\Python312\python.exe`) has all six deps (`numpy`, `pandas`, `matplotlib`, `plotly`, `streamlit`, `pyyaml`). Use plain `python`, not the venv.

```bash
streamlit run dashboard.py                          # from the repo root
cd .. && streamlit run dashboard.py   # from Trading/

python simulate.py --profile bleeder --cycles 12 --no-sweep --monte-carlo-runs 50

python tasks.py check        # lint + EVERY suite + the audit (~6m)
python -m pytest tests -q    # the same suites, as 190 pytest items
python checks/parity.py      # CLI and dashboard must be one model, one set of defaults
python checks/grid.py        # the fleet revolves, one trader/one trade, the ladder, cells
python checks/doctrine.py    # the field guide's own numbers: thresholds, rotation, archetypes
python checks/store.py       # ledger round-trip, migrations, schema guards
python checks/app.py         # exception sweep over ~55 dashboard states
python checks/css.py         # the stylesheet: tokens resolve, both themes whole
python checks/livecheck.py   # a live fleet renders through the simulator's derivations
python checks/controlcheck.py  # the control centre end to end, every button, over HTTP
python checks/factorycheck.py  # the hedge factory: ledger, K, the daily line, alerts
python checks/hedgeparity.py   # the live ledger and the agent agree with the workbook

python ops/calibrate_profiles.py           # report the archetype solve
python ops/calibrate_profiles.py --write   # and rewrite tradesync/config/profiles/*.yaml

python ops/calibrate_live.py               # solve a profile from YOUR OWN record
python ops/calibrate_live.py --write       # and write tradesync/config/profiles/live.yaml
```

Start small — the sweep is `sweep_win_steps × sweep_rr_steps` (default 100) *full simulations*, and Monte Carlo is another 100 on top.

## Parameters are data, not code

**Anything a person might want to change lives in [tradesync/config/](tradesync/config/), not in a Python literal.**

| file | owns |
|---|---|
| `defaults.yaml` | every field belonging to neither trader nor firm: horizon, capital, risk, seat counts, deployment, sweep/MC settings |
| `profiles/*.yaml` | the trader: `win_prob`, `rr_mean`, `rr_std`, `trade_acceptance` + the guide's calibration targets — one file per archetype |
| `firms/*.yaml` | the prop firm: fee, account sizes, targets, drawdown limits, lock threshold, profit split |
| `regimes.yaml` | the hidden market regime table and its draw order |

**The unit is a trade. There is no week.** The horizon is `cycles × trades_per_cycle` trades (10 × 25 = 250 by default), the ladder is `<phase>_stagger_trades` trades, the duty cycle is `<phase>_rotation_on/off_trades` trades, and the calendar's x axis counts trades. An earlier version stated all three in weeks and converted on the way in via a `WEEK_FIELDS` map — two denominations for one quantity, a CLI that offered both, and a chart axis that could not agree with the settings that produced it. `trades_per_day` survives only to day-stamp the event log.

**P1, P2 and Funded are one structure with three sets of numbers.** `defaults.yaml` has a `phases:` block with an identical entry per level — `seats`, `stagger_trades`, `rotation_on_trades`, `rotation_off_trades` — which `presets.load_defaults` flattens to `<phase>_<name>` config fields. The engine reads them through `config.seats_for/stagger_for/rotation_for(phase)`, so **nothing downstream branches on which level it is looking at**. They were three roles before (TIER 1 ACTIVE / TIER 2 BACKUP / TIER 3 PIPELINE) with rotation on the funded fleet only, which meant two thirds of the pipeline had no decorrelation at all and no check noticed, because nothing looked. `checks/parity.py` asserts every level declares every setting and that no config field is week-denominated.

`SimulationConfig.from_preset(profile=..., firm=..., **overrides)` composes them in that order and is **the only supported way to build a config**. Both drivers call it, which is why `checks/parity.py` can assert that a bare CLI invocation lands on byte-identical fields to a bare preset.

Three consequences worth knowing:

- **The CLI's argparse defaults are all `None`.** An unset flag falls through to the YAML; `--help` prints the YAML value. Adding a config field means one row in `FLAGS`, not a new literal.
- **The dashboard's profile selector now actually changes the trader.** It used to pass a label into `config.profile` while win rate and R:R came from sliders that ignored it. Those sliders now sit behind an explicit "Override the profile's trader parameters" checkbox.
- **`regimes.yaml: order` is load-bearing.** Regime selection is an RNG draw over that sequence; reordering it changes every seeded result. Append, never reorder.

`tradesync/models/enums.py` holds the string vocabulary (`Phase.EVAL1`, `Status.FAILED`, `Reason.BLOWN`, `Action.PENDING`, …). They are plain constant classes rather than `enum.Enum` because the values travel through pandas frames, JSON blobs and SQLite columns, and a bare `str` is the one type all three handle without an adapter.

## The model: one trader, one trade

**Every account live on a step gets THAT step's tick — same win, same R, same skip decision.** `MarketModel.build()` generates one continuous `MarketTick` sequence up front and `stream_index()` returns `step % stream_length` for *every* account. The trader's decision to pass on a setup lives on the tick (`MarketTick.taken`), so a skipped setup is skipped everywhere.

**All five shipped profiles set `trade_acceptance: 1.0` — the trader takes every valid setup, and no run produces a `SKIP` cell.** It was 0.85, which threw away one setup in seven; the skip draw is independent of the regime, the shock and the win, so it never modelled discretion, only a thinner sample of the same distribution — a throttle on how much of the horizon gets traded, dressed as trader behaviour. Setting it to 1.0 moved none of the four calibrated archetypes' measured win rate or R per trade (`checks/doctrine.py` §3, unchanged to three decimals), which is the proof it was carrying no signal. The machinery stays — the draw is still made, so seeds line up, `--trade-acceptance` still overrides it, `Action.SKIP` still renders, and a run stored under the old value still opens and draws its skips. `checks/common.run_legacy()` keeps 0.88.

> An earlier version gave each account its own offset into the stream, so accounts live at the same moment got *different* outcomes. That is physically incoherent — one trader placing one trade cannot win it on A0 and lose it on A1 — and it manufactured the diversification the simulator was built to test. Every correlation figure produced before that fix was an artefact. **`checks/grid.py` §2b asserts the invariant across 20 seeds**: no step may show two different `win` values, and on-duty accounts may not disagree about whether a setup was taken.

Diversification can therefore only come from accounts **not being alive together**:

- **The ladder is a per-SEAT opening date PLUS a collision rule**, and it needs both. Seat *k* of a level opens at `k × stagger_for(phase)` (`engine/seating.first_activation`), so the guide's calendar falls straight out: Acc 1 activates in W1, Acc 2 in W2, … Acc 5 in W5. Once a seat has opened it refills immediately — the guide draws Acc 2 binned in W6 and ON again in W8. **On its own that is only an opening ramp.** By trade 20 every seat's opening date is in the past, so `max(step, k × rung)` is just `step`, and two accounts promoted on the same trade entered on the same trade — measured over 25 seeds, 22% of P2 entrants shared their start trade with another entrant, and past the ramp *every* `rung_wait` was 0. So `SeatingChart.start_step_for` also pushes an entrant one rung on when the trade it would start on is already claimed (`booked_starts`, which holds only claims that have not come up yet — one per seat at most). **ONLY AN OPEN TENANCY HOLDS A CLAIM**, and that is a correction. Closed ones used to count, on the reasoning that a dead claim costs one rung while ignoring it risks two accounts on one start trade — but that risk needs a *live* account on the other side of it, and a closed tenancy can never be routed to (`evaluate` LEFT JOINs `occupancy ON to_seq IS NULL`), so at any step at or beyond the present — which is all this set contains — it will take no trade at all. Measured live, where it is not the "rare" case the old note assumed: standing the whole fleet down left five tenancies claiming starts 0–4, and the demo terminal seated in their place was pushed to signal 5 and copied nothing, on a fleet table showing it seated, bound and online. **The first fix was `to_step >= start_step` and it did not work**: `to_step` is inclusive and clamped never to fall below `from_step`, so an account stood down before the fleet had taken a single signal is recorded as having held the seat *through* signal 0 and its claim on 0 survived. `to_step` cannot answer "did it trade"; only `open` answers "will it". `checks/grid.py` §3b asserts both halves and still measures real collisions being pushed. **This is still not a queue**: an entrant waits behind the accounts arriving *with* it, never behind every account that ever arrived, and with nothing else entering it does not wait at all. The version that *was* a queue left four seats permanently idle with one account trading. `checks/grid.py` §3b asserts the invariant directly — no two entrants to a level are ever scheduled on the same trade — and prints how many were pushed. The schedule lives on `Occupancy.start_step`, not the account, because `AccountState.start_step` is re-dated on every promotion and so answers the wrong question for every tenancy but the last.
- **The duty cycle, at every level.** 4 trades ON / 1 OFF per level, and **its phase comes from the account's SEAT** (`engine/seating.py`), not from its id. **The offset is negated — `(-k × off) % period` — and the sign is load-bearing.** Seat *k* opens *k* rungs late, so it has to rest *k* rungs late or it gets cut short; `+k × off` rested the later-opening seats *earlier*, so A1 went off after two trades instead of four and the fleet never settled. At 5 seats, 4/1, rung 1 the offsets are 0, 4, 3, 2, 1 and the fleet reads exactly as the strategy describes: A0 / A0-A1 / A0-A1-A2 / A0-A1-A2-A3 / A1-A2-A3-A4 — five seats, four trading, one resting, forever. A replacement inherits its seat's rhythm rather than restarting the cycle. A level with fewer seats than off-blocks has stretches where nobody is due to rest — correct, and why `checks/grid.py` §1 asserts `min(on-duty) < seats` rather than `max`.
- **`execution_noise_std`** — per-account fill slippage on a *shared* winner's R. It never changes win/loss.

> **The rotation used to be inverted, and no test caught it.** `rotation_offset` was `account_id % (on + off)`, which with 20/5 gave offsets 0,1,2,3,4 inside a **one-week** period. Measured: for 16 of every 25 steps all five accounts took the identical trade, and at step 20 the entire fleet was idle. The mechanism the strategy is named after was synchronising the fleet rather than interleaving it. `checks/grid.py` §1 now asserts the duty phase directly — the old "one trader, one trade" check passed this *better* the more synchronised the fleet was, which is why it survived so long.

**Deployment timing is the single highest-impact setting in the model.** The control arm is `checks/doctrine.py` §5: same seed, same trader, same trade stream, the only difference being whether the fleet is laddered and rotated. Over 25 seeds, 250 trades:

> ⚠ **The table below was measured at 3 P1 seats, a 5-trade rung and a 100/25 duty cycle, and the shipped defaults are now 5 seats, a 1-trade rung and 4/1.** The *shape* still holds — that is what §5 asserts, and it re-measures on every run — but do not quote these dollar figures. Re-run `python checks/doctrine.py` for current numbers.

| trader | copy-all median | copy-all $0 runs | overlap | **RD** median | **RD** $0 runs | overlap |
|---|---|---|---|---|---|---|
| bleeder (−12%) | $0 | 19 / 25 | 24% | **$3,225** | **11 / 25** | 11% |
| rocket (−5%) | $0 | 17 / 25 | 26% | **$9,125** | **7 / 25** | 7% |
| flatline (0%) | $58,973 | 10 / 25 | 21% | **$60,768** | **4 / 25** | 10% |
| grinder (+2%) | $86,183 | 9 / 25 | 21% | $57,650 | **1 / 25** | 10% |
| climber (+5%) | $115,010 | 9 / 25 | 22% | $86,449 | **1 / 25** | 10% |

**Every archetype pays nothing far less often; the two profitable ones give up median to get there.** Mean lifetime overlap falls from 23% to 10%. That is the field guide's p2 claim for the losing traders — bleeder and rocket go from never paying to paying — and the ordinary tail-versus-median trade for the winning ones, who did not need the structure in the first place.

> **This table replaces two earlier ones, and the difference between them is the whole lesson.** The first was measured at the pre-doctrine defaults (150 steps, a broken 4-day/1-day rotation) and showed the ladder costing median to buy the tail. The second, after the rotation was fixed but with the ladder still applying only to the opening batch, showed every archetype improving on both. This one applies the ladder at all three levels — and at the time it was measured the ladder was still a *queue*, every entrant waiting one rung behind the last one forever, which is a throttle and is why the median cost came back. The ladder is now a per-seat opening date instead, so this table is one generation behind the model. `checks/common.run_legacy()` still reproduces the oldest settings.

Three things to hold on to:

1. **Concurrency is the enemy, not the goal.** Widening `<phase>_seats` raises the median while leaving the tail at zero, because the extra accounts are correlated. Any future work that "improves throughput" by adding parallelism is buying median with tail risk.
2. **The ladder rung is the opposite trade, and it is not monotonic.** Measured over 25 seeds *while the rung was still a queue* (median payout / runs paying nothing): a rung of 0 gave bleeder $0 and 17/25 zeros; 5 gave $3,225 and 11/25; 10 gave $4,281 and 10/25; 25 gave **$0 and 13/25** — worse than 5 on both counts, because a queue with a 25-trade rung can only ever start ten evaluations in a 250-trade run. That throttle is gone now the rung is a per-seat opening date, and **the shipped rung is 5** — one full duty period, which is the floor `checks/doctrine.py` asserts. It was 1, which cleared the "is there a ladder at all" bar and nothing else: the opening ramp finished by trade 4, and a colliding entrant was separated by a single trade, less than the duty cycle was already giving it. The lesson that survives is the method: don't assume longer is safer; measure.
3. **`avg_lifetime_overlap` is what to watch.** If it climbs, the fleet is collapsing into one account regardless of how many are open.

`get_diagnostics()` returns two numbers doing two different jobs. `avg_pairwise_correlation` is now an *invariant check*, not a diversification measure — it is ~1.0 by construction and the dashboard raises an error below 0.8. The real measure is **`avg_lifetime_overlap`**: for each pair, the share of the shorter account's trading life spent live alongside the other. `effective_accounts` derives from it.

## The pipeline

`tradesync/engine/pipeline.py` describes the three levels as `Stage` objects rather than three near-identical `while` blocks. Order is fixed and load-bearing: **funded, then P2, then P1.** Draining downstream before filling upstream is what lets an account promoted this step free a seat for the account behind it in the same step.

**A `Stage` names only what genuinely differs** — where its entrants queue, and which buffer it must not overfill. Seat count, ladder rung and duty cycle are all per-level config read by phase, so no line in the pipeline behaves differently for funded than for P1.

**Capacity is seats, not a headcount.** `SeatingChart` owns `config.seats_for(phase)` rows per level; the pipeline seats an incoming account or leaves it in its buffer.

Three rules in `engine/seating.py`, each of which was a bug before it was a rule:

- **A seat is vacated only when the account actually leaves the level**, not when it passes. An account that has cleared Phase 2 keeps its P2 seat, showing as `READY`, until a funded seat frees — the guide's "backup ready, activate immediately, zero downtime".
- **`to_step` is the last step the account actually held the seat.** `manage()` runs at the end of `step - 1`, so a promotion vacates at `step - 1` while a blow-up vacates at `step`. Getting this wrong overlaps two tenancies on one seat and puts two accounts on one calendar row.
- **Least-recently-used seat wins, not lowest index.** Lowest-index put every replacement back in seat 0: one row became a conveyor belt of nine short tenancies while the rows beside it stayed empty, and every funded replacement inherited seat 0's duty phase.

`defaults.yaml` ships **5 / 5 / 5 seats** and `initial_accounts: 5`, which is the field guide's own rotation calendar: five accounts entering one block apart, Acc 1 in W1 through Acc 5 in W5. Note the guide contradicts itself — p5 sizes the evaluation pipeline at $200–300K (2–3 accounts) while p3 draws five. The calendar wins, because it is the thing this chart models.

**Purchases are not rate-limited, but entry is.** An evaluation is bought the moment there is a seat and the money; the ladder acts on when it *starts*, not on when it is bought. That distinction matters — an older version throttled the purchase itself, which starved the levels so badly the funded fleet never filled more than two of its five seats. One guard remains: `_purchase` will not buy into a rung that falls past the end of the run, because paying a fee for an account that can never take a trade burns bankroll and inflates the fee total the ROI is measured against.

## Visualization layer

`tradesync/app/dashboard.py` is a thin renderer; charts live in `tradesync/viz/` and all data comes from engine methods (`get_calendar`, `get_seating`, `get_duty`, `get_step_slice`, `get_funnel`, `get_account_trace`, `get_correlation_matrix`, `get_diagnostics`, `get_state`, `get_ladder`, `get_trades`). Put new derivations in `tradesync/engine/views.py`, not the dashboard — that split is what keeps the two config paths from drifting. **That list is the whole public surface**; it used to name `get_lifecycle`, `get_activity_blocks` and `get_equity_by_account` too, none of which had a caller anywhere in the repo — 82 lines of derivation that `RunView` inherited, `checks/store.py` never compared, and any change to the event log would have silently broken. They are gone; git has them.

**Every derivation goes through `_trade_frame()`**, which rebuilds only when `len(trade_events)` grows. `get_diagnostics` used to build its own `pd.DataFrame([e.__dict__ ...])` instead — the most-called view on the page (a header KPI, all of Fleet health, and every CLI run) re-materialising ~10k rows that the ten methods around it were already sharing.

### The page: one header, three views, no sidebar

**There is no sidebar.** It held thirty controls permanently beside a chart whose whole grain is one trade per column, so the chart got whatever pixels were left. `st.session_state.view` is one of `run` / `settings` / `library`, reached from the header's ⚙ and 💾 buttons; `tradesync/app/controls.py` is now a settings *page*, not a sidebar.

- **A page, not a modal.** Six groups of settings do not fit in an `st.dialog` without becoming a scroll-box, and a page's widgets genuinely exist in the element tree while it is open — which is what lets `checks/app.py` sweep them. Modal nesting would also have blocked the Run Library.
- **Every settings widget is keyed**, because a widget that is not rendered loses an unkeyed value, and the settings page is not rendered most of the time. Two prefixes, and the split is the state contract: `cfg.*` is seeded from the chosen profile/firm and is **cleared** when either changes (`controls.forget_derived`, wired to both selectboxes' `on_change`); `ui.*` is the user's own navigation choice and is never cleared. Without the clear, picking a new trader silently kept the previous firm's risk numbers while the caption claimed otherwise. `checks/app.py` asserts the re-seed.
- **Model settings take effect on Apply; chart settings take effect at once.** There is no way to re-deal 250 trades under new rules half way through, so anything that changes the model is behind `✔ Apply & restart run`. Anything that only moves pixels ("P1 at the top") sits next to what it draws and applies immediately. `Controls` therefore carries *only* the model settings — display state lives in plain session keys.
- **The header renders last, into a container reserved first.** `main()` opens `st.container()`, runs the body, then fills the container. That is what lets the "⚙ N setting(s) changed" badge reflect the widgets on *this* rerun instead of the previous one. A header that lags the widgets under it by one interaction is worse than no header.
- **View transitions are `on_click` callbacks, never `st.rerun()` at the bottom of the page.** Tearing the settings view down mid-script leaves the widgets that built the config half-registered: Streamlit garbage-collects the state of anything the aborted run did not finish drawing, and the next interaction raises `KeyError: st.session_state has no key "ui.profile"`. Callbacks run *before* the script, so the page is built once, in the view it ends up in.
- **The settings page carries a provenance readout.** `controls.overrides_against_yaml()` re-composes `from_preset(profile, firm)` at the same seed and diffs it, so the expander says exactly which numbers are yours and which came out of `tradesync/config/`. A run you cannot account for is a run you cannot quote.
- **The step transport lives on the calendar page**, in the same row as the cursor slider — advancing the run and scrubbing the reading head are the same motion in two tenses. `_advance()` is a callback that also parks the cursor on the new live edge; stepping inline left every frame on the page one trade behind the caption above it.
- **Six tabs, always all six**, ordered one run → many runs: `🗓 Rotation Calendar · 💵 Money · 🔀 Market & Diversification · 🔬 Account Inspector · 📋 Trade Log · 🎲 Multi-Sim`. There was an Executive/Analyst radio in the header that hid the last three. A mode switch whose only effect is whether a tab exists buys nothing and costs a second page state to reason about and to sweep — tabs already hide their own contents until clicked. Multi-Sim was called "Distribution", which named what it drew rather than what it does and named nothing at all until a batch had been run; it now sits last, because it is the only tab that is not about *this* run.
- **One job, one place — a thing drawn twice reads as two things.** `checks/app.py` asserts both of these:
  - **An account is traced in the Account Inspector and nowhere else.** The calendar page's step table used to open its own `🔬 A0 — full trace` expander with a second "Trace an account" selectbox beside it, drawing the same `charts.account_balance` figure off the same `get_account_trace` and the same `inspect_account` session key — two controls writing one value, one of them showing strictly less, and a duplicate Plotly figure that only rendered because the two calls had been given different `key=`s. Selecting a row in `🔍 Live at trade N` now sets the Inspector's account and says so.
  - **Lifetime Overlap is a header KPI and appears nowhere below it.** It used to open Fleet health's second metric row as well. That panel is now two labelled groups — "Seats in use" (four) and "Is the fleet actually revolving?" (three) — because eight unlabelled metrics in two rows of four read as eight equal numbers, and they are not: the first four say how much of the structure is in use, the rest say whether it is doing the one thing it exists for.
- **Expand is ours; Streamlit's fullscreen is hidden.** The native expand renders one *element* into an overlay — chart only, no transport, no cursor, and no API to put them there. `⛶ Expand chart` instead hides the page around the chart (header, tabs, the panels below) via a plain `chart_expanded` session flag, so the step buttons and the slider come with it and `checks/app.py` can sweep both states. The native button is hidden by CSS rather than left there to disappoint; Plotly charts keep their modebar. Streamlit's fixed top bar goes the same way: `header[data-testid="stHeader"] {display: none}`, because it floated over the page and cropped the expanded transport row. **Hide the element, not its children** — that one selector is reliable, `stToolbarActions` / `stMainMenu` are not, and flattening the header to `height: 0` is the worst of the three: the bar keeps painting over content that has moved up underneath it. The cost is the running-status widget, which lives inside it.
- **The lifecycle funnel tab is gone.** `get_funnel()` still runs — its counts are two of the header KPIs and its `conserved` flag still raises a red banner — but the Sankey and its table are no longer drawn, and `charts.funnel_sankey` / `charts.funnel_table` have been deleted rather than left sitting in `tradesync/viz/` as an unrendered 72 lines.

**The lead chart is `tradesync.viz.calendar.rotation_calendar`, and it is the one chart that is NOT Plotly.** It is Altair/Vega-Lite; everything else is Plotly in `tradesync/viz/charts.py`, importing the same palette from `tradesync/viz/palette.py` so the two stacks cannot drift. Bokeh is not an option — `st.bokeh_chart` on Streamlit 1.44 requires Bokeh 2.4 and the installed version is 3.7.

**Three level bands, one row per seat, one cell per trade.** Four things it is, each of which was wrong in a version before it:

- **The x axis counts TRADES.** Not weeks, not days — the model has no such unit. It used to tick and label in weeks while the config was *also* week-denominated and the engine counted trades: three denominations for one quantity, and a chart that could not agree with the settings that produced it.
- **The bands are P1 / P2 / FUNDED and are drawn identically.** They were `TIER 3 · PIPELINE` / `TIER 2 · BACKUP` / `TIER 1 · ACTIVE`, which named three roles and hid the fact that they are one machine with three sets of numbers.
- **A row is a SEAT, not an account and not a packed interval.** The previous grid assigned rows by greedy first-fit packing, so a row meant nothing and an account jumped rows between renders. The row is the seat; the account is whoever is sitting in it. A band draws exactly `seats_for(phase)` rows whether or not they are occupied — an empty row is information.
- **The staircase IS the ladder.** Nothing is drawn before an account's first cell. Every level ladders its entrants, so every band opens on a cascade and keeps cascading as seats turn over. An earlier version drew the wait as a long grey "rail" bar with a ▸ marker, which dominated the canvas and was really an apology for the ladder barely existing in the *model*.
- **A cell is one trade, always the same size.** Bars sized by duration fail at both ends: over 9 steps they stretch into slabs, over 900 they collapse into hairlines.

Consequences worth knowing:

- **A reserved seat is drawn to its scheduled start even past the current step.** That is a schedule, not a forecast — the fee is paid and the rung is fixed — and it is what makes the ladder a visible staircase at step 1 rather than something you notice after it has happened.
- **The window follows the RUN, not the horizon.** `readable_window(total, cursor, drawn_to=...)` gives the widest range that still draws ≥ 4px cells (~275 trades at 1100px), clipped to the last trade that has anything on it — including a seat reserved for a rung that has not come up yet, which is a schedule and does count. Without `drawn_to` a freshly-started run drew 250 columns of which two were occupied, and the honest answer to "where is the ladder?" was "a few pixels wide at the far left of a mostly empty chart". The horizon is not data until it happens. **Both ends are capped, and only one of them used to be.** `MIN_CELL_PX = 4` stops a long run squashing; `MAX_CELL_PX = 64` stops a short one bloating. `MIN_SPAN = 40` was supposed to do the second job and never did — the line above it clamps to `total_steps - 1` first, so on a run shorter than 40 the floor was undone, and a run that short is the only case that has the defect. A live fleet one signal old drew that signal as a single 550px slab across half the canvas. `MIN_SPAN` still does its other job: when a *long* run has barely started, it stops the window collapsing onto the two columns that have content.
- **The ghost column is the NEXT trade, drawn before it happens — live only.** One grey cell per seat at `seq + 1`: light (`#b3bdcb`) for a seat the router would send the trade to, dark (`#39404d`) for one that would sit it out, and an **amber stroke** where sitting out is a *fault* rather than the duty cycle. That third case is the whole point — "3 of 5 will copy" is healthy when one is resting and one is below its rung, and an emergency when two terminals are dead, and both read identically as a count. `palette.GHOST_BY_DESIGN` is the one list that splits them; a verdict missing from it is treated as a fault, so a new router word draws attention rather than being swallowed. The data is `router.forecast()`, which is `route()` **without the INSERT** — same policy, same `evaluate`, same fleet cap, so the ghost cannot drift from the real decision. It is a forecast in one respect only: seats and duty offsets are arithmetic on `seq` and are exact, while node staleness and headroom move on their own, which is why `views._forecast_key` folds the verdicts into the chart's cache key. The version counters cannot see a terminal going quiet — they move on signals, executions and alerts — so cached against those alone the page would keep promising "all five will copy" for as long as nothing traded, which is exactly when you are staring at this column asking why. **Its key is HTML, not a second Vega legend** (`checks/grid.py` allows exactly one), and its wording comes from `router.REASON_LABEL` via a `why` column on the frame, because `tradesync/viz/` must not import `tradesync/live/` and the tooltip and the caption above it have to say the same words. Off by default, so the simulator's calendar is unchanged: there the next step is one `run_all()` away and the question does not arise.
- **Markers overlay a cell, they never replace it — but a lock and a bin deepen the shade under the glyph.** A lock lands on a winning trade and a bin on a losing one, so changing the *hue* would destroy the win/loss reading. Changing the *shade* does not: a locked cell is dark green (`#076b07`) and a blown one dark red (`#8f2323`), both with their own legend entry, because those two are what you scan the calendar for and a 5px glyph is not enough to find them by. The two colours sit dE 29.8 / dE 21.9 from the base win and loss fills and dE 85 / dE 36 from the off-duty orange, so a dead account never reads as a resting one; their contrast against the surface (2.80:1, 2.19:1) is under the palette's usual 3:1, which is the deliberate trade — these cells are read against the cells beside them, never against the background. **A promotion does not get a shade**: it is a move, not an outcome, and the account is alive and better off. ◆ lock, ✕ bin, ▲ promotion — and **the glyphs are drawn in ink**. Lock was `STATUS["good"]` on a win cell and bin was `STATUS["critical"]` on a loss cell, i.e. each drawn in exactly the fill colour beneath it, so the two markers that matter most were invisible and only ▲ ever showed.
- **One cell, one tooltip.** The marker layer used to carry a shorter tooltip of its own, so hovering a locked win gave `Event: payout locked` with no R or P&L while hovering two pixels away gave the R and P&L with no event — one cell answering two questions depending on where the pointer landed. Both layers now share the identical field list and `Event` is one of the fields. `cell_kind` is computed in `viz/calendar.py` only; `action` stays the engine's word for what the account did, because the step slice, the trade log and `checks/grid.py` all read it.
- **`ACTION_EMPHASIS` decides what recedes.** Wins and losses are the data and stay at full strength; `READY` and `SKIP` are context and drop to 0.3–0.45. Without this a saturated pipeline drew as a wall of "backup ready" with the trades lost inside it — true, and useless. `PENDING` is the exception at 0.60: it is the ladder.
- **Band order is FUNDED first**, putting the money where the eye lands. The "P1 at the top" toggle flips it for the "watch an account fall down the page" reading.
- **Size is two sliders, and "box width" is the only honest zoom.** A cell is one trade, so asking for wider boxes *is* asking for fewer trades on screen — "Box width (px)" feeds `readable_window(cell_px=...)` and the window narrows around the cursor; "Row height (px)" feeds `rotation_calendar(row_height=...)` and the chart grows down the page. Both are chart options, so they sit beside the chart and apply at once.
- **The chart pans and zooms in place.** An `alt.selection_interval(bind="scales", encodings=["x","y"])` is added to the *band* layer — the layer's x/y scales resolve as shared (only colour and the opacity channels are independent), so one binding moves every layer, and the band layer is the one that exists even before anything has traded. The tick list therefore runs to the end of the run (`_trade_ticks(..., until=)`), not to the window edge, or the axis goes blank the moment you drag; values outside the domain are simply not drawn. - **The window is where the view starts; `_draw_range` is what exists to be panned onto.** Pan is a client-side scale transform — Vega shows what is in the spec and cannot fetch more — so filtering the data to the window put empty canvas one drag to the right. The drawn range reaches `PAN_MARGIN = 3` window-widths each side, and the band fills, seat rows and tenancy labels follow it too or the background stops dead mid-drag. Two caps had to be reconciled: `CELL_BUDGET = 20_000` rects, enforced *exactly* by a binary search over cumulative per-trade counts (rows per trade are wildly uneven — a level fills over the run and empties when accounts blow out — so an average overshoots on the busy stretch, which is the one you are looking at), and Altair's own 5000-row inline limit, raised to `CELL_BUDGET` at import so there is one number in play instead of two.

Four Vega-Lite / Streamlit specifics that will bite:

- **Layered axes resolve as "shared" and merge, so a later layer carrying `axis=None` wins and the axes vanish entirely.** Exactly one layer declares them. `checks/grid.py` asserts precisely one axis-bearing layer and at most one legend-bearing layer.
- **The left gutter runs the x domain into negative trade numbers.** Those are a layout artefact and must never reach the axis, so ticks are placed explicitly on round trade counts via `_trade_ticks()`.
- **Streamlit 1.44 rejects `on_select` on a layered ("multi-view") Altair chart**, and this calendar is necessarily layered — so the chart itself cannot be a click target. Drill-down runs off the step-slice table (`st.dataframe(on_select="rerun")`) and a selectbox, applied only on change via `grid_pick`.
- Any two `st.plotly_chart` calls rendering identical figures need distinct `key=` values or Streamlit raises on the duplicate auto-generated ID.

PNG export for Altair needs `vl-convert-python` (installed) — `checks/grid.py` writes `artifacts/rotation_calendar.png` and `artifacts/rotation_calendar_step1.png`. **Render and *look* before shipping a chart change**; every defect fixed in this rebuild was caught by looking, not by tests.

**The step cursor is a real control, not a live-edge marker.** `get_step_slice(step)` returns who was live at any step and what they did — `trade` / `rest` / `skip` read straight off the logged rows, `waiting` inferred from an account that traded both before and after the step, and `pending` read off the accounts themselves, since a bought-but-not-started account has no trade rows at all yet.

Invariants worth re-checking after any engine change (all verified over 20+ seeds): every taken trade is exactly one win/loss cell; no account-trade has two cells; every cell sits inside a drawn tenancy on that tenancy's seat; no seat holds two accounts at once; no account goes backwards through the levels or is seated after blowing out; **at all three levels** every rest falls inside its seat's off phase and every trade inside its on phase; no two entrants to a level are scheduled to start on the same trade, and every wait past a seat's opening date is a whole number of rungs with another entrant actually holding the trade it wanted; nothing trades before its rung.

**`get_funnel()` self-checks.** Every purchased account must land on exactly one path, so inflow equals outflow at every node. It returns `conserved`; the dashboard renders a red banner if that ever goes False.

**Two TradeEvent fields exist specifically for charting:**
- `raw_balance_after` — the balance actually reached, *before* any pass/payout-lock reset. `balance_after` on those rows holds the post-reset value, so a curve plotted from it appears to pass below its own target. Always plot `raw_balance_after`.
- `phase_at_trade` — the phase the trade was taken in. Plain `phase` has already been advanced on a passing trade.

**Colours are validated, not chosen.** `tradesync/viz/palette.py` uses an ordinal blue ramp for pipeline stages (ordered progression → ramp, never a rainbow), the fixed status palette for outcomes, and categorical slots for identity. All three were run through the palette validator against the Streamlit dark surface `#0E1117`. Re-run it before changing any hex.

## Firm rules the live system found (`daily_loss_pct`, `min_trading_days`, `eval_fee_refundable`)

Back-ported in Phase 6. **All three ship OFF, so every figure in this file still
reproduces** — a firm's YAML turns them on. Only rules the *engine applies* live in
`FirmRules`; the others the copier tracks (consistency, weekend holding, payout cycle,
copy-trading terms) stay in its own database, because a config field the engine never
reads is the inert-parameter debt this repo already paid off once.
`news_blackout_minutes` was one of those and is now load-bearing live — as a **floor**
under the policy's own window, never as the setting; see the news guard below.

- **`daily_loss_pct`** — percent of the DAY's opening balance, and the one place
  `trades_per_day` is load-bearing rather than decorative. Tagged `Reason.DAILY_LOSS`,
  not `BLOWN`: a daily limit and a total drawdown kill at different balances for
  different reasons, and telling them apart is most of what "why do my evaluations fail"
  means. **A limit is only binding when it is reachable** — at 1% risk over 5 trades a
  day the worst possible day compounds to 4.90%, so a 5% limit can never fire and a 4%
  one fires constantly. `checks/doctrine.py` §6 asserts both halves of that.
- **`min_trading_days`** — an account cannot clear a phase until it has traded on this
  many distinct days. At the shipped defaults P1 falls in a handful of trades, which no
  firm would actually pay out on. Measured: 18 passes unrestricted, 7 at 20 days.
- **`eval_fee_refundable`** — the fee returns with the FIRST payout, into `bankroll` and
  **not** into `locked_payout_total`, because a refund returns money already spent rather
  than earning it. The locked total is what a payout claim is measured on.

**The day's baseline resets with the balance**, on a phase pass and on a payout lock, for
the same reason peak and trough do: every limit is measured per phase. Without it a P1
account that cleared at 110k and reset to 100k read as a 10% intraday loss and was killed
by its own pass — which is exactly what happened the first time this was wired up.

## The live fleet (`tradesync/store/live.py`)

**`LiveView` subclasses `RunView` subclasses `Simulator`, so the rotation calendar
draws a real fleet with no second implementation.** That was the stated point of
`run.source` from the day the ledger was written, and it is now load-bearing: the page
calls `get_calendar`, `get_seating`, `get_duty`, `get_funnel`, `get_diagnostics` and the
rest without asking what it is looking at. `checks/livecheck.py` asserts all eleven answer
and that the frames come back with identical columns.

## The master is the signal source, not a member of the fleet

**The master account is where the trader places trades — most likely a demo — and it is
the one terminal that is NOT part of the architecture it feeds.** It holds no seat, takes
no ladder rung, has no phase to pass and no drawdown limit to breach; its balance is not
in the bankroll and its floating P&L is not in any headline figure. **Its lot size is not
copied.** Each slave sizes from its own `prop_account.risk_pct` applied to *the master's*
entry and stop distance, so the master can trade 0.01 lots or 10 and the fleet trades
identically. What actually crosses the wire is intent: symbol, direction, entry, SL, TP,
and every later modification and close.

Four things enforce that, because "the master is not in the fleet" was previously true
only by convention:

- **`fleet.bind_node` refuses a master**, and live schema **v10** unbinds any that got
  through before it did. `node.account_id` was bindable for any role, and a bound master
  meant `/master/sync` wrote a demo balance over a real evaluation's cached state, with
  `fleet_view` then computing headroom against it.
- **`/master/sync` passes `account_id=None` unconditionally**, so the two agree even if a
  binding survives in an older database.
- **`fleet_view` returns `masters` separately from `unbound_nodes`.** A master sat in
  "unbound" forever, reading as an unfinished job whose obvious completion is the one
  thing now refused. `fleetctl fleet` prints the section even when empty, because *no
  master* is the loudest thing that table can say: nothing is copied, and every slave
  below looks perfectly healthy.
- **The dashboard's Fleet Balance / Equity / Floating P&L exclude it** and say "slaves
  only" on the label.

**A trade with no stop loss cannot be sized and is skipped.** Risk sizing needs a
distance; the master's own volume is not a substitute for one. The slave EA used to fall
back to `SLAVE_ACCOUNT_SIZE / MASTER_ACCOUNT_SIZE`, which quietly turned an arbitrary demo
volume into a real position on a funded account — both inputs are gone. `NO_STOP_LOTS`
(default `0` = skip) is the operator's explicit answer if the trader habitually opens
first and attaches the stop after.

## Two credentials, one per thing reachable from off the box

**`TRADESYNC_DASHBOARD_KEY` guards the control centre; `TRADESYNC_MASTER_KEY` guards the master's
posts.** The per-node key table (`api_key`, four roles, SHA-256 hashes, a lookup cache, a
bootstrap key on disk, a `keys.py` CLI, an `API_KEY` input on every EA) is gone — live
schema **v9** drops the table. The reason was topology: the five slave terminals run on
the same VPS as the API and call `http://127.0.0.1:8080`, so **those keys authenticated a
loopback call to itself** while costing six secrets to mint, paste into five terminals and
re-issue on every rebuild.

**The master then moved off the VPS, and that is why there are two keys rather than one.**
The trader posts from wherever they are, so `/trades/open`, `/trades/modify`,
`/trades/close`, `/orders/*` and `/master/sync` have to answer the public domain — the
loopback argument does not cover them, and an unauthenticated `/trades/open` on the
internet is a signal-injection endpoint for a five-account fleet. It is deliberately **not**
the dashboard key: that one halts the fleet, promotes accounts and resets the database, and
it has no business in an MT5 input on a laptop. The dashboard key is *accepted* on the
master routes and only there, so `checks/`, the rehearsal and `curl` can exercise the wire
without the master key spreading further than the terminal that needs it.

**`deploy.sh` draws the boundary at Caddy, and the matcher is split by owner rather than by
prefix** — `/trades/*` cannot be one rule, because the master POSTs `/trades/open` while
the slaves GET `/trades/active`:

| through the domain | |
|---|---|
| `/trades/active`, `/orders/pending`, `/slaves/*`, `/executions/closed`, `/telegram/*` | **403** — loopback only |
| `/trades/open`, `/trades/modify`, `/trades/close`, `/orders/*`, `/master/sync` | published, **master key** |
| the page, `/control/*`, `/admin/*`, `/live/*` | published, **dashboard key** |

A new endpoint therefore has to be classified deliberately instead of inheriting a
prefix's answer by accident.

**An EA still says who it is, in `X-Node-Id`, and that is identity rather than
authentication.** `/trades/active` routes per account, so the caller's id used to fall out
of the key it presented — removing keys without replacing that would have silently turned
the fleet back into `copy-all`, the arm `checks/doctrine.py` §5 measures as paying bleeder
$0 in 19 of 25 runs. An unknown node id routes to *nothing*, which is the safe direction.
`checks/controlcheck.py` asserts all three surfaces: the control surface refuses a wrong
key and a missing one, the master routes refuse both and accept the master key, and a
slave endpoint answers with no key at all. That last one matters as much as the others —
a fleet "secured" into refusing its own slaves raises nothing and simply stops copying.
`/health` reports `dashboard_auth` and `master_auth`, and `status: degraded` when either
is unset.

**Routing is unconditional, and there is no switch — that is a deliberate removal, not an
omission.** `tradesync/live/router.py` shipped behind a `dispatch_mode` meta key defaulting to
`shadow`: decisions computed and recorded while every slave still received every trade,
with `fleetctl.py dispatch --mode enforce`, `POST /control/dispatch` and a button on the
Safety tab to flip it. **A default is a decision.** A fleet that never threw the switch was
running `copy-all` — the arm `checks/doctrine.py` §5 measures as paying bleeder $0 in 19 of
25 runs — while the operator read "Revolving Door" on every other screen. The key, the
command, the endpoint and the button are gone; live schema **v7** deletes the row.

The one state that is not routed is **no fleet policy at all**, and it fails closed and
loudly: `routed_instructions` raises `NoPolicy`, `/trades/active` and `/orders/pending` answer
**503**, `/admin/status` reports `routing: "no policy -- slaves are being refused"`. Serving
everything there would be the same mistake in a fallback, and serving nothing silently
would be a fleet that looks healthy and trades air. `checks/controlcheck.py` asserts the
endpoint is a 404 and that nothing downstream reports a `mode` — a `mode` field is how a
switch grows back.

**The signal TTL gates ENTRY, not continued existence, and conflating the two closed live
positions.** `signal.expires_at` stops a slave that has been offline an hour from opening
everything it missed at prices an hour stale. But the EA reads a ticket's *absence* from
`/trades/active` as "the master closed it" (`CheckForClosedTrades`), so dropping the ticket
at TTL told every terminal to flatten a position the master still held — at the shipped 120
seconds, about two minutes after entry. `routed_instructions` now serves a decision once
`delivered_at` is set regardless of expiry, and `expire_signals` skips delivered signals for
the same reason: the distinction has to hold in both places or wiring the sweep into a timer
re-introduces it. `checks/controlcheck.py` asserts both halves — a delivered instruction
survives expiry, an uncollected one still expires.

**A CLOSE IS ABSENCE FROM BOTH LISTS, TWICE RUNNING — and this is the same mistake as the
TTL one, found again.** `CheckForClosedTrades` read a master ticket's absence from
`/trades/active` as "the master closed it", but a ticket is also absent for a reason that
has nothing to do with closing: it is still a pending ORDER, sitting in `/orders/pending`.
**The slave's entry price carries anti-detection jitter, so roughly half the fleet gets a
limit price better than the master's and therefore fills BEFORE the master does** — and in
that window the EA promoted its filled order into `g_mappings`, found the ticket missing
from the active list, and killed a position the master was still waiting to enter. It then
reopened, because the mapping was gone: **one signal, two entries, on the same account.**
Measured on master `#57988693421` (XAUUSD buy limit, 2026-08-14): slave limit placed at
4376.69 against the master's 4376.54, filled 13:04:15.626, promoted :16.060, closed :16.617
for −$39.12, master's own trigger landed :17.335, reopened :22.730. Two of five slaves did
it on one order; the two that escaped had jitter the other way and filled 0.4s before the
trigger, i.e. inside one poll interval — luck, not design. The fix is three rules in the EA:
the pending list is published as `g_api_pending_tickets` and a ticket in it is never closed;
the check moved out of `PollActiveTrades` into `OnTimer` *after* both polls, because it
needs both lists and used to run off one of them before the other had been fetched; and a
close needs the ticket missing twice running (`CLOSE_CONFIRM_POLLS`), which covers the
~130 ms in which a triggered order has left `/orders/pending` and not yet reached
`/trades/active`. `g_active_answered` / `g_pending_answered` keep a *failed* poll from ever
reading as an empty one — "no active trades" is the instruction to flatten the fleet, and
inferring it from a timeout is the worst thing this function can do.

**AN ORDER PULLED BEFORE IT FILLED IS NOT A TRADE — live schema v14 adds
`execution.status = 'cancelled'`, and the bug it fixes is a FALSE duplicate.** `execution` had
two statuses, so `sweep_closes` could only record a vanished row as *closed*. A pending order
that went quiet was therefore booked as a $0 inferred close — against the same
`(account, master_ticket)` as the entry that actually happened, because both share the master's
ticket — and `control.trade_record` joined both as legs. The page drew **⚠ Duplicate entry**.

Measured: master `#152486532185`, XAUUSD BUY LIMIT @ 4374.69, 2026-08-14 18:53:06. Slave_03's
own limit went in at **4374.67** — two cents lower, which is the anti-detection jitter — so when
the master's order triggered, ours had not filled. The EA did exactly the right thing: pulled
the unfilled limit and entered at market (4374.96, ticket `57995247977`), which is the only way
to copy the trade at all. Twenty seconds later — *precisely* `CLOSE_GRACE_SECONDS` — the pulled
order was swept up as a trade. **a1 never held two positions**, and the risk on the chased entry
was re-sized for the wider stop: it closed at exactly **−1.00R**.

**The false alarm is the damage, and it is worse than the silence it replaced.** A real double
entry had happened on this fleet nine hours earlier (the pending-order/close race above), and on
the page the two were indistinguishable — which is the whole value of the banner gone.

`order_type` is the discriminator and it is reliable: `observe` rewrites it to 0/1 the instant a
position answers to the ticket, which can only happen on a fill, so anything still carrying a
pending type never entered the market. A cancelled row keeps its place in the record — placing
the order was a real act — but writes **no `execution_close`**, so it is absent from P&L, from R,
from the balance curve and from every `JOIN execution_close` in the repo for free. The two joins
that pair a decision to a fill (`store/live.py::_trades`, `control.trade_record`) exclude it
explicitly, and `totals.pulled` counts it so the page still says *"1 order pulled unfilled"* —
the alternative to a wrong number is not no number. Both directions self-heal if the sweep
guesses wrong: telemetry reporting the ticket again resurrects it in `observe` (loudly), and an
exact close from the terminal's deal history supersedes it in `record_close`.

**Risk is a property of the ACCOUNT — `prop_account.risk_pct`, defaulting to 1%, live schema
v8.** It was read off `fleet_policy` by phase, so every account at a level risked the same
and no single one could be turned down; worse, **the number was never sent anywhere**. The
router computed `computed_risk_pct`, stored it on the decision, and the slave sized off
`SLAVE_ACCOUNT_SIZE / MASTER_ACCOUNT_SIZE` typed into the EA — so the policy's three
`*_risk_pct` columns decided nothing about a live order. Now `router.risk_pct_for` reads the
account, clips by `max_risk_pct`, and the figure rides out on `/trades/active`; the terminal
turns it into lots, because only it has the contract specs. Set it with
`fleetctl.py account risk`, `POST /control/accounts/{id}/risk`, or the fleet table's **risk**
button; every change is audited with its old value. **It is now the only sizing rule there
is** — the ratio fallback and both account-size inputs were removed with the master, so a
stopless trade is skipped rather than sized off a demo's volume. Two follow-on rules in the EA, each of
which was a bug the moment sizing stopped being a fixed ratio:

- **A partial close is detected from the master's own reduction applied to what we opened**
  (`TradeMapping.master_lots` / `intended_lots`), never by re-running the sizing function.
  Sizing applies ±`LOT_VARIANCE_PCT` jitter and risk sizing reads a balance that moves
  between polls, so two calls disagree and the difference reads as a partial close that
  never happened — whittling the position down a slice per poll.
- **The heuristic duplicate-guard sizes the same way the order would have been**
  (`ExpectedLots`, the unjittered centre). It identifies a position this EA already opened
  but lost the mapping to; if it stops recognising them, the trade is opened a *second* time.

**A PARTIAL CLOSE IS NOT A CLOSE, and `ReportClosedDeals` could not tell them apart.** Its
first pass selects a position on a `DEAL_ENTRY_OUT` deal existing — and a runner that has
given back 55% has one of those while still holding the other 45%. It then reported the
position as finished at the P&L of the leg that had closed, and `MarkPositionReported` plus
the `TS_M_` delete retired it for the rest of the session, so **the remaining 45% was never
reported at all**: `record_close` marked the execution closed under a live position, and the
trade's real result was lost for good, with `sweep_closes` eventually inferring something
else in its place. The gate is the **volume balance from the deal history** —
`sum(IN) > sum(OUT)` means a leg is still open — and not `PositionSelectByTicket`, because a
broker can hand a partially closed position a *new* ticket (`CheckAndModifyTrade` heals
exactly that) and because the same sum covers a scale-in for free. `record_close` also
restores `execution.volume` to the size the trade was **opened** at: telemetry leaves the
remnant there, and 0.45 lots sitting beside a full-lot `risk_amount` reads as a sizing fault.

**One position is one execution, one R and one cell**, so a runner appears on the calendar
when its last leg closes and its R is the whole trade's net against the risk it was *opened*
with. The consequence to expect: between the first partial and the final exit the broker's
balance carries realised profit that our record has no `execution_close` for, so
`safety.expected_balance` runs short and `recon_drift` warns. It is transient and clears
itself on the final report — and it is a warning, not a breach, so **routing is unaffected**.
`recon_baseline` is emphatically not the answer to it: that column is for a gap that can
never close, and this one closes on its own.

**A SCALE-IN IS NOT MIRRORED, and that is a decision rather than a gap.** Adding volume to a
funded account is new risk, so it has to answer the gates an entry does — the daily floor,
the fleet cap, the fail-line proximity — and none of them are reachable from inside
`CheckAndModifyTrade`. Copying it blind would put size on an account the router had already
stopped sending to. The EA prints it instead of ignoring it silently. Likewise **a slice
under the broker's minimum lot leaves the position whole**: our position is a *fraction* of
the master's, so the master closing 55% of 1.00 lots is us closing 55% of 0.02, and rounding
that to a full exit would turn "took some profit" into "left".

The three policy `*_risk_pct` columns stay imported and printed by `policy show` — they are a
faithful copy of the simulator policy the fleet was built from — but `max_risk_pct` is the
only one that now affects a live order. **The simulator itself is unchanged**: there, risk is
a property of the strategy under test and every account at a level is identical by
construction, so a per-account field would be the inert parameter this repo has paid off once.

**A SECOND TRADER GETS A SECOND BOX, and that is a firm rule rather than a
preference** — two traders may not operate from one device or IP. So there is no
tenant column and no `profile_id`: the fleets cannot share a machine, therefore
not a process or a database either, and the multi-tenant design that would have
scoped ~230 queries is retired unbuilt. Two deployments already have the
separation the rule demands, and `push.ps1 -VpsHost -Domain` already takes both.
[docs/plans/scaling/profiles_plan.md](docs/plans/scaling/profiles_plan.md) records it, including why the
master's fan-out to two boxes is a per-box FIFO queue rather than a second
blocking call: `SendHTTPPost` retries 3× with a 5s timeout and a 1s sleep, so a
box that is *down* blocks the EA for 17 seconds, and posting serially would let a
dead second fleet stall a live first one. It also carries the **signal relay** —
a durable HTTP tee that publishes once to N subscribers, which is the right
answer from three fleets on, because the master EA then never changes again. Its
one hard rule is that **the slaves never touch it**: a relay that decided who
copies would be `router.evaluate` reimplemented. All planned, none built.

The data comes from `src/tradesync/live/tradesync.db` — the trade copier, whose build-out
is [docs/plans/copier/production_plan.md](docs/plans/copier/production_plan.md). **Deploying it is
`tradesync/live/push.ps1` (Windows side: pack, upload, verify) driving
`tradesync/live/deploy.sh` (server side: venv, systemd, Caddy, ufw, backups), with the
VPS runbook in [docs/guide/deploy_hostinger.md](docs/guide/deploy_hostinger.md).** Both halves
are written for the *re*-deploy: the code is staged and swapped rather than copied
over the top, `tradesync.env` survives, and the push refuses to ship an archive
containing `tradesync.db`, `bootstrap_admin_key.txt` or a `.env`. The mapping that
matters:

| copier | model |
|---|---|
| `signal.seq` | **`step`** — the keystone. The live system counts signals, so `on_duty`, `first_activation` and `start_step_for` run live and unmodified. **Nullable** — see below. |
| `routing_decision` + `execution_close` | `TradeEvent` — one cell per seat-trade, skips included |
| `occupancy` | `Occupancy` — seats, the ladder, tenancies |
| `fleet_policy` + `firm` | `SimulationConfig`, composed through `from_preset` and overridden |

Three places it is lossy, all deliberate:

- **An open position's cell shows its FLOATING P&L** and moves. Hiding it until it closed
  would leave a hole exactly where the attention should be. Only *closed* trades compound
  into the balance curve, or the same money would be counted twice.
- **Every skip that is not a rest collapses to `Action.SKIP`.** The router has nine
  reasons and the model has one word for "seated, did not trade". The router's own word
  survives in `TradeEvent.reason`, so the tooltip and the trade log keep it; only the
  colour is shared. Growing `models/enums.py` to carry live-only states would put the
  vocabulary in two places.
- **`regime` is blank.** Live there is no hidden regime — the market is the market, not a
  state the model drew. Left empty rather than invented.

**A STOP LIMIT CARRIES TWO PRICES AND EVERY TABLE HAD ONE — live schema v15 adds
`stoplimit` to `signal` and `pending_orders`.** `BUY STOP LIMIT` (MQL5 type 6) and
`SELL STOP LIMIT` (7) are armed at a **stop** price which, when touched, places a **limit**
order at a second one. The master EA scanned
`type >= ORDER_TYPE_BUY_LIMIT && type <= ORDER_TYPE_SELL_STOP` — **types 2..5** — in four
places, so it never looked at one. Measured: master `#152486709903`, placed 2026-08-14
22:56, reached the server as **nothing at all** — no signal row, no `signal_event`, no
alert, and five slaves copying it perfectly by copying nothing. Plain `BUY STOP` / `SELL
STOP` (4/5) were always fine, which is why this hid for so long.

**The limit price is the ENTRY, and that is the half that decides real money.** Risk is
sized from where the position opens to the stop loss, and for these two types that is
`stoplimit`, not `price`. On the order above — a stop at 5727.17 against a limit at 4375.82
— sizing off the trigger would have been wrong by a factor of four, in the dangerous
direction. `ExecutePendingOrder` picks `entry = stoplimit > 0 ? stoplimit : price`.

**One jitter offset moves both prices.** `PRICE_VARIANCE_PIPS` is applied to the pair as a
unit, because jittering them independently changes the *distance* between trigger and limit,
and enough of that inverts their relationship and the broker rejects the order. Shifting the
whole structure keeps it valid and still makes two slaves look different. The same rule
holds in `CheckAndModifyOrder`, or a repriced order drifts apart from itself.

A slave asked to place one of these **with no limit price refuses and says so** rather than
falling back to `price`: that would put a real order on a funded account at a level nobody
chose. `/orders/modify` likewise keeps the stored `stoplimit` when the incoming one is 0, so
a master EA that predates v15 cannot silently erase the limit off an order that has one.
Every other order type carries 0 — which is what MT5 reports for them — so the column means
"this is a stop limit" without being nullable.

**A STEP IS A TRADE, so a PENDING ORDER TAKES ITS STEP WHEN IT FILLS — live schema v11
makes `signal.seq` nullable.** It was NOT NULL and assigned at `/orders/place`, so merely
*placing* a stop order consumed a step — and a step is what every account's duty phase is
counted in. Cancelling it left that step spent on something that never happened. Measured
live: two sell-stops placed and cancelled at seq 7 and 8 rotated the whole fleet two trades
on, and the calendar drew a full column of cells for each. A pending signal is now written
with `seq = NULL`; `api._promote_pending` stamps it the first time we learn it traded —
`/orders/triggered`, or `/trades/open` on the same ticket (in MT5 the position inherits the
order's), with `/trades/modify` and `/trades/close` as backstops against a lost trigger
post. `/orders/delete` therefore costs nothing: the row stays, with its price, its stops
and its verdicts, but it is not a step, draws no cell, and counts toward no overlap.

**Routing still happens at PLACEMENT, and that is a forecast, deliberately.** The slave has
to be told whether to mirror the order at all, so a pending order's verdict is evaluated
against the step it *would* take and re-stamped with the step it actually took. Who mirrors
an order is decided when the trader places it; the only alternative — re-deciding at the
fill — means cancelling an order already sitting on a terminal. **`signal.seq` is the
truth and `routing_decision.seq` is a denormalised copy** for one index, moved with it on
promotion; `store/live.py::_trades` reads `s.seq` and filters `s.seq IS NOT NULL`, or a
cancelled order would draw the column that started all this.

> **A run from before v11 keeps holes where its cancelled orders were, and that is
> correct.** The migration nulls the seq of every `pending` signal that ended `cancelled` or
> `expired`, which leaves the steps after it where they are — the calendar shows two grey
> columns rather than closing the gap. Renumbering was tried and reverted: the surviving
> decisions carry the `rotation_offset` they were made with, so shifting their step makes
> a seat's rest fall outside its own off phase, and "why did A1 rest on trade 7" stops
> being answerable. A visible scar beats a falsified record.

**THE BANKROLL HAD NO MONEY GOING IN — live schema v12 adds `deposit` and
`withdrawal`.** `cash_flow` recorded fees leaving and payouts arriving and nothing else, so
the one number an operator actually budgets against could not be computed at all: the page
could say $445 of fees paid and never *"and you have $6,530 left"*. `fleet.bankroll` now
returns two headline figures because there are two questions, and one number was answering
neither cleanly:

- **`net`** — payouts received less fees paid. The STRATEGY's result. Says nothing about
  whether you can afford the next evaluation.
- **`available`** — capital in, less what you took back, plus what the strategy returned.
  The BUDGET. This is the one the ＋ button on the Money tab feeds.

Account **balances are deliberately not in either**. That money is the firm's until a payout
clears, and counting it would report a fortune on five evaluations that could all fail
tomorrow. `fleet.cash_ledger` carries a running balance computed **backwards from
`available`**, so the oldest row shown still carries the true balance at that moment rather
than a total of the rows that happened to fit under the `limit`.

The migration also retires `refund`, **a word that never existed**: `control.CASH_KINDS`
accepted it and the CHECK constraint spelled it `fee_refund`, so booking one passed every
validation this system has and died on the INSERT.

**`system_reset` KEEPS the cash ledger by default, and it used to destroy it.** The dialog
always said the right thing — *"fees and payouts happened outside this system"* — while the
checkbox under that sentence started unticked, so the ordinary press of the button took the
money with the trade record. Measured: one press erased **$3,500 of deposits and $2,836.24
of fees** against five live evaluations, recoverable only because the reset's own audit entry
records the row counts and a file copy happened to be four minutes old. A deposit is capital
the operator typed in; an eval fee is a charge on a card that no button here can un-charge.
Neither is something the system *produced*, so under `system_reset`'s own stated rule — what
it was told stays, what it made goes — neither was ever in scope. `keep_cash` now defaults
**True** in `control`, in `control_api` (read as `body.get("keep_cash", True)`, never
`bool(body.get(...))`, or a caller that says nothing is taken to mean *destroy it*) and on
the checkbox. Clearing it is still available and `wipe_accounts` still requires it — the
dialog disables and unticks the box in that case rather than letting the server's refusal be
the first thing you see. **And the preview now states the money in dollars.** It was only
ever a row count, six rows down a list whose line above it said 25,687, so the one entry that
was real money read as the smallest thing on screen. `checks/controlcheck.py` runs a real
reset with nothing but `confirm` and asserts every cash row survives it.

**A RESET SEATS NOBODY, and it used to seat everyone.** `reset_fleet` walked every account
back to eval1 and then re-seated the whole fleet in account order, on the reasoning that the
ladder should open on the same staircase it did the first time. That reads as housekeeping
and is not: **a seat is what makes a real evaluation receive live orders**, and the ordinary
reason to press ↺ is that the fleet is being rebuilt — a terminal swapped, an account taken
out, a demo going in where a funded one was. Five live evaluations quietly put back on duty
is a decision, so it is now an act with three doors (the fleet table's 🪑,
`POST /control/accounts/{id}/seat`, `fleetctl.py seat`) and none of them is a side effect of
a clean-up. `reseat=True` is the old behaviour, read as `bool(body.get("reseat"))` — the
opposite reading to `keep_cash`, and for the same reason: a caller that says nothing must not
be taken to have asked for it. **The rehearsal passes it**, because `rehearse.fire` routes
through the real router and the real router routes to seats, so a rehearsal on an empty
seating chart proves nothing while passing every assertion by having nothing to look at —
and `is_dirty` has already established that database holds no real trading. The dialog
disables and unticks the box under `wipe_accounts`, since there are no accounts left to seat.
`checks/controlcheck.py` asserts a plain reset leaves no open tenancy.

**The evaluation fee is TYPED, not looked up.** The add-account form had a checkbox that
booked `firm.eval_fee`; it is now a dollar field defaulting to 0. The firm's number is a
*list price* and knows nothing about the discount code, the reset, or the account that came
free in a promotion — and a bankroll that silently disagrees with the card statement is
worse than one with a gap. `charge_fee` survives as the older spelling for `fleetctl`
("use the list price"), and an explicit `fee` beats it.

**`account_delete` is not `account_close`, and the difference is the whole point.** Closing
records that an evaluation *ended* and keeps its trades, its seat history and its fee,
because a blown account is evidence and ROI is measured against fees actually paid. Deleting
says it never belonged here — a row added by mistake, a duplicate, a test. `ACCOUNT_TABLES`
names all eleven tables that carry rows for one account, written out rather than discovered
from `PRAGMA foreign_key_list`, because two of them are not foreign keys at all
(`execution_close` reaches its account through `execution`; `node.account_id` is a binding
to *break*, not a row to destroy) and a skipped table leaves rows pointing at an id that no
longer exists. `account_delete_preview` returns the row counts and the dialog shows them
before it asks — on this fleet a real account is **61,118 rows**, almost all telemetry, and
that number is the argument for closing instead. The confirmation is the account id typed
back, because a dialog you can dismiss with the return key is not a confirmation. The audit
entry outlives the account: `audit_log` is not in `ACCOUNT_TABLES`.

**THERE ARE THREE WAYS TO STOP COPYING TO ONE ACCOUNT AND THEY ARE NOT
INTERCHANGEABLE.** `lock` stops routing and **keeps the seat**; `unseat` stops routing and
**frees the seat**; `close` ends the evaluation. The seat is the scarce thing — a level has
`seats_for(phase)` of them and no more — so the distinction is the whole answer to *"take
this live evaluation out and put a demo terminal in its place"*: locking it holds the place
you are trying to give away. `unseat` destroys nothing (the account, its trades, its fee,
its balance and every past tenancy stay, and the tenancy it ends keeps its bar on the
calendar with the reason as its exit), and **a position already open is unaffected** —
`routed_instructions` serves decisions already written, keyed on `node_id`, so a trade in
the market still takes the master's modifications and still closes with it. Dropping those
would flatten live positions to change a seating chart. It was reachable from
`fleetctl.py unseat` and `POST /control/accounts/{id}/unseat` and from nothing on the page,
which is the CLI-only half-shipping this repo has a rule against; the fleet table's 🪑 is
now a **toggle** — 🪑 seat on a row holding none, ⏏ unseat on a row holding one — because
one glyph doing opposite things per row is the same mistake as one red word for two kinds
of lock. An unseated account also carries a grey **⏸ UNSEATED · not trading** badge, since
a terminal reading `online` beside an account nothing is sent to is exactly the misleading
pairing the lock badge already fixed. **There is a third way a healthy-looking row can be
silent, and it is the only one that fixes itself**: an account whose ladder rung has not
come up is bound, online and showing a seat while copying nothing. `fleet_view` derives
`awaiting_rung` (start_seq past the next signal) and the row draws **⏳ WAITING FOR SIGNAL
N** — derived server-side for the same reason `awaiting_pass` is, so the browser is not
re-deriving a routing rule from two numbers. `--reason` gained `stood_down` and defaults to it: the
other four all describe an evaluation that *ended*, and the ordinary case is none of them.

**And an account holds ONE seat.** `router.seat_account` found a free seat and INSERTed
without asking whether the account already had one, so pressing 🪑 twice wrote a second
*open* tenancy — and `evaluate` LEFT JOINs `occupancy ON to_seq IS NULL`, so the account
came back **twice** in the verdict list, was decided on twice for one signal, and the same
trade was routed to its terminal twice. The refusal lives in `seat_account` rather than in
`control.seat` because that is the one place every caller passes through; `promote`,
`reseat_all` and `reset_fleet` all stand the account down (or drop the rows) first, which
is why none of them ever hit it.

**ONE SEAT, ONE NAME.** `seat_index` is 0-based in the database because it indexes an array
of seats; that is an implementation detail and is never shown. It leaked into the fleet
table, two toasts and the trade log, so the same seat read `S1` on the calendar
(`viz/calendar.py` has always labelled `seat + 1`) and `eval1 · 0` three inches below it,
and the fleet appeared to be numbered from zero. One `seatName()` helper on the page and one
`seat_of()` in `fleetctl` now own the conversion — with one survivor found later,
`fleetctl.py seat`'s own success line, which was the last surface still numbering the fleet
from zero.

**The `firm` column shows itself only when a second firm exists**, and `renderFleet`
decides that per render off `new Set(accounts.map(a => a.firm_id)).size > 1`. The firm
supplies the target, the fail line, the daily limit and the list fee for every row — but
with one firm on file every cell read `reference`, and a column that cannot vary carries no
information. It was removed outright for that reason, and that was half an answer: the
moment a second firm exists, an account filed under the wrong one is measured against
rules it is not held to, its `to target` and `to fail` are quietly wrong, and **with no
column there is nothing on the page that says so** — the only visible symptom was the row
order, since `fleet_view` sorts by `firm_id` first. **The add form's Firm select
does NOT hide itself, and briefly did** — which was the same reasoning applied to the wrong
thing. A column reports a fact and can be inferred; a form field is a *decision*, and hiding
the decision that determines an account's target, fail line and fee teaches the operator
that accounts have no firm. `to daily` went for a different reason: it needs
`firm.daily_loss_pct`, which is unset, so the column was five em-dashes wide.

**Everything typed at purchase can be typed wrong at purchase — `control.account_set` is
the edit, and the ✎ on every row opens it.** Add and edit are one dialog for the same
reason the firm's are: they ask for the identical details, and two would be two chances for
one to fall behind. Before it existed the only remedy for the wrong firm was to delete the
account and add it again, throwing away its seat, its fee and its history to fix a
spelling. `EDITABLE_ACCOUNT_FIELDS` is named explicitly rather than "every column of
`prop_account`", because `balance`, `peak_balance` and `recon_baseline` are things the
fleet *measures*, and a form that can type over a measurement can make the page agree with
itself and disagree with the broker. Two of the editable ones are not cosmetic: **`firm_id`
moves the lines the account is judged on**, and **`phase` is a correction, not a
promotion** — it writes no `phase_transition`, so nothing appears on the calendar and no
seat changes hands. `risk_pct` and the credentials stay out: `account_risk` clips against
the policy ceiling and `account_credentials` records the old login, and a second path that
skipped either would be the one people used. The fee is add-only, because it is a cash
movement that already happened and re-submitting it would book it twice.

**`control.accounts_renumber` is the one operation that changes an `account_id`, and
everywhere else that id is permanent.** It exists for one situation: a fleet whose
numbering has gaps because rows were added and deleted while it was being set up, and which
has not traded. **It refuses once there is a trade record** — by then the id is in the audit
log, in every screenshot of the calendar and in whatever the operator wrote down, and
renumbering does not lose data, it silently changes what the existing record *means*.
`force` is the way past. Three implementation notes, each of which was a failure first:
the ids move through a **scratch range offset past the highest in play**, because a direct
8→6 collides with the 6 still sitting there; the whole thing runs under
**`PRAGMA defer_foreign_keys=ON`**, because the parent row moves before its children and
between the two statements every `occupancy`, `execution` and `routing_decision` row points
at an id that does not exist yet; and it **parks the AUTOINCREMENT counter on the last id**.
`audit_log.target_id` is remapped with everything else, so the account's own history keeps
naming it, and the mapping is written to the log as one entry.

**The counter is the half nobody sees until an account is bought.** `account_id` is
`INTEGER PRIMARY KEY AUTOINCREMENT`, so SQLite holds a high-water mark in `sqlite_sequence`
and **never lowers it by itself** — that is the guarantee AUTOINCREMENT exists to give.
Compacting a live fleet's ids from 10, 11, 1, 2, 3 to 1..5 therefore left the counter on 11
and the next account bought came back as **12**: the gap the renumber was run to close,
reopened one row further down. `_reset_account_sequence` is called on both paths, including
the one that moves nothing — ids reading 1..N with the counter far above them is the same
defect and is exactly what a delete leaves behind — and `next_id` comes back in the result
so the toast and the CLI can say it. **It is reset here and nowhere else.** Everywhere else
that guarantee is worth having: an id freed by `account_delete` must not be handed to a
different account while the old one is still named in the audit log. This one operation has
already decided the opposite, out loud. **The default order is `(firm_id, natural label)`,
which is the order `fleet_view` draws in**, so the id column reads 1..N straight down the
page. Ordering by label alone numbered the fleet in an order nothing on screen was in.

**`execution.master_ticket` is the ONLY thing joining a decision to its outcome, and it is
backfilled, never overwritten.** `store/live.py::_trades` joins `routing_decision` to
`execution` on `(account_id, master_ticket)`; miss that join and the account draws as a
**skip on a trade it took and won** — a losing fleet and a working one look identical.
The row is created by the first telemetry that mentions the slave ticket, and that report
can predate the terminal knowing which master trade it belongs to: a pending order that
fills within seconds is reported as an *unmapped position*, because the slave EA resolved a
position's master from `g_mappings` alone and moved the mapping across only when the
master's order left `/orders/pending`. Measured live: order placed 17:49:43, filled by
17:49:48, promoted 17:49:57 — a nine-second hole, and `observe` wrote `master_ticket` on
INSERT only, so the 0 was permanent. Three changes, because one alone only narrows it:
`PromoteTriggeredOrders()` runs every timer tick instead of on the master's order
disappearing; the telemetry payload falls back to the order mappings (the order ticket *is*
the position ticket, so there is nothing to guess); and `executions.observe` backfills
`0 → real`. **`real → different-real` is refused and printed** — that is the copier losing
track of which trade this is, and silently agreeing with it is worse than leaving the
contradiction visible. `checks/controlcheck.py` asserts both directions. The same UPDATE
corrects `order_type` and `open_price` when a pending row becomes a position: the price a
limit was *placed* at is not the price it *filled* at, and an R multiple is measured from
the fill.

**Every non-trade cell draws the same grey, so the calendar carries `reason` and the
tooltip has a `Why` line.** Live, "skipped" covers nine router verdicts, one of which
(`routed_not_executed` — "routed, but nothing opened") is a *fault*: a terminal that is
down or an order the broker rejected. `Reason.WHY` labels the words the model knows;
anything else — the router's vocabulary is its own — falls through to the raw word with its
underscores opened out, so a new verdict appears in the tooltip without a second list to
keep in step. `Reason.WAITING_RUNG` / `HOLDING_SEAT` cover the two cells that have no trade
event at all.

**A promotion recorded after the last signal stretches the horizon rather than falling off
the edge.** The firm's email arrives when it arrives, so `phase_transition` rows past
`max(seq)` become events of their own and `steps` grows to cover them. Without that
`get_funnel()`'s `conserved` flag went False on every live render — a mapping gap crying
wolf on a check that is real.

**`at_seq` and `to_seq` are INCLUSIVE — the signal the thing happened ON — and
`router.current_seq()` is the NEXT signal, so it is the wrong number to stamp them with.**
`control.promote` and `control.account_close` take an explicit `at_seq`: the old tenancy
ends there (the account held that seat and traded on it) and the new one is taken from
`at_seq + 1`, because nothing trades the level it left and the level it entered on one
signal. Reading `current_seq()` inside the processing of a trade put the ▲ one trade past
the winner that earned it and let the account take one more trade at a level it had
already cleared — and drew the same trade twice, once on each band. The default is
`current_seq() - 1`, the last signal that actually happened, which is right for the
ordinary case of an email arriving between trades. `router.stand_account` additionally
refuses to set `to_seq` below the tenancy's own `from_seq`, so a promotion recorded before
the fleet has taken a single trade cannot draw a backwards bar.

**A pass and a payout lock RESET the balance, live as well as in the model, and the live
balance curve is accumulated rather than read.** `execution_close` records a trade's P&L,
not the account balance after it — the broker owns that number and it arrives on
telemetry, not per trade — so `store/live.py::_trades` sums from a per-account `running`
base. That sum used to run straight through every promotion, and a Phase 2 account
carrying its Phase 1 balance read as **248% of a target it had not been set yet**.
`RESET_TO` maps the three resetting reasons to the level whose base they reset to; the
seed is lazy, taken from the phase on the account's *first* trade, because
`AccountState.starting_balance` is the base of whatever level it is on **now** and would
start a funded account's Phase 1 curve at the funded base. `raw_balance_after` keeps the
balance the trade actually reached and `balance_after` the post-reset value — the
simulator's own convention, and why the calendar plots `raw`: the cell that earned the
pass must show the number that earned it. A funded lock has no occupancy row to be read
off (the account keeps its seat and keeps trading), so `payout_request.at_seq` — **schema
v6** — is what puts the ◆ on a trade and the reset after it. It is nullable: a payout
entered by hand months later has no signal number, and the calendar draws nothing rather
than inventing one.

**A PROFIT TARGET IS A PROPERTY OF THE FIRM, NOT OF THE ACCOUNT.** `firm.eval_p1_target_pct`
/ `eval_p2_target_pct` / `eval_fail_pct` / `funded_lock_pct` / `funded_fail_pct` are the whole
rule set, and `fleet.headroom` turns them into the fleet table's `to target` and `to fail`
distances from `starting_balance`. So the add-account form has no target field, and putting
one there would be three chances for an account to disagree with the rules its own headroom
is computed from. **A challenge with different numbers is a different firm row** — FTMO's
10% and an 8% firm are two rows, not one row with an override. Firms are a full CRUD surface
now (`control.firm_add` / `firm_set` / `firm_delete`, `POST /control/firms[/{id}[/delete]]`,
`fleetctl.py firm add|set|delete|list`, and the **🏛 Firms** panel under the fleet table);
`firm_import` remains the way to seed one from `tradesync/config/firms/*.yaml` when the YAML is
the source of truth. Two rules on the way in and out: the eight numbers in
`REQUIRED_FIRM_FIELDS` have **no defaults**, because a fail line guessed on your behalf
reads healthy right up until the firm closes the account; and a firm is **not deletable
while any account or cash movement still reads it**, since a blown evaluation is evidence
whose fee is in the ROI denominator and whose headroom is computed from that row.
**`firm_id` cannot be edited** — it is what every account points at. The add-account modal
now *shows* the chosen firm's
target, fail line, daily limit, minimum days and list fee for the phase and balance you have
typed, because the place people look for a missing field is the place to answer why it is
missing.

**THE DAILY GATE KNEW THE LIMIT AND NOT THE TRADE — live schema v17 adds
`fleet_policy.daily_buffer_pct`.** A firm's daily loss limit kills more evaluations than its
total drawdown does, and it is the one line a single normally-sized trade can breach.
`router.daily_floor` is the whole rule, and it is the **stricter of two**, both kept:

- **`daily_proximity_pct`** — the floor, as a fraction of the day's allowance. 20% of a 5%
  limit is *"stop routing once the account is 4% down"*, which is what stops the last of the
  allowance being nibbled away by trades each individually small enough to fit.
- **`risk_amount + daily_buffer_pct`** — one full loss of the order about to go out, plus a
  cushion in percent of the account base (0.2 = $200 on $100k) for the commission, swap and
  slippage that make a "1R" loss cost slightly more than 1R. Same unit and same reason as
  `target_buffer_pct`.

**The floor alone was the entire gate, and it is blind to size.** At 0.95% risk against a
$1,000 floor it held by **$50**, a margin between two settings that had never heard of each
other; at the policy's own 4.5% ceiling it would have waved a trade risking $4,500 through
with $1,000 of room. `computed_volume` therefore moves **above** the daily check in
`evaluate` — the gate needs to know how big the next loss can be before it decides whether to
send it — and the comparison is `<=`, so a room of exactly one trade's risk stops rather than
squeaking through.

**The daily leg is measured on the WORSE of balance and equity**, and was measured on balance
alone. Every firm that publishes a daily rule counts floating P&L against it: an open position
3% down has already spent 3% of the day whatever the balance still says. On balance alone our
figure read healthier than the firm's for exactly as long as a position stayed open — which is
the entire window in which the decision to send another one gets made. **A non-positive equity
is treated as a missing reading**, not a wipeout: the column is nullable and only telemetry
fills it, so a zero from a half-built payload would otherwise lock a healthy account through
`safety.check_limits`. The other two lines stay on balance — a target is claimed on a close,
and the fail line is the firm's own static/trailing rule.

**`firm.daily_reset_hour_utc` was a column nothing read.** The roll happened at midnight UTC,
so near the boundary the day was wrong in both directions: a loss at 23:00 counted against
yesterday's allowance for a firm whose day had already started, and the fresh allowance arrived
hours late. `fleet.trading_day(stamp, hour)` labels a timestamp `(t − hour).date()`; at hour 0
that is the identity, which is why it needed no migration and no existing row changed meaning.
`headroom` reports it as `daily_basis` (`utc_midnight` / `utc_2200`) rather than leaving an
unlabelled approximation, and the fleet table's `to daily` tooltip says it.

**The safe operating limit is the policy's job, not the firm's.** `firm.daily_loss_pct` is the
firm's published rule and must stay true — it is what `to daily` measures and what
`safety.DAILY_BREACH` locks on. Wanting to stop at 4% under a 5% rule is a *proximity* setting,
not a smaller firm: the shipped 20% delivers exactly that, and writing 4 into the firm row
instead would have the system reporting a fail line the firm does not hold you to. Same
argument as `recon_baseline` not being folded into `starting_balance`.

**`to daily` hides itself when no firm declares a limit, and the test is ANY, not ALL.** An
em-dash beside a real distance is the useful reading — *that* account's guard is not running —
so hiding the column whenever one firm is missing the number would hide exactly the fleet you
most need to look at. (The `firm` column's rule is the opposite one, and deliberately: it
carries no information when every row reads the same word.)

**EVERY DOLLAR FIGURE ON THE PAGE NOW CARRIES ITS SHARE — `$5,795 (5.80%)` — AND THE
DENOMINATOR IS DIFFERENT IN EVERY COLUMN.** That is the whole reason `fleet.headroom`
computes `target_pct` / `fail_pct` / `daily_pct` / `balance_pct` rather than the browser
dividing by `starting_balance`: a distance in dollars does not say how much room is left,
and $5,795 is a comfortable margin on a $250K account and nearly dead on a $25K one. Each
share is measured against the base **its own rule** is measured from —

- **target** from `starting_balance`, because the firm states the target as a percent of it;
- **fail** from `fail_from`, which is the **peak** on a trailing firm. Dividing a winning
  account's room by its starting balance overstates it by exactly the profit it has made,
  on the one line you least want to be wrong about — 8.80% against a true 8.15% in
  `checks/controlcheck.py`'s own case;
- **daily** from `daily_start_balance`, the day's own opening figure, which is neither the
  starting balance nor last night's close once a phase reset has landed in between.

The firm's published rule rides along as `target_rule_pct` / `fail_rule_pct` /
`daily_rule_pct`, so a tooltip says *"5.8% of 10%"* instead of leaving you to remember what
the rule was. **A rule the firm has not declared yields `None`, never 0** — the cell draws
its em-dash and no bracket, because a `(0%)` there reads as *no room left today*.

The same rule reaches four more places, each with the denominator that makes its
numerator mean something. `control.trade_history` returns `totals.base` / `net_pct` per
trade and `stats.capital_base` / `net_pct` for the headline card: **the base counts an
ACCOUNT once, not a LEG once**, because one account can hold two legs of one master trade —
that is what the master placing two orders looks like from here, and it happened live on
2026-08-26. Summing `starting_balance` per leg would double the capital and halve every
percentage, invisibly. The base is also scoped exactly as the P&L above it is: note that
`account_id` narrows the **signals**, not the decisions, so the numerator is not one
account's P&L either — a denominator scoped differently from its numerator is a percentage
of nothing in particular, and it would still look plausible on the card.

Two rendering rules, both in `withShare()`: an absent share renders as **nothing** rather
than `(NaN%)`, and the share is dimmer and smaller than the figure it qualifies. The slave
table's P&L already carried a bare trailing percent at full weight, which read as a second
column of its own — same size, same row, no relationship stated. The brackets are what fix
that reading. `plainMoney()` exists because `money()` returns *markup*, and the double
quotes in its null case close a `title=""` attribute.

**SEVEN UNLABELLED GLYPHS IN A ROW READ AS SEVEN EQUAL ACTIONS, and they are not** — the
first edits a label, the last erases 61,118 rows. Five rows of the fleet table was
thirty-five 30px squares, and the only way to tell any of them apart was to hover and wait
for a tooltip. They collapse to one **⋯** per row, opening a menu that gives the actions
their **names** back — which is the actual fix, since the label is the thing the icon was
standing in for. Nothing here is frequent enough to be worth a permanent square: this is a
panel touched a few times a week.

Three groups, and the grouping says something true rather than decorating the list — **what
you typed** (reversible, no effect on trading), **what it trades** (in force on the next
signal), **ending it**. Order runs least to most consequential, which is what the old
strip's hairline separator was reaching for. Each item carries the **value it would
change** — `0.95%` beside *Risk per trade*, `frees S2` beside *Unseat it* — so half the time
the menu answers the question that made you open it and you close it again without pressing
anything. The two locks stay distinguishable here too: *Resume routing* appears only on a
locked row, and reads `risks the pass` in amber on a target lock against `lock resolved
elsewhere` on any other.

Four things that were bugs before they were rules, and all four were caught by rendering it
and looking rather than by a test:

- **It lives on `<body>`, fixed-positioned, not in the cell.** The table sits inside
  `.table-scroll { overflow-x:auto }`, and an absolutely positioned child of a scroll
  container is clipped by it — the menu would open and be cut off at the table's edge. That
  is also why it carries a header naming the account: a panel floating free of its row has
  to say which row it belongs to.
- **It flips above when there is no room below, and caps its own height.** Measured at 407px
  of menu in a 368px window: clamping to the top edge alone still overflowed the bottom, and
  what falls off the bottom is the END of the list — the destructive group.
  `max-height:calc(100vh - 16px)` with `overflow-y:auto` is the other half.
- **Scrolling INSIDE the menu must not close it.** The scroll listener that closes an
  orphaned menu is on capture, because the table scrolls in its own box and that does not
  bubble — so the moment the menu gained an internal scrollbar, the first wheel tick over it
  closed it. The handler feature-tests `event.target.closest`, since a page scroll targets
  the document, which has none.
- **`renderFleet()` returns early while a menu is open.** The 2-second poll rebuilds the
  tbody, which destroys the button the menu is anchored to: it would float beside a row that
  no longer exists, still carrying the id it was built with. Same rule the open dialogs and
  the selects already follow — do not redraw what someone is using.

`handleFleetAction(button)` is the one implementation both callers share. The menu dispatches
the same `data-act`/`data-id` pair the buttons always carried, so nothing downstream changed;
a second copy of that ladder would be the one-job-two-places split this file spends its
comments undoing. **`🔗 bind` stays inline** in the terminal column — it is already a
labelled control in its own cell, and moving it in would be the thing-drawn-twice mistake.

## The emergency stop (`⏻ STOP` in the header)

**THE KILL SWITCH EXISTED AND COULD NOT BE PRESSED.** `db.set_halt` has been
there since Phase 4 and `router.evaluate` has always gated on `halted` first, so
"the fleet is stopped" was true of every *new* signal. Two things were not true
of it, and both are the whole job:

- **It was reachable from `POST /admin/halt` and nowhere else** — not the page,
  not `fleetctl`. A switch you need `curl` to press is a switch you do not have
  at the moment you need it, which is the CLI-only half-shipping this repo has a
  rule against, one layer further down.
- **Setting the flag stopped the router DECIDING and left every decision already
  written to be collected.** `routed_instructions` serves a `copy` decision for
  as long as `signal.expires_at` runs, so a trade routed a second before the
  press was still handed to the next slave that polled, and the position opened
  *after* the stop. "Stop" meant "stop, after one more".

`control.halt` is the operation; the header button, `POST /control/halt` and
`fleetctl.py halt` are the three doors, and `/admin/halt` is now the older
spelling of the same call rather than a weaker second implementation of it.

**STOPPING IS AN ENTRY GATE, NEVER AN EXIT — and this is the third time that
line has had to be written down.** The signal TTL dropping delivered tickets and
the pending-order race reading absence as a close were both the same error, so
the switch takes back only what has *not reached the market*:

- **not collected yet** — no terminal has seen it, so withdrawing it is the
  difference between a trade and no trade;
- **collected, and the order is still resting** — pulling an unfilled pending
  order costs nothing on the record (`execution.status = 'cancelled'`, v14,
  already means exactly "placed, never filled": no cell, no P&L, no
  duplicate-entry banner) and it is the case that would otherwise fill *after*
  you stopped the fleet.

**A filled position is left alone, and the discriminator is `order_type`** —
`executions.observe` rewrites it to 0/1 the instant a position answers to the
ticket, which can only happen on a fill. Withdrawing a decision under an open
position drops its ticket from both poll lists, and the slave reads that as "the
master closed it": the switch would flatten five funded evaluations at market.
A master close, a master SL/TP change, a stop-out and a closed-deal report all
pass through a halt untouched.

**The rule is per ACCOUNT, not per master ticket**, which is not a detail of the
implementation but the thing working: one master trade is copied by every
account on duty and they do not all get filled. `checks/controlcheck.py` catches
exactly this — 9101 routed to two accounts, one reported a position and one never
did, and the right answer is to pull one instruction and leave the other.

Five decisions on the surface, each of which could have gone the other way:

- **Stopping is one click and asks nothing; resuming asks.** The asymmetry is the
  risk. Stopping is reversible and closes nothing, and a confirmation dialog in
  front of an emergency stop is the dialog you are reading while the thing you
  are trying to stop carries on. Letting a fleet trade again *after* you stopped
  it because something looked wrong is the press worth slowing down.
- **The switch is always drawn, which is the opposite of the rule the news badge
  follows.** A badge announces; this is a control you have to *find*, and the
  moment you need it is the moment you cannot go looking. Quiet while running —
  an outline, no fill, no motion — and the loudest thing on the page when not.
- **It rides `/dashboard/data`, the 2-second poll, not `/live/version`.** Same
  reasoning as the News tab: those counters move on signals, executions, closes
  and alerts, and a halt is none of them — cached against them the switch would
  keep reading STOP for as long as nothing traded, which is the exact state a
  halted fleet is in. `risk.halted_at` / `halted_by` ride along, because on a
  fleet more than one person can reach, "who turned this off" is the first
  question.
- **There is a band as well as a pill.** A pill in the corner is enough to find
  the switch and nowhere near enough to say the fleet is stopped: the fleet
  table, the calendar and every P&L figure below carry on looking exactly as
  they did while it was trading, and a page that looks normal is a page you
  believe. The band is also the one place that says a halt leaves open positions
  open — **"the system is halted" must never be read as "I am flat"**, which is
  why the report the stop hands back has two lists and the second one is the one
  that is easy not to think of.
- **A second press is neither an error nor a no-op.** The flag keeps the *first*
  press's reason, time and actor — the pair you go back to the audit log for —
  while the withdrawal runs again, because the ordinary second press is
  "something slipped through".

**Switching it back on does not give back what it withdrew**, for the reason the
news guard gives: re-entering would buy at a price the stop loss was never
computed against, sized off a balance that has since moved, wearing the master's
old ticket. The fleet comes back on the master's **next** signal.

**It is not the news guard and does not share its word.** `withdrawn_reason` is
`kill_switch`, so the News tab's "what the guard withdrew" list stays about news
and the record says which of the two pulled a ticket.

## The news guard (`tradesync/live/news.py`)

**THE FLEET COPIED INTO RESTRICTED NEWS RELEASES BECAUSE NOTHING ON THE BOX KNEW
WHEN ONE WAS — live schema v18 adds `news_event`,
`routing_decision.withdrawn_at` and eight `fleet_policy` columns.** Every firm
here forbids trading a restricted release, and the one symbol this fleet actually
trades sits under the most violent tag on the calendar. The source is FTMO's
public economic calendar (`gw2.ftmo.com/public-api/v1/economic-calendar`, no
auth, `timezone=UTC`, ranges capped just under 21 days), and it is the source for
**both** firms deliberately: the underlying releases are the same events on the
same minute whoever lists them.

Measured over eight weeks, 619 events. Two findings shaped the whole design:

- **`restriction: true` is the firm's own flag and it is applied by TIME, not by
  importance.** On 2026-08-17 it marks CAD CPI (high) *and* "Foreign Securities
  Purchases" (low), because they share 15:30. So restricted-only already sweeps
  up the small events riding alongside a big one, and an `impact >= high` floor
  on top would throw away exactly those — which is why there is no impact
  setting.
- **`instrument = "USD + US Indices + XAUUSD + DXY"` is rare and clean**: 10
  events in 8 weeks, every one `high`, every one restricted — NFP, CPI, the FOMC
  statement, the Fed funds rate, the FOMC minutes, advance GDP.

**IT NEEDED NO EA CHANGE AND NO RECOMPILE, which is why it is built this way.**
The slave already closes a position whose master ticket is absent from
`/trades/active` and `/orders/pending` twice running (`CheckForClosedTrades`,
`CLOSE_CONFIRM_POLLS`), and already deletes a pending order that has left
`/orders/pending` (`CheckForDeletedOrders`). Dropping the decision out of
`router.routed_instructions` — one `AND d.withdrawn_at IS NULL` — is therefore
the entire flatten mechanism.

**THERE IS NO SCHEDULER IN THE API PROCESS AND THIS DOES NOT ADD ONE.** Five
terminals polling every 500 ms is ten calls a second, so **the fleet's own poll
is the blackout clock**: `news.observe` runs in `api._routed_or_503`, the one
chokepoint all three poll endpoints pass through, *before* the instructions are
read — so a withdrawal lands in the very response that carries it. It is one
indexed range query returning nothing on the ordinary tick. Only the **calendar**
is scheduled, by `tradesync-news.timer` every 30 minutes, because an outbound
HTTPS call with a 20-second timeout in the path the slaves hit ten times a second
is how the copier gets wedged. `news.fetch` is the only function that touches the
network and nothing on a request path calls it.

Ten rules, each of which is a way to get this wrong:

1. **THE GUARD GATES ENTRY AND THE FLATTEN, NEVER AN EXIT.** A master close, a
   master SL/TP modification, a stop-out and a closed-deal report all pass during
   a blackout untouched. This repo has shipped the opposite twice — the signal
   TTL dropping delivered tickets, and the pending-order race reading absence as
   a close — and both times the lesson was that "do not start" and "do not
   continue" are different questions. The withdrawal is an explicit column set by
   a named actor, never a ticket quietly failing a predicate.
2. **A FLATTEN IS FINAL FOR THAT SIGNAL.** The ticket never returns to that node,
   not when the window clears and not while the master still holds the position.
   Re-entering would buy back at a post-news price against a stop computed for a
   pre-news structure, sized fresh off a balance that has since moved: a
   different trade wearing the master's old ticket. The master's *next* signal
   routes normally, which is how the fleet comes back.
3. **A PENDING ORDER IS WITHDRAWN, NOT LEFT TO TRIGGER** — the case that actually
   breaks the firm's rule, since an order resting across the release fills
   *inside* the restricted window. It costs nothing to record: `execution.status
   = 'cancelled'` (v14) already means "placed, never filled", so it draws no
   cell, enters no P&L and raises no duplicate-entry banner.
4. **BLOCK EARLIER THAN YOU FLATTEN** — shipped 15 / 10 / 10. With the two equal,
   a trade entered a second before the boundary is closed a second later, paying
   spread and commission for nothing. And a flatten lead set *wider* than the
   block lead pulls the window open with it (`Guard.lead`), or the guard would
   close positions at T−20 while still routing new ones at T−18.
5. **IT IS NOT THE KILL SWITCH and must never call `db.set_halt`.** `db.py` is
   explicit that a halt which clears itself is worse than no halt, because you
   believe you have one; a news window clears itself by design. Separate gate,
   separate word, reported separately on `/health` and `/admin/status`.
6. **THE FIRM'S PUBLISHED RULE IS A FLOOR, NOT THE SETTING.**
   `firm.news_blackout_minutes` is what the firm holds the account to; the
   operating window is the policy's job. Identical split to `firm.daily_loss_pct`
   against `policy.daily_proximity_pct`, and the effective lead/tail is
   `max(policy, firm)` **per account**, because this fleet carries two firms that
   may print different numbers.
7. **WINDOWS MERGE.** 15:30 and 15:32 are one blackout, not two with a
   two-minute trading gap in the middle of a news storm.
8. **EVERY EVENT IS STORED; THE FILTER DECIDES WHAT BLACKS OUT.** ~620 rows per
   eight weeks. Storing only the matches would mean a filter change needs a
   re-fetch, and a News tab that can never show what it *ignored* — which is the
   half you go looking for when a release moved the market and nothing stopped.
   All-day events (a bank holiday, an OPEC meeting) are listed and never black
   out: there is no release minute to sit either side of.
9. **A STALE CALENDAR WARNS; IT DOES NOT STOP THE FLEET.** Stored events do not
   decay — Friday's payrolls are still Friday's payrolls. What staleness risks is
   an event *added* or *moved* upstream, so it is a `warn`. Holding no future
   event at all is `critical` — but only while no window is open, since inside
   one the guard is demonstrably working on the event it is standing in.
10. **THE MASTER IS NOT GATED.** The trader places what they place; this decides
    what the *fleet* copies. Blocking the master would need a change to an EA on
    a laptop this system does not control.

**The natural key is `(source, at_utc, title, instrument)` and it needs all
four.** The feed publishes no id; `(title, date)` is *not* unique — CAD and USD
both print "Trade Balance" at 15:30. A rescheduled event therefore arrives as a
new row while the old one is marked withdrawn, which is loud and is the honest
reading. `ingest` upserts (rows mutate: `actual` fills in after the release) and
withdraws only **inside the range the pull was authoritative for**, or a 14-day
refresh would erase every event beyond its own horizon. `ignored` / `ignore_note`
are the operator's hand and a refresh never touches them — which is why
`news_event` is on `system_reset`'s **keep** side beside `cash_flow`: the feed
rows are one command from being re-fetched, the judgement about which releases do
not matter here is not.

**A manual blackout is a row with `source='manual'`, not a second table** — it
reuses the filter, the merge, the display, the audit trail and the flatten for
nothing. It takes no lead or tail, because the operator typed the window they
meant; `flatten_from` is clamped to the window at both ends, since subtracting a
flatten lead from a manual start printed a deadline ten minutes *before* the
blackout it belonged to.

`SKIP_NEWS_BLACKOUT` sits **second in `evaluate`'s gate order, right after
`halted`** — a restricted release is fleet-wide and is not the account's fault,
which puts it in the same tier as the kill switch. `palette.GHOST_BY_DESIGN`
carries it, so the ghost column draws a news rest dark grey rather than wearing
the amber stroke that means a terminal is dead. `checks/parity.py` asserts **no
news field reaches `tradesync/models/config.py`**: the simulator has no clock and no
calendar, and a config field the engine never reads is the inert-parameter debt
this repo has already paid off once. The settings live in `LIVE_POLICY_COLUMNS`,
whose cast now reads **the type off the documented default** rather than off a
`_seconds` suffix — that heuristic was fine while every live column was a number
and wrong the moment `news_instruments` arrived carrying a JSON array.

Surfaces: the **📅 News** tab (a status strip, the next release with its three
deadlines, the 14-day calendar with a 🔕 per row, the settings, and what the
guard actually withdrew), a header badge on every tab, `POST /control/news/*`,
and `fleetctl.py news list|refresh|settings|ignore|blackout`. **The CLI section is
pure ASCII** — a Windows terminal is cp1252 and `print("⛔")` raises there, so the
one command an operator would reach for as a release approached would have died
on its own legend. The News tab is also **not version-gated** in the poller: those
counters move on signals, executions, closes and alerts, none of which happen as a
release approaches, so a cached tab would freeze its countdown at exactly the
moment you were watching it.

**THE PAGE IS ONE FILE AND ONE SYNTAX ERROR EMPTIES ALL OF IT, so `checks/controlcheck.py`
parses it before it starts the server.** The page is served as static files, so all
181 checks passed against a page whose script never ran — every one of them talks to the API,
and the API was healthy. The symptom is the worst shape a failure can take: the static
headers render, the layout is intact, and every `tbody` is empty, so the page reads as *a
fleet with nothing in it* rather than as broken. The check extracts each `<script>` block and
runs **`node --check`** on it — a parse, not a run, so it costs nothing — and reports a *skip*
rather than a pass when node is absent, because a check that silently does nothing is worse
than one that is not there.

The defect it was written for: **an HTML comment inside a JS template literal is still inside
the string, so a backtick in the prose closes it.** `renderFleet` builds its rows with
`` `...` ``, and a comment added above the `to daily` cell quoted the field name as
`` `daily_basis` `` — the way every other comment in the file quotes an identifier, and
correct in all of them, because those sit in ordinary HTML or on a `//` line. Here it ended
the template, and the browser said `Uncaught SyntaxError: Unexpected identifier
'daily_basis'`. This was the second time a pure-JS error blanked the page, which is what made
it worth a permanent guard rather than another fix.

**AN EVALUATION PAST ITS TARGET KEEPS NOTHING IT WINS, so its take profit is trimmed to
the line — live schema v16 adds `routing_decision.tp_override` and
`fleet_policy.target_buffer_pct`.** Passing resets the balance to the next level's base, so
an account that needed 3% and took 8% promotes to *exactly* the same Phase 2 account as one
that took 3%. Everything above the target is deleted — while the trade can still reverse and
cost the pass already earned. That is the one case where cutting a winner short is not a
mistake: the upside is zero and the downside is the thing you came for. `safety.check_limits`
already says this in words and acts on it **between** trades ("routing stops so the pass
cannot be traded away"); it simply cannot reach inside a position that is already open, and
`router.trimmed_tp` is the same rule applied at the only other moment there is — entry.

**The arithmetic needs no contract specs, which is why it can live on the server at all.**
The slave sizes so the stop distance costs `risk_amount`, so a move of *n* stop distances is
worth *n* × `risk_amount` whatever the symbol: `tp = entry + (needed / risk_amount) ×
|entry − sl|`, in the trade's own direction, where `needed` is the remaining headroom plus
the buffer. **`target_buffer_pct` defaults to 0.2 — $200 on a $100k account** — because
commission and swap come off the profit and the fill is not the price this was computed
from, and landing *on* the line is landing under it. 0 disables the trim entirely.

Five rules, each of which is a way to get it wrong:

- **Funded accounts are exempt and must stay that way.** `funded_lock_pct` is claimed
  repeatedly rather than cleared once, so every dollar past it is real money at the split.
  Trimming there caps the only account that pays.
- **It shortens trades and never lengthens them.** A master TP nearer than the line is left
  alone; the trader's own target still wins when it is the tighter one.
- **A stop limit is measured from its LIMIT price**, because that is where the position
  opens and R is measured from the fill. Measuring from the trigger on the live example in
  the v15 section would have been wrong by a factor of four.
- **No stop, no trim.** R is undefined without a distance, and a stopless trade is skipped
  anyway.
- **`forecast()` passes no signal**, so the ghost column computes nothing. It answers *who*
  would copy, not at what price.

It reaches the terminal with **no EA change**: `routed_instructions` now returns
`{ticket: {"risk_pct", "tp"}}` and `api._for_node` overwrites the row's `tp`, which the
slave already applies. The trade log marks the leg `TP✂`, and the trimmed price is on the
routing decision, so "why did a1 exit at 1.1204 when the master ran to 1.13" is answerable.

**`LIVE_POLICY_COLUMNS` exists because a policy change silently reset seven settings.** Both
`policy_import` and `policy_set` listed only `POLICY_COLUMNS` on the INSERT, so every
supersede took the schema DEFAULT for `signal_ttl_seconds`, `node_stale_seconds`,
`max_fleet_risk_pct`, the two proximity percentages and the two reconciliation tolerances —
changing a seat count from the browser reverted the TTL, and nothing said so. They are not in
`defaults.yaml` on purpose: the simulator has no terminals to go stale and no take profit to
trim, and a config field the engine never reads is the inert-parameter debt this repo has
already paid off once. `_carry_live_columns` takes what was asked, else what is in force,
else the documented default — which is also what lets a policy row written before a column
existed still answer for it, so `daily_buffer_pct` falls back to 0.2 rather than to zero on
a pre-v17 row. `router._policy_get` and `fleet._column` do the same job for a `sqlite3.Row`,
which raises on a name its SELECT did not carry rather than returning None.

**Passing was the one line watched in only one direction, and `safety.TARGET_REACHED` fixes
that.** `check_limits` runs on every `/slaves/sync`; two of an account's three lines killed
it and alerted, and the third one — the one that *pays* — said nothing, so an evaluation
could clear its target and go on trading against a limit it had already beaten until someone
happened to read a column.

**So it LOCKS.** Once the target is met every further trade on that account is pure downside:
the firm pays on the line being crossed, not on how far past it you got. This is the one lock
in `safety.py` that is not a fault — `FAIL_BREACH` locks a corpse, this one protects a win —
but the mechanism suits both, since a lock stops routing while keeping the seat, the tenancy
and the history. `TARGET_LOCK_REASON` is the exact string written to
`prop_account.routing_lock_reason`, and it is **matched, not just displayed**:
`fleet.fleet_view` derives `awaiting_pass` from it, the fleet table draws a green
`✔ TARGET MET · not trading` badge off *that* rather than by substring-matching prose in the
browser, and `control.promote` clears it. A red `🔒 LOCKED` and a green badge for the two
opposite meanings, because one red word for both is how you learn to ignore the one that
matters. **The alert is not cleared while the lock holds** — an open position can drag the
balance back under the line after routing has stopped, and withdrawing the alert there leaves
an account that is not trading with nothing on the page saying why.

**It still does not promote**, and `promote` is what lifts the lock. A pass is the firm's
decision arriving by email; recording it is exactly what the lock was waiting for, and what
comes back is a new set of broker books at a new level. **Any other lock survives a
promotion** — a fail-line breach is about something else entirely, and clearing it silently
would be `promote` answering a question it was not asked. A 🔓 action appears on locked rows
for the case where the firm resolved it some other way; on a target lock it warns first, since
resuming trading there risks a pass already earned. **Funded accounts are exempt**: their
"target" is `funded_lock_pct`, a thing claimed repeatedly rather than a level cleared once, so
locking on it would stop every profitable funded account permanently.

**AND THERE ARE TWO PROMOTION PATHS, SO "`promote` LIFTS THE LOCK" WAS HALF A RULE.**
`factory.advance` is the factory's own pass, deliberately not `control.promote` — a factory
lineage is unseated by design, so promoting it through the router would refuse for want of a
seat and demand a fleet policy it has no use for. It listed everything else a promotion does
(new phase, books reset to the stage's start, a transition row, fresh credentials) and omitted
the unlock. Measured: account 2 locked at its eval2 target on 18 Nov, advanced eval2 → funded
on 29 Nov at 11:50, and the next order placed — a XAUUSD buy limit at 23:24 — came back
`skip / account_locked`. **Every order after it would have, for good**, and the two reasons it
cannot heal itself are worth knowing because they are both load-bearing elsewhere: `check_limits`
gates `at_target` on `phase != "funded"`, so nothing re-examines the lock once the account is
funded; and `router.evaluate` does not refuse a target lock outright but asks whether a full
loss could give the pass back, comparing `risk_amount` against `above_target = -room["target"]`
— which, on books that have just been reset to a *new* stage, is the distance still **to** the
next target, so the clearance is negative and no trade of any size can satisfy it. The account
reads bound, online and healthy on every screen and is silent.

So `factory.advance` now clears it on the same terms `promote` does — only
`TARGET_LOCK_REASON`, never a fail-line or an operator's lock — and clears the
`target_reached` alert **keyed by the stage being LEFT**, since `check_limits` only ever tries
the key for the phase the account is on now and it is never on that one again. Under both of
them sits the net: `check_limits` lifts a `TARGET_LOCK_REASON` found on a **funded** account and
raises `stale_target_lock` saying a trade may have been missed. That rule cannot misfire, because
"funded accounts are exempt from this lock" is already decided five lines above it — and the
narrow branch beside it stays narrow on purpose, since a genuinely-at-target account whose
floating P&L dips back under the line must keep its lock. `checks/factorycheck.py` asserts the
pass lifts it, that a fail-line lock survives the same pass, and that a funded account cannot
keep one.

**A DATABASE IS CREATED ONLY WHERE SOMEBODY NAMED IT.** `db.py` has always documented the
fallback as a trap — systemd hands the service `TRADESYNC_DB` out of `tradesync.env`, a CLI
typed over SSH inherits nothing, lands on the path beside the module and *creates* it — and
answered it with a line on stderr. A warning is not enough, and the fix above is how that was
proved: `venv/bin/python -m tradesync.live.fleetctl unlock --account 2` printed the warning,
then buried it under **nineteen lines of `[schema] migrated to v2 … v20`** — the migrator
cheerfully building the phantom database the warning was about — and reported `account 2
unlocked`. Nothing was unlocked. An `unlock` down that path costs a minute; `cash_add`,
`promote`, `account_close` or `system_reset` is a confident report about money that never
moved. `_connect` now **refuses to create** the file when `TRADESYNC_DB` is unset. The rule is
about creation, not about the path: an explicitly named file may be created, because that is a
deployment building a new box, while an unset one may only be *opened* — a missing file there
means this process is pointed somewhere nobody else reads. The developer convenience is intact
(in a checkout `storage/live/tradesync.db` already exists), and it lives in `_connect` rather
than at import so the `checks/` that build their own tempfile connections and import this
module only for `now()` and `init_risk()` are untouched. **On the control host use the wrapper**,
which sources the env file and runs the package properly: `tradesync fleetctl <command>`. Note
the bare script path fails outright anyway — `python tradesync/live/fleetctl.py` puts the
script's own directory on `sys.path`, not the package root, and dies on
`ModuleNotFoundError: No module named 'tradesync'`.

**AN ALERT THAT CANNOT BE CLEARED IS AN ALERT YOU LEARN TO SCROLL PAST — live schema v13
adds `prop_account.recon_baseline`.** `safety.expected_balance` is built from the trade
record (`starting_balance` + every close we logged) precisely so that comparing it to the
broker is not comparing the broker to itself. The consequence nobody had answered: **empty
the record and our number is short by exactly the profit whose rows went with it, forever.**
Measured on the live fleet — a `system_reset` at 15:43 left four accounts drifting
$1,574 / $1,705 / $2,438 / $3,418, one alert seen **2,033 times**, and no future sync could
ever have closed it. The brokers keep their balances through our reset; we do not.

So the gap is *expressible*. `control.account_rebaseline` measures it once, writes it to
`recon_baseline`, clears the alert and audits what it accepted; `✔ known` on the alert row,
`POST /control/accounts/{id}/rebaseline` and `fleetctl.py account rebaseline` are the three
doors. It is **idempotent** — recomputed at the current baseline and shifted by the
remainder, so running it twice does not double the offset. `system_reset` now does it
automatically, reading each account's last `reconciliation` row **before** the table is
deleted, so the condition cannot recur.

**It is deliberately not folded into `starting_balance`, and that is the whole reason it is
a separate column.** That number is what `fleet.headroom` measures the profit target and the
fail line from, so quieting an alert through it would move the two lines the firm actually
judges the account on — an evaluation marked passed or dead at a balance invented to stop a
warning. `checks/controlcheck.py` asserts `starting_balance` is untouched, that the offset
does not double, and that an account which has never reconciled is *refused*: there is no
broker figure to accept, and inventing one is the failure this whole file exists to prevent.

What it buys is the **next** divergence — a close never recorded, a hand-placed trade, an EA
sizing wrong. Those are what `recon_drift` is for, and they are invisible underneath a
permanent one.

**A TELEMETRY POST IS A SERIES, NOT A HEARTBEAT LOG, and both tables were writing one row
per post.** The slave EA syncs every 10 timer ticks at 500 ms — one `/slaves/sync` every 5
seconds per terminal — and the handler wrote an `account_snapshot` row **and** a
`reconciliation` row unconditionally. Five terminals is **86,400 rows a day in each table**.
Measured on the live fleet: 69,785 reconciliation rows, every one `verdict='match'`, and per
account ~14,000 rows carrying **one** distinct `(our_balance, broker_balance, our_open_count,
broker_open_count)` tuple. Fourteen thousand copies of one fact.

**The comparison was never the problem and has not changed.** Every sync IS the broker's own
report, which is exactly what lets `check_limits`, the orphan detector and the stale-node
check run with no polling loop anywhere. `safety._record_reconciliation` and
`executions.snapshot` now decide only whether to *write it down*: a row when the verdict
changes, when the open or orphan counts move, when either balance moves by a cent, or when
nothing has been written for the heartbeat interval (300 s). Down from 86,400 a day to
roughly 1,500.

Four consequences worth knowing:

- **The first reconciliation after a process start is ALWAYS written.**
  `safety.reconciled_since_boot` reads this table to decide whether an account may be routed
  to at all, so a suppressed unchanged row would be a *retention change silently becoming a
  routing change* — a fleet that quietly refuses to trade, which is the worst shape a failure
  here can take.
- **A cent, not an epsilon.** Balances arrive already rounded to the broker's precision, but
  `expected_balance` sums every close and can differ from itself in the last bit, and a
  change-gated table that fires on floating-point noise is a per-sync table again.
- **`account_snapshot`'s stated purpose survives intact.** It exists so "a drawdown breach
  that lasted ninety seconds and recovered leaves a trace" — that *is* a change, twice, so it
  is exactly what the gate keeps. What it drops is the horizontal line between them.
- **`reconciliation` had no retention at all, and that was the actual bug.**
  `executions.maybe_prune` deleted from `account_snapshot` and said "only `account_snapshot`
  is pruned" as though that were a considered scope — the considered part is that
  *executions and closes* stay out, because they are the record the ROI is measured against.
  A table of the same shape, written on the same request, at the same rate, was simply
  missed. `PRUNABLE` now names both, `RECON_RETENTION_DAYS` is 90 against the snapshots' 7,
  and `PRUNE_BATCH` went from 5,000 to 20,000 — at five terminals the old cap was deleting
  5,000 an hour against 3,600 arriving, a 1.4× margin that is not a retention policy.

**And the WAL was bigger than the database.** 69.7 MB of log against 21.8 MB of live data in
a 66.9 MB file (11,013 of 16,336 pages on the freelist, left by a reset — SQLite never
returns those to the OS without `VACUUM`). Nothing was wrong with the writes: `db.py` keeps
one connection per thread open for the life of the process, and at ~20 requests a second a
read snapshot is open almost every instant, so the auto-checkpointer copies pages into the
main file but never gets the quiet moment it needs to *reset* the log. `_connect` now sets
`PRAGMA journal_size_limit` (8 MB, twice the 1000-page checkpoint threshold), so the first
checkpoint that does get a clear run truncates it instead of letting the file ratchet up.

`checks/controlcheck.py` asserts twelve identical syncs write no row, that such a sync still
comes back carrying its verdict, that a moved balance and an appearing position each write
exactly one, and that `PRUNABLE` holds the two series tables and not the record.

**A pass issues a NEW broker account; only `account_id` survives it.** That id is ours and
is what carries a seat, a tenancy history and a balance curve across three sets of broker
books — so the login has to move with the promotion or the terminal on that seat is
reporting an account we no longer trade. `control.promote` takes `login`/`server`
(optional: the email announcing the pass and the one carrying the credentials do not
always arrive together) and `control.account_credentials` sets or corrects them later,
with the old value in the audit log. Surfaced in all three places: `promote --login`,
`account credentials`, `POST /control/accounts/{id}/credentials`, and the fleet table's
`login` button.

**The rehearsal CYCLE is what `checks/controlcheck.py` asserts, not one rehearsal.** Both
bugs in this area only appear on the second run: `rehearse.clear()` left `phase_transition`
rows behind, and since `at_seq` is a signal number a stale promotion was re-drawn on
whatever trade later occupied that seq — a losing cell wearing "Passed to the next level",
and an account that had apparently cleared Phase 1 five times. A single fresh rehearsal
passes every check; run → reset → run is what the operator actually does. The clear is
scoped to `confirmed_by='rehearsal'`, so a pass an operator recorded by hand survives it.
Note the section has to lift `min_trading_days` first: a rehearsal stamps every trade with
the same timestamp, so under that gate nothing is ever promoted and the assertions pass by
having nothing to look at.

## The channel (`tradesync/live/notify.py`)

**THE ALERT WAS RAISED AND THERE WAS NOWHERE FOR IT TO GO — live schema v19 adds
`notification` and six `fleet_policy` columns.** On 26 August `orphan_unmapped`
fired at 00:20:05, five seconds after the first bad fill, and was re-raised 27
times over 96 minutes before the stop-out. `notify.send` pushed it once, on a
daemon thread, and then never again — so the channel could only ever say that
things had got *worse*, never that they had stayed that way, and one message
followed by silence is indistinguishable from a condition that fixed itself.

**Two topics in one supergroup, and the split is the whole design.** `activity`
carries trades, closes, promotions, seat changes, cash and the daily report and
is *designed to be muted*; `alerts` carries breaches, orphans, drift, stale
terminals, the kill switch and news flattens and is not. A channel that fires on
every normal event is a channel you mute, and adding a chatty trade feed to the
destination that already went unread would have recreated 26 August with more
steps. One supergroup with Forum topics means **one `chat_id`, one bot token, one
permission surface** — Telegram mutes a topic, not a chat — where two chats would
be two secrets in `tradesync.env` and two chances for one to be misconfigured
silently. The topic is just where the severity lands: `message_thread_id`.

**`/control/notify/*`, never `/telegram/*`.** That prefix is already an INBOUND
signal source (`/telegram/signal`, `/telegram/pending`, `/telegram/force_entry`)
that feeds trades *into* the copier and is loopback-only. Everything here is
outbound and sits behind the dashboard key; reusing the word would put "a trade
arrived" and "we announced a trade" on one prefix across two auth boundaries.

**The request path only ENQUEUES.** Five terminals poll every 500 ms and nothing
on that path may make an outbound HTTPS call — the same rule `news.py` follows,
and for the same reason. A hook costs one INSERT in the transaction it is already
in; a single worker thread (`notify.start()`, from `api.py` at import) owns the
wire. **One worker, not one thread per push**: the version this replaces spawned
a daemon thread per message, which with three alerts a year is fine and with a
trade feed delivers *out of order* — "closed" arriving before "opened". One
thread draining one queue gives ordering and rate limiting for free.

**`dedupe_key` is UNIQUE, and that is the idempotency.** `signal:412` is one
message for the life of that trade however many times the hook fires and however
many times the process restarts mid-send. A second enqueue on a live key is an
**edit**: the body is replaced, the row returns to `queued`, and the worker
resolves it against `message_id` into `editMessageText`. A Telegram edit does not
re-notify, which is exactly what is wanted — one buzz when the trade opens, and
then the message quietly becomes the live record of it. **Two pushes per trade,
the open and the close, is the whole cost of the feed**, against sixteen events
for one master signal fanning out to five decisions, five fills and five closes.

Four columns carry the rest of it, and two are not in the original sketch:

- **`queued_at` is the coalescing clock and is NOT `created_at`.** It moves every
  time the body is rewritten, so the window is measured on the current *text*
  rather than on the row — which is what turns five fills arriving over two
  seconds into one edit instead of one edit per fill.
- **`reply_to_key` is stored and `reply_to` is resolved at SEND time.** The
  parent is usually still queued when the child is written — a halt and its
  resume, an alert and its escalation — so resolving the id at enqueue time left
  every thread flat. `checks/controlcheck.py` asserts both halves.
- `pin` exists because the halt message is pinned and the resume unpins it.
- `escalate_at` is the missing half above: an uncleared `critical` re-pushes at
  15 / 60 / 240 minutes as a reply on its own thread. `warn` never escalates.
  **The clear is also a message**, threaded under the original, because an alert
  that closes in silence leaves a channel that can only report deterioration.

**Unconfigured is visible, not silent.** With no bot token the rows are still
written, with `state='dropped'`, so you can read what would have gone out before
turning it on; `/health` reports `notify: unconfigured`, which is a state and not
a failure. A `failed` row makes it `degraded` — the failure mode that matters is
the quiet one, where the fleet keeps trading and the announcements stop.

**A bounded failure is bounded.** 403 (bot removed), 401 (revoked token) and 400
(a message that cannot render) stop at once and rest as `failed`; anything else
retries five times with the attempt count on the row. **A later hook does not
quietly requeue a failed row** — retrying a removed bot on every fill is how a
notification system becomes a busy loop — so `retry failed` on the page (and
`control.notify_retry`) is an act. 429 honours `retry_after` exactly, and the
token bucket sits at 15/min under Telegram's ~20/min group ceiling so it should
never be reached; on overflow the non-critical tail **collapses into one "… and N
more" line** rather than queueing a backlog that arrives ten minutes late and
describes a market that has moved. The outbox is bounded at 500 rows and drops
the oldest `info` first; `critical` is never dropped for depth.

**TWO PROCESSES DRAIN THIS OUTBOX AND NEITHER OWNED A ROW.** The API's worker
thread runs every second for the life of the process; `tradesync-digest.timer`
fires `fleetctl notify digest` hourly, and that command enqueues **and drains**
in a process of its own. Both selected the same `queued` rows, both put them on
the wire, and whichever finished last wrote its outcome over the other's.
Measured on 31 August: the timer's run reported `2 message(s) delivered` at
00:02:14 and exited while the worker was already ten seconds into sending the
same two. The worker's copy of the weekly report timed out and stamped `failed`
over a row that held a `message_id` and a `sent_at` — **a delivered message
reported as a failure**, which is what put DEGRADED on the page. The badge said
the channel had stopped talking at the moment it was in fact talking fine.

**No duplicate actually reached the group, and that was luck rather than
design.** Probing the chat for message ids 14–20 (`editMessageReplyMarkup`
with no markup — it answers *not modified* for a message that exists and *not
found* for one that does not, and changes nothing either way) returned exactly
three: the earlier cleared alert, the weekly report and the daily one. The
racing send was spared only because it timed out. On a healthy network both
drainers would have succeeded and the group would have held two copies of each
report, with one `message_id` recorded — the state `dedupe_key` cannot repair,
because by then the send has already happened.

`_claim` is the fix and it is a **compare-and-swap on `queued_at`** — the value
read is the value required, and moving it `LEASE_SECONDS` into the future takes
the row out of every other drainer's SELECT. No new column and no new state,
because `queued_at` already means *"do not send before this time"* in both of
its jobs: the coalescing window and now the lease. A process that dies mid-send
loses the lease, not the message. Note the token bucket is per-process
(`_sent_at` is module state), so two drainers also each believed they had the
full 15/min — one owner per row is what makes that figure mean anything.

**A RETRY BUDGET IS A COUNT AND A CLOCK, AND IT ONLY EVER HAD THE COUNT.**
`MAX_ATTEMPTS = 5` against a one-second worker loop spans under a minute, so
the same TLS handshake outage that caused the above consumed the entire budget
inside itself — the daily report survived on its fifth and last attempt, purely
by luck of the ordering. `BACKOFF_SECONDS = (5, 30, 120, 600)` is written onto
`queued_at` on a transient failure, so a row rides out roughly twelve minutes
rather than fifty seconds. A handshake timeout is the textbook transient
failure and was being spent at the rate of a refused connection.

**AND `drain` COUNTED THE ROWS IT PICKED UP, NOT THE ONES THAT WENT.** `_tick`
returned `len(head)`, so `fleetctl notify digest` printed *"2 message(s)
delivered"* on the night one of the two had just timed out — a false success on
the one line an operator reads to find out whether the report went out. That
line is also what made the outage look like a clean run in the journal.
`_deliver` now returns whether it delivered and `_tick` sums it.

**A NO-OP EDIT IS A SUCCESS, AND TELEGRAM REPORTS IT AS A 400.** `retry
failed`, a second drainer and a catch-up after a restart all re-send a body
that has not changed; `Bad Request: message is not modified` is the answer, and
reading it as a bounded 400 would retire a message sitting correct and complete
in the group. It is matched on the description and returned as `ok`.

**Nothing raises.** Every entry point swallows its own exceptions: the `alert`
row, the `execution` and the `audit_log` entry are the record, and this is the
announcement. A notification bug must not be able to fail a trade.

**No dashboard key ever reaches a message.** Every "open in dashboard" is
`TRADESYNC_DASHBOARD_URL` plus a fragment and the browser authenticates as it always
has. A Telegram group is a place messages get forwarded out of, and the dashboard
key halts the fleet and resets the database — the whole reason it is separate
from the master key is that it has no business anywhere casual. The page reports
*whether* each secret is set and never what it is.

**The hook for every lifecycle event is `safety.audit`, not fourteen call sites
in `control.py`.** Every one of those operations already writes an audit row
carrying the actor, the subject and the before/after — which *is* the message —
so hanging the announcement off the one chokepoint means a fifteenth operation
cannot ship without one. `notify.AUDIT_EVENTS` still decides which are worth a
message, because auto-announcing every internal write is how the channel becomes
the thing it exists to avoid. `cash_add` writes no audit row (it *is* the record)
and is hooked directly, with `bankroll.available` — the budget, not the
strategy's `net` — on the line under the movement. `halt` and `unhalt` are
audited like everything else and are deliberately **absent** from the table: the
switch has its own format carrying **both of its lists**, and it is posted from
`control.halt` where those lists exist. *"The system is halted" must never be
read as "I am flat"*, and a channel printing only the withdrawal count would
teach exactly that misreading.

**A lock draws red on Alerts and a target lock draws green on Activity** — the
same split `safety.TARGET_LOCK_REASON` already forces on the fleet table. One red
word for two opposite meanings is how you learn to ignore the one that matters.

**`computed_volume` is RISK IN ACCOUNT CURRENCY, not lots**, and the design
sketch said otherwise. Rendering it as a lot size printed *"3,740.75 lots"* on a
fleet that traded 6.6 — turning it into lots needs the symbol's contract specs
and only the terminal has those. The signal message therefore shows what is
actually known at the time: the risk the router sent, until a fill reports the
size it became. Caught by rendering it against the real record and looking, which
is the only way anything in this file's chart sections was ever caught.

Three more rules the messages keep:

- **A close is posted when the LAST leg closes, not the first.** A partial close
  is not a close and neither is one account out of four; `cancelled` executions
  are absent, because v14 means "placed, never filled".
- **An inferred close is marked `≈`.** Commission and swap are unknown on those
  rows and the number is approximate; the channel does not launder that.
- **⏳ means "not yet a trade", not "was placed as an order".** `signal.kind`
  stays `pending` for the life of the row, so keying the icon off it drew a
  filled limit as still resting, next to the seq it could only have got by
  filling. `seq IS NULL` is the actual question.

**The settings live on `fleet_policy`, not in `defaults.yaml`**, for the reason
the news ones do: the simulator has no Telegram, no clock and no group to post
to, and a config field the engine never reads is the inert-parameter debt this
repo has already paid off once. `checks/parity.py` asserts no `notify_*` field
reaches `tradesync/models/config.py`, and `LIVE_POLICY_COLUMNS` carries them across
every policy supersede — which is the bug that list was created for.
`notify_digest_hour_utc` is **-1 for "follow the firm"** where the sketch said
NULL, because `_carry_live_columns` reads "what was asked, else what is in force,
else the documented default": a NULL in force falls through to the default on
every supersede, so the setting could never be *held*.

**The daily report goes at the firm's own reset hour**, the boundary
`fleet.trading_day()` uses everywhere else, so the day in the report is the day
the firm is judging you on. `tradesync-digest.timer` fires **hourly** and
`notify.digest_due` decides — a fixed `OnCalendar` would hard-code the reset hour
into a unit file, where changing it means a redeploy, and the policy already
answers that question. It reports the day that just **ended**: at the reset hour
`trading_day(now)` has already rolled. Five blocks in the order you would ask the
questions — what happened, where that leaves the accounts, can I afford another
one, is anything broken, what is coming — every figure an existing engine call.
**Open legs are stated separately and never folded into `net`**, or the same
money is counted twice, and **HEALTH is always printed including when it is all
green**, because a section that only appears when something is wrong cannot
distinguish "nothing wrong" from "the check did not run". It counts **bound**
slaves: an unbound leftover node made a healthy five read as "0 of 6". The weekly
variant rides the same timer on Sunday — same code, wider range.

**`notification` is on the reset's MOVING side and is in `executions.PRUNABLE`.**
Both were nearly missed and both matter: `dedupe_key` is `signal:{signal_id}` and
the ids restart with the record, so an outbox left standing after a
`system_reset` means the first signal of the new record finds a row already
`sent` and the channel **edits a message about a trade that no longer exists**
into a description of one that does. `checks/controlcheck.py` now asserts that
every table the schema creates has a place in the reset plan. The retention is 90
days beside `reconciliation` — at ~15 rows a day it will never be the reason a
prune runs, and naming it now is cheaper than finding it later, which is exactly
what `reconciliation` reaching 69,785 rows cost.

**It is outbound only, and that is a boundary rather than an omission.** No
webhook, no bot commands, no `/halt` from your phone. A bot that can act on the
fleet is a fourth control surface with the weakest auth model in the system —
group membership — sitting beside three that took real thought, and the kill
switch already has three doors.

Secrets in `tradesync.env`, all yours to mint: `TRADESYNC_TELEGRAM_BOT_TOKEN`,
`TRADESYNC_TELEGRAM_CHAT_ID`, and **a thread id per topic** —
`TRADESYNC_TELEGRAM_ALERT_THREAD` and `TRADESYNC_TELEGRAM_ACTIVITY_THREAD`. The first cut
named only the Alerts one and let Activity fall to the group's general thread,
which is right for a group with ONE topic and wrong the moment someone builds
the two this design describes: every trade message would land in *General* with
an empty *Activity* topic sitting above it. Unset is still
degraded-but-working — that topic's messages go to the general thread. `TRADESYNC_DASHBOARD_URL` is the plain domain for the links.
`TRADESYNC_NOTIFY_MIN_SEVERITY` is gone: it could not be changed without restarting the
API, which is the half-shipping the **🔔 Channel** tab exists to end — the six
settings, a test send, a retry, and the last fifty messages with their state.
`fleetctl.py notify list|settings|test|drain|digest` is the same surface from a
terminal, **pure ASCII** like the news section, because a Windows console is
cp1252 and the one command an operator reaches for when the channel looks wrong
must not die on its own output.

## The watchdog (`notify._watch`)

**THE CHECK THAT NOTICES TERMINALS GOING QUIET WAS DRIVEN BY TERMINALS NOT
BEING QUIET.** `safety.check_stale_nodes` had exactly one caller — inside
`/slaves/sync`. So it ran on every telemetry post and never once when it
mattered: when all six terminals stopped, nothing called it, and the page read
`critical_alerts: 0` with an empty alert list while the fleet was dead. A guard
whose trigger is the thing it guards against is not a guard.

Measured on 1 September. `unattended-upgrades` ran at ~06:03 UTC and
`needrestart` mass-restarted services, cycling `mt5-display` / `mt5-fleet` /
`mt5-view` three times in six minutes. On the last start each terminal loaded
the EA and then aborted its initialisation — `initializing of Trade_S
(XAUUSD,H1) failed with code 0 (symbol synchronization timeout)`, then `expert
Trade_S removed`, on all five between 06:17:55 and 06:18:20. **A removed expert
never retries and nothing re-attaches it**, so five terminals sat logged in,
connected and idle for nine hours. No alert, no message, nothing on the page.

`notify._loop` already ticks every second, so the sweep costs one indexed query
a minute and no new thread. Three rules it keeps:

- **The worker starts even with no bot token**, and it used to refuse to. The
  thread has two jobs now, and gating the whole loop on Telegram being
  configured would make the fleet's only heartbeat check a feature of the
  notifier rather than of the box.
- **Only pure observation belongs here.** `systemic_halt_check` is deliberately
  *not* on the clock: it can trip the fleet halt, and a halt fired at three in
  the morning because the terminals are legitimately off is a decision this loop
  is not entitled to make.
- **The master is included, and it was the one node excluded.** The filter was
  `account_id IS NOT NULL`, and a master is unbound by design — `bind_node`
  refuses one — so the single node whose silence means *nothing trades at all*
  was invisible to it. An unbound *slave* is still skipped: that is a leftover,
  not a terminal anyone is waiting on.

**Two supervision gaps the same morning exposed, neither of them code in this
repo.** `/usr/local/bin/mt5` has `ALL='1 2 3 4 5'`, so `mt5-fleet.service` never
managed `MT5-M` — the five slaves came back and the signal source did not.
And `MT5-M` had no `startup.ini`, which is the file the slaves have carried
since the day a hand-attached EA was lost to a kill; without it the master
terminal comes back **idle**, with every slave below it reading perfectly
healthy. It has one now.

## The terminals (`tradesync/live/mt5.sh`)

**THE FLEET DIED TWICE IN TWO DAYS AT WHAT LOOKED LIKE A SPECIFIC TIME AND WAS
NOT.** `apt-daily-upgrade.timer` is Ubuntu stock: `OnCalendar=*-*-* 6:00` with
`RandomizedDelaySec=60m`. One job, a different random offset each morning --
**06:03 on 1 September, 06:53 on 2 September**. It installs a library,
`needrestart` restarts every service using it, and that swept up
`mt5-display` / `mt5-fleet` / `mt5-view`. Four separate faults followed from
that one trigger, and each is now fixed in a different place:

- **The expert is dropped and never re-attached.** Each terminal came back and
  aborted its init with `symbol synchronization timeout`, then `expert Trade_S
  removed` -- all five within 25 seconds of each other. **A removed expert
  never retries.** The process is up, the broker is connected, the window is
  there, and nothing is copied. This is the failure mode to keep in mind: every
  outward sign reads healthy.
- **The master was outside the launcher.** `ALL='1 2 3 4 5'` never held `M`, so
  systemd restarted the five slaves and not the thing that feeds them. It is
  `'1 2 3 4 5 M'` now.
- **The login was lost.** MT5 persists credentials on a CLEAN exit, and the X
  server being pulled out from under Wine is not one -- so the terminals came
  back sitting on a password dialog. `[Common] Login/Password/Server` in
  `startup.ini` removes the dependency on a graceful shutdown entirely.
- **`needrestart` may no longer restart anything here.**
  `/etc/needrestart/conf.d/90-tradesync-fleet.conf` sets `restart = "l"` and pins
  `mt5-*`, `tradesync` and `xrdp` to 0. Upgrades still install; nothing bounces
  itself.

**One chart per launch, and it used to be one MORE every launch.** `[StartUp]`
opens a *new* chart each start and MT5 saves the profile, so the count grew by
one per restart -- measured at `chart01..chart11`, eleven identical XAUUSD,H1
tabs on every slave. Untidy is the least of it: with eleven charts it is not
visible which one carries the EA, and once the expert is dropped the remaining
ten look exactly the same. `clean_profile` empties
`MQL5/Profiles/Charts/Default` before every launch, so the launcher owns the
chart set and every start is identical. A chart holds nothing that matters --
the EA's state is in global variables and the backend.

**`mt5 ea` exists because the truth was only in a UTF-16 log.** `status`
answers "is the process up", which was *yes* through both outages. Note the
`tr -d '\r'` in it is load-bearing: converted lines keep their CRLF, so every
end-of-line pattern silently fails without it -- the first version of this
command reported "no expert loaded today" for terminals whose logs plainly said
otherwise.

### Chart templates (`mt5 savetemplate`)

**`[StartUp]` ATTACHES EXACTLY ONE EXPERT, AND THE MASTER NEEDS TWO.** `Trade_M`
on XAUUSD H1 publishes the signals; `SessionsStrategy` on XAUUSD M2 is the
thing that *produces* them. Only the first is expressible in `startup.ini`, so
the second was being re-attached by hand after every restart — and once
`clean_profile` existed it was being wiped by us on every launch as well.

A template is the chart set the launcher restores after wiping:
`/opt/tradesync/mt5-templates/<N>/*.chr`, copied in before each start. So a
launch is `[StartUp]`'s one chart **plus** whatever the template holds, and the
result is identical every time.

**MT5 serialises a chart — expert, inputs, objects — only when it EXITS**, which
is exactly why nothing had ever captured it. `mt5 savetemplate N` stops the
terminal, takes what it wrote, and starts it again if it was running. Attach or
re-tune an expert in the GUI, run that once, and every future start comes back
with it. The saved file is real MT5 output, never hand-written: a `.chr` is
UTF-16 with an `<expert>` block, and guessing at that format would break the
profile in a way that reads as "the EA just isn't there".

The template lives outside the deployed package, so a redeploy cannot take it.

**`mt5 ea` reports EVERY expert, not the last log line.** The master runs two,
and a check that reads only the most recent event would call the terminal
healthy while one of them was gone — which is the precise shape of the failure
the command exists to find.

### Auto-heal (`mt5 heal`, `tradesync-heal.timer`)

`safety.check_stale_nodes` says a terminal has gone silent within a minute;
this is what does something about it. Every two minutes, for each terminal, it
resolves the node id **from the preset the EA is actually launched with** --
never from a second list here, because a list that drifts heals the wrong
terminal -- and restarts it if it has stopped reporting. Four guards, and the
first is the one that makes it safe to run unattended:

- **It never restarts a terminal whose account holds a position.** Reconnecting
  is cheap when the account is flat and is not when it is not. A stale terminal
  with something open is a human's problem, and the alert for it is already
  raised.
- **`HEAL_STALE_SECONDS` (240) is well past `node_stale_seconds`**, so a slow
  poll is never mistaken for a fault.
- **`HEAL_COOLDOWN_SECONDS` (900)** -- one restart per terminal per 15 minutes,
  so a terminal that cannot come back does not become a restart loop.
- **`touch /opt/tradesync/no-heal`** stops it dead, for when a human is working
  on the box.

`HEAL_DRY=1 HEAL_STALE_SECONDS=1 mt5 heal` prints the decision for every
terminal and changes nothing -- a watchdog that restarts live trading terminals
has to be provable without restarting a live trading terminal.

**The password is typed with `mt5 setpass N` and never appears anywhere else.**
It is read without echo, written straight into a root-owned `chmod 600`
`startup.ini`, and never passed as an argument -- arguments are visible in
`ps`. Regenerating the ini files preserves whatever password is already in
them.

**`deploy.sh` installs the launcher, the heal timer and the needrestart guard**,
because `mt5.sh` shipped in the package and was copied to `/usr/local/bin` by
hand -- so a rebuilt box came up with whatever was there before, including,
twice, an `ALL` line with no master in it.

## The run ledger (`tradesync/store/ledger.py`)

SQLite sits **at the boundary, not in the hot loop**. The engine computes in memory (pandas over ~10k events beats a round trip through SQL); a finished run is persisted in one transaction on demand from the header's 💾 Runs view, or per iteration if "Save each run to the ledger" is ticked before a Multi-Sim.

**The reason it exists is `run.source` (`'sim' | 'live'`).** One schema for simulated and real rows means the same charts render either, so a live fleet can start writing here without changing anything downstream.

- **Column DDL is generated from the models' dataclasses** (`_columns()`), so the tables cannot drift from the model. `trade_event`, `cash_event`, `equity_event` and `account` all carry a nullable `ts` the simulator never fills; a live feed has real timestamps and adding it now avoids a migration later.
- **`PRAGMA user_version` holds the schema version; `RunStore.MIGRATIONS` upgrades in order** and an unbridgeable gap raises `SchemaVersionError` rather than writing mixed-shape rows. Currently **v5**: v1→v2 renamed `account.stream_offset` to `rotation_offset`; v2→v3 added `account.purchased_step`; v3→v4 added `account.seat` and the `occupancy` table; v4→v5 renames `occupancy.tier` to `occupancy.phase` and adds `occupancy.start_step`, backfilled to `from_step` (a pre-v5 run laddered nothing outside P1, so "started when seated" is what actually happened). Add a migration whenever the dataclasses change.
- **Occupancy is stored, not re-derived.** A seat's history across levels cannot be recovered from the trade log, and the calendar draws one row per seat, so a run loaded from SQLite would otherwise render a different chart than the live one. `checks/store.py` asserts the calendar frames come back byte-identical. A run stored before v4 has no occupancy rows and degrades to an empty calendar — its trade log, funnel and equity views are unaffected.
- **`_config_from_json` fills fields the model has gained since the run was stored** rather than raising, and reports them as `<name> (defaulted)` in `meta["unknown_config_fields"]`. Refusing to open an older run teaches nobody anything; silently pretending it was run at today's defaults would be worse.
- **`RunView` subclasses `Simulator` deliberately.** Every `get_*` derivation then works on a stored run *exactly* as on a live one — verified byte-identical for the trade frame, calendar (seating and cells), ladder, funnel, step slice, per-level duty and diagnostics. It has no market stream and no pipeline, so `step()` / `run_all()` raise, and it carries `read_only = True`.
- **Guard on `getattr(sim, "read_only", False)`, never `isinstance`.** Under some entry points the engine module can load twice and an isinstance check silently returns False for a genuine `RunView`.
- The DB path is `simulator.db`, overridable with `TRADESYNC_SIM_DB` (which is how the check harness keeps it out of the repo). It is gitignored.

## The profiles are the field guide's five archetypes

`tradesync/config/profiles/` holds the guide's p4 traders, **calibrated by search rather than by hand**. `checks/doctrine.py` §3 asserts the measurement on every run:

| profile | guide WR | measured WR | guide net | measured R/trade | nominal `win_prob` |
|---|---|---|---|---|---|
| rocket | 31% | 0.310 | −5% | **−0.049** | 0.2813 |
| grinder | 39% | 0.389 | +2% | +0.019 | 0.3661 |
| flatline | 37% | 0.369 | 0% | **−0.002** | 0.3453 |
| bleeder | 43% | 0.429 | −12% | **−0.123** | 0.4068 |
| climber | 38% | 0.380 | +5% | +0.049 | 0.3573 |

**Three of the five are genuinely negative-expectancy**, which is what makes the central claim testable at all. The default profile is `bleeder` — the guide's losing trader.

**Nominal is not realized, and that is the whole reason `ops/calibrate_profiles.py` exists.** `win_prob` passes through a regime shift, a shared shock and a sigmoid before it becomes an outcome (bleeder: nominal 0.407 → realized 0.430), and `rr_mean` is the centre of a clipped lognormal, not the mean of the winners it produces. Feeding the guide's numbers in *directly* gives something else entirely — which is exactly how the previous five profiles ended up positive-EV while calling themselves losers. Re-run the tool rather than editing the YAML by hand; `calibrated: true` is meant to mean a measurement.

The superseded profiles live in `tradesync/config/profiles/legacy/` as `v1_*`. They still load — a stored run naming one must still open — but `presets.profile_names()` hides them unless asked. `checks/common.run_legacy()` reproduces the old settings wholesale.

**`ops/calibrate_live.py` solves a profile from the operator's own record**, which is
the point of Phase 6: the trader the model runs stops being one of the guide's five
illustrations and becomes a measurement of you. It reads the trade copier's database,
takes the **master's signals deduplicated across the fleet** (one signal is one trade the
trader took, however many accounts copied it — averaging over executions would weight a
signal by how many accounts happened to be on duty, which is a property of the rotation
and not of the trader), and runs the same bisection `calibrate_profiles.py` uses.

Two guards, both of which exist because a profile that *looks* measured but is not is
worse than an archetype that admits what it is:

- **It refuses under 200 trades** unless you pass `--force`, and prints the Wilson 95%
  interval either way. Below that the interval is wider than the spread between the
  guide's own archetypes.
- **It uses `close_source='reported'` by default.** An inferred close carries no
  commission and no swap, so including it biases R upward by exactly the cost of trading.
  The report says what share of the sample is exact.

**A note on which "realized R" you are reading.** Calibration measures the *trade stream*: one account, every trade, no rotation — the trader's own record, which is what the guide's "net return" describes. `get_diagnostics()["realized_r_per_trade"]` is *fleet-weighted* and will differ, because accounts are promoted out of winning streaks and blow out of losing ones. Neither is wrong; they answer different questions.

## Model mechanics that are easy to get wrong

- **Percent vs fraction.** Every `*_pct` config field is a whole-number percent (`2.0` = 2%) and is divided by 100 at the point of use. `AccountState.max_drawdown_pct` is the exception — it's a fraction, and the dashboard multiplies by 100 for display.
- **`loss_risk_multiplier` applies to eval phases only.** Funded accounts always use flat `funded_risk_pct`. Both are then clipped to `max_risk_pct`.
- **Balance resets on every phase transition.** Passing P1 resets balance to `starting_balance`; passing P2 resets `starting_balance` *and* balance to `funded_start_balance`. Peak/trough reset too, so drawdown is measured per-phase, not lifetime.
- **Payout locking is the compounding mechanic.** When a funded balance exceeds `starting_balance * (1 + funded_lock_pct/100)`, the excess — times `funded_profit_split_pct/100` — is added to `locked_payout_total` **and** to `bankroll` (which then funds more eval fees). Under `profit_reset_after_lock=True` (the default) the account resets and keeps trading; otherwise it moves to `completed`.
- **`funded_profit_split_pct` defaults to 100, which is not realistic and is deliberate.** Real firms pay 80–90%, but the guide's headline figures ($3,000 per 3% lock on $100K) are gross, so 100 is what reproduces them. Set it to 80–90 to see the architecture net of the split. This is the largest single unmodelled term in the guide's own arithmetic — its declining trader is quoted at 30 locks *and* +$14,760, which do not reconcile at $3,000 a lock under any split.
- **`net_equity = bankroll + locked_payout_total` double-counts each payout**, since the payout was already added to `bankroll`. Both drivers do this consistently so cross-run comparisons stay valid, but the headline number is not a real cash figure. Don't "fix" this without checking downstream metrics (`roi_pct`, the MC distributions, the equity plots).
- **Reproducibility.** The CLI seeds off `--seed`; Monte Carlo uses `seed_offset=10_000 + run_idx` and the sweep derives offsets from the grid point. The dashboard's reset deliberately uses `random.randint(1, 999999)`, so interactive runs are *not* reproducible — only its "Run Multi-Sim" path uses the deterministic `seed_base + i`.

## The Funding Factory (`tradesync/live/hedger.py`, `factory.py`)

The other half of `tradesync/live/`, sharing this database and nothing else. Its full
reference, verified against the live box, is
[`docs/guide/funding_factory_reference.md`](docs/guide/funding_factory_reference.md). The
parts that bite:

**K is frozen for a stage, and it is the server's.** `K = sunk / (MLL% −
friction allowance)`, recomputed only at a stage boundary. The agent applies
`lots_per_prop_lot = K × 100 / starting_balance` and never derives a size. Over-
hedging is the dangerous direction: a full max-loss would then pay out MORE
than was sunk, which makes failing the challenge profitable.

**The friction allowance is measured from the OUTCOME, not from the parts.**
`lambda_exec` is commission and swap; `lambda_basis` is the gap between the two
ENTRY fills. Neither prices the exit, which crosses the spread again. Measured
over six live stages the parts model allowed 0.23 points of the 9 and the hedge
paid 0.53 — a 94% recovery of an arithmetic that promises 100%, and −478.88 of
real money. `Friction.observe_stage_result` now asks what a settled stage
actually returned against what K promised, and `per_unit_k` takes the larger of
the two estimates. A stage with a REFUSAL is inadmissible: unhedged prop
movement sits in the denominator.

**`hedge_stage.hedge_pnl` is GROSS.** `exec_cost` is a separate column on the
same row. `fleet.bankroll` and `hedge_position` work in NET (`realised_pnl −
exec_cost`). Mixing the two conventions is a silent few percent.

**A fee is a bankroll expense, always.** Never the float, never refused for
being short, never refunded by deleting the lineage — a delete DETACHES the fee
rather than destroying it.

**The daily line is a price, not a distance.** The floor is `day_open −
allowance`, fixed when the day opens, so room is `mark − floor` and a banked
gain is extra room. `mark = min(balance, equity)`: a floating gain buys nothing.

**A balance cannot move without a trade.** `books_opened_at` plus
`fleet.books_are_unproven`: a snapshot that disagrees with freshly stated books
is the terminal still showing the PREVIOUS account, and the whole tick is
ignored — not just the anchor, because `peak_balance` and `max_drawdown_pct`
are MAX accumulators.

**An alert does not outlive its condition.** `hedge_ledger_drift` is RAISED only
when the hedge balance moved (the ledger/balance race fires any other trigger
on every settled trade) but CLEARED on any heartbeat, because the race can make
the two disagree and never agree.

---

## Multi-hedge: several prop accounts on one float

Built 1 Dec 2026. **The defaults turned it ON on 3 Dec 2026** (a saved policy
row always beats a default, so an existing box is unchanged); what is left of the plan is operational, not code. The four
planning documents are in `docs/plans/multi-hedge/`, and
`multi_hedge_build.md` carries a build-status table at the top.

**Three settings decide everything**, on the Factory policy form:

```
max_lineages          30    how many challenges may be hedged at once
allocator_enforce     1     refuses a lineage that does not fit; 0 is shadow
reservation_excursion 1.0   the reservation covers the PATH, not the endpoint
```

A second lineage needs all three of: the limit raised, the allocator
enforcing, and a float that is not already over-committed. `open_lineage`
checks them in that order and says which one refused.

**The allocator** (`factory.allocation`) is `K x span x excursion x (1 +
friction)` per lineage, summed. Four rules, each a way to get it wrong: the
span is what is LEFT to climb and is recomputed every heartbeat (pinning it
over-reserves 3x and starves the queue, which is F7); `usable_equity` is the
broker's own FREE MARGIN, never `order_calc_margin`, which is blind to this
broker's news cap; the friction is each lineage's own measured allowance,
charged gross (I10); and **an unknown float reads `over`**, so enforcement
refuses on missing data rather than assuming safety.

**The keyspace was the dangerous part and is done.** `hedge_position` is keyed
`(account_id, prop_ticket)` since **v47** — two firms' brokers number tickets
from their own counters, and under the old global key the second pair
overwrote the first, leaving one real hedge with no row and a funded account
reading as covered while naked. The owner column stays NULLABLE on purpose:
`delete_lineage` blanks it to keep a pair whose attempt was erased, and
`effectiveness` counts that money. Every lookup carries `account_id` and
compares with `IS`, not `=`; `checks/factorycheck.py` greps for one that does
not. `factory._pair_account` is the ONE path allowed to turn a bare ticket
into a lineage and refuses an ambiguous one.

**Agent side.** `hedger.mandates()` serves the set at `GET /factory/mandates`;
`MandateCache` keys one mandate per lineage and `for_lineage` returns **None
rather than falling back** — the fallback is the guess that makes F3 a
plausible, wrong K. `__main__.handle` swaps `role.mandate` per event in a
`finally`. **`lineage_id: auto` stands the role down once two lineages are
open**: it means "follow whatever is open", which is one answer for one
challenge and a coin toss for two. Pin every prop role.
`PairGuard.sweep` keeps a live set PER LINEAGE — one shared set meant two prop
roles would take turns CLOSING each other's hedges, because a pair absent from
the live set reads as abandoned.

**Reconciliation is the gate.** `factory.ledger_reconciliation` recomputes I1,
I5, I6 and I8 from the pair rows and `tradesync-recon.timer` runs it at 22:10
UTC, one verdict per day in `factory_recon` (**v48**). Phase 1 may not begin
until `readiness.recon_clean_days` reaches 14, and a MISSING day breaks the
streak as a drifting one does. **I8 must net off `runon_pnl`**: the stage books
the MIRROR and the pair row books the position, so a hedge left on its own
brackets differs by exactly that.

**The phase count is a property of the FIRM, not of the system.** A one-step
firm leaves `eval_p2_target_pct` empty (stored 0) and its ladder is eval1 ->
funded. `hedger.firm_phase_next` is the one place that decides;
`schema.PHASES` / `PHASE_NEXT` are the vocabulary's default chain. **Do NOT
fake a one-step firm with a zero-target eval2**: `start_stage` re-strikes K at
every boundary, so a phantom stage re-strikes it twice against a sunk cost
including a stage that never traded, the journey draws an empty panel, and
`effectiveness` books a free pass into the pass rate. See
`docs/plans/multi-hedge/phase_count_audit.md`.

**A refused hedge holds the prop account back** (`safety.REFUSAL_LOCK_REASON`,
decided 1 Dec). Whatever refused the mirror is still true for the next trade,
so announcing it and doing nothing means the second naked position arrives by
the same path. **It is an ENTRY gate and never an exit** — the third time that
line has had to be written here, after the signal TTL and the pending-order
race. Nothing lifts it automatically.

**A LOGIN IS IDENTITY; A LINEAGE CLAIM IS A GUESS.** A prop agent
stamps its events with the lineage its mandate names, and
`lineage_id: auto` means "follow whatever is open" -- which for an
agent whose own lineage has ENDED is a claim on somebody else's
ledger. Measured 2 Dec: the accounts had been added with placeholder
logins (`pending-1`, `pending-2`), so nothing tied a terminal to an
account; account 2 blew, its terminal kept reporting, `auto` resolved
to the only lineage still open, and `fleet.touch_account` wrote
98,624.40 over account 1's 99,001.00 every five seconds.
`peak_balance` and `max_drawdown_pct` are MAX accumulators, so it does
not wash out on the next tick. `factory._account_for_node` resolves
the account from the broker login the node reports against
`prop_account.broker_login` -- two facts, not an inference -- and the
lineage claim is only the fallback. A node reporting a login no
account claims raises `node_login_unknown`: that state is the bug
waiting to happen again, and the placeholder that caused it looked
purely cosmetic on the fleet table. `_resolve_lineage` also no longer
requires `closed_at IS NULL`: closed means the evaluation ended, not
that the row is gone, and its events still belong to it.

**`POST /factory/match` ANSWERS "WHICH CHALLENGE AM I", and the agent stops
guessing.** `factory.match_lineage` takes the login the terminal is really on:
a login on file beats a pinned number, which beats being the only one open; a
pin that does not exist never falls back onto another challenge. An agent told
no goes `muted` (publishes nothing) rather than have its events filed on
somebody else's lineage. `lineage_id: auto` is therefore right for every prop
role again, and the hedge is always `auto`. An older host answers 404 and the
old rules in `mandate.acquire` still apply.

**THE 3 DEC SWEEP: what still assumed one lineage.** The AGENT's `pair` table
is keyed `(prop_ticket, lineage_id)` now, as the server has been since v47, and
an event key gains `@lineage` only on a real clash (`Store.row_key`,
`factory._event_key`) so every stored key still matches its replays.
`PairGuard.sweep` judges a pair against ITS OWN lineage's snapshot time -- the
other account's newer snapshot used to count as proof and closed the hedge. A
close needs no mandate; only an entry does, and an unknown lineage is fetched
once before it is refused. `advance`, `graduate`, `edit` and `delete` refuse an
unnamed account while several are open (`_which_lineage`); the page always
names it. `preflight` has a row per open lineage (`max_loss:2`), matched to its
own agent by login (`_prop_lines`). In the window `_all_agents` is the ONE list
of what this machine runs; closing used to stop only the account on screen.
`tests/agent/test_two_accounts_one_hedge.py` drives the real hedge loop.

**A CHALLENGE IS BOUGHT WITH ITS LOGIN.** It was sent only when a VPS terminal
was picked in the same form, so everywhere else it took a second dialog. One
login is one OPEN account (`_login_problem`); a finished account's login may be
used again (`_release_login`), which is what a reset demo is, and every lookup
by login takes the open row first. Agents report `broker_server`, so nobody
types it. On the VPS each account has its own agent: `prop-N.yaml` under
`prop-hedge-prop@N`, chosen by `wiring.slot_for`. The page has no native
`confirm`/`prompt`: use `yes` / `askOne` / `ask`.

**A LINEAGE THAT ENDS BRINGS ITS COVER HOME.** `blow` settled the
ledger, retired it and closed the account while saying nothing to the
terminal, so the mirrors stayed open -- the stage booked
`hedge_pnl 0.00` and the journey read the full fee as the result of an
attempt whose cover was still floating. An open hedge on a dead
lineage is not a hedge: the prop account it offsets is gone, so it is
a naked position nobody is watching, and it holds the allocator's
reservation against the float and starves the next attempt.
`factory.settle_open_mirrors` requests a close for every unsettled
pair and is called from BOTH endings -- `graduate` needs it for a
stronger reason than `blow`, since hedging there is over by its own
definition. `pending` counts as unsettled: a resting mirror left armed
on a dead lineage is how a hedge fills for an account that no longer
exists. It never touches the prop leg.

**`pair_log` IS THE RECORD; `pairs` IS ONLY WHAT IS LIVE.** The Live
pairs table empties the moment a trade settles, so the one thing this
system does had nowhere it could be read back. The **Trade & hedge
history** panel draws one row per prop trade with ITS OWN mirror
beside it -- both tickets, both entries, the basis, the K it was sized
at, what the hedge returned and what it cost. A hedge P&L with no prop
trade next to it is a number nobody can check.

**THREE PARTS CAN BE STALE INDEPENDENTLY AND ALL THREE LOOK HEALTHY.**
The API serves old handlers, the browser holds an old `dashboard.js`,
the agent runs an old wheel -- and the page renders perfectly in every
case. An evening went into reading source that was already correct on
disk. `tradesync.live.build` gives the git commit (`+` when the tree
has edits it does not carry), falling back to the newest mtime where
there is no checkout; `/health` carries it, the page carries its own
stamp, and a mismatch puts a band across the top. It is computed ONCE
per process on purpose: a value that followed the files would let a
stale process claim to be fresh.

**The event cursor belongs to a CONTROL HOST, not to a role.** One
state directory serves every host an agent is pointed at, so a cursor
earned against production crossed into a rehearsal server and asked it
for events after 265579 when its newest was 2743 -- served an empty
list, for ever, while every surface read healthy. The host is in the
key, and `outbound` returns `latest` (its own high-water mark, which
`cursor` is not -- that echoes `since` back) so an agent ahead of the
host restarts at 0. An unattributable legacy cursor is never
inherited: re-reading is deduped by `note_inbound` and costs one pass,
while skipping is silent and permanent.

**Rehearsing it.** `docs/guide/local_multi_machine_test.md` and
`agents/test/README.md`: `desktop\Test Dashboard (new DB).bat` serves a new
empty database on port 8082 with its own key, and `desktop\Test Agents.bat`
runs the agents from `agents/test/*.yaml`. One MT5 **installation** per
account, not just one login -- `mt5.initialize(login=...)` SWITCHES the
terminal's account, so two agents on one path log each other out and it reads
as a flaky connection.

**ONE FACTORY ACCOUNT PER SIGNAL (v54, 8 Dec 2026).** `router.evaluate` used
to give every eligible factory account a `copy` verdict, so two lineages made
the copier copy-all -- the simulator's "copies = N", its worst case for a
shared float. `fleetroute.route_signal` now runs at the end of `evaluate`:
among the factory accounts that passed every safety gate, the routing rule
(`fleetrules`, all eight of the simulator's, parity-tested in
`test_fleet_parity.py`; adaptive / `tight_at` 1 by default since v57 -- at 3 the
fleet read as tight almost always) offers the signal
to the first that is FLAT and whose need for THIS signal (`K x (take + cost x
stake) + margin`, from the signal's own entry, stop and take profit) fits the
free float less every open trade's need. The rest become `factory_*` skips;
a signal nobody takes is a `factory_missed` row, and a fleet that cannot
trade at all raises `factory_deadlock` ("Float short: add $X"). One open
factory trade per symbol, never the opposite side at one firm.
`factory_route_mode` off / shadow / on is the switch. **Hand trades are never
refused**: the account card shows the next trade's need before it is placed.

**MONEY IS PRICED PER INSTRUMENT, NEVER AS GOLD (v58, 10 Dec 2026).** A
false "float short" came from pricing a USTEC trade with gold's 100 oz
contract. The agent reports `value_per_price` (`point_value / point`: account
money per 1.00 of price per lot, right in any quote currency -- a GBPJPY
contract is in yen) in the hedge heartbeat; `fleetroute.value_of` prices open
trades and costs from it (typed > reported > contract size > 100), and the
capacity check compares open NOTIONAL money against `equity x share /
hedge_capacity_excursion_pct`, not gold lots. Any new sizing or money formula
goes through `value_of` or stays contract-free like `fleetrules`' margin.

**A trailing line re-strikes K** (`hedger.restrike_check`, on every prop
snapshot, only when flat; `hedge_restrike` logs each one). The line type is
per phase on `firm` (`eval1_dd_kind` ...: static / eod / close / intraday).
The agent re-fetches a lineage's mandate after a prop close when the mandate
says `dynamic_k`, because an old K after a win is over-cover. The daily
reconciliation's I5 allows one extra K per applied re-strike.

**A payout that has not won everything back does not graduate**: the lineage
keeps its hedge and a new funded cycle is struck on what is still owed.

---

## Firm Lab (`hedge/firmlab.py`)

Judges a product BEFORE it is bought, off the live sizing rule:
`Q = size x split x funded MLL / (g x fee x PRODUCT(1 + g x target / MLL))`,
`g = (1 + f) / (1 - f)`. Q <= 1 can never pay; about 2 is where the payout fits
inside the funded loss limit. **The formula prices one clean run and can say
yes to a product that loses money**, so the verdict also needs the seeded
stress test, which charges friction per TRADE and lets accounts die trailing,
on time and after a climb. `tests/suites/test_firmlab.py` holds it to
`hedger.quote`, to the workbook, and to "a static death with no friction
returns everything". **Trailing is priced with the DYNAMIC K** (re-struck when the line
moves, so owed compounds `1 + g x d / room` per day) and is `dynamic`, never
`good`: the LIVE hedge still freezes K, and neither it nor the agent follows a
line that moves.
Profiles live in `firm_profile` (v52), kept by a reset.
**Its float is the CLEAN run** -- no friction, margin or buffer, the operator's
choice on 4 Dec; the stress percentiles sit beside it and are not in it.

## The hedge simulator (`docs/plans/research/`)

`hedge_engine.js` is the engine, `hedge_simulator.html` only draws it, and
`node hedge_report.js > hedge_results.md` writes every quoted figure. One mode: a
lineage is a fleet of one. `tests/suites/test_hedge_engine.py` runs it under node
and requires **Firm Lab, which is separate Python, to agree** -- change a rule in
one and that test fails until the other has it. At zero friction every chain of
every product must net exactly the cushion; if that breaks, stop.

## Known path debt

- **Streamlit version pin.** The installed Streamlit is 1.44.1, where `st.dataframe`/`st.plotly_chart` take `width` as an **integer pixel count**. Passing `width='stretch'` (1.49+ syntax) raises `TypeError: 'str' object cannot be interpreted as an integer`. Use `use_container_width=True` on this version.
- To smoke-test the dashboard without a browser, use `checks/app.py`, or Streamlit's harness directly — it executes the script and surfaces exceptions, which `curl`ing the port does not:
  ```python
  from streamlit.testing.v1 import AppTest
  at = AppTest.from_file('dashboard.py', default_timeout=300); at.run()
  [b for b in at.button if 'Run to end' in b.label][0].click().run()
  print(at.exception)
  ```
  Note `st.caption` output lands in `at.caption`, not `at.markdown`, and `at.selectbox` is ordered main-area-first — look widgets up by `label`, never by index.
- The guide's code links (`scripts/the guide's strategy script`) and CLI examples point at a location that has now moved twice. Its parameter reference predates the engine, so sections 4, 5 and 9 do not describe the buffered pipeline.
