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

**Time convention: the unit is a trade.** There is no week in this model. The
horizon is `cycles * trades_per_cycle` trades, the ladder is `<phase>_stagger_trades`
trades and the duty cycle is `<phase>_rotation_on/off_trades` trades. An earlier
version stated all three in weeks and converted on the way in, which meant two
denominations for one quantity and a chart axis that disagreed with the config.

**Level convention: P1, P2 and Funded are one structure, three sets of numbers.**
Every level has `<phase>_seats`, `<phase>_stagger_trades`,
`<phase>_rotation_on_trades` and `<phase>_rotation_off_trades`, named by the
`Phase` constant, and `phase_field()` is how the engine reads them -- so nothing
downstream special-cases a level. The YAML nests them under `phases:` and
`presets.load_defaults` flattens them to these names.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

from tradesync.models import presets

# The per-level settings, in the order they read. Every one of these exists once
# per phase as `<phase>_<name>`; see `defaults.yaml: phases`.
PHASE_FIELDS = ("seats", "stagger_trades", "rotation_on_trades", "rotation_off_trades")


@dataclass(frozen=True)
class SimulationConfig:
    profile: str
    seed: int
    cycles: int
    trades_per_cycle: int
    trades_per_day: int
    initial_fee_bankroll: float
    eval_fee: float
    eval_start_balance: float
    eval_p1_target_pct: float
    eval_p2_target_pct: float
    eval_fail_pct: float
    funded_start_balance: float
    funded_lock_pct: float
    funded_fail_pct: float
    # Share of locked profit the trader actually keeps. Real firms pay 80-90%;
    # the model shipped 100% for years, which overstates every payout figure.
    # Left at 100 by default so existing measurements do not silently move.
    funded_profit_split_pct: float
    # --- firm rules the live system found (Phase 6) -----------------------
    # All three default to OFF so every figure measured before they existed
    # still reproduces. A firm's YAML turns them on. See presets.FirmRules.
    daily_loss_pct: float | None
    min_trading_days: int | None
    eval_fee_refundable: bool
    funded_risk_pct: float
    eval_p1_risk_pct: float
    eval_p2_risk_pct: float
    loss_risk_multiplier: float
    max_risk_pct: float
    trade_acceptance: float
    common_shock_std: float
    rr_mean: float
    rr_std: float
    rr_min: float
    rr_max: float
    win_prob: float
    regime_switch_prob: float
    profit_reset_after_lock: bool
    output_dir: Path
    generate_sweep: bool
    sweep_rr_min: float
    sweep_rr_max: float
    sweep_rr_steps: int
    sweep_win_min: float
    sweep_win_max: float
    sweep_win_steps: int
    monte_carlo_runs: int

    # --- The three levels -------------------------------------------------
    # One block per level, identical in shape. P1, P2 and Funded are the same
    # machine with different numbers; read them through `phase_field` so no
    # caller has to know which level it is looking at.
    #
    #   seats                accounts the level holds at once = calendar rows
    #   stagger_trades       THE LADDER: trades an entrant waits behind the
    #                        previous entrant before its first trade here
    #   rotation_on/off      THE DUTY CYCLE, phased by seat. 0 = always on.
    eval1_seats: int = 1
    eval1_stagger_trades: int = 0
    eval1_rotation_on_trades: int = 0
    eval1_rotation_off_trades: int = 0

    eval2_seats: int = 1
    eval2_stagger_trades: int = 0
    eval2_rotation_on_trades: int = 0
    eval2_rotation_off_trades: int = 0

    funded_seats: int = 1
    funded_stagger_trades: int = 0
    funded_rotation_on_trades: int = 0
    funded_rotation_off_trades: int = 0

    # --- Revolving Door deployment ---------------------------------------
    # Per-account fill slippage. Multiplicatively jitters realised R on a SHARED
    # winner so co-live accounts are not bit-identical. Never flips win/loss.
    execution_noise_std: float = 0.0
    # Set False to disable EVERY level's ladder at once -- the fully-correlated
    # copy-trading failure mode, and the control arm in checks/doctrine.py.
    stagger_enabled: bool = True

    # --- Pipeline width ---------------------------------------------------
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
    def from_preset(cls, profile: str = "bleeder", firm: str = "reference",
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

    # -- the three levels, read uniformly ---------------------------------
    def phase_field(self, phase: str, name: str) -> int:
        """One level's setting, by name. `phase` is a `Phase` constant.

        Every per-level setting is stored as `<phase>_<name>`, so this is the
        only place that has to know the naming scheme -- and no caller has to
        branch on which level it is looking at. That symmetry is the point: P1,
        P2 and Funded are one machine with three sets of numbers.
        """
        return int(getattr(self, f"{phase}_{name}"))

    def seats_for(self, phase: str) -> int:
        """How many accounts this level holds at once -- and therefore how many
        rows the rotation calendar draws for it.

        **ZERO IS A REAL ANSWER, not a misconfiguration to be corrected.** The
        live ladder is funded-only: the Funding Factory carries an account
        through eval1 and eval2 and hands it over at the first payout, so those
        two levels are configured to no seats rather than left standing empty.
        The floor used to be 1, which turned "this level is not run" into "this
        level is empty" -- a different and wrong statement, and one that cost a
        band, a title and a gap on every calendar.

        No simulator run changes: `defaults.yaml` sets 5 seats at every level,
        and a config that asked for 0 was previously given 1 without saying so.
        """
        return max(self.phase_field(phase, "seats"), 0)

    def stagger_for(self, phase: str) -> int:
        """The ladder rung at this level, in trades. 0 when laddering is off."""
        if not self.stagger_enabled:
            return 0
        return max(self.phase_field(phase, "stagger_trades"), 0)

    def rotation_for(self, phase: str) -> tuple[int, int]:
        """(trades ON, trades OFF) for this level. (0, 0) means always on."""
        on = max(self.phase_field(phase, "rotation_on_trades"), 0)
        off = max(self.phase_field(phase, "rotation_off_trades"), 0)
        return (on, off) if on > 0 and off > 0 else (0, 0)

    @property
    def trader(self) -> presets.TraderProfile:
        return presets.profile(self.profile)

    def target_for(self, phase: str) -> tuple[float, float]:
        """(base balance, target pct) for a stage.

        Balance resets to the base on every phase change and on every payout
        lock, so the configured constant is the right reference -- not whatever
        the account happened to hold.
        """
        from tradesync.models.enums import Phase
        if phase == Phase.EVAL1:
            return float(self.eval_start_balance), float(self.eval_p1_target_pct)
        if phase == Phase.EVAL2:
            return float(self.eval_start_balance), float(self.eval_p2_target_pct)
        return float(self.funded_start_balance), float(self.funded_lock_pct)

    def risk_pct_for(self, phase: str) -> float:
        """Base risk for a stage, before the loss multiplier and the cap."""
        from tradesync.models.enums import Phase
        if phase == Phase.EVAL1:
            return float(self.eval_p1_risk_pct)
        if phase == Phase.EVAL2:
            return float(self.eval_p2_risk_pct)
        return float(self.funded_risk_pct)

    def fail_pct_for(self, phase: str) -> float:
        from tradesync.models.enums import Phase
        return float(self.eval_fail_pct if Phase.is_evaluation(phase) else self.funded_fail_pct)

    def starting_balance_for(self, phase: str) -> float:
        from tradesync.models.enums import Phase
        return float(self.eval_start_balance if Phase.is_evaluation(phase)
                     else self.funded_start_balance)
