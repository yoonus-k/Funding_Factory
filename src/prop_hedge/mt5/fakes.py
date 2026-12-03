"""An in-memory terminal, so the whole hedge lifecycle is testable.

This is the payoff for moving off MQL5. Opening a pair, mirroring brackets,
partial closes, orphan detection, a cancelled pending, a reconnect that must
re-sync before resuming -- all of it runs here with no terminal, no broker and no
market, in milliseconds.

It models the parts of MT5 that the roles actually depend on, and deliberately
not more: price is whatever the test sets, fills are immediate, and pendings
trigger when `set_price` crosses them.
"""

from __future__ import annotations

from dataclasses import replace
from itertools import count

from prop_hedge.core.events import OrderType, Side
from .session import (
    AccountInfo, OrderResult, PendingOrder, Position, SymbolSpec, RETCODE_DONE,
)

def _triggers(o: PendingOrder, *, bid: float, ask: float) -> bool:
    """Has this resting order been reached?

    Spelled out one case at a time. An earlier version folded these into a
    chained conditional and had BUY LIMIT inverted, which the pending-mirror
    tests caught -- the direction of each comparison is the only content here, so
    it gets one line each.

        BUY  LIMIT  fills when the ask falls TO it      ask <= price
        SELL LIMIT  fills when the bid rises TO it      bid >= price
        BUY  STOP   fills when the ask rises THROUGH it ask >= price
        SELL STOP   fills when the bid falls THROUGH it bid <= price
    """
    limit = o.order_type is OrderType.LIMIT
    if o.side is Side.BUY:
        return ask <= o.price_open if limit else ask >= o.price_open
    return bid >= o.price_open if limit else bid <= o.price_open


GOLD_SPEC = SymbolSpec(
    name="XAUUSD", point=0.01, digits=2, min_lot=0.01, max_lot=200.0,
    lot_step=0.01, contract_size=100.0, point_value=1.0,
)


