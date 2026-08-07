# WWA Simulator

A Monte Carlo simulator for a staged-evaluation prop-firm account architecture:
evaluations → funded fleet → profit locking → fee recycling.

It does **not** replay market data. Trade outcomes come from a regime-conditioned
probability model, because the question is not "does this trader make money" but
**"can the structure extract payouts from a trader who doesn't?"**

The specification is the *Revolving Door Strategy* field guide in [docs/](docs/).
`checks/doctrine.py` measures the model against its published numbers; when the
two disagree, the guide is right and the code is wrong.

## Run it

```bash
streamlit run dashboard.py                                  # the cockpit
python simulate.py --profile bleeder --cycles 12 --no-sweep # batch + artifacts
python checks/run_all.py                                    # every invariant
```

Needs `numpy`, `pandas`, `matplotlib`, `plotly`, `streamlit`, `pyyaml`, and
`vl-convert-python` for PNG export. No install step — the entry points put the
repo root on `sys.path`.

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
wwa/models   config, accounts, seats, events, the vocabulary, YAML presets
wwa/engine   the model — market stream, seating, pipeline, step loop, derivations
wwa/viz      Plotly charts + the Vega-Lite rotation calendar, one shared palette
wwa/store    the SQLite run ledger (one schema for simulated and live rows)
wwa/app      Streamlit: the settings page (controls.py) and the page shell (dashboard.py)
wwa/cli      argparse and batch orchestration
wwa/config   defaults.yaml, regimes.yaml, profiles/*.yaml, firms/*.yaml
checks/      invariants — there is no pytest here on purpose
tools/       calibrate_profiles.py — solves the archetypes, rewrites their YAML
```

Parameters live in `wwa/config/*.yaml`, not in Python literals. Adding a trader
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

See [CLAUDE.md](CLAUDE.md) for the full engineering notes and
[docs/](docs/) for the model rationale and design plans.
