"""Sizing, anchored to the simulator's own numbers.

The figures below are not invented for the test -- they are the workbook's
Hedge/Trade column and lot sizes observed in the 2025 backtest. If this file goes
red, the live agent has drifted from the oracle and the oracle is right.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from prop_hedge.sizing import (
    LotSpec, basis_points, hedge_per_trade, mirrored_brackets, size_hedge,
)

# XAUUSD on Exness: point 0.01, 1 lot = 100 oz, so $1 per point per lot.
GOLD = LotSpec(min_lot=0.01, max_lot=200.0, lot_step=0.01,
               point_value=1.0, contract_size=100.0)

P1_RISK = 10.0 / 3.0     # MLL 10% / N 3 -> 3.3333 percentage points
FUNDED_RISK = 2.0        # MLL 10% / N 5


class TestHedgePerTrade:
    """Row 9 of Prop_hedge.xlsx: Hedge/Trade = Hedge/% x Risk%."""

    @pytest.mark.parametrize("k, risk, expected", [
        (60.0, P1_RISK, 200.0),       # Phase 1,  sunk 600
        (108.0, P1_RISK, 360.0),      # Phase 2,  sunk 1080
        (162.0, FUNDED_RISK, 324.0),  # Funded,   sunk 1620
    ])
    def test_matches_the_workbook(self, k, risk, expected):
        assert hedge_per_trade(k, risk) == pytest.approx(expected, abs=0.01)


class TestSizeHedge:
    def test_funded_peak_matches_the_backtest(self):
        """K=348.32 at 2% risk on a 139-point stop produced 5.00 lots live."""
        s = size_hedge(k_per_percent=348.32, risk_pct_points=FUNDED_RISK,
                       stop_distance_points=139.0, spec=GOLD, max_hedge_lots=6.0)
        assert s.ok
        assert s.lots == pytest.approx(5.01, abs=0.01)
        assert s.hedge_per_trade == pytest.approx(696.64, abs=0.01)

    def test_phase1_typical(self):
        """K=68.2 at 3.3333% on a $3.15 stop (315 points)."""
        s = size_hedge(k_per_percent=68.2, risk_pct_points=P1_RISK,
                       stop_distance_points=315.0, spec=GOLD, max_hedge_lots=6.0)
        assert s.ok
        assert s.lots == pytest.approx(0.72, abs=0.01)

    def test_scale_invariant_to_stop_distance_only(self):
        """Doubling the stop halves the lots. Nothing else is in the formula."""
        a = size_hedge(k_per_percent=100.0, risk_pct_points=2.0,
                       stop_distance_points=200.0, spec=GOLD, max_hedge_lots=50.0)
        b = size_hedge(k_per_percent=100.0, risk_pct_points=2.0,
                       stop_distance_points=400.0, spec=GOLD, max_hedge_lots=50.0)
        assert a.lots == pytest.approx(b.lots * 2, abs=0.01)

    def test_rounds_down_never_up(self):
        """Rounding up over-hedges, which makes blowing up profitable."""
        s = size_hedge(k_per_percent=100.0, risk_pct_points=2.0,
                       stop_distance_points=1050.0, spec=GOLD, max_hedge_lots=6.0)
        assert s.raw_lots == pytest.approx(0.19047, abs=0.0001)
        assert s.lots == 0.19          # not 0.20

    def test_k_zero_turns_the_hedge_off(self):
        """Payouts have retired the sunk cost. The model working, not a fault."""
        s = size_hedge(k_per_percent=0.0, risk_pct_points=P1_RISK,
                       stop_distance_points=315.0, spec=GOLD, max_hedge_lots=6.0)
        assert not s.ok
        assert "nothing left to recover" in s.refusal

    def test_no_stop_is_refused_only_on_the_legacy_path(self):
        """Stop-distance sizing genuinely cannot work without a stop. It is now
        the FALLBACK, reached only by a mandate issued before the control host
        shipped `lots_per_prop_lot`."""
        s = size_hedge(k_per_percent=60.0, risk_pct_points=P1_RISK,
                       stop_distance_points=0.0, spec=GOLD, max_hedge_lots=6.0)
        assert not s.ok
        assert s.method == "stop_distance"
        assert "no stop" in s.refusal

    def test_a_stopless_trade_is_hedged_lot_for_lot(self):
        """The price move cancels out of the mirror, so no stop is needed to
        size. Refusing here left the prop position completely unhedged, which is
        strictly worse than hedging it without a mirrored bracket."""
        s = size_hedge(k_per_percent=75.0, risk_pct_points=P1_RISK,
                       stop_distance_points=0.0, spec=GOLD, max_hedge_lots=6.0,
                       prop_lots=4.0, lots_per_prop_lot=0.075)
        assert s.ok, s.refusal
        assert s.method == "lot_proportional"
        assert s.lots == pytest.approx(0.30)

    def test_lot_proportional_tracks_the_REAL_risk_not_the_nominal(self):
        """The bug this replaces. Stop-distance sizing multiplies K by the
        mandate's nominal risk%, so it assumes every prop trade is sized to
        exactly that. Risk 1% instead of 3.33% and it over-hedges 3.3x -- which
        makes a blow-up pay out MORE than the sunk cost and turns failure into
        profit, breaking the invariant the whole model rests on."""
        # Same stop, a third of the size: the hedge must be a third as big.
        big = size_hedge(k_per_percent=60.0, risk_pct_points=P1_RISK,
                         stop_distance_points=3000.0, spec=GOLD,
                         max_hedge_lots=6.0, prop_lots=11.11,
                         lots_per_prop_lot=0.06)
        small = size_hedge(k_per_percent=60.0, risk_pct_points=P1_RISK,
                           stop_distance_points=3000.0, spec=GOLD,
                           max_hedge_lots=6.0, prop_lots=3.33,
                           lots_per_prop_lot=0.06)
        assert big.lots == pytest.approx(0.66)
        assert small.lots == pytest.approx(0.19)
        assert big.lots > small.lots * 3

        # The legacy path never sees prop_lots at all, so it returns the same
        # hedge for a trade risking 1% as for one risking 3.33%. That is the
        # error, stated as a test.
        legacy = [size_hedge(k_per_percent=60.0, risk_pct_points=P1_RISK,
                             stop_distance_points=3000.0, spec=GOLD,
                             max_hedge_lots=6.0).lots
                  for _ in (11.11, 3.33)]
        assert legacy[0] == legacy[1] == pytest.approx(0.06)

    def test_a_different_contract_size_is_scaled_not_assumed(self):
        """A mini contract on one side would silently make the hedge a tenth of
        what it should be."""
        mini = size_hedge(k_per_percent=75.0, risk_pct_points=P1_RISK,
                          stop_distance_points=0.0, spec=GOLD,
                          max_hedge_lots=6.0, prop_lots=4.0,
                          lots_per_prop_lot=0.075, prop_contract_size=10.0)
        # prop lot is a tenth the size, so the hedge must be a tenth: 0.30 -> 0.03
        assert mini.lots == pytest.approx(0.03)

    def test_the_mirror_is_path_independent(self):
        """Summed over any trades at any sizes, total hedge gain =
        K x (total prop loss %). A full max-loss returns the sunk cost however
        the account got there -- which the nominal-risk formula only achieves if
        every trade happens to be the nominal size."""
        K, START, CONTRACT, MLL = 75.0, 100_000.0, 100.0, 10.0
        factor = K * 100.0 / START                      # lots_per_prop_lot

        # Three unequal losing trades that together consume the whole 10% MLL.
        # Deliberately NOT uniform: that is the case the nominal-risk formula
        # gets wrong.
        trades = ((4.0, 12.5), (9.0, 2.7778), (2.0, 12.5))
        lost = sum(lots * CONTRACT * move for lots, move in trades)
        recovered = sum(lots * factor * CONTRACT * move for lots, move in trades)

        assert lost / START * 100.0 == pytest.approx(MLL, abs=0.01)
        assert recovered == pytest.approx(K * MLL, abs=0.5)    # 750

    def test_over_ceiling_refuses_rather_than_clamping(self):
        """A clamp would report success while leaving the lineage under-hedged."""
        s = size_hedge(k_per_percent=348.0, risk_pct_points=FUNDED_RISK,
                       stop_distance_points=50.0, spec=GOLD, max_hedge_lots=6.0)
        assert not s.ok
        assert "refusing rather than under-hedging" in s.refusal
        assert s.raw_lots > 6.0        # still reported, for the dashboard

    def test_below_broker_minimum_refuses_rather_than_rounding_up(self):
        s = size_hedge(k_per_percent=1.0, risk_pct_points=0.1,
                       stop_distance_points=10_000.0, spec=GOLD, max_hedge_lots=6.0)
        assert not s.ok
        assert "below broker minimum" in s.refusal


class TestMirroredBrackets:
    def test_long_prop_gives_inverted_short_hedge(self):
        """Plan 6.5, with the plan's own worked example."""
        sl, tp = mirrored_brackets(prop_sl=2646.85, prop_tp=2657.56)
        assert (sl, tp) == (2657.56, 2646.85)

    def test_both_legs_exit_at_the_same_price(self):
        """The property that makes the link supervisory rather than critical."""
        prop_sl, prop_tp = 2646.85, 2657.56
        h_sl, h_tp = mirrored_brackets(prop_sl=prop_sl, prop_tp=prop_tp)
        # prop stops out at prop_sl -> hedge takes profit at the same number
        assert h_tp == prop_sl
        # prop takes profit at prop_tp -> hedge stops out at the same number
        assert h_sl == prop_tp

    def test_missing_prop_tp_leaves_the_hedge_without_a_stop(self):
        sl, tp = mirrored_brackets(prop_sl=2646.85, prop_tp=None)
        assert sl is None and tp == 2646.85


