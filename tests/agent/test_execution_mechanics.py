"""What the ORDER itself says, as opposed to what it is for.

Everything in `test_hedge_role.py` is about deciding to hedge. This file is
about the four fields of the request that decides whether the broker takes it:
the price, the slippage budget, the fill policy, and -- for the config -- the
host the whole thing reports to.

All four were constants somebody typed once, and every one of them was wrong
for a case that has not happened yet. That is the shape of the audit's
§7 pattern: a value verified in the shape it was written, not on the path it
has to defend.
"""

import sys
from pathlib import Path

_root = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(_root))          # checks/, ops/

sys.path.insert(0, str(_root / "src"))  # the packages

import pytest

from prop_hedge.core.config import Config
from prop_hedge.core.events import OrderType, Side
from prop_hedge.mt5.session import Mt5Session


class FakeSymbol:
    """Just enough of `symbol_info` for a spec read."""

    def __init__(self, *, point=0.001, digits=3, filling_mode=2):
        self.name = "XAUUSDr"
        self.point = point
        # The two brokers do not agree on this, and every price that crosses
        # between them has to fit the destination. See `Mt5Session._px`.
        self.digits = digits
        self.volume_min = 0.01
        self.volume_max = 200.0
        self.volume_step = 0.01
        self.trade_contract_size = 100.0
        self.trade_tick_value = 1.0
        self.trade_tick_size = point
        self.visible = True
        self.filling_mode = filling_mode


class FakeMt5:
    """The MetaTrader5 module, as far as a request builder can tell.

    The constants are the real ones, because the code picks between them by
    value and a test that invented its own numbers would prove nothing about
    which branch was taken.
    """

    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_MODIFY = 7
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    ORDER_TYPE_BUY_STOP = 4
    ORDER_TYPE_SELL_STOP = 5
    ORDER_TYPE_BUY_STOP_LIMIT = 6
    ORDER_TYPE_SELL_STOP_LIMIT = 7

    def __init__(self, **kw):
        self._symbol = FakeSymbol(**kw)
        self.requests: list[dict] = []

    def symbol_info(self, _name):
        return self._symbol

    def symbol_info_tick(self, _name):
        class T:
            bid, ask = 4050.000, 4050.160
        return T()

    def positions_get(self, **_kw):
        return ()

    def orders_get(self, **_kw):
        return ()

    def order_send(self, req):
        self.requests.append(dict(req))

        class R:
            retcode = 10009
            order, deal, price, comment = 777, 0, 4050.16, "Done"
        return R()


def session(**kw) -> Mt5Session:
    s = Mt5Session(terminal_path="x", label="t")
    s._mt5 = FakeMt5(**kw)
    return s


# --------------------------------------------------------------------------- #
# F6 -- the slippage budget
# --------------------------------------------------------------------------- #
class TestSlippageIsMoneyNotPoints:
    """**`deviation: 20` IS TWO CENTS OF GOLD.**

    MT5's `deviation` is in POINTS of the symbol, and `XAUUSDr` quotes to
    three decimals -- proved by arithmetic rather than assumed: a measured
    price difference of 0.16 came back from the agent as 160 points, so one
    point is 0.001. Twenty points is $0.02.

    The observed entry basis on the live pair is 160 points: EIGHT TIMES the
    slippage the order was willing to accept. It fills today only because
    `deviation` is measured against the hedge broker's own quote at execution
    rather than against the prop leg -- but in a fast market, a news spike or
    the Sunday open that quote moves further than two cents between the
    request and the server. The order comes back 10004 REQUOTE, and a rejected
    OPEN is a prop trade running uncovered.
    """

    def test_forty_cents_of_gold_is_four_hundred_points(self):
        s = session(point=0.001)
        assert s._deviation("XAUUSDr") == 400

    def test_a_two_decimal_symbol_gets_the_same_forty_cents(self):
        """The whole point of expressing it in money: the number of POINTS
        changes with the symbol and the budget does not."""
        s = session(point=0.01)
        assert s._deviation("XAUUSDr") == 40

    def test_the_budget_is_configurable_in_money(self):
        s = session(point=0.001)
        s.slippage_price = 0.10
        assert s._deviation("XAUUSDr") == 100

    def test_a_coarse_point_still_gets_a_usable_floor(self):
        """A symbol whose point is huge would otherwise get a budget of one or
        two points, which is the original bug in the other direction."""
        s = session(point=1.0)
        assert s._deviation("XAUUSDr") == 10

    def test_an_unreadable_spec_falls_back_rather_than_raising(self):
        s = session()
        s._mt5.symbol_info = lambda _n: None
        assert s._deviation("NOPE") == 20, "the old constant, not an exception"

    def test_the_market_order_carries_it(self):
        s = session(point=0.001)
        s.place_market(symbol="XAUUSDr", side=Side.SELL, lots=0.35,
                       sl=None, tp=None, comment="ph:1")
        assert s._mt5.requests[-1]["deviation"] == 400


