"""The terminal boundary. The only module that imports `MetaTrader5`.

Everything above this file takes a `Session` and therefore works against
`FakeSession` in tests -- which is the single largest practical gain of moving
off MQL5, since the whole hedge lifecycle becomes testable with no terminal and
no market.

THE SINGLETON
-------------
`MetaTrader5.initialize(path=...)` binds the CALLING PROCESS to exactly one
terminal; there is no second handle. Watching one terminal while trading another
needs two OS processes (plan 4.2). `_PROCESS_BOUND` makes a second `connect()` in
the same process fail loudly instead of silently stealing the first one's
connection, because the failure mode otherwise is a hedge role quietly reading
the prop terminal.

Alternating initialize/shutdown to serve both roles from one process is not
supported and must not be added: it drops connection state and misses fills on
the one path that cannot afford it.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from time import monotonic, sleep
from typing import Protocol, runtime_checkable

from prop_hedge.core.events import OrderType, Side

log = logging.getLogger(__name__)

_PROCESS_BOUND: str | None = None


class SessionError(RuntimeError):
    pass


class ReadOnlyViolation(SessionError):
    """Something tried to send an order through a read-only session.

    Plan 4.3: the factory NEVER sends an order to a prop account. This exception
    exists so that invariant is enforced by the type system rather than by
    everyone remembering it.
    """


@dataclass(frozen=True, slots=True)
class SymbolSpec:
    name: str
    point: float
    digits: int
    min_lot: float
    max_lot: float
    lot_step: float
    contract_size: float
    point_value: float      # $ per point per lot
    #: The broker's `SYMBOL_FILLING_*` BITMASK for this symbol -- which fill
    #: policies it will accept. Carried because `type_filling` was hardcoded
    #: to IOC on every send, and a symbol whose mask forbids IOC answers
    #: 10030 UNSUPPORTED_FILLMODE: a retcode in neither `_RETRYABLE` nor
    #: `_VENUE_SHUT`, so it reads as a permanent refusal and the prop trade
    #: goes uncovered for good. 0 means the terminal did not say, and the
    #: caller falls back to IOC -- which is what every symbol this has ever
    #: run against accepts.
    filling_mode: int = 0
    #: `trade_tick_size` -- the smallest price increment the broker will
    #: ACCEPT, which is not always its `point`. Gold on this account has
    #: tick == point == 0.001 (measured 30 Oct), so rounding to `digits`
    #: already lands on a tick here. It is carried because a coarser tick is
    #: the one version of the precision problem that can outrun the guard's
    #: tolerance -- see `_px`. 0 means the terminal did not say, and `_px`
    #: falls back to `digits`.
    tick_size: float = 0.0


@dataclass(frozen=True, slots=True)
class Position:
    ticket: int
    symbol: str
    side: Side
    volume: float
    price_open: float
    sl: float | None
    tp: float | None
    profit: float
    # MT5's position profit EXCLUDES both of these. `swap` is on the position
    # itself; `commission` is only ever on the DEALS, so it reads 0 here and is
    # recovered by `closed_cost` after the close.
    swap: float = 0.0
    commission: float = 0.0
    comment: str = ""


@dataclass(frozen=True, slots=True)
class PendingOrder:
    ticket: int
    symbol: str
    side: Side
    order_type: OrderType
    volume: float
    price_open: float
    sl: float | None
    tp: float | None
    comment: str = ""


@dataclass(frozen=True, slots=True)
class AccountInfo:
    login: int
    balance: float
    equity: float
    margin_free: float
    currency: str
    # False when the terminal's Algo Trading switch is off, OR when the account
    # is read-only (investor login). Plan 11: detected at startup and on every
    # reconnect, because silently not hedging is worse than refusing to run.
    trade_allowed: bool
    # The account's NOMINAL leverage, and the margin currently committed.
    #
    # Neither of these sizes anything -- `margin_for` does that. They are here
    # because the two questions they answer have no other source: has the
    # broker changed this account's tier under us (leverage), and how close is
    # the float to a stop-out (equity / margin). The hedge account carries a
    # position worth many times its own equity, so the second one is not
    # academic.
    leverage: int = 0
    margin: float = 0.0
    #: As the terminal spells it, which is the only spelling that logs in.
    server: str = ""

    @property
    def margin_level(self) -> float | None:
        """Equity as a percentage of margin in use. None when nothing is open.

        This is the number the broker liquidates on, so it is the number worth
        watching. `margin_free` alone cannot say how close the account is: a
        thin account with nothing open has plenty of free margin right up until
        the moment it has a position.
        """
        if self.margin <= 0:
            return None
        return self.equity / self.margin * 100.0


@dataclass(frozen=True, slots=True)
class OrderResult:
    ok: bool
    ticket: int | None = None
    price: float | None = None
    retcode: int | None = None
    comment: str = ""

    @property
    def retryable(self) -> bool:
        """Whether sending the same order again, NOW, is sane.

        Requotes, price-off and busy-server are transient. Invalid volume or no
        money are not -- retrying those just burns the window during which the
        hedge still would have been useful.
        """
        return self.retcode in _RETRYABLE

    @property
    def venue_shut(self) -> bool:
        """The request was fine. The market will not take it yet.

        A weekend, a session break, a halt, or a terminal with algo trading
        switched off. This is a THIRD answer, and the code only had two: an
        order that worked and an order that failed. A shut market is neither.
        There is nothing to resend in the next quarter second, nothing an
        operator can do, and nothing wrong with the system -- so a caller that
        retries should space its attempts out, and a caller that alerts should
        say it once.

        The code had no way to ask, so `PairGuard` read "Market closed" as a
        failed close, left the pair in `closing`, and retried on the next poll:
        twenty rejected orders a second, each one an ERROR, for as long as the
        weekend lasted. See `PairGuard._attempt_close`.

        The comment is checked as well as the retcode because not every broker
        bothers with 10018 -- Exness answers the text, and the text is the only
        thing some gateways pass through.
        """
        if self.retcode in _VENUE_SHUT:
            return True
        low = self.comment.lower()
        return "market closed" in low or "market is closed" in low


# MT5 TRADE_RETCODE_* values. Named here rather than imported so this module
# parses without the package installed (tests, CI, Linux).
_RETRYABLE = {
    10004,  # REQUOTE
    10021,  # PRICE_OFF
    10006,  # REJECT
    10008,  # PLACED but unconfirmed
    10010,  # DONE_PARTIAL
    # 10024, not 10027. 10027 is CLIENT_DISABLES_AT -- the terminal's own Algo
    # Trading button -- which resending cannot fix and which belongs below.
    10024,  # TOO_MANY_REQUESTS
    10031,  # connection lost
    # **A PRICE-RELATIVE REJECTION IS NOT A PERMANENT ONE, AND BOTH OF THESE
    # WERE BEING TREATED AS PERMANENT.**
    #
    # Neither 10015 nor 10016 was in this set or in `_VENUE_SHUT`, so `_open`
    # wrote `refused` for them -- which is not a live state, so `PairGuard`
    # never looked at the pair again and the prop position ran uncovered for
    # the rest of its life. That is finding F2 exactly, for a retcode class
    # nobody had enumerated.
    #
    # And they are reached by ordinary conditions, not by a bug:
    #
    #   * a bracket closer to the market than the broker's
    #     `trade_stops_level`, which is 0 on `XAUUSDr` (measured 30 Oct) and
    #     is NOT zero on every broker -- a mirrored stop is placed wherever
    #     the prop trade's stop happens to be, so nothing on our side
    #     controls the distance;
    #   * a price inside the freeze level;
    #   * a price the broker cannot represent -- which `_px` now prevents,
    #     but prevention and recovery are different jobs.
    #
    # Each of those clears as the market moves away, so retrying is the right
    # answer; and the ladder doubles 0.25s -> 60s, so a cause that does NOT
    # clear is one order a minute with a standing critical beside it, rather
    # than twenty a second or a pair quietly abandoned.
    #
    # 10014 INVALID_VOLUME and 10013 INVALID_REQUEST stay OUT: those are our
    # own bugs and no amount of waiting fixes them.
    10015,  # INVALID_PRICE
    10016,  # INVALID_STOPS
}

#: Not a rejection: a closed door. Wait, do not escalate, do not hammer.
_VENUE_SHUT = {
    10017,  # TRADE_DISABLED     - trading disabled for this account
    10018,  # MARKET_CLOSED      - the weekend, or a session break
    10026,  # SERVER_DISABLES_AT - the broker switched algo trading off
    10027,  # CLIENT_DISABLES_AT - the terminal's own Algo Trading button
    10029,  # FROZEN             - inside the broker's freeze level
}
RETCODE_DONE = 10009

#: MT5 `DEAL_ENTRY_*` values that SETTLE a position, as opposed to opening one.
#: A deal list without one of these in it has not finished the round turn, so
#: there is nothing in it to measure. Named here for the same reason as the
#: retcodes above: this module parses without the package installed.
_DEAL_CLOSES = {
    1,  # DEAL_ENTRY_OUT      - closed by an order
    2,  # DEAL_ENTRY_INOUT    - reversed through zero
    3,  # DEAL_ENTRY_OUT_BY   - closed against an opposite position
}


@dataclass(frozen=True, slots=True)
class MarginQuote:
    """What the next order would cost, and whether it would be taken.

    **TWO ANSWERS, BECAUSE THE SECOND ONE IS THE ONE THAT MATTERS.** A margin
    figure says what a hedge would hold; `accepted` says whether the broker
    would take it at all. They are not the same question: an order can be
    priced perfectly and still be refused.

    `source` is how the figure was obtained, and it is reported rather than
    hidden because the two are not equally trustworthy:

      "server"  -- `order_check`, the same call the terminal makes to decide
                   whether to grey out the Buy button. The server's own
                   answer, under whatever rule it has in force this instant.
      "local"   -- `order_calc_margin`, a formula the TERMINAL evaluates:
                   symbol spec and account leverage, nothing else. On this
                   broker `margin_initial` is 0.0, so it reduces to
                   notional / account_leverage and returns the account tier
                   for ever. It cannot show a restriction, by construction.
      "none"    -- the question could not be asked.
    """
    margin: float | None
    accepted: bool | None = None     # None: the server was not asked
    retcode: int | None = None
    comment: str = ""
    source: str = "none"


#: What `order_check` returns when the request is fine. 0 is what the Python
#: binding gives for a clean check; 10009 is TRADE_RETCODE_DONE, which some
#: builds return instead. Anything else is the broker declining, and the two
#: that matter here are 10019 (no money) and 10018 (market closed).
MARGIN_CHECK_OK = (0, 10009)


@runtime_checkable
class Session(Protocol):
    """What the roles are allowed to know about a terminal."""

    # -- reads ------------------------------------------------------------
    def alive(self) -> bool: ...
    def account(self) -> AccountInfo: ...
    def positions(self, symbol: str | None = None) -> list[Position]: ...
    def pending_orders(self, symbol: str | None = None) -> list[PendingOrder]: ...
    def symbol_spec(self, symbol: str) -> SymbolSpec: ...
    def tick(self, symbol: str) -> tuple[float, float]: ...   # (bid, ask)
    def margin_for(self, symbol: str, side: Side,
                   lots: float) -> float | None: ...
    def margin_quote(self, symbol: str, side: Side,
                     lots: float) -> MarginQuote: ...
    def charged_cost(self, position_ticket: int) -> float: ...
    def closed_cost(self, position_ticket: int) -> float: ...
    def closed_pnl(self, position_ticket: int) -> float | None: ...
    def settled(self, position_ticket: int) -> dict | None: ...

    # -- writes (a read-only session raises ReadOnlyViolation) -------------
    def place_market(self, *, symbol: str, side: Side, lots: float,
                     sl: float | None, tp: float | None,
                     comment: str) -> OrderResult: ...
    def place_pending(self, *, symbol: str, side: Side, order_type: OrderType,
                      lots: float, price: float, sl: float | None,
                      tp: float | None, comment: str) -> OrderResult: ...
    def modify(self, ticket: int, *, sl: float | None, tp: float | None,
               price: float | None = None) -> OrderResult: ...
    def close(self, ticket: int, *, lots: float | None = None) -> OrderResult: ...
    def cancel(self, ticket: int) -> OrderResult: ...


class ReadOnly:
    """Wraps a session so every write raises. Used for the prop terminal.

    Belt and braces: an investor login already cannot place an order at the
    broker, and this makes a stray call fail in our own process with a clear
    message rather than as an opaque retcode from the server.
    """

    __slots__ = ("_inner",)

    def __init__(self, inner: Session) -> None:
        self._inner = inner

    # lifecycle and reads pass through -- connecting is not a write
    def connect(self) -> None:
        fn = getattr(self._inner, "connect", None)
        if fn:
            fn()

    def shutdown(self) -> None:
        fn = getattr(self._inner, "shutdown", None)
        if fn:
            fn()

    @property
    def inner(self) -> Session:
        return self._inner

    def alive(self) -> bool: return self._inner.alive()
    def account(self) -> AccountInfo: return self._inner.account()
    def positions(self, symbol=None): return self._inner.positions(symbol)
    def pending_orders(self, symbol=None): return self._inner.pending_orders(symbol)
    def symbol_spec(self, symbol): return self._inner.symbol_spec(symbol)
    def tick(self, symbol): return self._inner.tick(symbol)
    def margin_for(self, symbol, side, lots):
        return self._inner.margin_for(symbol, side, lots)
    def margin_quote(self, symbol, side, lots):
        return self._inner.margin_quote(symbol, side, lots)
    def closed_cost(self, position_ticket): return self._inner.closed_cost(position_ticket)
    def charged_cost(self, position_ticket):
        return self._inner.charged_cost(position_ticket)
    def closed_pnl(self, position_ticket): return self._inner.closed_pnl(position_ticket)
    def settled(self, position_ticket): return self._inner.settled(position_ticket)

    def _refuse(self, what: str):
        raise ReadOnlyViolation(
            f"{what} attempted on a READ-ONLY session. The factory never sends "
            f"orders to a prop account (plan 4.3); hedge execution belongs to "
            f"the personal account only."
        )

    def place_market(self, **kw): self._refuse("place_market")
    def place_pending(self, **kw): self._refuse("place_pending")
    def modify(self, ticket, **kw): self._refuse("modify")
    def close(self, ticket, **kw): self._refuse("close")
    def cancel(self, ticket): self._refuse("cancel")


# ---------------------------------------------------------------------------
# IS THE TERMINAL ALREADY THERE?
# ---------------------------------------------------------------------------
# `MetaTrader5.initialize(path=...)` does not only attach. If it cannot reach
# that terminal's IPC it **launches** one -- bare: no `/portable`, no
# `/config:startup.ini`, and therefore no credentials.
#
# 11 November 2026, MT5-1. The terminal was briefly busy synchronising, the
# prop agent's reconnect timed out, the package started a second copy of it,
# and the box came back with a terminal sitting on a login dialog asking for a
# password that lives in a file it was never handed. Every retry after that
# timed out against the dialog, so the agent could not heal itself either.
#
# `attach_only` is the promise that this agent never logs a terminal in.
# Starting one without its config breaks that promise from the other side: not
# the wrong account, but no account at all. So the promise is kept by refusing
# to call `initialize` when the terminal is not already running -- the launcher
# owns terminals (`mt5 start N`, `mt5 heal`), and it is the only thing that
# knows about `startup.ini`.
#
# **A CAPABILITY TEST, NOT A PLATFORM TEST.** The agent runs under the Wine
# python, where `os.name` is "nt" and `/proc` is readable anyway and lists the
# Windows command lines (`C:\MT5-1\terminal64.exe /portable /config:...`).
# A host that cannot answer -- a native Windows PC -- returns None, and nothing
# is enforced there, which leaves that setup exactly as it was.

def _running_terminal_cmdlines() -> list[list[str]] | None:
    """Every running MT5 terminal's argv, or None if we cannot tell.

    Our own process is skipped. A command line that merely MENTIONS a terminal
    -- this function's own test run, an editor, a `grep` -- is not a terminal.
    """
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return None
    me = str(os.getpid())
    out: list[list[str]] = []
    for pid in pids:
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                raw = fh.read()
        except OSError:          # it exited between listdir and open
            continue
        if b"terminal64.exe" not in raw:
            continue
        out.append([a for a in raw.decode("utf-8", "replace").split("\x00") if a])
    return out


def _terminal_is_running(path: str) -> bool | None:
    r"""True / False / None for "cannot tell on this host".

    **THE TERMINAL IS WHAT argv[0] SAYS IT IS.** A running terminal looks like
    `C:\MT5-1\terminal64.exe /portable /config:C:\MT5-1\startup.ini`, so the
    path is argv[0] and nothing else has to be true.

    Two looser tests were tried and both say yes to things that are not a
    terminal: a SUBSTRING test matched the program doing the asking, whose own
    `-c` source named the path, and an ANY-ARGUMENT test matched
    `grep -r C:\MT5-1\terminal64.exe /etc`. The `start.exe /exec <path>`
    wrapper wine leaves beside each terminal is deliberately not counted
    either: if the wrapper outlives the terminal, "running" is exactly the
    wrong answer, because the point of asking is to stop the MetaTrader5
    package starting a replacement of its own.
    """
    argvs = _running_terminal_cmdlines()
    if argvs is None:
        return None
    want = path.replace("/", "\\").lower()
    return any(argv and argv[0].replace("/", "\\").lower() == want
               for argv in argvs)


# ---------------------------------------------------------------------------
# The real thing
# ---------------------------------------------------------------------------

class Mt5Session:
    """A live MetaTrader 5 terminal, reached over the package's IPC.

    `MetaTrader5` is imported inside `connect()` so this module is importable
    anywhere -- tests and CI never need the package, and neither does a Linux
    control host.
    """

    def __init__(self, *, terminal_path: str, login: int | None = None,
                 password: str | None = None, server: str | None = None,
                 label: str = "mt5", attach_only: bool = False) -> None:
        self.terminal_path = terminal_path
        self.label = label
        self._login = login
        self._password = password
        self._server = server
        # See `TerminalConfig.attach_only`: do not hand credentials to
        # `initialize`, because that re-logs the TERMINAL, not this process.
        self.attach_only = bool(attach_only)
        self._mt5 = None
        # How long `_round_turn` waits for the CLOSING deal to file. Two
        # seconds against a thing that normally takes milliseconds, on a path
        # that runs once per pair close -- and the alternative is booking a
        # profit of zero. See `_round_turn`.
        self.deal_wait_seconds: float = 2.0
        # **HOW MUCH SLIPPAGE AN ORDER WILL ACCEPT, IN THE PRICE'S OWN UNITS.**
        # See `_deviation`: this was 20 POINTS, hardcoded, which on a
        # three-decimal gold symbol is two cents.
        self.slippage_price: float = 0.40

    # -- lifecycle --------------------------------------------------------
    def connect(self) -> None:
        global _PROCESS_BOUND
        if _PROCESS_BOUND and _PROCESS_BOUND != self.label:
            raise SessionError(
                f"this process is already bound to terminal '{_PROCESS_BOUND}'. "
                f"The MetaTrader5 package is a per-process singleton: run the "
                f"prop and hedge roles as separate processes (plan 4.2)."
            )

        # See `_terminal_is_running`: refused BEFORE the import, because the
        # damage is done by `initialize` itself.
        if self.attach_only and _terminal_is_running(self.terminal_path) is False:
            raise SessionError(
                f"{self.label}: {self.terminal_path} is not running, and this "
                f"agent attaches to terminals -- it never starts one. "
                f"`MetaTrader5.initialize` would launch it without its startup "
                f"config, and it would come up on a login dialog with no "
                f"credentials. Start it with `mt5 start N`, or leave it to "
                f"`mt5 heal`; this agent connects on its next retry."
            )

        import MetaTrader5 as mt5     # noqa: N813  (vendor casing)
        self._mt5 = mt5

        kw = {"path": self.terminal_path}
        if self._login is not None and not self.attach_only:
            kw |= {"login": int(self._login), "password": self._password,
                   "server": self._server}
        if not mt5.initialize(**kw):
            raise SessionError(f"initialize failed for {self.label}: {mt5.last_error()}")

        _PROCESS_BOUND = self.label
        info = self.account()

        # **THE ACCOUNT MUST BE THE ONE WE WERE TOLD TO USE.**
        #
        # Until now `login` was only ever an instruction to `initialize`, and
        # nothing afterwards checked that it had been obeyed -- so an attach
        # that landed somewhere else, or a terminal somebody had re-logged by
        # hand, came up looking perfectly healthy. `HedgeRole._wrong_account`
        # catches it at order time, which is the right last line of defence and
        # the wrong first one: by then the agent has been reporting heartbeats
        # about the wrong account for however long it has been up.
        #
        # Refusing here costs a restart. Not refusing costs an agent that
        # believes it is hedging and is not, or -- with `execute` on and a
        # shared Wine prefix -- one placing orders on a prop account.
        if self._login is not None and int(info.login or 0) != int(self._login):
            mt5.shutdown()
            _PROCESS_BOUND = None
            raise SessionError(
                f"{self.label}: terminal {self.terminal_path} is logged into "
                f"{info.login}, not the configured {self._login}. Refusing to "
                f"run against an account this agent was not told to use."
            )

        log.info("%s connected: login=%s balance=%.2f trade_allowed=%s%s",
                 self.label, info.login, info.balance, info.trade_allowed,
                 " (attached, not logged in)" if self.attach_only else "")

    def shutdown(self) -> None:
        global _PROCESS_BOUND
        if self._mt5 is not None:
            self._mt5.shutdown()
        _PROCESS_BOUND = None

    def alive(self) -> bool:
        if self._mt5 is None:
            return False
        try:
            return self._mt5.terminal_info() is not None and self._mt5.account_info() is not None
        except Exception:
            return False

    # -- reads ------------------------------------------------------------
    def account(self) -> AccountInfo:
        a = self._mt5.account_info()
        if a is None:
            raise SessionError(f"{self.label}: account_info() is None")
        return AccountInfo(login=a.login, balance=a.balance, equity=a.equity,
                           margin_free=a.margin_free, currency=a.currency,
                           trade_allowed=bool(a.trade_allowed),
                           leverage=int(getattr(a, "leverage", 0) or 0),
                           margin=float(getattr(a, "margin", 0.0) or 0.0),
                           server=str(getattr(a, "server", "") or ""))

    def positions(self, symbol: str | None = None) -> list[Position]:
        raw = (self._mt5.positions_get(symbol=symbol) if symbol
               else self._mt5.positions_get())
        return [self._position(p) for p in (raw or ())]

    def pending_orders(self, symbol: str | None = None) -> list[PendingOrder]:
        raw = (self._mt5.orders_get(symbol=symbol) if symbol
               else self._mt5.orders_get())
        out = []
        for o in raw or ():
            ot = _ORDER_TYPE.get(o.type)
            if ot is None:          # a market order in flight; not a pending
                continue
            out.append(PendingOrder(
                ticket=o.ticket, symbol=o.symbol, side=_ORDER_SIDE[o.type],
                order_type=ot, volume=o.volume_current, price_open=o.price_open,
                sl=o.sl or None, tp=o.tp or None, comment=o.comment or ""))
        return out

    def symbol_spec(self, symbol: str) -> SymbolSpec:
        s = self._mt5.symbol_info(symbol)
        if s is None:
            raise SessionError(f"{self.label}: unknown symbol {symbol!r}")
        if not s.visible:
            self._mt5.symbol_select(symbol, True)
            s = self._mt5.symbol_info(symbol)
        # $ per point per lot. tick_value is per tick, so scale by how many
        # points a tick spans -- they differ on instruments with tick_size > point.
        ppp = s.trade_tick_value * (s.point / s.trade_tick_size) if s.trade_tick_size else 0.0
        return SymbolSpec(name=s.name, point=s.point, digits=s.digits,
                          min_lot=s.volume_min, max_lot=s.volume_max,
                          lot_step=s.volume_step, contract_size=s.trade_contract_size,
                          point_value=ppp,
                          filling_mode=int(getattr(s, "filling_mode", 0) or 0),
                          tick_size=float(getattr(s, "trade_tick_size", 0.0)
                                          or 0.0))

    def tick(self, symbol: str) -> tuple[float, float]:
        t = self._mt5.symbol_info_tick(symbol)
        if t is None:
            raise SessionError(f"{self.label}: no tick for {symbol!r}")
        return t.bid, t.ask

    def charged_cost(self, position_ticket: int) -> float:
        """What this position has cost SO FAR, while it is still open.

        **COMMISSION IS TAKEN AT THE OPEN, NOT AT THE CLOSE.** The balance
        drops by the whole round turn's commission within a second or two of
        the position appearing; `closed_cost` reads the same figure, but only
        once there is a closing deal to wait for. Between those two moments the
        money has left the account and nothing in our books has said so.

        27 Oct 2026: the float's balance sat 7.00 below what the ledger
        computed for three hours and raised `hedge_ledger_drift`. There was no
        missing money. The open hedge on prop 2129870098 had been charged its
        7.00 at 15:01:00 for a position opened at 15:01:01, and the books do
        not record a cost until the pair closes -- so the gap was that
        commission, and it would have closed itself the moment the trade did.
        The reconciliation had been doing this on every open position all
        along; a 0.33-lot hedge hides inside the tolerance and a 1.00-lot one
        does not.

        Unlike `closed_cost` this does NOT wait for a settling deal -- there
        isn't one yet, and waiting two seconds per open position on a path
        that runs every heartbeat would be its own problem. It sums what has
        been filed, which for a live position is the opening deal.
        """
        if self._mt5 is None:
            return 0.0
        try:
            deals = self._mt5.history_deals_get(position=int(position_ticket))
        except Exception as exc:
            log.debug("no deals for open position %s: %s", position_ticket, exc)
            return 0.0
        total = 0.0
        for d in deals or ():
            total += float(getattr(d, "commission", 0.0) or 0.0)
            total += float(getattr(d, "swap", 0.0) or 0.0)
        # Positive is a COST, matching `exec_cost` everywhere else: the broker
        # files commission as a negative number on the deal.
        return round(-total, 2)

    def margin_for(self, symbol: str, side: Side,
                   lots: float) -> float | None:
        """What the broker would charge to open this order RIGHT NOW.

        The figure alone, for callers that only have to decide whether the
        float can carry it. `margin_quote` is the same question with the
        broker's verdict attached.

        None means the question could not be asked -- an unknown symbol, no
        tick, a terminal that went away. The caller treats that as "unknown",
        never as "affordable": refusing to hedge because a check failed would
        be the check doing the damage it exists to prevent.
        """
        return self.margin_quote(symbol, side, lots).margin

    def margin_quote(self, symbol: str, side: Side,
                     lots: float) -> MarginQuote:
        """**ASK THE SERVER, AND ASK IT THE RIGHT QUESTION.**

        Neither of MT5's two margin calls answers "what would this order
        cost" on its own.

        `order_calc_margin` is a LOCAL formula: the terminal reads the symbol
        specification and the account leverage and divides for itself. Here
        `margin_initial` is 0.0, so it reduces to notional / account_leverage
        and returns the account tier for ever -- a flat 1:2000 at every size
        from 0.01 to 5 lots, measured one minute before an FOMC release on
        28 Oct 2026. A server-side restriction is invisible to it.

        `order_check` goes to the server, but it returns **the ACCOUNT's
        margin after the order, not the order's own cost**. With
        `margin_hedged = 0` that is netted against what is already open, and
        the netting is total. Measured at 20:07 UTC with a BUY 0.35 running:

            SELL 0.35 ->   0.00    fully offset
            SELL 1.00 -> 132.32    (1.00 - 0.35) x 203.57
            BUY  0.07 ->  85.61    71.36 already held + 14.25

        Reading that as the order's cost made the gate print 1:3080 -- higher
        than the account's own tier, which is impossible and was the giveaway.

        **So: the MARGINAL margin of one lot, measured on the server.** Two
        checks a lot apart, both clear of whatever is open; the difference is
        the server's per-lot rate under whatever rule is in force. It came
        back 203.57 on both sides at 20:07 -- 407,142 / 203.57 = 1:2000.

        The verdict is asked separately at the size that would really be
        sent: a "no money" on a 2-lot probe says nothing about a 0.07 hedge.

        **Nothing is placed, modified or reserved.** None means the question
        could not be asked, which the caller treats as unknown, never as
        affordable.
        """
        if self._mt5 is None:
            return MarginQuote(margin=None)
        try:
            bid, ask = self.tick(symbol)
        except Exception as exc:
            log.debug("no tick to price margin for %s: %s", symbol, exc)
            return MarginQuote(margin=None)
        buy = side is Side.BUY
        price = ask if buy else bid
        kind = (self._mt5.ORDER_TYPE_BUY if buy else self._mt5.ORDER_TYPE_SELL)

        # **THE PROBE MUST BE THE ORDER WE WOULD ACTUALLY SEND.** This carried
        # `deviation: 20` and a hardcoded IOC while `place_market` had been
        # taught to ask the symbol -- so the verdict below was about a
        # DIFFERENT request from the one the agent would place.
        #
        # It is not cosmetic. `order_check` VALIDATES `type_filling`: on a
        # symbol whose mask forbids IOC it answers 10030 UNSUPPORTED_FILLMODE,
        # which `accepted` reads as the broker declining -- so the gate would
        # draw "the broker would REFUSE the next hedge" and BLOCK, over an
        # order that `place_market` would now send as FOK and the broker would
        # take. A false block is a prop trade nobody hedges because a screen
        # said not to.
        #
        # Caught by benchmarking the fixes against the audit rather than
        # against my own notes: F10 was applied to the send path and not to
        # the path that asks the broker about it, which is the audit's own
        # section 7 fault committed while closing the audit.
        fill = self._filling(symbol)
        slip = self._deviation(symbol)

        def ask_server(volume: float):
            try:
                return self._mt5.order_check({
                    "action": self._mt5.TRADE_ACTION_DEAL, "symbol": symbol,
                    "volume": round(float(volume), 2), "type": kind,
                    "price": price, "deviation": slip,
                    "type_filling": fill,
                    "type_time": self._mt5.ORDER_TIME_GTC})
            except Exception as exc:
                log.debug("order_check failed for %s at %s: %s",
                          symbol, volume, exc)
                return None

        # -- the verdict, on the order that would really be sent -----------
        accepted = retcode = None
        comment = ""
        try:
            spec = self.symbol_spec(symbol)
            step = float(spec.lot_step or 0.01) or 0.01
            size = max(float(spec.min_lot or step),
                       round(float(lots) / step) * step)
        except Exception:
            size = max(0.01, float(lots))
        verdict = ask_server(size)
        if verdict is not None:
            retcode = int(getattr(verdict, "retcode", -1))
            comment = str(getattr(verdict, "comment", "") or "")
            accepted = retcode in MARGIN_CHECK_OK

        # -- the cost, as the marginal margin of ONE LOT -------------------
        open_volume = 0.0
        try:
            open_volume = sum(p.volume for p in self.positions(symbol))
        except Exception as exc:
            log.debug("cannot total the open volume on %s: %s", symbol, exc)
        base = round(open_volume + 1.0, 2)
        lo, hi = ask_server(base), ask_server(round(base + 1.0, 2))
        if lo is not None and hi is not None:
            per_one = (float(getattr(hi, "margin", 0.0) or 0.0)
                       - float(getattr(lo, "margin", 0.0) or 0.0))
            if per_one > 0:
                return MarginQuote(margin=round(per_one * float(lots), 2),
                                   accepted=accepted, retcode=retcode,
                                   comment=comment, source="server")

        try:
            need = self._mt5.order_calc_margin(kind, symbol, float(lots), price)
        except Exception as exc:
            log.debug("order_calc_margin failed for %s: %s", symbol, exc)
            return MarginQuote(margin=None)
        if need is None:
            return MarginQuote(margin=None)
        return MarginQuote(margin=float(need), accepted=accepted,
                           retcode=retcode, comment=comment, source="local")

    # -- what an order is allowed to accept -------------------------------
    def _deviation(self, symbol: str) -> int:
        """The slippage budget, in POINTS of this symbol.

        **`deviation` IS IN POINTS, AND IT WAS HARDCODED TO 20.** `XAUUSDr`
        quotes to three decimals -- proved by arithmetic rather than assumed:
        a measured price difference of 0.16 came back from the agent as 160
        points, so one point is 0.001. Twenty points is therefore **two cents
        of gold**, against an observed entry basis on the live pair of 160
        points. Eight times the slippage the order was willing to accept.

        It fills today only because `deviation` is measured against the hedge
        broker's own quote at the moment of execution, not against the prop
        leg. In a fast market, a news spike or the Sunday open, that quote
        moves more than two cents between the request and the server, the
        order comes back 10004 REQUOTE or 10021 PRICE_OFF -- and a rejected
        OPEN is a prop trade running uncovered until `PairGuard` gets one in.
        A rejected close is cheaper: the pair stays `closing` and is retried.

        So the budget is expressed in money, where a person can judge it, and
        converted to the symbol's own points here. Forty cents on gold is
        about an eighth of the median stop and more than twice the worst entry
        basis measured so far.

        A floor of 10 points, because a symbol with a coarse point -- a
        two-decimal index, say -- would otherwise get a budget of one or two,
        which is the same bug in the other direction.
        """
        try:
            point = float(self.symbol_spec(symbol).point or 0.0)
        except Exception as exc:
            log.debug("no spec to size the slippage for %s: %s", symbol, exc)
            return 20
        if point <= 0:
            return 20
        return max(10, int(round(float(self.slippage_price) / point)))

    def _px(self, symbol: str, price: float | None) -> float | None:
        """A price from the PROP broker, rounded to what the HEDGE broker can
        hold.

        **THE TWO BROKERS DO NOT QUOTE TO THE SAME PRECISION, AND EVERY PRICE
        THAT CROSSES BETWEEN THEM WAS SENT UNROUNDED.** `place_market`,
        `place_pending` and `modify` all did `float(sl)` on a number that came
        off the prop account, and `mirrored_brackets` is a straight swap -- so
        the prop leg's stop is sent to the hedge broker exactly as the prop
        broker spelled it.

        That is invisible today and only today. Both accounts are Exness and
        both quote gold to three decimals, so the numbers already fit. The
        live prop account is a rehearsal: the real one is a prop firm --
        FundedNext, FTMO, Funding Pips -- and those quote gold to **two or
        three** decimals depending on the firm and the server. The first
        2-decimal hedge symbol, or any pair where the prop side carries more
        digits than the hedge side, turns `sl=2646.855` into a request the
        broker cannot represent.

        **AND THAT FAILURE IS PERMANENT, NOT TRANSIENT.** MT5 answers 10015
        INVALID_PRICE or 10016 INVALID_STOPS, and neither is in `_RETRYABLE`
        nor in `_VENUE_SHUT` -- so `_open` writes `refused`, which is not a
        live state, `PairGuard` never looks at the pair again, and the prop
        position runs uncovered for the rest of its life. That is exactly
        finding F2 of the edge-case audit, reachable by nothing more than
        signing up with a different prop firm.

        **THE TICK, NOT ONLY THE DIGITS, AND THE DIFFERENCE IS THE ONE CASE
        THAT CAN OUTRUN THE GUARD.** `trade_tick_size` is the smallest
        increment the broker will accept and it is not always the `point`: a
        symbol can quote five decimals and trade in half-pips. Rounding to
        `digits` would send a price the broker still has to snap, and
        `PairGuard` then compares its leg against a number it never held.
        The arithmetic matters here --

            rounding to the symbol's own DIGITS moves a price by at most
            point/2, and the guard's tolerance is 1.0 x point. So a digit
            mismatch, however many digits, is ALWAYS within half the
            tolerance and can never make the guard re-send.

            snapping to a TICK coarser than two points moves it by up to
            tick/2, which exceeds that tolerance -- and then the guard asks
            for a price the broker cannot hold, twenty times a second, for
            the life of the trade.

        The second is the 18 October hammering rebuilt, and it is the reason
        this rounds to the tick. (An earlier version of this docstring claimed
        a two-digit mismatch would do it. That was wrong: the ratio is always
        1:2 regardless of the gap. Measured on `XAUUSDr` 30 Oct, tick == point
        == 0.001, so this account is in the safe case today and the real prop
        firms are the unknown.)

        Rounding here rather than at the call sites because there are six of
        them across three request builders, and the one that gets forgotten is
        the one that costs a trade. `None` passes through: an absent bracket is
        not a price, and `mirrored_brackets` returns None whenever the prop leg
        has no stop.
        """
        if price is None:
            return None
        try:
            spec = self.symbol_spec(symbol)
            digits, tick = int(spec.digits), float(spec.tick_size or 0.0)
        except Exception as exc:
            log.debug("no spec for %s, sending the price as-is: %s",
                      symbol, exc)
            return float(price)
        if tick > 0:
            # Snap to the tick, then trim to the digits: the division
            # reintroduces binary noise (2646.86 / 0.01 is not exact) and a
            # price carrying it is one more thing for the broker to reject.
            return round(round(float(price) / tick) * tick, digits)
        return round(float(price), digits)

    def _filling(self, symbol: str, *, pending: bool = False) -> int:
        """The fill policy this symbol will actually accept.

        **10030 UNSUPPORTED_FILLMODE IS A PERMANENT REFUSAL IN THIS
        CODEBASE.** It is in neither `_RETRYABLE` nor `_VENUE_SHUT`, so
        `_open` writes `refused` for it -- not a live state -- and the guard
        never looks at the pair again. One symbol with a different fill mask
        and every hedge against it is lost silently, for good.

        Nothing about this account requires IOC: it was hardcoded because it
        works on Exness's gold. The mask says which policies the broker will
        take, so it is read instead of assumed. IOC first, because a partial
        fill of a hedge beats none and the remainder is retried; then FOK.

        A resting order is a different question: RETURN is the only policy
        that means "leave the remainder on the book", which is what a pending
        order is for, so that one keeps its own answer.
        """
        m = self._mt5
        mask = 0
        try:
            mask = int(self.symbol_spec(symbol).filling_mode or 0)
        except Exception as exc:
            log.debug("no filling mask for %s: %s", symbol, exc)
        if pending:
            return m.ORDER_FILLING_RETURN
        if mask & 2:                              # SYMBOL_FILLING_IOC
            return m.ORDER_FILLING_IOC
        if mask & 1:                              # SYMBOL_FILLING_FOK
            return m.ORDER_FILLING_FOK
        # The terminal said nothing, or said something this build does not
        # know. IOC is what every symbol this has run against accepts, and it
        # is what the code did unconditionally until now.
        return m.ORDER_FILLING_IOC

    # -- writes -----------------------------------------------------------
    def place_market(self, *, symbol, side, lots, sl, tp, comment) -> OrderResult:
        bid, ask = self.tick(symbol)
        req = {
            "action": self._mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(lots),
            "type": (self._mt5.ORDER_TYPE_BUY if side is Side.BUY
                     else self._mt5.ORDER_TYPE_SELL),
            "price": ask if side is Side.BUY else bid,
            "deviation": self._deviation(symbol),
            "comment": comment[:31],
            "type_time": self._mt5.ORDER_TIME_GTC,
            "type_filling": self._filling(symbol),
        }
        # Rounded to what THIS broker can hold -- see `_px`. These numbers
        # came off the prop account, which may quote to more decimals.
        if sl:
            req["sl"] = self._px(symbol, sl)
        if tp:
            req["tp"] = self._px(symbol, tp)
        return self._send(req)

    def place_pending(self, *, symbol, side, order_type, lots, price, sl, tp,
                      comment) -> OrderResult:
        req = {
            "action": self._mt5.TRADE_ACTION_PENDING,
            "symbol": symbol,
            "volume": float(lots),
            "type": self._pending_type(side, order_type),
            # The mirrored pending rests at the PROP order's own price, so this
            # is the one place a prop price becomes an order price. See `_px`.
            "price": self._px(symbol, price),
            "comment": comment[:31],
            "type_time": self._mt5.ORDER_TIME_GTC,
            "type_filling": self._filling(symbol, pending=True),
        }
        if sl:
            req["sl"] = self._px(symbol, sl)
        if tp:
            req["tp"] = self._px(symbol, tp)
        return self._send(req)

    def modify(self, ticket: int, *, sl, tp, price=None) -> OrderResult:
        """Move the brackets of a position, or the brackets AND PRICE of an order.

        **THESE ARE TWO DIFFERENT REQUESTS AT THE BROKER AND ONLY ONE WAS
        IMPLEMENTED.** A position's brackets move with TRADE_ACTION_SLTP,
        addressed by `position`. A resting order's move with
        TRADE_ACTION_MODIFY, addressed by `order` -- a different action, a
        different field, and it carries a `price` that SLTP has no concept of.

        Sent the old way, a pending ticket was looked up in `positions()`,
        found nothing, and came back `position N not found` without a single
        byte reaching the terminal. The hedge role logged that as a warning and
        moved on, so every edit to a resting mirror failed in a way that looked
        like ordinary noise. Nothing retried it and nothing added it up.

        `price` is required by TRADE_ACTION_MODIFY whether or not it is what
        changed -- omit it and the request carries price 0, which the server
        rejects as an invalid price. So the order's CURRENT price is read and
        resent when the caller has nothing to say about it.
        """
        pos = [p for p in self.positions() if p.ticket == ticket]
        if pos:
            if price is not None and abs(float(price) - pos[0].price_open) > 1e-9:
                # Not a broker limitation to work around: a filled position's
                # entry is history. Say so rather than sending a request that
                # silently ignores the field.
                return OrderResult(
                    ok=False, comment=(f"position {ticket} is filled at "
                                       f"{pos[0].price_open} - a position's "
                                       f"entry price cannot be moved"))
            req = {"action": self._mt5.TRADE_ACTION_SLTP, "position": int(ticket),
                   "symbol": pos[0].symbol,
                   "sl": self._px(pos[0].symbol, sl) or 0.0,
                   "tp": self._px(pos[0].symbol, tp) or 0.0}
            return self._send(req)

        resting = [o for o in self.pending_orders() if o.ticket == ticket]
        if resting:
            o = resting[0]
            req = {"action": self._mt5.TRADE_ACTION_MODIFY, "order": int(ticket),
                   "symbol": o.symbol,
                   "price": self._px(
                       o.symbol, price if price is not None else o.price_open),
                   "sl": self._px(o.symbol, sl) or 0.0,
                   "tp": self._px(o.symbol, tp) or 0.0,
                   "type_time": self._mt5.ORDER_TIME_GTC, "expiration": 0}
            return self._send(req)

        return OrderResult(ok=False,
                           comment=f"no position or order {ticket} to modify")

    def close(self, ticket: int, *, lots: float | None = None) -> OrderResult:
        pos = [p for p in self.positions() if p.ticket == ticket]
        if not pos:
            # Already gone. Idempotent on purpose: PairGuard closes on every
            # poll, so it will try again after the close has already landed.
            return OrderResult(ok=True, comment=f"position {ticket} already closed")
        p = pos[0]
        bid, ask = self.tick(p.symbol)
        req = {
            "action": self._mt5.TRADE_ACTION_DEAL,
            "symbol": p.symbol,
            "position": int(ticket),
            "volume": float(lots if lots else p.volume),
            "type": (self._mt5.ORDER_TYPE_SELL if p.side is Side.BUY
                     else self._mt5.ORDER_TYPE_BUY),
            "price": bid if p.side is Side.BUY else ask,
            "deviation": self._deviation(p.symbol),
            "comment": "ph-close",
            "type_time": self._mt5.ORDER_TIME_GTC,
            "type_filling": self._filling(p.symbol),
        }
        return self._send(req)

    def cancel(self, ticket: int) -> OrderResult:
        if not any(o.ticket == ticket for o in self.pending_orders()):
            return OrderResult(ok=True, comment=f"order {ticket} already gone")
        return self._send({"action": self._mt5.TRADE_ACTION_REMOVE,
                           "order": int(ticket)})

    # -- helpers ----------------------------------------------------------
    def _send(self, req: dict) -> OrderResult:
        r = self._mt5.order_send(req)
        if r is None:
            return OrderResult(ok=False, comment=f"order_send None: {self._mt5.last_error()}")
        ok = r.retcode == RETCODE_DONE
        return OrderResult(ok=ok, ticket=(r.order or r.deal) or None,
                           price=r.price or None, retcode=r.retcode,
                           comment=r.comment or "")

    def _pending_type(self, side: Side, order_type: OrderType) -> int:
        m = self._mt5
        table = {
            (Side.BUY, OrderType.LIMIT): m.ORDER_TYPE_BUY_LIMIT,
            (Side.SELL, OrderType.LIMIT): m.ORDER_TYPE_SELL_LIMIT,
            (Side.BUY, OrderType.STOP): m.ORDER_TYPE_BUY_STOP,
            (Side.SELL, OrderType.STOP): m.ORDER_TYPE_SELL_STOP,
            (Side.BUY, OrderType.STOP_LIMIT): m.ORDER_TYPE_BUY_STOP_LIMIT,
            (Side.SELL, OrderType.STOP_LIMIT): m.ORDER_TYPE_SELL_STOP_LIMIT,
        }
        try:
            return table[(side, order_type)]
        except KeyError:
            raise SessionError(f"not a pending order type: {side} {order_type}")

    def _round_turn(self, position_ticket: int, wait: float | None = None):
        """Every deal of one position -- once the CLOSING deal has filed.

        **A PARTIAL DEAL LIST IS NOT A SHORTER ANSWER, IT IS A WRONG ONE.**
        MT5 files the closing deal within milliseconds of answering the order,
        but not synchronously with it, so a read taken straight after a close
        can come back holding only the ENTRY deal. Both callers below then
        summed that: the entry's commission looked like the whole round turn's
        cost, and the entry's profit -- which is always zero -- looked like
        what the trade made.

        19 Oct 2026, hedge 2585303399: a 0.34-lot gold position carried over a
        weekend and closed at the Monday open was recorded as `profit 0.00,
        exec_cost 2.38, pnl_source "deal"`. The broker had credited **360.19**.
        The books were short by exactly that, the attempt it belonged to
        reported a 36% recovery against every other stage's 95%, and the
        `hedge_ledger_drift` alert that caught it was the only thing in the
        system that knew.

        The guard was `if not deals`, which only catches an EMPTY list. The
        real question is whether the CLOSING deal is in it: `entry` is
        DEAL_ENTRY_IN for an opening deal and OUT / INOUT / OUT_BY for the
        ones that settle a position. Without one of those there is nothing to
        measure yet, so this waits a moment for it and then says None rather
        than returning half a round turn as if it were all of it.

        Bounded and polled, because this runs once per pair close and the
        thing it is waiting for normally arrives in milliseconds. Returning
        None is not a failure: the callers each have a documented fallback.
        """
        if self._mt5 is None:
            return None
        wait = self.deal_wait_seconds if wait is None else wait
        deadline = monotonic() + max(0.0, wait)
        while True:
            try:
                deals = self._mt5.history_deals_get(position=int(position_ticket))
            except Exception as exc:
                log.debug("history_deals_get failed for %s: %s",
                          position_ticket, exc)
                return None
            if deals and any(int(getattr(d, "entry", 0) or 0) in _DEAL_CLOSES
                             for d in deals):
                return deals
            if monotonic() >= deadline:
                log.debug("no closing deal for %s after %.1fs (%d deal(s))",
                          position_ticket, wait, len(deals or ()))
                return None
            sleep(0.15)

    def closed_cost(self, position_ticket: int) -> float:
        """What a round turn actually cost: commission plus swap, as a COST.

        Positive means it cost money, which is the sign `hedger.observe_trade`
        and `Friction.observe_cost` expect -- they divide it by K to learn
        lambda. A swap credit therefore reduces it, correctly.

        Only the DEALS carry commission, so this has to be asked after the
        position is gone -- and only once the CLOSING deal is among them, or
        the entry's commission reads as the whole round turn's. See
        `_round_turn`. 0.0 when it cannot be measured, which is the
        conservative direction and lets the caller fall back to the swap it
        read off the open position.
        """
        deals = self._round_turn(position_ticket)
        if not deals:
            return 0.0
        total = 0.0
        for d in deals:
            total += float(getattr(d, "commission", 0.0) or 0.0)
            total += float(getattr(d, "swap", 0.0) or 0.0)
            # Exness and others book the commission as a separate fee field on
            # the deal rather than in `commission`.
            total += float(getattr(d, "fee", 0.0) or 0.0)
        return -total

    def closed_pnl(self, position_ticket: int) -> float | None:
        """What the round turn ACTUALLY made, from the deals.

        `None` when the deals are not filed yet, so the caller can fall back to
        the figure it read before closing rather than report a zero.

        The pre-close reading cannot be trusted as the final word. It is taken
        from `positions()` a few hundred milliseconds before the order goes in,
        so it is stale by whatever the market did in between -- and if that read
        finds nothing at all, it stays 0.0 and a winning hedge is recorded as
        having made nothing. Both happened on lineage 13: one pair reported
        242.32 against a broker credit of 254.37, and the next reported 0.00
        against 378.14. The ledger was short by 390 on a lineage whose whole
        purpose was to be measured.

        `profit` here excludes commission and swap, which is what `exec_cost`
        carries separately -- the two must not double-count.

        **None ALSO WHEN THE CLOSING DEAL HAS NOT FILED**, which is the case
        that cost 360.19 on 19 Oct 2026. A list holding only the ENTRY deal
        sums to a profit of zero, and zero is indistinguishable from a hedge
        that broke even -- so it was booked, and reported as having come from
        the deals. See `_round_turn`.
        """
        deals = self._round_turn(position_ticket)
        if not deals:
            return None
        return sum(float(getattr(d, "profit", 0.0) or 0.0) for d in deals)

    def settled(self, position_ticket: int) -> dict | None:
        """A closed position's result from its deals, or None until they are
        all filed. Never waits: the caller asks again next poll.

        Volume out must equal volume in. After a partial close the history
        holds a closing deal while the rest is still filing.
        """
        deals = self._round_turn(position_ticket, wait=0.0)
        if not deals:
            return None
        outs = [d for d in deals
                if int(getattr(d, "entry", 0) or 0) in _DEAL_CLOSES]
        vol_out = sum(float(d.volume) for d in outs)
        vol_in = sum(float(d.volume) for d in deals if d not in outs)
        if vol_out <= 0 or vol_out + 1e-9 < vol_in:
            return None

        def total(name):
            return sum(float(getattr(d, name, 0.0) or 0.0) for d in deals)

        last = max(outs, key=lambda d: (getattr(d, "time_msc", 0) or 0))
        return {
            "profit": total("profit"),
            "commission": total("commission") + total("fee"),
            "swap": total("swap"),
            "close_price": sum(float(d.price) * float(d.volume)
                               for d in outs) / vol_out,
            "reason": _DEAL_REASON.get(int(getattr(last, "reason", -1)), "closed"),
        }

    def _position(self, p) -> Position:
        return Position(
            ticket=p.ticket, symbol=p.symbol,
            side=Side.BUY if p.type == 0 else Side.SELL,
            volume=p.volume, price_open=p.price_open,
            sl=p.sl or None, tp=p.tp or None, profit=p.profit,
            swap=float(getattr(p, "swap", 0.0) or 0.0),
            commission=float(getattr(p, "commission", 0.0) or 0.0),
            comment=getattr(p, "comment", "") or "")


#: Why a closing deal happened, in MT5's numbering.
_DEAL_REASON = {0: "manual", 1: "manual", 2: "manual", 3: "expert",
                4: "sl", 5: "tp", 6: "stop_out"}

# MT5 order-type ints -> our enums. 0/1 are market BUY/SELL and are excluded
# from the pending map on purpose.
_ORDER_TYPE = {2: OrderType.LIMIT, 3: OrderType.LIMIT,
               4: OrderType.STOP, 5: OrderType.STOP,
               6: OrderType.STOP_LIMIT, 7: OrderType.STOP_LIMIT}
_ORDER_SIDE = {0: Side.BUY, 1: Side.SELL,
               2: Side.BUY, 3: Side.SELL,
               4: Side.BUY, 5: Side.SELL,
               6: Side.BUY, 7: Side.SELL}
