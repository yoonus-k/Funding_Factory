# WWA Simulator

A Monte Carlo simulator for a staged-evaluation prop-firm account architecture:
evaluations → funded fleet → profit locking → fee recycling.

It does **not** replay market data. Trade outcomes come from a regime-conditioned
probability model, because the question is not "does this trader make money" but
**"can the structure extract payouts from a trader who doesn't?"**

## Run it

```bash
streamlit run dashboard.py                                   # the cockpit
python simulate.py --profile declining --cycles 12 --no-sweep # batch + artifacts
python checks/run_all.py                                     # every invariant
```

Needs `numpy`, `pandas`, `matplotlib`, `plotly`, `streamlit`, `pyyaml`, and
`vl-convert-python` for PNG export. No install step — the entry points put the
repo root on `sys.path`.

## The one thing to understand

**One trader, one trade.** Every account live on a step takes *that step's*
trade — same win, same R. A single person cannot win a trade on one account and
lose it on another at the same moment, so accounts can only decorrelate by **not
being alive together**.

That is what the deployment ladder does. Five evaluations are *bought* at step 0
but *started* one every 25 steps. Over 20 seeds:

| | lifetime overlap | median payout | runs paying $0 |
|---|---|---|---|
| all five started together | 61% | $94,482 | **8 / 20** |
| the same five, laddered | 40% | $41,488 | **0 / 20** |

Starting them together doubles the median and puts a zero in the tail. That
trade-off is the entire thesis, and the tier grid draws it: thin rails are
accounts bought and waiting, solid runs of cells are accounts trading.

## Layout

```
wwa/models   config, accounts, events, the string vocabulary, YAML presets
wwa/engine   the model — market stream, pipeline, step loop, derivations
wwa/viz      Plotly charts + the Vega-Lite tier grid, one shared palette
wwa/store    the SQLite run ledger (one schema for simulated and live rows)
wwa/app      Streamlit sidebar and page
wwa/cli      argparse and batch orchestration
wwa/config   defaults.yaml, regimes.yaml, profiles/*.yaml, firms/*.yaml
checks/      invariants — there is no pytest here on purpose
```

Parameters live in `wwa/config/*.yaml`, not in Python literals. Adding a trader
profile or a prop firm means dropping in a YAML file.

## Caveat that matters

**Every shipped trader profile is positive-EV**, including the one named
`declining`. Payouts from any of them are a profitable trader making money, not
evidence about structure. `checks/parity.py` prints the nominal-vs-measured
table on every run so this cannot be forgotten.

See [CLAUDE.md](CLAUDE.md) for the full engineering notes and
[docs/](docs/) for the model rationale and design plans.
