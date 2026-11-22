"""Sizing, anchored to the simulator's own numbers.

The figures below are not invented for the test -- they are the workbook's
Hedge/Trade column and lot sizes observed in the 2025 backtest. If this file goes
red, the live agent has drifted from the oracle and the oracle is right.
"""

import sys
from pathlib import Path

_root = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(_root))          # checks/, ops/

sys.path.insert(0, str(_root / "src"))  # the packages

import pytest

from prop_hedge.core.sizing import (
    LotSpec, basis_points, mirrored_brackets, size_hedge,
)

# XAUUSD on Exness: point 0.01, 1 lot = 100 oz, so $1 per point per lot.
GOLD = LotSpec(min_lot=0.01, max_lot=200.0, lot_step=0.01,
               point_value=1.0, contract_size=100.0)

# What the 2025 backtest happened to risk per trade. NOT a setting any more,
# here or anywhere: the trader sizes each trade on its own merits, and these
# are simply the sizes the oracle's rows were taken at.
P1_RISK = 10.0 / 3.0
FUNDED_RISK = 2.0


class TestKIsPerPoint:
    """Row 9 of Prop_hedge.xlsx, read the way the model actually works.

    `hedge_per_trade(K, risk)` used to live in `sizing`, and the agent sized a
    hedge from a NOMINAL risk per trade. It is gone, because the nominal was a
    fiction -- the trader risks what the setup is worth, 1% to 4.5%. K is
    dollars per percentage POINT of prop drawdown, so a trade's cover is K
    times that trade's own size, and these are the same three rows.
    """

    @pytest.mark.parametrize("k, risk, expected", [
        (60.0, P1_RISK, 200.0),       # Phase 1,  sunk 600
        (108.0, P1_RISK, 360.0),      # Phase 2,  sunk 1080
        (162.0, FUNDED_RISK, 324.0),  # Funded,   sunk 1620
    ])
    def test_matches_the_workbook(self, k, risk, expected):
        assert k * risk == pytest.approx(expected, abs=0.01)

    def test_the_cover_follows_the_trade(self):
        """One K answers every trade size, which is the whole point."""
        k = 60.0
        assert [k * r for r in (1.0, 2.5, 4.5)] == [60.0, 150.0, 270.0]
        # ...and only the TOTAL fall matters, not how it was split up.
        assert k * (1.0 + 2.5 + 4.5) == pytest.approx(k * 8.0)