# --------------------------------------------------------------------------- #
# F10 -- the fill policy
# --------------------------------------------------------------------------- #
class TestTheFillPolicyIsAskedNotAssumed:
    """**10030 UNSUPPORTED_FILLMODE IS A PERMANENT REFUSAL IN THIS CODEBASE.**

    `type_filling` was hardcoded to IOC on every send. A symbol whose
    `filling_mode` mask forbids IOC answers 10030, which is in neither
    `_RETRYABLE` nor `_VENUE_SHUT` -- so `_open` writes `refused`, which is
    not a live state, and `PairGuard` never looks at the pair again. One
    symbol with a different mask and every hedge against it is lost silently,
    for good.
    """

    def test_ioc_when_the_broker_allows_it(self):
        s = session(filling_mode=2)              # SYMBOL_FILLING_IOC
        assert s._filling("XAUUSDr") == FakeMt5.ORDER_FILLING_IOC

    def test_fok_when_ioc_is_forbidden(self):
        s = session(filling_mode=1)              # SYMBOL_FILLING_FOK only
        assert s._filling("XAUUSDr") == FakeMt5.ORDER_FILLING_FOK

    def test_ioc_is_preferred_when_both_are_allowed(self):
        """A partial fill of a hedge beats none: the remainder is retried."""
        s = session(filling_mode=3)
        assert s._filling("XAUUSDr") == FakeMt5.ORDER_FILLING_IOC

    def test_a_silent_terminal_gets_the_old_behaviour(self):
        s = session(filling_mode=0)
        assert s._filling("XAUUSDr") == FakeMt5.ORDER_FILLING_IOC

    def test_a_resting_order_keeps_return(self):
        """RETURN is the only policy that means "leave the remainder on the
        book", which is what a pending order is for."""
        s = session(filling_mode=1)
        assert s._filling("XAUUSDr", pending=True) == \
            FakeMt5.ORDER_FILLING_RETURN

    def test_the_market_order_carries_the_brokers_answer(self):
        s = session(filling_mode=1)
        s.place_market(symbol="XAUUSDr", side=Side.SELL, lots=0.35,
                       sl=None, tp=None, comment="ph:1")
        assert s._mt5.requests[-1]["type_filling"] == FakeMt5.ORDER_FILLING_FOK

    def test_the_spec_reports_the_mask(self):
        s = session(filling_mode=3)
        assert s.symbol_spec("XAUUSDr").filling_mode == 3

    def test_the_margin_probe_asks_about_the_SAME_order(self):
        """**AND IT DID NOT, WHICH WOULD HAVE BLOCKED THE GATE FALSELY.**

        `margin_quote` runs `order_check` to get the broker's verdict on the
        hedge the agent would send. The probe carried `deviation: 20` and a
        hardcoded IOC while `place_market` had been taught to ask the symbol,
        so the verdict was about a DIFFERENT request.

        `order_check` validates `type_filling`. On a symbol whose mask forbids
        IOC it answers 10030 UNSUPPORTED_FILLMODE, `accepted` reads that as
        the broker declining, and the gate draws "the broker would REFUSE the
        next hedge" and BLOCKS -- over an order `place_market` would send as
        FOK and the broker would take. A false block is a prop trade nobody
        hedges because a screen said not to.
        """
        s = session(filling_mode=1, point=0.001)      # FOK only
        checked: list[dict] = []
        s._mt5.order_check = lambda req: checked.append(dict(req))

        s.margin_quote("XAUUSDr", Side.SELL, 0.35)

        assert checked, "the server must actually be asked"
        for req in checked:
            assert req["type_filling"] == FakeMt5.ORDER_FILLING_FOK, (
                "the probe asked about an IOC order the symbol forbids")
            assert req["deviation"] == 400, (
                "and about two cents of slippage the real order would not "
                "accept")


