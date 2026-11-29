# the reference architecture Simulator

A Monte Carlo simulator for a staged-evaluation prop-firm account architecture:
evaluations → funded fleet → profit locking → fee recycling.

It does **not** replay market data. Trade outcomes come from a regime-conditioned
probability model, because the question is not "does this trader make money" but
**"can the structure extract payouts from a trader who doesn't?"**

The specification is the *Revolving Door Strategy* field guide in [docs/](../).
`checks/doctrine.py` measures the model against its published numbers **on the
guide's own terms** — `checks.common.DOCTRINE_BASELINE` — because the shipped
defaults have moved away from them on purpose (145424c: a 1-trade rung, a 5%/9%
funded band, an 80% split). Asserting the guide's figures against the shipped
values made that suite fail every run for two months, which told nobody
anything. The question it asks now is whether this model can still reproduce
the doctrine when given the doctrine.

## Run it

```bash
streamlit run dashboard.py                                  # the cockpit
python simulate.py --profile bleeder --cycles 12 --no-sweep # batch + artifacts
python tasks.py check                                       # every invariant
```

Needs `numpy`, `pandas`, `matplotlib`, `plotly`, `streamlit`, `pyyaml`, and
`vl-convert-python` for PNG export. No install step — the entry points put the
repo root on `sys.path`.

## …and run it for real

`tradesync/live/` is the live half: an MT5 master/slave trade copier on a VPS
that runs **this same structure on real accounts**. The keystone is that a
signal's sequence number *is* the simulator's `step`, so the seating rules are
loaded from `tradesync/` by file path and run live unmodified — one implementation of
the ladder and the duty cycle, not two.

`tradesync/live/` also carries the **Funding Factory**, which shares this database
and nothing else: it buys prop-firm challenges one at a time and mirrors every
prop trade onto a personal account, inverted and scaled, so that failing a
challenge returns the fee instead of costing it. The ladder manufactures
decorrelation; the factory manufactures funded accounts to put on it.

| you want to | read |
|---|---|
| deploy it, and operate it day to day | [tradesync/live/README.md](../../src/tradesync/live/README.md) — setup Steps 0–7, then *Running it day to day* |
| understand the hedge factory, its money and its invariants | [docs/guide/funding_factory_reference.md](funding_factory_reference.md) — verified against the live box |
| press its buttons | `Prop_Hedge/docs/guide/factory_operating_guide.md`, in the agent's repo |
| know why it is built this way | [docs/plans/copier/production_plan.md](../plans/production_plan.md) — the design record, 6 phases, 18 tables |
| draw the real fleet | the dashboard's **💾 Runs → 📡 Live fleet** — same charts, via `tradesync/store/live.py` |
| simulate *yourself* instead of an archetype | `python ops/calibrate_live.py --write` |

**Routing is unconditional** — a slave receives the signals routed to it and
nothing else. There is no shadow mode and no switch: a fleet running this code
runs the Revolving Door, because the alternative is the `copy-all` control arm
below, and that arm pays a losing trader nothing. Import a policy before you
point slaves at the box; until one exists they are refused with a 503 rather
than quietly served every trade.

## The one thing to understand

**One trader, one trade.** Every account live on a step takes *that step's*
trade — same win, same R. A single person cannot win a trade on one account and
lose it on another at the same moment, so accounts can only decorrelate by **not
being alive together**.

Two mechanisms do that, both about time, and **both run at all three levels** —
P1, P2 and Funded are one structure with three sets of numbers:

- **The ladder** — seat *k* of a level opens at *k* × rung, once, so the level
  ramps up instead of switching on all at once. Shipped rung: 1 trade.
- **The duty cycle** — 4 trades on, 1 off, phased by the account's **seat**, so a
  level's seats rest in turn rather than the level resting together.

At the shipped 5 seats / rung 1 / 4-on-1-off, a level reads exactly as the
strategy describes it — five seats, four trading, one resting, forever:

```
trade 0   A0                    trade 3   A0 A1 A2 A3
trade 1   A0 A1                 trade 4      A1 A2 A3 A4   A0 rests, it did its 4
trade 2   A0 A1 A2              trade 5   A0    A2 A3 A4   A1 rests
```

Same seed, same trader, same trade stream — the only difference being whether
the fleet is laddered and rotated (25 seeds, 250 trades; measured at the earlier
3-seat / rung-5 / 100-on-25-off defaults, so treat the shape as the finding and
re-run `checks/doctrine.py` for current figures):

| trader | copy-all median | copy-all $0 runs | revolving door | $0 runs |
|---|---|---|---|---|
| bleeder (−12% net) | $0 | 19 / 25 | **$3,225** | **11 / 25** |
| rocket (−5%) | $0 | 17 / 25 | **$9,125** | **7 / 25** |
| flatline (0%) | $58,973 | 10 / 25 | **$60,768** | **4 / 25** |
| grinder (+2%) | $86,183 | 9 / 25 | $57,650 | **1 / 25** |

Every archetype pays nothing far less often. The already-profitable ones give up
median to get there — the usual tail-versus-median trade — while the losing ones
go from never paying to paying, which is the claim worth testing. The rotation
calendar draws it: one row per seat, one cell per trade, three level bands, and
a staircase where the ladder deploys.

## Layout

```
tradesync/models   config, accounts, seats, events, the vocabulary, YAML presets
tradesync/engine   the model — market stream, seating, pipeline, step loop, derivations
tradesync/viz      Plotly charts + the Vega-Lite rotation calendar, one shared palette
tradesync/store    the SQLite run ledger (one schema for simulated and live rows)
tradesync/app      Streamlit: the settings page (controls.py) and the page shell (dashboard.py)
tradesync/cli      argparse and batch orchestration
tradesync/config   defaults.yaml, regimes.yaml, profiles/*.yaml, firms/*.yaml
checks/      invariants — there is no pytest here on purpose. `run_all.py` is all nine
tools/       calibrate_profiles.py solves the archetypes; fix_*/seed_* repair live data,
             each rehearsing on a copy and committing nothing unless its checks hold
```

Parameters live in `tradesync/config/*.yaml`, not in Python literals. Adding a trader
profile or a prop firm means dropping in a YAML file. **The unit is a trade** —
there is no week anywhere in this model — and the three levels are configured by
an identical `phases:` block each, so a level cannot quietly behave differently
from its neighbours.

## Caveat that matters

The five trader profiles are the field guide's archetypes, calibrated by search
so their *realized* win rate and net return land on the guide's figures — three
of the five are genuinely negative-expectancy. That makes the central claim
testable, **not true**. What the payouts above show is that this structure
extracts money from a losing trader *under this model's assumptions*: a
regime-conditioned probability draw with no spreads, no slippage, no news gaps,
no broker rule enforcement, and no link between the trader's edge and the
regime. The guide's claim is stronger than anything this simulator can settle.

See [CLAUDE.md](../../CLAUDE.md) for the full engineering notes and
[docs/](../) for the model rationale and design plans.
