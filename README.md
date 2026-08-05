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

Two mechanisms do that, and both are about time:

- **The ladder** — evaluations are *bought* together but *started* a week apart.
- **The duty cycle** — 4 weeks on, 1 week off, and its phase comes from the
  account's **seat**, so the five funded seats rest in turn. Exactly four of
  five trade at any moment.

Same seed, same trader, same trade stream — the only difference being whether
the fleet is laddered and rotated (25 seeds, 10 weeks):

| trader | copy-all median | copy-all $0 runs | revolving door | $0 runs |
|---|---|---|---|---|
| bleeder (−12% net) | $0 | 16 / 25 | **$3,499** | **12 / 25** |
| flatline (0%) | $67,861 | 9 / 25 | **$68,839** | **4 / 25** |
| grinder (+2%) | $21,171 | 10 / 25 | **$75,764** | **1 / 25** |

Every archetype improves on both the median and how often it pays nothing. The
rotation calendar draws it: one row per seat, one cell per trade, three tier
bands, and a staircase down the left where the ladder deploys.

## Layout

```
wwa/models   config, accounts, seats, events, the vocabulary, YAML presets
wwa/engine   the model — market stream, seating, pipeline, step loop, derivations
wwa/viz      Plotly charts + the Vega-Lite rotation calendar, one shared palette
wwa/store    the SQLite run ledger (one schema for simulated and live rows)
wwa/app      Streamlit sidebar and page
wwa/cli      argparse and batch orchestration
wwa/config   defaults.yaml, regimes.yaml, profiles/*.yaml, firms/*.yaml
checks/      invariants — there is no pytest here on purpose
tools/       calibrate_profiles.py — solves the archetypes, rewrites their YAML
```

Parameters live in `wwa/config/*.yaml`, not in Python literals. Adding a trader
profile or a prop firm means dropping in a YAML file. Rotation and deployment
are written in **weeks** there, because the field guide is; the config stores
steps.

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
