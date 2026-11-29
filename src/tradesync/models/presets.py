"""Declarative model parameters, loaded from `tradesync/config/*.yaml`.

Three things used to be hardcoded in three different places, and all three drifted:

  * the trader   -- `PROFILE_PRESETS` lived in the CLI, so the dashboard's
                    profile selector changed a label and nothing else;
  * the firm     -- account sizes, targets and fees were literals in the CLI's
                    argparse defaults AND in the dashboard's `build_config`,
                    with different numbers in each;
  * the market   -- `REGIME_PARAMS` was a class attribute on the simulator.

They are now data. Editing a YAML file changes the model; adding a file adds a
profile or a firm without touching Python. Everything is validated on load, so a
typo in a key fails loudly at startup rather than silently defaulting.
"""

from __future__ import annotations

from dataclasses import MISSING, dataclass, fields, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


class PresetError(ValueError):
    """A config file is missing, malformed, or names a field the model has no slot for."""


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise PresetError(f"missing config file: {path}")
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if not isinstance(data, dict):
        raise PresetError(f"{path} must contain a YAML mapping, got {type(data).__name__}")
    return data


def _build(kind, data: dict[str, Any], source: Path):
    """Construct a dataclass from a mapping, naming the file when it goes wrong."""
    known = {field.name for field in fields(kind)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise PresetError(f"{source}: unknown key(s) {', '.join(unknown)}. "
                          f"Known keys: {', '.join(sorted(known))}")
    missing = sorted(
        field.name for field in fields(kind)
        if field.name not in data
        and field.default is MISSING and field.default_factory is MISSING
    )
    if missing:
        raise PresetError(f"{source}: missing required key(s) {', '.join(missing)}")
    return kind(**data)


# ---------------------------------------------------------------------------
# The trader
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TraderProfile:
    """What the person at the keyboard does, independent of firm or structure."""

    name: str
    label: str
    description: str
    win_prob: float
    rr_mean: float
    rr_std: float
    trade_acceptance: float
    calibrated: bool = False
    realized_r_per_trade: float | None = None
    notes: str = ""

    # --- Calibration targets from the field guide, p4 ---------------------
    # An archetype the guide names comes with published numbers: the trader's
    # own net return, their win rate, and what the Revolving Door extracted
    # from them. They live here rather than in the check script so the target
    # and the parameters that are supposed to hit it sit in one file.
    source: str = ""
    target_win_rate: float | None = None
    target_net_return_pct: float | None = None
    target_rd_locked: float | None = None

    # --- And the parameters that were MEASURED to hit them ----------------
    # `win_prob` and `rr_mean` above are whatever this fleet is running, which
    # is not always the calibrated pair: the bleeder has been on a working
    # 0.3 x 4R since 145424c while still declaring `calibrated: true`, with
    # the real pair in a YAML comment where nothing could read it and nothing
    # could tell when it drifted.
    #
    # A claim nobody can check is not a claim. These hold the pair
    # `ops/calibrate_profiles.py` found, so `checks/doctrine.py` can ask
    # whether the MODEL still reproduces the archetype even when the fleet is
    # deliberately running something else. Null means the two are the same.
    calibrated_win_prob: float | None = None
    calibrated_rr_mean: float | None = None

    @property
    def as_calibrated(self) -> "TraderProfile":
        """This profile with the calibrated pair in force, if it has one."""
        if self.calibrated_win_prob is None and self.calibrated_rr_mean is None:
            return self
        return replace(
            self,
            win_prob=(self.win_prob if self.calibrated_win_prob is None
                      else self.calibrated_win_prob),
            rr_mean=(self.rr_mean if self.calibrated_rr_mean is None
                     else self.calibrated_rr_mean))

    # Set from the directory, not the file: anything under profiles/legacy/ is
    # superseded but still loadable, so stored runs referencing it still open.
    legacy: bool = False

    @property
    def nominal_r_per_trade(self) -> float:
        """Expectancy in R from the stated parameters alone.

        The realized figure is consistently higher -- see `notes` on each
        profile. That gap is the single biggest caveat in this simulator.
        """
        return self.win_prob * self.rr_mean - (1.0 - self.win_prob)

    @property
    def edge_gap(self) -> float | None:
        """Realized minus nominal. Positive means the profile is mislabelled."""
        if self.realized_r_per_trade is None:
            return None
        return self.realized_r_per_trade - self.nominal_r_per_trade

    def as_config_fields(self) -> dict[str, float]:
        return {"win_prob": self.win_prob, "rr_mean": self.rr_mean,
                "rr_std": self.rr_std, "trade_acceptance": self.trade_acceptance}


# ---------------------------------------------------------------------------
# The firm
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FirmRules:
    """Terms of the account agreement: fees, sizes, targets, kill thresholds."""

    name: str
    label: str
    description: str
    eval_fee: float
    eval_start_balance: float
    eval_p1_target_pct: float
    eval_p2_target_pct: float
    eval_fail_pct: float
    funded_start_balance: float
    funded_lock_pct: float
    funded_fail_pct: float
    # 100 = the trader keeps everything, which is what the field guide's payout
    # figures assume. Real firms sit at 80-90.
    funded_profit_split_pct: float = 100.0

    # --- rules the live system found and the model was missing ----------
    # Back-ported in Phase 6 of docs/plans/copier/production_plan.md. All three default to
    # OFF, so every measurement taken before they existed still reproduces --
    # setting them in a firm's YAML is what turns each rule on.
    #
    # Only rules the ENGINE APPLIES live here. The others the copier tracks
    # (consistency, news blackouts, weekend holding, payout cycle, copy-trading
    # terms) stay in its own database, because a config field nothing reads is
    # the inert-parameter debt this repo has already paid off once.

    # The most common single cause of a failed evaluation, and the model had
    # only a total drawdown limit. Percent of the day's opening balance.
    daily_loss_pct: float | None = None
    # A fleet that clears Phase 1 in two trades cannot actually collect.
    min_trading_days: int | None = None
    # Many firms return the evaluation fee with the first payout, which changes
    # the fee-recycling arithmetic the whole strategy rests on.
    eval_fee_refundable: bool = False

    def as_config_fields(self) -> dict[str, float]:
        skip = {"name", "label", "description"}
        return {field.name: getattr(self, field.name)
                for field in fields(self) if field.name not in skip}

    def target_for(self, phase: str) -> tuple[float, float]:
        """(base balance, target pct) -- the yardstick a stage is measured against."""
        from tradesync.models.enums import Phase
        if phase == Phase.EVAL1:
            return self.eval_start_balance, self.eval_p1_target_pct
        if phase == Phase.EVAL2:
            return self.eval_start_balance, self.eval_p2_target_pct
        return self.funded_start_balance, self.funded_lock_pct


# ---------------------------------------------------------------------------
# The market
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RegimeSpec:
    """One hidden market regime's effect on the same trader."""

    name: str
    win_shift: float
    rr_shift: float
    shock: float


@dataclass(frozen=True)
class RegimeTable:
    """The regime set, in a fixed order.

    Order is load-bearing: regime selection is an RNG draw over `order`, so
    reordering it changes every seeded result.
    """

    order: tuple[str, ...]
    start: str
    specs: dict[str, RegimeSpec]

    def __getitem__(self, name: str) -> RegimeSpec:
        return self.specs[name]

    def __iter__(self):
        return iter(self.order)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def load_defaults() -> dict[str, Any]:
    """Baseline SimulationConfig fields that belong to neither trader nor firm.

    The `phases:` block is nested in the YAML and flat on the config, so it is
    flattened here rather than in `from_preset` -- that way everything reading
    the defaults (the CLI's --help, the parity check's "every field has a
    declared source") sees exactly the keys the config has.
    """
    from tradesync.models.config import PHASE_FIELDS
    from tradesync.models.enums import Phase

    data = dict(_read(CONFIG_DIR / "defaults.yaml"))
    levels = data.pop("phases", None)
    if not isinstance(levels, dict):
        raise PresetError("defaults.yaml: missing the `phases:` block "
                          f"(needs one entry per level: {', '.join(Phase.ORDER)})")
    unknown = sorted(set(levels) - set(Phase.ORDER))
    if unknown:
        raise PresetError(f"defaults.yaml: phases names unknown level(s) {', '.join(unknown)}. "
                          f"Known levels: {', '.join(Phase.ORDER)}")
    for phase in Phase.ORDER:
        settings = levels.get(phase)
        if not isinstance(settings, dict):
            raise PresetError(f"defaults.yaml: phases.{phase} is missing or not a mapping")
        stray = sorted(set(settings) - set(PHASE_FIELDS))
        if stray:
            raise PresetError(f"defaults.yaml: phases.{phase} has unknown key(s) "
                              f"{', '.join(stray)}. Known: {', '.join(PHASE_FIELDS)}")
        for name in PHASE_FIELDS:
            if name not in settings:
                raise PresetError(f"defaults.yaml: phases.{phase} is missing '{name}'. "
                                  "Every level declares every setting -- that symmetry is "
                                  "the point.")
            data[f"{phase}_{name}"] = settings[name]
    return data


@lru_cache(maxsize=1)
def load_profiles() -> dict[str, TraderProfile]:
    directory = CONFIG_DIR / "profiles"
    out: dict[str, TraderProfile] = {}
    # Recursive: `profiles/legacy/` holds the pre-calibration profiles, which
    # have to stay loadable or runs already in the ledger stop opening.
    for path in sorted(directory.rglob("*.yaml")):
        data = _read(path)
        data.setdefault("legacy", path.parent.name == "legacy")
        profile = _build(TraderProfile, data, path)
        if profile.name != path.stem:
            raise PresetError(f"{path}: name '{profile.name}' does not match the filename")
        if profile.name in out:
            # Two files claiming one name would have the loser silently win on
            # directory order, and a stored run naming that profile would then
            # resolve to different trader parameters than it was run with.
            raise PresetError(f"{path}: profile '{profile.name}' is already defined elsewhere")
        out[profile.name] = profile
    if not out:
        raise PresetError(f"no trader profiles found in {directory}")
    return out


@lru_cache(maxsize=1)
def load_firms() -> dict[str, FirmRules]:
    directory = CONFIG_DIR / "firms"
    out: dict[str, FirmRules] = {}
    for path in sorted(directory.glob("*.yaml")):
        firm = _build(FirmRules, _read(path), path)
        if firm.name != path.stem:
            raise PresetError(f"{path}: name '{firm.name}' does not match the filename")
        out[firm.name] = firm
    if not out:
        raise PresetError(f"no firm rule sets found in {directory}")
    return out


@lru_cache(maxsize=1)
def load_regimes() -> RegimeTable:
    data = _read(CONFIG_DIR / "regimes.yaml")
    order = tuple(data["order"])
    specs = {name: RegimeSpec(name=name, **values) for name, values in data["regimes"].items()}
    missing = [name for name in order if name not in specs]
    if missing:
        raise PresetError(f"regimes.yaml: order names undefined regime(s) {missing}")
    extra = [name for name in specs if name not in order]
    if extra:
        raise PresetError(f"regimes.yaml: regime(s) {extra} are defined but absent from `order`, "
                          "so they can never be drawn")
    if data["start"] not in specs:
        raise PresetError(f"regimes.yaml: start regime '{data['start']}' is not defined")
    return RegimeTable(order=order, start=data["start"], specs=specs)


def profile(name: str) -> TraderProfile:
    profiles = load_profiles()
    if name not in profiles:
        raise PresetError(f"unknown profile '{name}'. Available: {', '.join(sorted(profiles))}")
    return profiles[name]


def firm(name: str) -> FirmRules:
    firms = load_firms()
    if name not in firms:
        raise PresetError(f"unknown firm '{name}'. Available: {', '.join(sorted(firms))}")
    return firms[name]


def profile_names(include_legacy: bool = False) -> list[str]:
    """Selectable profiles. Legacy ones load but are hidden unless asked for."""
    return sorted(name for name, item in load_profiles().items()
                  if include_legacy or not item.legacy)


def firm_names() -> list[str]:
    return sorted(load_firms())
