"""The trader's single trade stream.

There is ONE trader and ONE sequence of trades. `MarketModel` generates it up
front, independent of any account, and every account live at a step reads that
step's tick -- same win, same R, same decision to skip.

That is not a simplification, it is the thing the simulator exists to test. An
earlier version gave each account its own offset into the stream, so accounts
live at the same moment got *different* outcomes. One trader placing one trade
cannot win it on A0 and lose it on A1 simultaneously, and that bug manufactured
exactly the diversification the model is supposed to measure.

RNG call order in `build()` is load-bearing: regime switch, shock, win draw,
R:R draw (winners only), take/skip draw. Change the order and every seeded
result in the repo moves.
"""

from __future__ import annotations

import math

import numpy as np

from tradesync.models.config import SimulationConfig
from tradesync.models.events import MarketTick
from tradesync.models.presets import RegimeTable, load_regimes


def clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


def sigmoid(value: float) -> float:
    """Numerically stable logistic -- exp(-x) overflows for large negative x."""
    if value >= 0:
        z = math.exp(-value)
        return 1.0 / (1.0 + z)
    z = math.exp(value)
    return z / (1.0 + z)


class MarketModel:
    """Draws the trade stream from a regime-conditioned probability model.

    The regime table comes from `tradesync/config/regimes.yaml`; it used to be a dict
    literal on the simulator class.
    """

    def __init__(self, config: SimulationConfig, rng: np.random.Generator,
                 regimes: RegimeTable | None = None):
        self.config = config
        self.rng = rng
        self.regimes = regimes or load_regimes()

    def sample_rr(self, mean: float, std: float, rr_min: float, rr_max: float) -> float:
        """Lognormal reward:risk. `rr_max` clips the right tail -- and clipping
        it too tightly quietly erases the difference between profiles."""
        loc = math.log(max(mean, 0.2)) - 0.5 * std * std * 0.30
        value = float(self.rng.lognormal(mean=loc, sigma=max(std, 0.05)))
        return clip(value, rr_min, rr_max)

    def build(self, length: int) -> list[MarketTick]:
        """The whole run's worth of trades, generated once, before any account."""
        config = self.config
        stream: list[MarketTick] = []
        regime = self.regimes.start
        choices = list(self.regimes.order)

        for _ in range(length):
            if self.rng.random() < config.regime_switch_prob:
                regime = str(self.rng.choice(choices))
            spec = self.regimes[regime]

            shock = float(self.rng.normal(0.0, 1.0))
            latent = config.win_prob + spec.win_shift + shock * config.common_shock_std
            # The sigmoid is why realized win rates run above nominal ones --
            # see the profile calibration table in CLAUDE.md.
            p_win = clip(sigmoid((latent - 0.5) * 4.2), 0.02, 0.98)
            win = bool(self.rng.random() < p_win)
            rr = self.sample_rr(config.rr_mean + spec.rr_shift, config.rr_std,
                                config.rr_min, config.rr_max) if win else 0.0
            # The trader decides ONCE whether the setup is worth taking. If it
            # is skipped, it is skipped on every account.
            taken = bool(self.rng.random() <= config.trade_acceptance)
            stream.append(MarketTick(regime=regime, win=win, rr=rr, shock=shock,
                                     p_win=p_win, taken=taken))
        return stream
