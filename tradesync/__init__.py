"""the reference architecture prop-firm architecture simulator.

A Monte Carlo simulator for a staged-evaluation prop-firm structure. It does NOT
replay market data -- trade outcomes are drawn from a regime-conditioned
probability model. The research question is whether the *structure* (staged
evaluations → funded fleet → profit locking → fee recycling) can extract payouts
from a trader with weak or negative personal expectancy.

Layout:

    tradesync.models    data only: config, accounts, events, the vocabulary, presets
    tradesync.engine    the model: market stream, pipeline, step loop, derivations
    tradesync.viz       charts (Plotly) and the rotation calendar (Vega-Lite)
    tradesync.store     the SQLite run ledger
    tradesync.app       the Streamlit dashboard
    tradesync.cli       the batch command line

`tradesync.viz` and `tradesync.app` are not imported here -- they pull in Plotly, Altair and
Streamlit, and the engine must stay importable without them.
"""

from tradesync.engine import Simulator
from tradesync.models import (
    AccountState, Action, CashEvent, CashFlow, EquityEvent, FirmRules, MarketTick,
    Phase, Reason, SimulationConfig, Source, Status, TradeEvent, TraderProfile,
)

__version__ = "0.3.0"

__all__ = [
    "Simulator", "SimulationConfig", "AccountState",
    "TradeEvent", "CashEvent", "EquityEvent", "MarketTick",
    "Phase", "Status", "Reason", "Action", "CashFlow", "Source",
    "TraderProfile", "FirmRules", "__version__",
]
