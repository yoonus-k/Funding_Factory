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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from prop_hedge.config import Config
from prop_hedge.events import Side
from prop_hedge.mt5.session import Mt5Session


class FakeSymbol:
    """Just enough of `symbol_info` for a spec read."""

    def __init__(self, *, point=0.001, digits=3, filling_mode=2):
        self.name = "XAUUSDr"
        self.point = point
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

    def __init__(self, **kw):
        self._symbol = FakeSymbol(**kw)
        self.requests: list[dict] = []

    def symbol_info(self, _name):
        return self._symbol

    def symbol_info_tick(self, _name):
        class T:
            bid, ask = 4050.000, 4050.160
        return T()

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