class TestBasis:
    def test_unsigned_points(self):
        assert basis_points(2650.00, 2650.30, 0.01) == pytest.approx(30.0)
        assert basis_points(2650.30, 2650.00, 0.01) == pytest.approx(30.0)

    def test_thirty_points_is_about_a_tenth_of_a_median_stop(self):
        """Why basis_alert_points defaults to 30: $0.30 on a $3.15 stop."""
        median_stop_points = 315.0
        assert basis_points(2650.0, 2650.30, 0.01) / median_stop_points == pytest.approx(
            0.0952, abs=0.001)


class TestMirroredOrderType:
    """Inverting the side is not enough -- the TYPE has to invert too, or the
    mirror waits for the opposite price move."""

    def test_limit_and_stop_swap(self):
        from prop_hedge.events import OrderType
        from prop_hedge.sizing import mirrored_order_type as m
        assert m(OrderType.LIMIT) is OrderType.STOP
        assert m(OrderType.STOP) is OrderType.LIMIT

    def test_market_passes_through(self):
        from prop_hedge.events import OrderType
        from prop_hedge.sizing import mirrored_order_type as m
        assert m(OrderType.MARKET) is OrderType.MARKET

    def test_the_mirror_waits_for_the_same_price_move(self):
        """prop BUY LIMIT @P fills on a FALL to P; so must the hedge."""
        from prop_hedge.events import OrderType, Side
        from prop_hedge.mt5.fakes import _triggers
        from prop_hedge.mt5.session import PendingOrder
        from prop_hedge.sizing import mirrored_order_type

        P = 2645.0
        prop = PendingOrder(ticket=1, symbol="XAUUSD", side=Side.BUY,
                            order_type=OrderType.LIMIT, volume=1.0,
                            price_open=P, sl=None, tp=None)
        hedge = PendingOrder(ticket=2, symbol="XAUUSD", side=Side.SELL,
                             order_type=mirrored_order_type(OrderType.LIMIT),
                             volume=1.0, price_open=P, sl=None, tp=None)

        # price falls through P: BOTH must trigger
        bid, ask = 2643.96, 2644.04
        assert _triggers(prop, bid=bid, ask=ask)
        assert _triggers(hedge, bid=bid, ask=ask)

        # price above P: NEITHER may trigger
        bid, ask = 2649.96, 2650.04
        assert not _triggers(prop, bid=bid, ask=ask)
        assert not _triggers(hedge, bid=bid, ask=ask)


