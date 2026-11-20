"""Data models: the vocabulary, the state, the events, and the parameters.

Nothing in here simulates anything. `tradesync.engine` does that, `tradesync.viz` renders it
and `tradesync.store` persists it -- all three depend on this package and none of them
on each other.
"""

from tradesync.models.account import AccountState
from tradesync.models.config import SimulationConfig
from tradesync.models.enums import Action, CashFlow, Phase, Reason, Source, Status
from tradesync.models.events import CashEvent, EquityEvent, MarketTick, TradeEvent
from tradesync.models.presets import (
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
