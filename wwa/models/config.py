"""The run configuration.

Deliberately one flat frozen dataclass rather than a tree of nested models. It
is serialised whole into the run ledger's `config_json` and rebuilt from it, so
every field has to survive a JSON round trip and a `dataclasses.fields()` walk.
The *composition* happens in `from_preset`, which assembles this flat record out
of the three declarative sources (defaults, trader profile, firm rules) --
that is where the structure lives, not in the storage shape.

Percent convention: every `*_pct` field here is a whole-number percent (`2.0`
means 2%) and is divided by 100 at the point of use. `AccountState.max_drawdown_pct`
is the exception -- it is a fraction.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

from wwa.models import presets


@dataclass(frozen=True)
class SimulationConfig:
    profile: str
    seed: int
    cycles: int
    trades_per_cycle: int
    trades_per_day: int
    max_concurrent_funded: int
    accounts_per_rotation: int
    initial_fee_bankroll: float
    eval_fee: float
    eval_start_balance: float
    eval_p1_target_pct: float
    eval_p2_target_pct: float
    eval_fail_pct: float
    funded_start_balance: float
    funded_lock_pct: float
    funded_fail_pct: float
    funded_risk_pct: float
    eval_p1_risk_pct: float
    eval_p2_risk_pct: float
    loss_risk_multiplier: float
    max_risk_pct: float
    trade_acceptance: float
    common_shock_std: float
    idiosyncratic_shock_std: float
    rr_mean: float
    rr_std: float
    rr_min: float
    rr_max: float
    win_prob: float
    regime_switch_prob: float
    profit_reset_after_lock: bool
    max_cycles_without_replacement: int
    output_dir: Path
    generate_sweep: bool
    sweep_rr_min: float
    sweep_rr_max: float
    sweep_rr_steps: int
    sweep_win_min: float
    sweep_win_max: float
    sweep_win_steps: int
    monte_carlo_runs: int
    monte_carlo_trades: int
    monte_carlo_accounts: int

    # --- Revolving Door deployment ---------------------------------------
    # Every account live on a step takes THAT step's trade, so accounts can only
    # decorrelate by not being alive together. These are the whole mechanism.
    #
    # Minimum gap before the next replacement evaluation is bought.
    # 0 means "auto": one trading week (trades_per_day * 5).
    stagger_trades: int = 0
    # Duty cycle for the funded fleet ("4 ON / 1 OFF"), measured in trades.
    # Both must be > 0 for rotation to engage; 0 means always on.
    rotation_on_trades: int = 0
    rotation_off_trades: int = 0
    # Per-account fill slippage. Multiplicatively jitters realised R on a SHARED
    # winner so co-live accounts are not bit-identical. Never flips win/loss.
    execution_noise_std: float = 0.0
    # Set False to reproduce the fully-correlated copy-trading failure mode.
    stagger_enabled: bool = True

    # --- Pipeline width ---------------------------------------------------
    # How many evaluations may be trading at once in each stage. 1 reproduces
    # the original strictly-sequential factory.
    max_concurrent_p1: int = 1
    max_concurrent_p2: int = 1
    # Evaluations BOUGHT together at step 0. They are STARTED on a ladder --
    # see AccountState.purchased_step.
    initial_accounts: int = 1
    # Depth of the buffers between stages. Widening the pipeline without
    # widening these just moves the bottleneck.
    p2_buffer_cap: int = 5
    funded_buffer_cap: int = 5

    # -- construction ----------------------------------------------------
    @classmethod
    def field_names(cls) -> set[str]:
        return {field.name for field in fields(cls)}

    @classmethod
    def from_preset(cls, profile: str = "declining", firm: str = "wwa",
                    **overrides: Any) -> "SimulationConfig":
        """Compose defaults + trader profile + firm rules, then apply overrides.

        This is the ONLY way a config should be built. Both drivers call it, so
        the CLI and the dashboard cannot disagree about a default again.
        """
        trader = presets.profile(profile)
        rules = presets.firm(firm)

        data: dict[str, Any] = dict(presets.load_defaults())
        data.update(trader.as_config_fields())
        data.update(rules.as_config_fields())
        data["profile"] = trader.name

        unknown = sorted(set(overrides) - cls.field_names())
        if unknown:
            raise TypeError(f"unknown config field(s): {', '.join(unknown)}")
        # None means "not specified" so a CLI flag left unset falls through to
        # the preset instead of blanking it.
        data.update({key: value for key, value in overrides.items() if value is not None})

        stray = sorted(set(data) - cls.field_names())
        if stray:
            raise presets.PresetError(
                f"config YAML defines field(s) the model has no slot for: {', '.join(stray)}")
        data["output_dir"] = Path(data["output_dir"])
        return cls(**data)

    def with_(self, **overrides: Any) -> "SimulationConfig":
        """A copy with fields replaced -- for sweeps and seed offsets."""
        return replace(self, **overrides)

    # -- derived ---------------------------------------------------------
    @property
    def steps(self) -> int:
        return int(self.cycles) * int(self.trades_per_cycle)

    @property
    def trader(self) -> presets.TraderProfile:
        return presets.profile(self.profile)

    def target_for(self, phase: str) -> tuple[float, float]:
        """(base balance, target pct) for a stage.

        Balance resets to the base on every phase change and on every payout
        lock, so the configured constant is the right reference -- not whatever
        the account happened to hold.
        """
        from wwa.models.enums import Phase
        if phase == Phase.EVAL1:
            return float(self.eval_start_balance), float(self.eval_p1_target_pct)
        if phase == Phase.EVAL2:
            return float(self.eval_start_balance), float(self.eval_p2_target_pct)
        return float(self.funded_start_balance), float(self.funded_lock_pct)

    def risk_pct_for(self, phase: str) -> float:
        """Base risk for a stage, before the loss multiplier and the cap."""
        from wwa.models.enums import Phase
        if phase == Phase.EVAL1:
            return float(self.eval_p1_risk_pct)
        if phase == Phase.EVAL2:
            return float(self.eval_p2_risk_pct)
        return float(self.funded_risk_pct)

    def fail_pct_for(self, phase: str) -> float:
        from wwa.models.enums import Phase
        return float(self.eval_fail_pct if Phase.is_evaluation(phase) else self.funded_fail_pct)

    def starting_balance_for(self, phase: str) -> float:
        from wwa.models.enums import Phase
        return float(self.eval_start_balance if Phase.is_evaluation(phase)
                     else self.funded_start_balance)