def test_basis_is_measured_in_the_brokers_own_points():
    """The units trap that put the ledger out by 10x.

    Gold quotes at 2 decimals on some brokers and 3 on others. The SAME fill is
    31.6 points or 316 points depending on whose point you use, and the control
    host was hardcoding 0.01 while the agent read 0.001 off the symbol spec.
    Every threshold and the Phase 0 readiness gate read that column.
    """
    prop_entry, hedge_entry = 4112.870, 4113.186          # the first live fill

    assert basis_points(prop_entry, hedge_entry, 0.001) == pytest.approx(316, abs=1)
    assert basis_points(prop_entry, hedge_entry, 0.01) == pytest.approx(31.6, abs=0.1)
    # Same money either way -- which is exactly why the error is invisible
    # until a threshold is compared against it.
    assert abs(prop_entry - hedge_entry) == pytest.approx(0.316, abs=0.001)


def test_the_measured_basis_reaches_the_control_host():
    """It is carried on HEDGE_PLACED so the server never has to guess the
    digits of a broker it has no connection to."""
    from prop_hedge.events import Event, Kind
    ev = Event(kind=Kind.HEDGE_PLACED, prop_ticket=1, basis_points=316.0)
    assert Event.from_dict(ev.to_dict()).basis_points == 316.0