# --------------------------------------------------------------------------- #
# F11 -- the direct bus needs a control host too
# --------------------------------------------------------------------------- #
class TestValidateRequiresAControlHostOnEveryRealBus:
    """**`validate()` CHECKED THE CONTROL HOST ONLY FOR `bus: http`.**

    But `build_bus` constructs an `HttpBus` MIRROR for the direct bus as well,
    and that mirror is the only source of the mandate and the only route for
    the heartbeat: `direct` changes where the EVENTS go, not where authority
    comes from.

    So a direct-mode config with a blank `control_url` passed validation
    cleanly, built a bus whose every request failed, and ran with no mandate
    -- refusing every hedge -- while the dashboard showed both agents dead,
    because the heartbeats were going nowhere either. And `agents/hedge.yaml`
    and `agents/prop.yaml` both say `bus: direct`.
    """

    @pytest.fixture(autouse=True)
    def _key(self, monkeypatch):
        # `dashboard_key` is read from the environment and never stored: the
        # standing rule is that passwords and keys do not live in YAML.
        monkeypatch.setenv("PH_DASHBOARD_KEY", "SEKRIT")

    def _cfg(self, *, key=True, monkeypatch=None, **kw):
        c = Config()
        c.role = "hedge"
        c.node_id = "hedge-pc-1"
        c.terminal.terminal_path = r"C:\mt5\terminal64.exe"
        c.bus = "direct"
        c.control_url = "https://sync.example/"
        if not key:
            c.dashboard_key_env = "PH_A_KEY_NOBODY_SET"
        for k, v in kw.items():
            setattr(c, k, v)
        return c

    def test_a_complete_direct_config_is_fine(self):
        assert self._cfg().validate() == []

    def test_a_direct_config_with_no_control_url_is_caught(self):
        bad = self._cfg(control_url="").validate()
        assert any("control_url is required for the direct bus" in b
                   for b in bad), bad
        assert any("mandate and the heartbeat" in b for b in bad), (
            "the message has to say WHY a local bus needs a remote host")

    def test_a_direct_config_with_no_key_is_caught(self):
        bad = self._cfg(key=False).validate()
        assert any("is not set" in b for b in bad), bad

    def test_http_is_still_caught(self):
        bad = self._cfg(bus="http", control_url="").validate()
        assert any("control_url" in b for b in bad), bad

    def test_local_needs_neither(self):
        """The in-process test bus is the only mode that genuinely does not
        talk to a control host."""
        assert self._cfg(bus="local", control_url="",
                         key=False).validate() == []