class FakeSession:
    def __init__(self, *, balance: float = 3000.0, price: float = 2650.0,
                 spread_points: float = 9.0, spec: SymbolSpec = GOLD_SPEC,
                 trade_allowed: bool = True, label: str = "fake",
                 login: int = 9999) -> None:
        self.label = label
        self._login = login
        self._balance = balance
        self._mid = price
        self._spread = spread_points * spec.point
        self._spec = spec
        self._trade_allowed = trade_allowed
        self._alive = True

        self._positions: dict[int, Position] = {}
        self._pendings: dict[int, PendingOrder] = {}
        self._tickets = count(1000)

        # test introspection
        self.sent: list[tuple[str, dict]] = []
        self.closed: list[tuple[int, float]] = []
        self.fail_next: OrderResult | None = None
        # The hedge account's capacity, and what the broker is doing to it.
        # `restriction` is the multiplier Exness applies to new gold margin:
        # 1.0 normally, 2.0 before the daily break, 10.0 inside a news window.
        self.leverage: int = 2000
        self.margin_used: float = 0.0
        self.restriction: float = 1.0
        self.margin_unavailable: bool = False
        #: The server prices the order and then declines it -- 10019 "No
        #: money". `order_calc_margin` could never report this; `order_check`
        #: is how the agent finds out before a prop position goes uncovered.
        self.margin_refuses: bool = False
        # A STANDING failure, which the fake had no way to express. Every
        # refusal it could model cleared itself on the next call, so no test
        # could describe a market that stays shut -- which is the condition
        # that brought the hedge agent down on 18 Oct.
        self.fail_every: OrderResult | None = None
        self.slippage_points: float = 0.0
        # Commission + swap per round turn, as a COST. Zero by default so every
        # existing expectation holds; a test that cares sets it.
        self.round_turn_cost: float = 0.0
        # What the DEALS say the round turn made. None means "not filed yet",
        # which is the case the caller has to fall back from.
        self.settled_pnl: float | None = None
        self.settled_deal: dict | None = None

    # -- what this broker can hold --------------------------------------
    def _px(self, symbol: str, price: float | None) -> float | None:
        """Round a price to this broker's digits, exactly as `Mt5Session._px`.

        **A FAKE THAT ACCEPTS A PRICE THE REAL BROKER WOULD REJECT IS NOT A
        TEST DOUBLE.** This did not exist, and two things followed from that.

        `Mt5Session` rounds every outgoing price because the prop broker and
        the hedge broker do not quote to the same precision -- see its own
        `_px`. The fake stored whatever it was handed, so the leg it held was
        a price no broker could have held.

        Worse, `PairGuard._reconcile_mirror` looks the method up with
        `getattr(session, "_px", None)` and skips the rounding when it is
        absent. So the rounding branch -- the one that stops the guard
        chasing a precision the broker cannot represent -- was never once
        executed by any test in this suite. The one bug neither the fake nor
        the real session could show is the one where they agree, which is the
        argument this file already makes about `modify` and a resting order.
        """
        if price is None:
            return None
        tick = float(getattr(self._spec, "tick_size", 0.0) or 0.0)
        if tick > 0:
            return round(round(float(price) / tick) * tick, self._spec.digits)
        return round(float(price), self._spec.digits)

    # -- test controls ----------------------------------------------------
    def set_price(self, mid: float) -> list[int]:
        """Move the market. Returns tickets of pendings that triggered."""
        self._mid = mid
        triggered = []
        for t, o in list(self._pendings.items()):
            if _triggers(o, bid=self._bid, ask=self._ask):
                del self._pendings[t]
                self._positions[t] = Position(
                    ticket=t, symbol=o.symbol, side=o.side, volume=o.volume,
                    price_open=o.price_open, sl=o.sl, tp=o.tp, profit=0.0,
                    comment=o.comment)
                triggered.append(t)
        return triggered

    def go_offline(self) -> None: self._alive = False
    def come_back(self) -> None: self._alive = True

    def relogin(self, login: int, *, balance: float | None = None) -> None:
        """The terminal, pointed at a DIFFERENT account, mid-run.

        Not hypothetical and not rare: the operator opens a fresh broker
        account between attempts and relogs the terminal without stopping
        the agent. Positions belong to an account, so they go too.
        """
        self._login = login
        if balance is not None:
            self._balance = balance
        self._positions.clear()
        self._pendings.clear()

    def inject_position(self, **kw) -> int:
        """Put a position there without going through place_* -- for simulating
        the prop account, whose trades we never create ourselves."""
        t = kw.pop("ticket", None) or next(self._tickets)
        kw.setdefault("symbol", self._spec.name)
        kw.setdefault("sl", None); kw.setdefault("tp", None)
        kw.setdefault("profit", 0.0); kw.setdefault("comment", "")
        self._positions[t] = Position(ticket=t, **kw)
        return t

    def set_profit(self, ticket: int, profit: float) -> None:
        """Move a position's open P&L. The hedge role reads this just before
        closing, because the close result does not report what was made."""
        from dataclasses import replace
        if ticket in self._positions:
            self._positions[ticket] = replace(self._positions[ticket],
                                              profit=float(profit))

    def inject_pending(self, **kw) -> int:
        t = kw.pop("ticket", None) or next(self._tickets)
        kw.setdefault("symbol", self._spec.name)
        kw.setdefault("sl", None); kw.setdefault("tp", None)
        kw.setdefault("comment", "")
        self._pendings[t] = PendingOrder(ticket=t, **kw)
        return t

    def drop(self, ticket: int) -> None:
        """Make a position vanish, as a manual close or force-close would."""
        self._positions.pop(ticket, None)
        self._pendings.pop(ticket, None)

    @property
    def _bid(self) -> float: return round(self._mid - self._spread / 2, self._spec.digits)

    @property
    def _ask(self) -> float: return round(self._mid + self._spread / 2, self._spec.digits)

    # -- Session reads ----------------------------------------------------
    def alive(self) -> bool: return self._alive

    def account(self) -> AccountInfo:
        return AccountInfo(login=self._login, balance=self._balance,
                           equity=self._balance,
                           margin_free=self._balance - self.margin_used,
                           currency="USD",
                           trade_allowed=self._trade_allowed,
                           leverage=self.leverage, margin=self.margin_used)

    def margin_for(self, symbol: str, side: Side, lots: float) -> float | None:
        """What this fake broker would charge, under the current restriction.

        **A FAKE THAT IS MORE PERMISSIVE THAN THE BROKER IS NOT A TEST DOUBLE,
        IT IS A SECOND COPY OF THE ASSUMPTION** -- the lesson from the resting
        mirror, where the fake shared the real session's hole so the two agreed
        and no test could fail. So this models the thing that actually bites:
        `restriction` is the factor Exness applies to new gold positions around
        news (10x, 1:2000 -> 1:200) and the daily break (2x). Set it in a test
        and the margin goes up exactly as it does at 15:29 on a payrolls
        Friday.

        `margin_unavailable` models the other real answer: a terminal that
        cannot price the question at all.
        """
        if self.margin_unavailable:
            return None
        try:
            spec = self.symbol_spec(symbol)
        except Exception:
            return None
        notional = float(lots) * spec.contract_size * self._bid
        return notional / max(1.0, self.leverage / self.restriction)

    def margin_quote(self, symbol: str, side: Side, lots: float):
        """The same figure, with the broker's verdict attached.

        A FAKE THAT ALWAYS SAYS YES IS NOT A TEST DOUBLE. `margin_refuses`
        models the answer that actually hurts -- a server that prices the
        order and then declines it -- which is the case `order_check` was
        adopted to catch and which `order_calc_margin` could never report.
        """
        from .session import MarginQuote
        need = self.margin_for(symbol, side, lots)
        if need is None:
            return MarginQuote(margin=None)
        if self.margin_refuses:
            return MarginQuote(margin=need, accepted=False, retcode=10019,
                               comment="No money", source="server")
        return MarginQuote(margin=need, accepted=True, retcode=0,
                           comment="Done", source="server")

    def positions(self, symbol: str | None = None) -> list[Position]:
        return [p for p in self._positions.values()
                if symbol is None or p.symbol == symbol]

    def pending_orders(self, symbol: str | None = None) -> list[PendingOrder]:
        return [o for o in self._pendings.values()
                if symbol is None or o.symbol == symbol]

    def symbol_spec(self, symbol: str) -> SymbolSpec: return self._spec

    def tick(self, symbol: str) -> tuple[float, float]: return self._bid, self._ask

    def closed_cost(self, position_ticket: int) -> float:
        return self.round_turn_cost

    def charged_cost(self, position_ticket: int) -> float:
        """What a still-open position has already cost.

        The real broker takes the whole commission at the OPEN, so for a live
        position this is the same figure `closed_cost` will report later. The
        fake says so too: a double that charged nothing until the close would
        be a second copy of the assumption that produced the 27 Oct phantom
        drift.
        """
        return (self.round_turn_cost
                if position_ticket in self._positions else 0.0)

    def closed_pnl(self, position_ticket: int) -> float | None:
        return self.settled_pnl

    def settled(self, position_ticket: int) -> dict | None:
        return self.settled_deal

    # -- Session writes ---------------------------------------------------
    def _maybe_fail(self) -> OrderResult | None:
        r, self.fail_next = self.fail_next, None
        return r or self.fail_every

    def place_market(self, *, symbol, side, lots, sl, tp, comment) -> OrderResult:
        self.sent.append(("market", dict(symbol=symbol, side=side, lots=lots,
                                         sl=sl, tp=tp, comment=comment)))
        if (f := self._maybe_fail()):
            return f
        slip = self.slippage_points * self._spec.point
        price = (self._ask + slip) if side is Side.BUY else (self._bid - slip)
        price = round(price, self._spec.digits)
        t = next(self._tickets)
        # Rounded, like the real broker: the brackets came off the PROP
        # account and this one may quote to fewer decimals.
        self._positions[t] = Position(ticket=t, symbol=symbol, side=side,
                                      volume=lots, price_open=price,
                                      sl=self._px(symbol, sl),
                                      tp=self._px(symbol, tp),
                                      profit=0.0, comment=comment)
        return OrderResult(ok=True, ticket=t, price=price, retcode=RETCODE_DONE)

    def place_pending(self, *, symbol, side, order_type, lots, price, sl, tp,
                      comment) -> OrderResult:
        self.sent.append(("pending", dict(symbol=symbol, side=side,
                                          order_type=order_type, lots=lots,
                                          price=price, sl=sl, tp=tp,
                                          comment=comment)))
        if (f := self._maybe_fail()):
            return f
        t = next(self._tickets)
        price = self._px(symbol, price)
        self._pendings[t] = PendingOrder(ticket=t, symbol=symbol, side=side,
                                         order_type=order_type, volume=lots,
                                         price_open=price,
                                         sl=self._px(symbol, sl),
                                         tp=self._px(symbol, tp),
                                         comment=comment)
        return OrderResult(ok=True, ticket=t, price=price, retcode=RETCODE_DONE)

    def modify(self, ticket: int, *, sl, tp, price=None) -> OrderResult:
        """Brackets on a position; brackets AND price on a resting order.

        The fake used to know only about positions, which is exactly the hole
        the real session had -- so the one bug neither could show was the one
        where they agreed. A resting order is modifiable here now, and a
        position's entry price is not, because that is what the broker does.
        """
        self.sent.append(("modify", dict(ticket=ticket, sl=sl, tp=tp,
                                         price=price)))
        if (f := self._maybe_fail()):
            return f
        p = self._positions.get(ticket)
        if p is not None:
            if price is not None and abs(float(price) - p.price_open) > 1e-9:
                return OrderResult(
                    ok=False, comment=(f"position {ticket} is filled at "
                                       f"{p.price_open} - a position's entry "
                                       f"price cannot be moved"))
            self._positions[ticket] = replace(p, sl=self._px(p.symbol, sl),
                                              tp=self._px(p.symbol, tp))
            return OrderResult(ok=True, ticket=ticket, retcode=RETCODE_DONE)
        o = self._pendings.get(ticket)
        if o is not None:
            self._pendings[ticket] = replace(
                o, sl=self._px(o.symbol, sl), tp=self._px(o.symbol, tp),
                price_open=(o.price_open if price is None
                            else self._px(o.symbol, price)))
            return OrderResult(ok=True, ticket=ticket, retcode=RETCODE_DONE)
        return OrderResult(ok=False,
                           comment=f"no position or order {ticket} to modify")

    def close(self, ticket: int, *, lots: float | None = None) -> OrderResult:
        self.sent.append(("close", dict(ticket=ticket, lots=lots)))
        if (f := self._maybe_fail()):
            return f
        p = self._positions.get(ticket)
        if p is None:
            # Idempotent, like the real one: PairGuard retries every poll.
            return OrderResult(ok=True, comment=f"position {ticket} already closed")
        price = self._bid if p.side is Side.BUY else self._ask
        vol = lots or p.volume
        if vol >= p.volume:
            del self._positions[ticket]
        else:
            self._positions[ticket] = Position(
                ticket=p.ticket, symbol=p.symbol, side=p.side,
                volume=round(p.volume - vol, 8), price_open=p.price_open,
                sl=p.sl, tp=p.tp, profit=p.profit, comment=p.comment)
        self.closed.append((ticket, vol))
        return OrderResult(ok=True, ticket=ticket, price=price, retcode=RETCODE_DONE)

    def cancel(self, ticket: int) -> OrderResult:
        self.sent.append(("cancel", dict(ticket=ticket)))
        if ticket not in self._pendings:
            return OrderResult(ok=True, comment=f"order {ticket} already gone")
        del self._pendings[ticket]
        return OrderResult(ok=True, ticket=ticket, retcode=RETCODE_DONE)