class TestSizeHedge:
    def test_funded_peak_matches_the_backtest(self):
        """K=348.32, a 2% prop trade on a 139-point stop: 5.00 lots live.

        Sized lot-proportionally, which is the only path there is now. The
        factor is K scaled to the account and the prop trade's own size does
        the rest.
        """
        start, contract = 100_000.0, 100.0
        factor = 348.32 * 100.0 / start
        prop_lots = (FUNDED_RISK / 100.0 * start) / (contract * 1.39)
        s = size_hedge(k_per_percent=348.32, stop_distance_points=139.0,
                       spec=GOLD, max_hedge_lots=6.0, prop_lots=prop_lots,
                       lots_per_prop_lot=factor, prop_contract_size=contract)
        assert s.ok, s.refusal
        assert s.lots == pytest.approx(5.01, abs=0.01)
        assert s.hedge_per_trade == pytest.approx(696.64, abs=2.0)

    def test_rounds_down_never_up(self):
        """Rounding up over-hedges, which makes blowing up profitable."""
        s = size_hedge(k_per_percent=100.0, stop_distance_points=1050.0,
                       spec=GOLD, max_hedge_lots=6.0,
                       prop_lots=1.0, lots_per_prop_lot=0.19047)
        assert s.raw_lots == pytest.approx(0.19047, abs=0.0001)
        assert s.lots == 0.19          # not 0.20

    def test_k_zero_turns_the_hedge_off(self):
        """Payouts have retired the sunk cost. The model working, not a fault."""
        s = size_hedge(k_per_percent=0.0, stop_distance_points=315.0,
                       spec=GOLD, max_hedge_lots=6.0,
                       prop_lots=1.0, lots_per_prop_lot=0.068)
        assert not s.ok
        assert "nothing left to recover" in s.refusal

    def test_without_the_factor_it_refuses_rather_than_guessing(self):
        """The fallback is GONE, and this is why.

        It multiplied K by a nominal risk per trade and divided by the stop,
        so a trade at a third of nominal was hedged three times over -- and an
        over-hedged blow-up pays out MORE than was sunk, which turns failing
        the challenge into a profit. There is no nominal risk to fall back to
        any more, so the only honest answer is to refuse.
        """
        s = size_hedge(k_per_percent=60.0, stop_distance_points=315.0,
                       spec=GOLD, max_hedge_lots=6.0,
                       prop_lots=0.10, lots_per_prop_lot=0.0)
        assert not s.ok
        assert "nominal risk" in s.refusal

    def test_a_stopless_trade_is_hedged_lot_for_lot(self):
        """The price move cancels out of the mirror, so no stop is needed to
        size. Refusing here left the prop position completely unhedged, which is
        strictly worse than hedging it without a mirrored bracket."""
        s = size_hedge(k_per_percent=75.0,
                       stop_distance_points=0.0, spec=GOLD, max_hedge_lots=6.0,
                       prop_lots=4.0, lots_per_prop_lot=0.075)
        assert s.ok, s.refusal
        assert s.method == "lot_proportional"
        assert s.lots == pytest.approx(0.30)

    def test_lot_proportional_tracks_the_REAL_risk_not_the_nominal(self):
        """The bug this replaces, and the reason the fallback is gone.

        Stop-distance sizing multiplied K by the mandate's nominal risk%, so
        it assumed every prop trade was sized to exactly that. Risk 1% instead
        of 3.33% and it over-hedged 3.3x -- which makes a blow-up pay out MORE
        than the sunk cost and turns failure into profit, breaking the
        invariant the whole model rests on. The trader risks anywhere from 1%
        to 4.5%, so being wrong was the normal case and not the edge one.
        """
        # Same stop, a third of the size: the hedge must be a third as big.
        big = size_hedge(k_per_percent=60.0,
                         stop_distance_points=3000.0, spec=GOLD,
                         max_hedge_lots=6.0, prop_lots=11.11,
                         lots_per_prop_lot=0.06)
        small = size_hedge(k_per_percent=60.0,
                           stop_distance_points=3000.0, spec=GOLD,
                           max_hedge_lots=6.0, prop_lots=3.33,
                           lots_per_prop_lot=0.06)
        # 0.6666 and 0.1998, each to the NEAREST step rather than floored --
        # see `size_hedge` on the carry. Flooring made the first 0.66 and the
        # second 0.19, both short, every time.
        assert big.lots == pytest.approx(0.67)
        assert small.lots == pytest.approx(0.20)
        assert big.lots > small.lots * 3

    def test_a_different_contract_size_is_scaled_not_assumed(self):
        """A mini contract on one side would silently make the hedge a tenth of
        what it should be."""
        mini = size_hedge(k_per_percent=75.0,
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
        s = size_hedge(k_per_percent=348.0, stop_distance_points=50.0,
                       spec=GOLD, max_hedge_lots=6.0,
                       prop_lots=20.0, lots_per_prop_lot=0.348)
        assert not s.ok
        assert "refusing rather than under-hedging" in s.refusal
        assert s.raw_lots > 6.0        # still reported, for the dashboard

    def test_below_broker_minimum_refuses_rather_than_rounding_up(self):
        s = size_hedge(k_per_percent=1.0, stop_distance_points=10_000.0,
                       spec=GOLD, max_hedge_lots=6.0,
                       prop_lots=0.01, lots_per_prop_lot=0.001)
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
        from prop_hedge.core.events import OrderType
        from prop_hedge.core.sizing import mirrored_order_type as m
        assert m(OrderType.LIMIT) is OrderType.STOP
        assert m(OrderType.STOP) is OrderType.LIMIT

    def test_market_passes_through(self):
        from prop_hedge.core.events import OrderType
        from prop_hedge.core.sizing import mirrored_order_type as m
        assert m(OrderType.MARKET) is OrderType.MARKET

    def test_the_mirror_waits_for_the_same_price_move(self):
        """prop BUY LIMIT @P fills on a FALL to P; so must the hedge."""
        from prop_hedge.core.events import OrderType, Side
        from prop_hedge.mt5.fakes import _triggers
        from prop_hedge.mt5.session import PendingOrder
        from prop_hedge.core.sizing import mirrored_order_type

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
    from prop_hedge.core.events import Event, Kind
    ev = Event(kind=Kind.HEDGE_PLACED, prop_ticket=1, basis_points=316.0)
    assert Event.from_dict(ev.to_dict()).basis_points == 316.0


# --------------------------------------------------------------------------- #
# the ceiling is aggregate
# --------------------------------------------------------------------------- #
def _spec():
    from prop_hedge.core.sizing import LotSpec
    return LotSpec(min_lot=0.01, max_lot=200.0, lot_step=0.01,
                   point_value=1.0, contract_size=100.0)


def _size(**kw):
    from prop_hedge.core.sizing import size_hedge
    base = dict(k_per_percent=60.0, stop_distance_points=315.0, spec=_spec(),
                max_hedge_lots=1.0, prop_lots=5.0, lots_per_prop_lot=0.2,
                prop_contract_size=100.0)
    return size_hedge(**(base | kw))


def test_the_ceiling_counts_what_is_already_open():
    """**`max_hedge_lots` WAS PER TRADE AND NOTHING SUMMED THE BOOK.** Three
    concurrent prop positions produced three independent hedges, each measured
    against the same ceiling, with no limit at all on the total -- so a 6.00
    "safety limit" permitted 18 lots. One lot of gold is $100 of P&L per $1.00
    of gold; 18 is $1,800, against a float of about $1,360."""
    assert _size(already_open_lots=0.0).lots == pytest.approx(1.0)
    over = _size(already_open_lots=0.5)
    assert not over.ok
    assert "0.50 already open" in over.refusal
    assert "0.50 lots of room left" in over.refusal


def test_the_room_left_is_what_is_compared():
    """1.00 of ceiling, 0.40 open, a 0.60 hedge: exactly fits."""
    fits = _size(already_open_lots=0.4, prop_lots=3.0)
    assert fits.ok and fits.lots == pytest.approx(0.6)


def test_zero_open_is_the_old_behaviour_exactly():
    """The default must not change how a single trade is sized -- every other
    sizing test in this file relies on it."""
    assert _size().lots == _size(already_open_lots=0.0).lots


class TestTheLotCarry:
    """The remainder a trade could not place belongs to the NEXT trade.

    The invariant the model rests on is about the STAGE: summed over its
    trades, the hedge returns K x (total prop loss %). Rounding each trade on
    its own broke that by ~8% every time, because `lots_per_prop_lot` is ~0.06
    and the broker's step is 0.01 -- one step is a sixth of the whole hedge.
    """

    SPEC = LotSpec(min_lot=0.01, max_lot=50.0, lot_step=0.01,
                   point_value=1.0, contract_size=100.0)

    def _size(self, prop_lots, carry):
        return size_hedge(k_per_percent=62.2278, stop_distance_points=300.0,
                          spec=self.SPEC, max_hedge_lots=6.0,
                          prop_lots=prop_lots, lots_per_prop_lot=0.0622278,
                          carry=carry)

    def test_account_1_would_have_settled_positive(self):
        """The five real trades of the lineage that lost 37.82.

        Prop lots read off MT5-1's own log, 11-17 Nov 2026. Flooring placed
        0.07/0.09/0.06/0.12/0.04 and gave up 41.27 of a 55.61 shortfall.
        """
        prop = [1.24, 1.51, 1.00, 1.96, 0.78]
        carry, placed, exact = 0.0, 0.0, 0.0
        for lots in prop:
            s = self._size(lots, carry)
            assert s.ok, s.refusal
            carry = s.carry_out
            placed += s.lots
            exact += lots * 0.0622278
        # Flooring placed 0.38 lots against 0.4046 wanted -- 6.1% short, and
        # worse where it mattered because the biggest miss was on a losing
        # trade. With the carry the stage is within half a step, full stop.
        assert placed == pytest.approx(0.40, abs=1e-9)
        assert abs(placed - exact) <= self.SPEC.lot_step / 2 + 1e-9
        assert abs(carry) <= self.SPEC.lot_step / 2 + 1e-9

    def test_the_running_total_never_drifts(self):
        """Twenty identical trades: flooring loses a step every time."""
        carry, placed = 0.0, 0.0
        for _ in range(20):
            s = self._size(1.0, carry)
            carry, placed = s.carry_out, placed + s.lots
        exact = 20 * 0.0622278
        assert abs(placed - exact) <= self.SPEC.lot_step / 2 + 1e-9
        # What the old behaviour would have done, for the contrast.
        assert 20 * 0.06 == pytest.approx(1.20)
        assert placed == pytest.approx(1.24, abs=1e-9)

    def test_over_hedging_is_bounded_at_half_a_step(self):
        """The reason flooring was there at all: a blow-up must never return
        MORE than the sunk cost. It cannot, by more than half a step."""
        carry, placed, exact = 0.0, 0.0, 0.0
        for lots in (0.9, 1.7, 0.3, 2.4, 1.1, 0.05, 3.3, 0.8):
            s = self._size(lots, carry)
            carry = s.carry_out
            placed += s.lots
            exact += lots * 0.0622278
            assert placed - exact <= self.SPEC.lot_step / 2 + 1e-9

    def test_a_trade_too_small_to_hedge_still_refuses_but_keeps_its_place(self):
        """A naked prop trade is still reported as one -- the carry is not a
        quiet IOU -- but its size is not thrown away either."""
        s = self._size(0.05, 0.0)          # 0.0031 lots, under the 0.01 minimum
        assert not s.ok and "below broker minimum" in s.refusal
        assert s.carry_out == pytest.approx(0.05 * 0.0622278)
        # And the next ordinary trade picks it up.
        nxt = self._size(1.0, s.carry_out)
        assert nxt.ok and nxt.lots == pytest.approx(0.07)

    def test_a_ceiling_refusal_does_not_poison_the_carry(self):
        """A whole unhedged trade is not rounding dust. Feeding it forward
        would hand the next trade a lot of extra size."""
        s = size_hedge(k_per_percent=62.2278, stop_distance_points=300.0,
                       spec=self.SPEC, max_hedge_lots=1.0, prop_lots=100.0,
                       lots_per_prop_lot=0.0622278, carry=0.004)
        assert not s.ok and "over ceiling" in s.refusal
        assert s.carry_out == pytest.approx(0.004)


class TestTheMirrorsBracketsSitBeyondThePropsOwn:
    """Mirrored at the SAME prices the two legs do not close together.

    A prop LONG takes profit by selling at the BID; its mirror SHORT stops out
    by buying at the ASK, so the hedge's stop is reached a whole spread
    earlier -- every time, plus whatever two brokers' quotes differ by.
    18 Nov 2026, pair 294839030/396893456: both brackets at 3789.41, the hedge
    stopped out first and the prop reached it two minutes later.
    """

    def test_a_long_props_mirror_shifts_UP_at_both_ends(self):
        """First to take profit, last to take a loss."""
        sl, tp = mirrored_brackets(prop_sl=3749.48, prop_tp=3789.41,
                                   prop_is_long=True, buffer_pct=0.02)
        assert sl == pytest.approx(3789.41 * 1.0002)
        assert tp == pytest.approx(3749.48 * 1.0002)
        # ABOVE the prop's target: a rising market takes the prop's profit
        # before it can stop the mirror out.
        assert sl > 3789.41
        # ABOVE the prop's stop: a falling market banks the mirror's gain
        # before the prop stops out -- so the mirror is never left open and
        # in profit with nothing to mirror.
        assert tp > 3749.48

    def test_a_short_props_mirror_shifts_DOWN_at_both_ends(self):
        sl, tp = mirrored_brackets(prop_sl=3781.00, prop_tp=3740.00,
                                   prop_is_long=False, buffer_pct=0.02)
        assert sl == pytest.approx(3740.00 * 0.9998)
        assert tp == pytest.approx(3781.00 * 0.9998)
        assert sl < 3740.00 and tp < 3781.00

    def test_no_sequence_of_prices_stops_out_both_legs(self):
        """**THE WHOLE POINT, AND THE FIRST VERSION FAILED IT.**

        It pushed each bracket away from the mirror's own entry, so on a
        falling market the prop's stop came FIRST and the mirror was left
        open, deep in profit, with its stop forty points away. Price reverses,
        the mirror runs into it, and both legs lose -- the race the buffer
        exists to prevent, rebuilt on the other side.
        """
        prop_sl, prop_tp = 3749.48, 3789.41
        sl, tp = mirrored_brackets(prop_sl=prop_sl, prop_tp=prop_tp,
                                   prop_is_long=True, buffer_pct=0.02)
        # Falling: the mirror's target is reached before the prop's stop.
        assert tp > prop_sl
        # Rising: the prop's target is reached before the mirror's stop.
        assert prop_tp < sl
        # So whichever way price goes, the leg that WINS closes first and the
        # mirror can never be stopped out while the prop is still open.
        assert sorted((prop_sl, tp, prop_tp, sl)) == [prop_sl, tp, prop_tp, sl]

    def test_the_buffer_beats_the_basis_that_caused_it(self):
        """0.02% on gold at 3789 is $0.76, against the 0.564 measured on the
        pair that demonstrated the race."""
        sl, tp = mirrored_brackets(prop_sl=3749.48, prop_tp=3789.41,
                                   prop_is_long=True, buffer_pct=0.02)
        assert sl - 3789.41 > 0.564
        assert tp - 3749.48 > 0.564

    def test_zero_is_the_old_behaviour_exactly(self):
        assert mirrored_brackets(prop_sl=1.0, prop_tp=2.0, prop_is_long=True,
                                 buffer_pct=0.0) == (2.0, 1.0)

    def test_a_missing_bracket_stays_missing(self):
        """A prop trade with no stop is a hedge with no target, buffered or
        not -- there is no number to push out."""
        assert mirrored_brackets(prop_sl=None, prop_tp=None,
                                 prop_is_long=True, buffer_pct=0.02) == (None, None)
        sl, tp = mirrored_brackets(prop_sl=None, prop_tp=3789.41,
                                   prop_is_long=True, buffer_pct=0.02)
        assert tp is None and sl > 3789.41