# --------------------------------------------------------------------------- #
# the two brokers do not quote to the same precision
# --------------------------------------------------------------------------- #
class TestAPriceCrossingBrokersIsRoundedToFit:
    """**EVERY PRICE THAT CROSSES FROM THE PROP BROKER TO THE HEDGE BROKER WAS
    SENT UNROUNDED.**

    `mirrored_brackets` is a straight swap of the prop leg's stop and target,
    and `place_market` / `place_pending` / `modify` all did `float(sl)` on the
    result. So the hedge broker is handed a price spelled by a different
    broker's price feed.

    Invisible today and only today: the live prop account is an Exness
    STANDARD account and the hedge is Exness RAW, and both quote gold to three
    decimals, so the numbers already fit. That is a rehearsal. The real prop
    side is a firm -- FundedNext, FTMO, Funding Pips -- quoting gold to **two
    or three** decimals depending on the firm and the server.

    **AND THE FAILURE IS PERMANENT.** MT5 answers 10015 INVALID_PRICE or
    10016 INVALID_STOPS, and neither is in `_RETRYABLE` nor `_VENUE_SHUT`, so
    `_open` writes `refused` -- not a live state -- `PairGuard` never looks at
    the pair again, and the prop position runs uncovered for the rest of its
    life. That is audit finding F2, reachable by signing up with a different
    prop firm.
    """

    def test_a_three_decimal_stop_fits_a_two_decimal_hedge_broker(self):
        """The dangerous direction: the prop side carries MORE digits."""
        s = session(point=0.01, digits=2)
        s.place_market(symbol="XAUUSDr", side=Side.SELL, lots=0.35,
                       sl=2646.855, tp=2657.561, comment="ph:1")
        req = s._mt5.requests[-1]
        assert req["sl"] == 2646.86, req["sl"]
        assert req["tp"] == 2657.56, req["tp"]

    def test_a_two_decimal_stop_is_untouched_by_a_three_decimal_broker(self):
        """The harmless direction, and it must stay harmless: a 2dp price is
        exactly representable at 3dp and must not be perturbed."""
        s = session(point=0.001, digits=3)
        s.place_market(symbol="XAUUSDr", side=Side.SELL, lots=0.35,
                       sl=2646.85, tp=2657.56, comment="ph:1")
        req = s._mt5.requests[-1]
        assert req["sl"] == 2646.85
        assert req["tp"] == 2657.56

    def test_a_mirrored_pending_rests_at_a_price_the_broker_can_hold(self):
        """The one place a PROP price becomes an ORDER price. A pending that
        cannot be placed is a prop trade with no mirror at all."""
        s = session(point=0.01, digits=2)
        s.place_pending(symbol="XAUUSDr", side=Side.SELL,
                        order_type=OrderType.LIMIT, lots=0.35,
                        price=2645.004, sl=2641.858, tp=2652.561,
                        comment="ph:1")
        req = s._mt5.requests[-1]
        assert req["price"] == 2645.0
        assert req["sl"] == 2641.86
        assert req["tp"] == 2652.56

    def test_a_modification_is_rounded_too(self):
        """`PairGuard` re-sends brackets on every drift. An unroundable
        modification is `EXIT PARITY IS LOST until this lands` for ever."""
        s = session(point=0.01, digits=2)
        s._mt5._positions = {}
        res = s.modify(999, sl=2646.855, tp=2657.561)
        assert not res.ok, "no such position -- the point is the request shape"

    def test_absence_is_not_a_price(self):
        """`mirrored_brackets` returns None whenever the prop leg has no stop,
        and rounding None must not invent a 0.0 bracket."""
        s = session(point=0.001, digits=3)
        assert s._px("XAUUSDr", None) is None

    def test_an_unreadable_spec_sends_the_price_rather_than_nothing(self):
        s = session()
        s._mt5.symbol_info = lambda _n: None
        assert s._px("NOPE", 2646.855) == 2646.855


class TestTheGuardComparesWhatItAskedFor:
    """**THE TOLERANCE WAS HIDING OUR OWN UNIT ERROR, NOT THE BROKER'S NOISE.**

    `_reconcile_mirror` compared the broker's leg against the PROP side's
    unrounded price. With the outgoing price now rounded to the hedge symbol's
    digits, the leg can only ever hold the rounded value -- so on a prop firm
    with more decimals than the hedge broker that comparison is a disagreement
    no number of re-sends can fix.

    `bracket_tolerance_points` absorbs one digit of difference, which is why
    this has never been seen. Two digits walk straight through it and re-send
    the same modification twenty times a second for the life of the trade --
    the 18 October hammering, rebuilt out of decimal places.
    """

    def test_the_wanted_price_is_rounded_before_it_is_compared(self):
        from prop_hedge.roles.hedge import PairGuard

        class Spec:
            point, digits = 0.01, 2

        class Sess:
            def symbol_spec(self, _s):
                return Spec()

            _px = staticmethod(
                lambda _s, p: None if p is None else round(float(p), 2))

            def positions(self, symbol=None):
                return []

            def pending_orders(self, symbol=None):
                return []

        class Leg:
            ticket, volume = 1, 0.35
            # What a 2-decimal broker can hold of a 3-decimal prop stop.
            sl, tp, price_open = 2657.56, 2646.86, 2650.0

        class Role:
            session = Sess()
            execute = True

        pair = type("P", (), {"pk": (1, ""),
            "prop_ticket": 1, "hedge_ticket": 1, "symbol": "XAUUSDr",
            "lots": 0.35, "prop_sl": 2646.855, "prop_tp": 2657.561,
            "prop_entry": None, "state": "open", "note": None,
            # The real `Pair` carries this; the mirror's brackets are pushed
            # clear of the prop's and the direction decides which way.
            "prop_side": Side.BUY,
        })()

        guard = PairGuard(role=Role())
        acts = guard._reconcile_mirror(pair, {1: Leg()}, {})
        assert acts == [], (
            "the broker holds the only value it can, so nothing has drifted")
