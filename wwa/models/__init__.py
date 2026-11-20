"""Data models: the vocabulary, the state, the events, and the parameters.

Nothing in here simulates anything. `wwa.engine` does that, `wwa.viz` renders it
and `wwa.store` persists it -- all three depend on this package and none of them
on each other.
"""

from wwa.models.account import AccountState
from wwa.models.config import SimulationConfig
from wwa.models.enums import Action, CashFlow, Phase, Reason, Source, Status
from wwa.models.events import CashEvent, EquityEvent, MarketTick, TradeEvent
from wwa.models.presets import (
    FirmRules, PresetError, RegimeSpec, RegimeTable, TraderProfile,
    firm, firm_names, load_defaults, load_firms, load_profiles, load_regimes,
    profile, profile_names,
)

__all__ = [
    "AccountState", "SimulationConfig",
    "Action", "CashFlow", "Phase", "Reason", "Source", "Status",
    "CashEvent", "EquityEvent", "MarketTick", "TradeEvent",
    "FirmRules", "PresetError", "RegimeSpec", "RegimeTable", "TraderProfile",
    "firm", "firm_names", "load_defaults", "load_firms", "load_profiles",
    "load_regimes", "profile", "profile_names",
]
