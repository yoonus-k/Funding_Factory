"""Trade Sync Engine API.

Phase 0 of docs/plans/copier/production_plan.md -- "stop the bleeding": the two `/admin`
endpoints that could wipe or leak the database are gone, SQLite runs in WAL with
a busy timeout (db.py), and the risk state survives a restart.

**The EA wire endpoints below take no credential.** The terminals share this box
and call `http://127.0.0.1:8080`, so a key here authenticated a loopback call to
itself; `auth.py` has the full reasoning and `deploy.sh` refuses these paths at
Caddy so nothing off the box can reach them. The one guarded surface is the
control centre (`control_api.py`) and the `/admin` switches, behind a single
`TRADESYNC_DASHBOARD_KEY`.

An EA still says who it is, in `X-Node-Id` -- `/trades/active` cannot route
without knowing which slave is asking. That is identity, not authentication.
"""

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from typing import Annotated, List
import sqlite3
import os
from datetime import datetime, timedelta

from tradesync.live import build
from tradesync.live.copier import control
from tradesync.live.copier import executions
from tradesync.live.hedge import factory
from tradesync.live.copier import fleet
from tradesync.live.guards import news
from tradesync.live.copier import router
from tradesync.live.guards import notify
from tradesync.live.guards import safety
from tradesync.live import schema
from tradesync import operator
from tradesync.live.copier import seating_bridge
from tradesync.live.routes.auth import (ACTOR, DASHBOARD, MASTER, NODE, key_configured,
                   master_key_configured)
from tradesync.live.db import (current_risk_pct, enable_wal, get_db, init_risk, now, read_risk,
                record_result, set_halt)

app = FastAPI(title="Trade Sync Engine API")

# The operator's surface -- accounts, seats, promotions, money, the live chart.
# It is a router in its own module because this file is the EA wire protocol and
# the two have different audiences, different auth and different reasons to
# change. See `control_api.py`; the logic is in `control.py`, once.
from tradesync.live.routes import control_api  # noqa: E402
app.include_router(control_api.router)

# The Funding Factory: sequential hedged challenges upstream of the ladder. Its
# own module for the same reason control_api is -- a different audience (two
# Python agents plus one dashboard tab), a different guard on the agent wire, and
# a different reason to change. Logic is in `factory.py` and `hedger.py`, once.
from tradesync.live.routes import factory_api  # noqa: E402
app.include_router(factory_api.router)

# The terminals. Its own router because what it operates is the AGENT half --
# it shells out to /usr/local/bin/mt5 and reads the Wine tree -- reached from
# the control half, and keeping that in one file makes the boundary visible.
from tradesync.live.routes import terminal_api  # noqa: E402
app.include_router(terminal_api.router)


def init_db():
    """Create the database if it is not there, then bring it to the current schema.

    The v1 DDL used to sit inline here, which made `api` the only thing that
    could create a database -- so the CLI could not run against a fresh file at
    all. It lives in `schema.py` now, next to the migrations that build on it.
    """
    with get_db() as conn:
        schema.create_base_tables(conn)
        # Phase 0 addition: a risk state that outlives the process.
        init_risk(conn)
        conn.commit()

        # Phase 1: the durable record. Runs after the v1 tables exist, because
        # the migration seeds `execution` from whatever `slave_trades` holds.
        started_at = schema.migrate(conn)
        if started_at < schema.SCHEMA_VERSION:
            print(f"[schema] database upgraded v{started_at} -> v{schema.SCHEMA_VERSION}",
                  flush=True)


# Initialize DB on startup. WAL first -- it is a file property and wants setting
# before anything opens a long-lived read.
enable_wal()
init_db()
# A restart never re-opens: until an account reports to us again, nothing is
# routed to it. A backend returning from an outage must not re-issue an hour of
# stale signals to a terminal that has been offline just as long.
with get_db() as _conn:
    safety.mark_boot(_conn)
# THE ONE THREAD THAT OWNS THE WIRE. Five terminals poll every 500 ms and
# nothing on that path may make an outbound HTTPS call, so every hook writes a
# row and this drains it. Unconfigured is not an error -- `notify.enqueue`
# writes those rows `dropped` and there is nothing to drain.
notify.start()

# ======================== MODELS ========================

# A ticket is the master position's 64-bit identifier and there is no such thing
# as a negative one. It is typed rather than merely documented because the one
# way it goes wrong is silent at every layer below: an EA that formats a
# 152-billion identifier with MQL5's 32-bit `%d` sends -2146193703, SQLite
# stores it without complaint, `/trades/active` serves it, and the slave drops
# it on `master_ticket > 0` -- six trades routed, delivered and copied by
# nobody, with nothing in any log. A 422 on the way in is where that becomes
# visible, and the master EA already prints the failure.
Ticket = Annotated[int, Field(gt=0)]

class TradeOpen(BaseModel):
    master_ticket: Ticket
    symbol: str
    order_type: int
    lot_size: float
    open_price: float
    sl: float
    tp: float

class TradeModify(BaseModel):
    master_ticket: Ticket
    sl: float
    tp: float
    lot_size: float | None = None

class TradeClose(BaseModel):
    master_ticket: Ticket

class TradeResponse(BaseModel):
    master_ticket: int
    symbol: str
    order_type: int
    lot_size: float
    open_price: float
    sl: float
    tp: float
    status: str
    updated_at: str
    # THIS node's risk, off its own account. The slave turns it into lots,
    # because only the terminal knows the symbol's contract specs. 0 means
    # "size it the old way" -- see `_for_node`.
    risk_pct: float = 0.0

class OrderPlace(BaseModel):
    master_ticket: Ticket
    symbol: str
    # 2=BuyLimit 3=SellLimit 4=BuyStop 5=SellStop 6=BuyStopLimit 7=SellStopLimit
    order_type: int
    lot_size: float
    price: float
    sl: float
    tp: float
    # The second price a STOP LIMIT carries: `price` is the stop that arms it,
    # this is the limit it then places. 0 for every other type, which is what
    # MT5 reports too. Defaulted so a master EA that predates schema v15 still
    # posts successfully -- it simply cannot send one of these.
    stoplimit: float = 0.0

class OrderModify(BaseModel):
    master_ticket: Ticket
    price: float
    sl: float
    tp: float
    stoplimit: float = 0.0

class OrderDelete(BaseModel):
    master_ticket: Ticket

class OrderResponse(BaseModel):
    master_ticket: int
    symbol: str
    order_type: int
    lot_size: float
    price: float
    sl: float
    tp: float
    status: str
    updated_at: str
    risk_pct: float = 0.0
    # The slave needs both prices or it cannot place a stop limit at all, and
    # it must size from THIS one -- it is where the position opens.
    stoplimit: float = 0.0

# --- Telemetry Models ---
class AccountMetrics(BaseModel):
    initial_balance: float | None = None
    balance: float
    equity: float
    margin_level: float
    broker: str = "Unknown"

class MasterTradeMetrics(BaseModel):
    ticket: int
    symbol: str
    type: int
    volume: float
    price: float
    sl: float
    tp: float
    profit: float

class MasterSync(BaseModel):
    master_id: str
    account: AccountMetrics
    trades: List[MasterTradeMetrics]

class SlaveTradeMetrics(BaseModel):
    master_ticket: int
    slave_ticket: int
    symbol: str
    type: int
    volume: float
    price: float
    sl: float
    tp: float
    profit: float

class SlaveSync(BaseModel):
    slave_id: str
    account: AccountMetrics
    trades: List[SlaveTradeMetrics]

# --- Closed deals (Phase 1) ---
# Optional and additive: the server already infers closes from telemetry, so a
# fleet running the old EAs still gets a complete history. What this buys is
# EXACTNESS -- the real close price, and the commission and swap that turn a
# floating profit into the number on the account statement.
class ClosedDeal(BaseModel):
    slave_ticket: int
    master_ticket: int
    symbol: str
    order_type: int
    volume: float
    open_price: float
    close_price: float | None = None
    gross_pnl: float
    commission: float = 0.0
    swap: float = 0.0
    # What 1R was worth on this account, in account currency. The terminal knows
    # it (SL distance x volume x tick value) and the server does not, so it has
    # to travel. Without it the trade counts toward P&L but not toward R.
    risk_amount: float | None = None
    close_reason: str | None = None
    opened_at: str | None = None
    closed_at: str | None = None

class ClosedDealBatch(BaseModel):
    slave_id: str
    deals: List[ClosedDeal]

# ======================== TRADE ENDPOINTS ========================

@app.post("/trades/open")
def open_trade(trade: TradeOpen, node: str = MASTER):
    with get_db() as conn:
        cursor = conn.cursor()
        stamp = now()
        executions.log_signal_event(
            conn, trade.master_ticket, "open", node,
            symbol=trade.symbol, order_type=trade.order_type, price=trade.open_price,
            sl=trade.sl, tp=trade.tp, volume=trade.lot_size)
        routed = _record_signal(
            conn, trade.master_ticket, "market", trade.symbol, trade.order_type,
            trade.open_price, trade.sl, trade.tp, trade.lot_size,
            origin="master_ea", issued_by=node)
        try:
            cursor.execute("""
                INSERT INTO active_trades (master_ticket, symbol, order_type, lot_size, open_price, sl, tp, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'Open', ?)
            """, (trade.master_ticket, trade.symbol, trade.order_type, trade.lot_size, trade.open_price, trade.sl, trade.tp, stamp))
            conn.commit()
        except sqlite3.IntegrityError:
            # If it already exists, update it to ensure we don't return 400
            # This makes the endpoint idempotent and prevents infinite retry loops on timeout
            cursor.execute("""
                UPDATE active_trades SET status = 'Open', lot_size = ?, updated_at = ? WHERE master_ticket = ?
            """, (trade.lot_size, stamp, trade.master_ticket))
            conn.commit()
    return {"message": "Trade opened/updated successfully", "routing": routed}

@app.post("/trades/modify")
def modify_trade(trade: TradeModify, node: str = MASTER):
    with get_db() as conn:
        cursor = conn.cursor()
        stamp = now()
        executions.log_signal_event(
            conn, trade.master_ticket, "modify", node,
            sl=trade.sl, tp=trade.tp, volume=trade.lot_size)
        # Backstop. `/trades/modify` is about a POSITION, so a pending signal
        # still waiting for its step has demonstrably filled and the trigger
        # post was lost. Cheap when there is nothing to promote, which is
        # every other call.
        _promote_pending(conn, trade.master_ticket)
        if trade.lot_size is not None and trade.lot_size > 0:
            cursor.execute("""
                UPDATE active_trades SET sl = ?, tp = ?, lot_size = ?, updated_at = ? WHERE master_ticket = ? AND status = 'Open'
            """, (trade.sl, trade.tp, trade.lot_size, stamp, trade.master_ticket))
        else:
            cursor.execute("""
                UPDATE active_trades SET sl = ?, tp = ?, updated_at = ? WHERE master_ticket = ? AND status = 'Open'
            """, (trade.sl, trade.tp, stamp, trade.master_ticket))

        if cursor.rowcount == 0:
            pass # Idempotent: Active trade not found or already closed (no error returned)
        conn.commit()
    return {"message": "Trade modified successfully"}


def _record_signal(conn, master_ticket: int, kind: str, symbol: str, order_type: int,
                   price: float, sl, tp, volume, origin: str, issued_by: str,
                   risk_pct=None, stoplimit: float = 0.0) -> dict | None:
    """Give the master's intent a sequence number and route it.

    **`seq` is the simulator's `step`.** That is what lets `on_duty`,
    `first_activation` and `start_step_for` be used live and unmodified -- see
    seating_bridge.py.

    **A STEP IS A TRADE, so a PENDING order does not take one until it fills.**
    It used to: placing a stop order consumed a step and moved every account's
    duty phase on, and cancelling it left that step spent on something that never
    happened. Measured live -- two sell-stops placed and cancelled -- the whole
    fleet rotated two trades for nothing. A pending signal is now written with
    `seq = NULL` and `_promote_pending` stamps it the first time we learn it
    traded.

    Routing still happens HERE, at placement, because the slave has to be told
    whether to mirror the order at all. So a pending order's verdict is evaluated
    against the step it WOULD take, and re-stamped with the step it actually took
    when it fills. That forecast is inherent: who mirrors an order is decided
    when the trader places it, and the only alternative -- re-deciding at the
    fill -- would mean cancelling an order already sitting on a terminal.

    Idempotent on `master_ticket`: an EA retrying a post must not consume a
    second sequence number, because a gap in the sequence is a gap in the duty
    cycle every account is phased against.

    Returns None when no fleet policy is configured yet, which is not an error --
    the copier keeps working exactly as it did before Phase 3 until someone
    imports one.
    """
    existing = conn.execute(
        "SELECT signal_id, seq FROM signal WHERE master_ticket=? AND status='open'",
        (master_ticket,)).fetchone()
    if existing:
        # The master reporting a POSITION on a ticket we hold a pending signal
        # for is the fill: in MT5 the position inherits the order's ticket. That
        # is the trade, so this is where its step is stamped.
        if kind == "market" and existing["seq"] is None:
            return _promote_pending(conn, master_ticket) or {
                "signal_id": existing["signal_id"], "seq": None, "reused": True}
        return {"signal_id": existing["signal_id"], "seq": existing["seq"], "reused": True}

    try:
        policy = router.current_policy(conn)
    except router.NoPolicy:
        return None

    # The step a pending order WOULD take. Stored on its decisions so the router
    # has a phase to evaluate against; `signal.seq` stays NULL until it fills.
    seq = router.current_seq(conn)
    stamp = now()
    expires = (datetime.fromisoformat(stamp)
               + timedelta(seconds=int(policy["signal_ttl_seconds"]))).isoformat()
    conn.execute("""
        INSERT INTO signal (seq, origin, master_node, master_ticket, kind, symbol,
                            order_type, master_volume, risk_pct, price, sl, tp,
                            stoplimit, received_at, expires_at, status)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open')
    """, (None if kind == "pending" else seq, origin, issued_by, master_ticket,
          kind, symbol, order_type, volume,
          risk_pct, price, sl, tp, stoplimit, stamp, expires))
    signal_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()

    summary = router.route(conn, signal_id, seq)
    # THE CHANNEL'S FIRST HALF, and it costs one INSERT on this path. The
    # decisions are already written by `route` above, so the message carries
    # the whole fleet block from the outset -- "4 of 5 copied" plus the reason
    # the fifth sat out is what answers "is the copier working" without opening
    # anything. Fills and floating P&L arrive later as silent edits.
    notify.push_signal(conn, signal_id)
    conn.commit()
    where = f"seq {seq}" if kind != "pending" else f"pending (would be seq {seq})"
    print(f"[route] {where} #{master_ticket} {symbol}: "
          f"{summary['copy']} copy / {summary['skip']} skip {summary['reasons']}",
          flush=True)
    return {"signal_id": signal_id, "seq": None if kind == "pending" else seq,
            **summary}


def _promote_pending(conn, master_ticket: int) -> dict | None:
    """A pending order has filled: give it the step it just became.

    Returns None when there is nothing to promote -- the ticket is a market
    signal, or a pending one that already has its step. Both are the ordinary
    case, and both must be cheap, because this is called on every close and
    every modify as a backstop against a missed `/orders/triggered`.

    The step is taken NOW, not at placement, so it is the trade's own number
    even if market trades landed while the order rested. `routing_decision.seq`
    is a denormalised copy of `signal.seq` and is moved with it -- one index
    reads it, and a decision stranded on the provisional number would draw the
    fill on a trade that belongs to something else.
    """
    row = conn.execute(
        "SELECT signal_id, seq, symbol FROM signal WHERE master_ticket=? "
        "AND kind='pending' AND seq IS NULL ORDER BY signal_id DESC LIMIT 1",
        (master_ticket,)).fetchone()
    if row is None:
        return None
    seq = router.current_seq(conn)
    conn.execute("UPDATE signal SET seq=? WHERE signal_id=?", (seq, row["signal_id"]))
    conn.execute("UPDATE routing_decision SET seq=? WHERE signal_id=?",
                 (seq, row["signal_id"]))
    # The message was posted saying `pending`; it now knows its step.
    notify.push_signal(conn, row["signal_id"])
    conn.commit()
    print(f"[route] filled #{master_ticket} {row['symbol']}: takes seq {seq}",
          flush=True)
    return {"signal_id": row["signal_id"], "seq": seq, "promoted": True}


def _close_signal(conn, master_ticket: int, status: str = "closed") -> None:
    conn.execute("UPDATE signal SET status=? WHERE master_ticket=? AND status='open'",
                 (status, master_ticket))


def _close_trade(master_ticket: int, issued_by: str) -> dict:
    """The close, factored out so `/telegram/close` can reuse it.

    It cannot simply call the route function any more: that would pass FastAPI's
    `Depends` sentinel in place of the injected node id.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        executions.log_signal_event(conn, master_ticket, "close", issued_by)
        # The same backstop as `/trades/modify`: closing a POSITION proves the
        # order filled, so it takes its step now rather than being lost. Late is
        # better than absent -- the trade happened and the slaves copied it.
        _promote_pending(conn, master_ticket)
        _close_signal(conn, master_ticket)
        cursor.execute("""
            UPDATE active_trades SET status = 'Closed', updated_at = ? WHERE master_ticket = ? AND status = 'Open'
        """, (now(), master_ticket))
        conn.commit()
    return {"message": "Trade closed successfully"}


@app.post("/trades/close")
def close_trade(trade: TradeClose, node: str = MASTER):
    return _close_trade(trade.master_ticket, node)

def _routed_or_503(conn, node_id: str) -> dict:
    """This node's cleared tickets and their risk percents, or a loud refusal.

    Routing is unconditional, so "no fleet policy" cannot quietly degrade to
    copy-all -- that is the arm the whole architecture exists to avoid -- and it
    must not quietly degrade to silence either. The slave gets a 503 it will log
    and retry, and the fleet trades nothing until a policy is imported.

    **THE FLEET'S OWN POLL IS THE NEWS CLOCK, and this is where it ticks.** There
    is no scheduler in this process and this deliberately does not add one: five
    terminals asking every 500 ms is ten calls a second, so a blackout that began
    a second ago is already acted on, and `news.observe` is one indexed range
    query returning nothing on the ordinary tick. It runs BEFORE the instructions
    are read, so a withdrawal lands in the very response that carries it -- the
    ticket simply is not in the list, and the slave closes its copy after two
    confirming polls with no EA change of any kind.
    """
    try:
        news.observe(conn, router.current_policy(conn))
        # **IT HAS TO COMMIT ITS OWN WRITES, and it did not.** `get_db()` rolls
        # back anything uncommitted on exit, and the only commit on this path
        # was inside `router.mark_delivered`, which returns EARLY when the node
        # collected nothing. So on a fleet holding no delivered ticket -- a
        # weekend, an hour between trades, the whole of the time before the
        # first trade of the day -- everything `news.observe` wrote was
        # discarded ten times a second: the flatten's withdrawals, the stranded
        # check, the staleness alert and its clear, and the blackout notice.
        #
        # Measured live: `news_calendar_stale` raised 26 August sat open with
        # `seen_count` frozen at 97,671 while the feed had long since
        # repopulated -- it could not clear itself, because the clear was rolled
        # back on every poll. The writes only ever persisted when the fleet
        # happened to be holding something, which is the half of the day the
        # news guard is least needed.
        conn.commit()
        return router.routed_instructions(conn, node_id)
    except router.NoPolicy as error:
        raise HTTPException(status_code=503, detail=str(error))


def _for_node(rows: list[dict], allowed: dict[int, dict]) -> list[dict]:
    """Keep what this node was routed, and stamp each row with its own terms.

    `risk_pct` belongs to the ACCOUNT, so the same master trade goes out to two
    slaves carrying two different numbers -- which is the whole point of it
    being per account. The row is a copy of the master's trade with one field
    added; the master's `lot_size` still travels, because a trade with no stop
    cannot be sized from risk and the slave falls back to scaling it.

    **`tp` is overwritten the same way, and that needs no EA change**: the
    terminal already applies whatever take profit this row carries. An
    evaluation within reach of its profit target is sent a TP on the line
    instead of the master's, because everything it wins past the line is erased
    when it promotes -- see `router.trimmed_tp`. A funded account, and an
    evaluation not yet in reach, get the master's own number untouched.

    **AND THE TRIM IS A CEILING, NOT A REPLACEMENT.** It used to be the latter:
    once a ticket had an override, every later `tp` on the row was discarded in
    favour of a number frozen at routing time. The master could move a take
    profit all day and the fleet would never hear of it -- while a stop moved on
    the same order arrived within the poll, because nothing overrides `sl`.
    Reported from the live fleet on 11 Nov 2026, on a resting order; it was
    never only pendings, because `/trades/active` comes through here too and an
    open position's take profit was just as deaf.

    `trimmed_tp` already states the rule this restores -- "Never extends a
    target the trader set closer than ours ... this shortens trades, it never
    lengthens them" -- and it could only apply it to the TP it saw at entry. Ask
    it of every poll instead: the trim stands when the master is reaching past
    the line, and the master wins whenever it is asking for less.
    """
    out = []
    for row in rows:
        ticket = int(row["master_ticket"])
        terms = allowed.get(ticket)
        if terms is None:
            continue
        row = {**row, "risk_pct": terms["risk_pct"]}
        if terms.get("tp") is not None:
            row["tp"] = _nearer_tp(row.get("order_type"), row.get("tp"),
                                   float(terms["tp"]))
        out.append(row)
    return out


def _nearer_tp(order_type, master_tp, trimmed: float) -> float:
    """Whichever take profit is nearer, in the trade's own direction.

    Direction from the MT5 order type, where every buy is even and every sell
    is odd: buy 0, sell 1, buy limit 2, sell limit 3, buy stop 4, sell stop 5,
    buy stop limit 6, sell stop limit 7. A buy takes the lower of the two, a
    sell the higher.

    A master TP of 0 means "no take profit", which is not nearer than anything
    -- the trim is the only number there is. An order type that cannot be read
    keeps the trim too: the target line is the thing that must not be
    overshot, so it is what an unknown falls back to.
    """
    try:
        master = float(master_tp or 0.0)
    except (TypeError, ValueError):
        return trimmed
    if master <= 0:
        return trimmed
    try:
        is_buy = int(order_type) % 2 == 0
    except (TypeError, ValueError):
        return trimmed
    return min(master, trimmed) if is_buy else max(master, trimmed)


@app.get("/trades/active", response_model=List[TradeResponse])
def get_active_trades(node: str = NODE):
    """What THIS node should copy -- and only that.

    It needs no EA update to mean this: the caller is already authenticated, so
    the server knows which node is asking and therefore which account it is
    bound to. Resting accounts, accounts still on their ladder rung and accounts
    near a fail line simply do not see the trade. That is what makes the copier
    the Revolving Door instead of `copy-all`, the arm `checks/doctrine.py` §5
    measures as paying a losing trader nothing.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM active_trades WHERE status = 'Open'")
        rows = [dict(row) for row in cursor.fetchall()]

        rows = _for_node(rows, _routed_or_503(conn, node))
        router.mark_delivered(conn, node,
                              [r["master_ticket"] for r in rows])
        return rows

# ======================== PENDING ORDER ENDPOINTS ========================

@app.post("/orders/place")
def place_order(order: OrderPlace, node: str = MASTER):
    with get_db() as conn:
        cursor = conn.cursor()
        stamp = now()
        executions.log_signal_event(
            conn, order.master_ticket, "place", node,
            symbol=order.symbol, order_type=order.order_type, price=order.price,
            sl=order.sl, tp=order.tp, volume=order.lot_size)
        routed = _record_signal(
            conn, order.master_ticket, "pending", order.symbol, order.order_type,
            order.price, order.sl, order.tp, order.lot_size,
            origin="master_ea", issued_by=node, stoplimit=order.stoplimit)
        try:
            cursor.execute("""
                INSERT INTO pending_orders (master_ticket, symbol, order_type, lot_size, price, sl, tp, stoplimit, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
            """, (order.master_ticket, order.symbol, order.order_type, order.lot_size, order.price, order.sl, order.tp, order.stoplimit, stamp))
            conn.commit()
        except sqlite3.IntegrityError:
            cursor.execute("""
                UPDATE pending_orders SET status = 'Pending', lot_size = ?, updated_at = ? WHERE master_ticket = ?
            """, (order.lot_size, stamp, order.master_ticket))
            conn.commit()
    return {"message": "Order placed/updated successfully", "routing": routed}

@app.post("/orders/modify")
def modify_order(order: OrderModify, node: str = MASTER):
    with get_db() as conn:
        cursor = conn.cursor()
        executions.log_signal_event(
            conn, order.master_ticket, "modify_order", node,
            price=order.price, sl=order.sl, tp=order.tp)
        # `stoplimit` moves with the other two: dragging a stop-limit order on
        # the chart changes both prices, and updating one without the other
        # would leave the slave placing a limit at a price the master no longer
        # holds. COALESCE-style guard: an older master EA sends 0, and 0 is a
        # legitimate value for every non-stop-limit order, so the existing value
        # is kept when the incoming one is 0 and the order is a stop limit.
        cursor.execute("""
            UPDATE pending_orders
               SET price = ?, sl = ?, tp = ?, updated_at = ?,
                   stoplimit = CASE WHEN ? > 0 THEN ? ELSE stoplimit END
             WHERE master_ticket = ? AND status = 'Pending'
        """, (order.price, order.sl, order.tp, now(),
              order.stoplimit, order.stoplimit, order.master_ticket))
        conn.commit()
    return {"message": "Order modified successfully"}

@app.post("/orders/delete")
def delete_order(order: OrderDelete, node: str = MASTER):
    """The master cancelled a pending order.

    **It costs the fleet nothing.** The signal keeps its row -- the price, the
    stops and the routing verdicts are the record of what was intended, and
    `signal_event` already holds the place and the cancel -- but with `seq` still
    NULL it is not a step, draws no cell, and leaves every account's duty phase
    exactly where it was. An order that already FILLED has its step and keeps it;
    it cannot be cancelled anyway, only closed.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        executions.log_signal_event(conn, order.master_ticket, "cancel", node)
        _close_signal(conn, order.master_ticket, "cancelled")
        cursor.execute("""
            UPDATE pending_orders SET status = 'Deleted', updated_at = ? WHERE master_ticket = ? AND status = 'Pending'
        """, (now(), order.master_ticket))
        conn.commit()
    return {"message": "Order deleted successfully"}

@app.post("/orders/triggered")
def trigger_order(order: OrderDelete, node: str = MASTER):
    """The master's pending order became a position. **This is where it becomes
    a trade**, and therefore where it takes its step -- see `_promote_pending`.
    Until now the step was spent at placement, so an order that was cancelled
    instead moved the fleet's whole duty cycle on for nothing."""
    with get_db() as conn:
        cursor = conn.cursor()
        executions.log_signal_event(conn, order.master_ticket, "trigger", node)
        promoted = _promote_pending(conn, order.master_ticket)
        cursor.execute("""
            UPDATE pending_orders SET status = 'Triggered', updated_at = ? WHERE master_ticket = ? AND status = 'Pending'
        """, (now(), order.master_ticket))
        conn.commit()
    return {"message": "Order marked as triggered", "routing": promoted}

@app.get("/orders/pending", response_model=List[OrderResponse])
def get_pending_orders(node: str = NODE):
    """Pending orders for this node. Routed exactly as `/trades/active` is."""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM pending_orders WHERE status = 'Pending'")
        rows = [dict(row) for row in cursor.fetchall()]

        rows = _for_node(rows, _routed_or_503(conn, node))
        router.mark_delivered(conn, node,
                              [r["master_ticket"] for r in rows])
        return rows


class FleetPoll(BaseModel):
    trades: List[TradeResponse]
    orders: List[OrderResponse]


@app.get("/slaves/poll", response_model=FleetPoll)
def poll_fleet(node: str = NODE):
    """`/trades/active` and `/orders/pending` in one request.

    **The saving is CPU, not latency, and it is larger than it looks.** The EA
    asked both questions on the same 500 ms timer, so five terminals made twenty
    requests a second all day. Each one opened a connection, ran the routing
    query and committed a delivery mark -- and in MT5 each one is a blocking
    `WebRequest`, which under Wine is a wininet call round-tripping through
    `wineserver`. The box was spending more time on the syscalls than on the
    work: 55,000 context switches a second, system time nearly equal to user
    time, at a fleet that takes a handful of trades a day.

    One request answers both, so the routing lookup runs once instead of twice
    and the delivery mark is one commit over the union rather than two. Nothing
    about WHEN a slave learns of a trade changes -- the timer is untouched.

    The two originals stay. A terminal running an older `Trade_S.ex5` must keep
    copying, and this endpoint is the fallback's fallback: if it ever 404s the
    EA goes back to asking twice.
    """
    with get_db() as conn:
        cursor = conn.cursor()
        allowed = _routed_or_503(conn, node)

        cursor.execute("SELECT * FROM active_trades WHERE status = 'Open'")
        trades = _for_node([dict(r) for r in cursor.fetchall()], allowed)

        cursor.execute("SELECT * FROM pending_orders WHERE status = 'Pending'")
        orders = _for_node([dict(r) for r in cursor.fetchall()], allowed)

        # One commit over both. A ticket can only be in one of the two lists --
        # it is a pending order or it is a position -- so the union is simply
        # the concatenation, and de-duplicating it would hide a copier fault
        # rather than fix one.
        router.mark_delivered(conn, node,
                              [r["master_ticket"] for r in trades + orders])
        return {"trades": trades, "orders": orders}

# ======================== DASHBOARD & TELEMETRY ENDPOINTS ========================

@app.post("/master/sync")
def sync_master(sync: MasterSync, node: str = MASTER):
    with get_db() as conn:
        cursor = conn.cursor()
        stamp = now()

        cursor.execute("SELECT connected_at, initial_balance FROM master_accounts WHERE master_id=?", (sync.master_id,))
        row = cursor.fetchone()
        connected_at = row["connected_at"] if row else stamp

        configured_initial_balance = (
            sync.account.initial_balance
            if sync.account.initial_balance is not None and sync.account.initial_balance > 0
            else None
        )
        if configured_initial_balance is not None:
            initial_balance = configured_initial_balance
        else:
            initial_balance = row["initial_balance"] if row and row["initial_balance"] is not None else 0.0

        cursor.execute("""
            INSERT OR REPLACE INTO master_accounts (master_id, connected_at, last_ping, broker, initial_balance, balance, equity, margin_level)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (sync.master_id, connected_at, stamp, sync.account.broker, initial_balance, sync.account.balance, sync.account.equity, sync.account.margin_level))

        cursor.execute("DELETE FROM master_live_trades WHERE master_id=?", (sync.master_id,))
        for t in sync.trades:
            cursor.execute("""
                INSERT INTO master_live_trades (master_id, ticket, symbol, type, volume, open_price, sl, tp, profit, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (sync.master_id, t.ticket, t.symbol, t.type, t.volume, t.price, t.sl, t.tp, t.profit, stamp))

            # Auto-heal execution tables in case of backend restarts to prevent orphaned states
            if t.type in (0, 1):
                cursor.execute("""
                    INSERT OR IGNORE INTO active_trades (master_ticket, symbol, order_type, lot_size, open_price, sl, tp, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'Open', ?)
                """, (t.ticket, t.symbol, t.type, t.volume, t.price, t.sl, t.tp, stamp))
            elif t.type in (2, 3, 4, 5):
                cursor.execute("""
                    INSERT OR IGNORE INTO pending_orders (master_ticket, symbol, order_type, lot_size, price, sl, tp, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
                """, (t.ticket, t.symbol, t.type, t.volume, t.price, t.sl, t.tp, stamp))

        # Identity, and nothing more. **The master is not a prop account.** It
        # is where the trader places trades — most likely a demo, off this VPS
        # — so it holds no seat, sits on no ladder rung, has no phase and no
        # drawdown limit, and its balance is not part of the bankroll. It
        # registers here only so the fleet page can say whether the signal
        # source is alive.
        #
        # This used to resolve `account_id` and call `touch_account` with it,
        # which meant a master bound by mistake wrote a demo balance over a real
        # evaluation's cached state — and the headroom on the fleet page was
        # then computed against it. `fleet.bind_node` now refuses a master
        # outright; this passes None regardless, so the two agree even if a
        # binding survives from an older database.
        fleet.register_node(conn, sync.master_id, "master",
                            sync.account.broker, stamp)

        # Append-only series alongside the "latest" row above. `master_accounts`
        # answers "where is it now"; this answers "where has it been", which is
        # what a drawdown that recovered before anyone looked needs.
        executions.snapshot(conn, sync.master_id, "master", sync.account,
                            open_positions=len(sync.trades),
                            floating_pnl=sum(t.profit for t in sync.trades),
                            stamp=stamp, account_id=None)

        conn.commit()
    return {"message": "Master synced successfully"}

@app.post("/slaves/sync")
def sync_slave(sync: SlaveSync):
    with get_db() as conn:
        cursor = conn.cursor()
        stamp = now()

        cursor.execute("SELECT connected_at, initial_balance FROM slave_accounts WHERE slave_id=?", (sync.slave_id,))
        row = cursor.fetchone()
        connected_at = row["connected_at"] if row else stamp

        configured_initial_balance = (
            sync.account.initial_balance
            if sync.account.initial_balance is not None and sync.account.initial_balance > 0
            else None
        )
        if configured_initial_balance is not None:
            initial_balance = configured_initial_balance
        else:
            initial_balance = row["initial_balance"] if row and row["initial_balance"] is not None else 0.0

        # The EA no longer carries an account-size input -- it had one only to
        # scale the master's lots, and that sizing rule is gone -- so the base
        # this terminal's profit is measured against comes from the prop account
        # it is bound to. That is the right source anyway: the firm sets it, it
        # resets on every phase pass, and a number typed into a terminal input
        # goes stale the first time the account is promoted.
        if not initial_balance:
            bound = conn.execute(
                "SELECT a.starting_balance FROM node n "
                "JOIN prop_account a USING (account_id) WHERE n.node_id=?",
                (sync.slave_id,)).fetchone()
            if bound and bound["starting_balance"]:
                initial_balance = bound["starting_balance"]

        cursor.execute("""
            INSERT OR REPLACE INTO slave_accounts (slave_id, connected_at, last_ping, broker, initial_balance, balance, equity, margin_level)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (sync.slave_id, connected_at, stamp, sync.account.broker, initial_balance, sync.account.balance, sync.account.equity, sync.account.margin_level))

        # `slave_trades` is now explicitly a CACHE of what is open right now.
        # Truncate-and-rewrite is correct for that, and it is what the dashboard
        # reads. The durable record lives in `execution` and is never truncated,
        # which is what makes `/slaves/recovery` safe (see executions.py).
        cursor.execute("DELETE FROM slave_trades WHERE slave_id=?", (sync.slave_id,))
        for t in sync.trades:
            cursor.execute("""
                INSERT INTO slave_trades (slave_id, master_ticket, slave_ticket, symbol, type, volume, open_price, sl, tp, profit, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (sync.slave_id, t.master_ticket, t.slave_ticket, t.symbol, t.type, t.volume, t.price, t.sl, t.tp, t.profit, stamp))

        # The record. `observe` creates an execution for anything new and
        # refreshes liveness; `sweep_closes` closes what has been absent past
        # the grace period. No EA change is needed for either -- the payload
        # above already carries every field an execution row wants.
        account_id = fleet.register_node(conn, sync.slave_id, "slave",
                                         sync.account.broker, stamp)
        if account_id:
            fleet.touch_account(conn, account_id, sync.account.balance,
                                sync.account.equity, stamp)

        # RECONCILIATION. This post IS the broker's own report -- its balance and
        # its open positions -- so every sync is the comparison, and no separate
        # polling loop is needed. See safety.py.
        recon = None
        if account_id:
            try:
                policy = router.current_policy(conn)
                recon = safety.reconcile(conn, account_id, sync.slave_id,
                                         sync.account.balance, sync.trades, policy)
                account = conn.execute(
                    fleet.ACCOUNT_WITH_LINE + " WHERE a.account_id=?",
                    (account_id,)).fetchone()
                firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                                    (account["firm_id"],)).fetchone()
                if firm is not None:
                    safety.check_limits(conn, account_id, account, firm,
                                        fleet.headroom(account, firm))
                safety.check_stale_nodes(conn, int(policy["node_stale_seconds"]))
                # A seat held by a finished account is a standing condition,
                # so it is swept here rather than discovered when somebody
                # happens to open the policy dialog.
                safety.check_dead_seats(conn)
                safety.systemic_halt_check(conn)
            except router.NoPolicy:
                pass    # nothing to reconcile against until a policy exists

        executions.observe(conn, sync.slave_id, sync.trades, stamp, account_id)
        executions.sweep_closes(conn, sync.slave_id)
        # AFTER both, never between: `observe` creates the row a fill is read
        # off and `sweep_closes` retires the one a pulled order left behind, so
        # a render in the middle draws a fleet that was true for neither. The
        # edit itself is throttled inside `push_signal` -- telemetry arrives
        # every five seconds from every terminal, and one open position must
        # not spend the whole rate budget redrawing its own last line.
        notify.push_open_signals(conn)
        executions.snapshot(conn, sync.slave_id, "slave", sync.account,
                            open_positions=len(sync.trades),
                            floating_pnl=sum(t.profit for t in sync.trades),
                            stamp=stamp, account_id=account_id)

        conn.commit()
        executions.maybe_prune(conn)
    return {"message": "Slave synced successfully", "reconciliation": recon}

@app.get("/slaves/recovery/{slave_id}")
def slave_recovery(slave_id: str):
    """Ticket mapping that survives a crash -- read from the record, not the cache.

    This used to read `slave_trades`, which `/slaves/sync` deletes and rewrites
    from whatever the terminal reported. A sync arriving during an MT5 reconnect
    therefore destroyed the mapping this endpoint exists to protect.
    """
    with get_db() as conn:
        return executions.open_map(conn, slave_id)

# ======================== THE TRADE RECORD ========================

@app.post("/executions/closed")
def report_closed(batch: ClosedDealBatch):
    """Exact close data from a terminal's own deal history.

    Idempotent by design: an EA that reconnects and replays its recent history
    should repair the record, not corrupt it. A deal already stored as
    `inferred` is upgraded to `reported` and its approximate P&L replaced.
    """
    outcomes: dict[str, int] = {}
    with get_db() as conn:
        row = conn.execute("SELECT account_id FROM node WHERE node_id=?",
                           (batch.slave_id,)).fetchone()
        account_id = row["account_id"] if row else None
        for deal in batch.deals:
            outcome = executions.record_close(conn, batch.slave_id, deal, account_id)
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        conn.commit()
    return {"message": "Closed deals recorded", "counts": outcomes}


@app.get("/fleet", dependencies=[DASHBOARD])
def fleet_view(include_closed: bool = False):
    """Who is who: every account with its firm, node, headroom and realised P&L.

    `headroom` is a distance in account currency to each line that matters --
    target, fail, daily loss -- computed from the firm's own numbers. A `null`
    means the firm has not declared that rule, which is not the same as no room
    and must not be rendered as zero.

    Read-only. Phase 4 is where anything acts on these figures.
    """
    with get_db() as conn:
        return fleet.fleet_view(conn, include_closed=include_closed)


@app.get("/routing/recent", dependencies=[DASHBOARD])
def routing_recent(limit: int = 25):
    """The last N signals with every account's verdict. The calendar, in text.

    Skips are here as well as copies, which is the point -- a decision log with
    only the copies in it cannot answer "why did A3 not take that trade".
    """
    with get_db() as conn:
        return router.recent(conn, limit=max(1, min(int(limit), 200)))


@app.get("/routing/overlap", dependencies=[DASHBOARD])
def routing_overlap():
    """The number to watch: how much of the fleet is really one account.

    `CLAUDE.md` -- "if `avg_lifetime_overlap` climbs, the fleet is collapsing
    into one account regardless of how many are open." Copy-all measures 23% in
    the simulator, the Revolving Door 10%; this is what the fleet actually did.
    """
    with get_db() as conn:
        return router.overlap(conn)


@app.get("/nodes/{node_id}/instructions")
def node_instructions(node_id: str):
    """What this node is cleared to copy, with the reasoning attached.

    A per-node view of `routing_decision`. `/trades/active` is what the EA
    actually polls; this is for looking at what the router decided and why.
    """
    with get_db() as conn:
        rows = conn.execute("""
            SELECT s.seq, d.decision, d.reason, d.phase, d.seat_index,
                   d.rotation_offset, d.computed_risk_pct, d.delivered_at,
                   s.master_ticket, s.symbol, s.order_type, s.price, s.sl, s.tp, s.status
              FROM routing_decision d JOIN signal s USING (signal_id)
             WHERE d.node_id = ? ORDER BY d.decision_id DESC LIMIT 100
        """, (node_id,)).fetchall()
        return {"node_id": node_id, "decisions": [dict(r) for r in rows]}


@app.get("/alerts", dependencies=[DASHBOARD])
def alerts_view(severity: str | None = None, include_cleared: bool = False):
    """Live conditions, most severe first.

    An alert that persists is one row seen N times, not N rows -- re-raising
    bumps the count. Conditions that go away clear themselves, because an alert
    that cannot clear becomes noise and noise is how a real one gets missed.
    """
    with get_db() as conn:
        if include_cleared:
            rows = conn.execute(
                "SELECT * FROM alert ORDER BY raised_at DESC LIMIT 200").fetchall()
            return [dict(r) for r in rows]
        return safety.open_alerts(conn, severity)


@app.get("/reconciliation", dependencies=[DASHBOARD])
def reconciliation_view(account_id: int | None = None, limit: int = 50):
    """Broker versus our record, per account.

    `balance_delta` is a quality metric before it is a fault: closes we only
    INFERRED carry no commission and no swap, so a small persistent drift
    measures how much of the record is approximate. `detail.inferred_closes`
    says how much.
    """
    query, params = "SELECT * FROM reconciliation", []
    if account_id:
        query += " WHERE account_id = ?"
        params.append(account_id)
    query += " ORDER BY recon_id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 500)))
    with get_db() as conn:
        return [dict(r) for r in conn.execute(query, params)]


class LockCommand(BaseModel):
    account_id: int
    reason: str = "manual"


@app.post("/admin/lock")
def admin_lock(cmd: LockCommand, node: str = ACTOR):
    """Stop routing to ONE account. Not a close, and not a fleet halt."""
    with get_db() as conn:
        safety.lock_account(conn, cmd.account_id, cmd.reason, node)
        conn.commit()
    return {"message": f"account {cmd.account_id} locked", "reason": cmd.reason}


@app.post("/admin/unlock")
def admin_unlock(cmd: LockCommand, node: str = ACTOR):
    with get_db() as conn:
        ok = safety.unlock_account(conn, cmd.account_id, node)
        conn.commit()
    return {"message": f"account {cmd.account_id} "
                       f"{'unlocked' if ok else 'was not locked'}"}


@app.get("/audit", dependencies=[DASHBOARD])
def audit_view(limit: int = 100):
    """Every override, and who made it."""
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM audit_log ORDER BY audit_id DESC LIMIT ?",
            (max(1, min(int(limit), 500)),))]


@app.get("/bankroll", dependencies=[DASHBOARD])
def bankroll_view():
    """Fees out, payouts in, net. The strategy's actual scoreboard.

    Not the simulator's `net_equity`, which double-counts every payout (it lands
    in the bankroll AND in the locked total) and is not a cash figure.
    """
    with get_db() as conn:
        return fleet.bankroll(conn)


@app.get("/executions/history", dependencies=[DASHBOARD])
def execution_history(slave_id: str | None = None, limit: int = 200):
    """Closed trades, newest first. The thing that did not exist before Phase 1."""
    query = """
        SELECT e.execution_id, e.slave_id, e.master_ticket, e.slave_ticket, e.symbol,
               e.order_type, e.volume, e.open_price, e.risk_amount, e.opened_at,
               c.closed_at, c.close_price, c.gross_pnl, c.commission, c.swap,
               c.net_pnl, c.r_multiple, c.close_reason, c.close_source
          FROM execution e JOIN execution_close c USING (execution_id)
    """
    params: list = []
    if slave_id:
        query += " WHERE e.slave_id = ?"
        params.append(slave_id)
    query += " ORDER BY c.closed_at DESC LIMIT ?"
    params.append(max(1, min(int(limit), 2000)))

    with get_db() as conn:
        return [dict(r) for r in conn.execute(query, params)]


@app.get("/stats", dependencies=[DASHBOARD])
def stats(slave_id: str | None = None):
    """Live win rate and R per trade -- per account and for the fleet.

    This is the payoff of Phase 1 and the input to Phase 6: the simulator's
    trader profile can stop being one of five archetypes from the field guide
    and become a measurement of this operator.

    `reported_share` is not decoration. R computed over inferred closes is
    approximate (no commission, no swap, often no risk_amount), so a figure with
    a low reported share is an estimate and should be read as one.
    """
    where, params = ("WHERE e.slave_id = ?", [slave_id]) if slave_id else ("", [])
    with get_db() as conn:
        # Grouped by ACCOUNT where one is bound, by node where none is. The
        # account is the unit that matters -- it is what the firm's rules apply
        # to -- but a node trading before anyone bound it still has to report.
        rows = conn.execute(f"""
            SELECT COALESCE(a.label, e.slave_id)                   AS slave_id,
                   e.account_id                                    AS account_id,
                   a.firm_id                                       AS firm_id,
                   COUNT(*)                                        AS trades,
                   SUM(CASE WHEN c.net_pnl > 0 THEN 1 ELSE 0 END)  AS wins,
                   SUM(c.net_pnl)                                  AS net_pnl,
                   AVG(c.r_multiple)                               AS avg_r,
                   COUNT(c.r_multiple)                             AS trades_with_r,
                   SUM(CASE WHEN c.close_source='reported' THEN 1 ELSE 0 END) AS reported
              FROM execution e
              JOIN execution_close c USING (execution_id)
              LEFT JOIN prop_account a ON a.account_id = e.account_id
              {where}
             GROUP BY COALESCE(CAST(e.account_id AS TEXT), e.slave_id)
             ORDER BY 1
        """, params).fetchall()

    def shape(row) -> dict:
        trades = row["trades"] or 0
        return {
            "slave_id": row["slave_id"],
            "account_id": row["account_id"],
            "firm_id": row["firm_id"],
            "trades": trades,
            "wins": row["wins"] or 0,
            "win_rate": round((row["wins"] or 0) / trades, 4) if trades else None,
            "net_pnl": round(row["net_pnl"] or 0.0, 2),
            "r_per_trade": round(row["avg_r"], 4) if row["avg_r"] is not None else None,
            "trades_with_r": row["trades_with_r"] or 0,
            "reported_share": round((row["reported"] or 0) / trades, 4) if trades else None,
        }

    per_account = [shape(r) for r in rows]
    total = sum(a["trades"] for a in per_account)
    fleet = {
        "trades": total,
        "wins": sum(a["wins"] for a in per_account),
        "net_pnl": round(sum(a["net_pnl"] for a in per_account), 2),
        "win_rate": (round(sum(a["wins"] for a in per_account) / total, 4)
                     if total else None),
        # Weighted by trade count, not a mean of means: an account with three
        # trades must not count as much as one with three hundred.
        "r_per_trade": (round(
            sum(a["r_per_trade"] * a["trades_with_r"] for a in per_account
                if a["r_per_trade"] is not None)
            / sum(a["trades_with_r"] for a in per_account), 4)
            if sum(a["trades_with_r"] for a in per_account) else None),
    }
    return {"fleet": fleet, "accounts": per_account}

@app.get("/dashboard/data", dependencies=[DASHBOARD])
def get_dashboard_data():
    with get_db() as conn:
        cursor = conn.cursor()

        # `status` is computed here rather than in the browser so there is ONE
        # definition of online -- `fleet.node_status`, the same one the fleet
        # table and `fleetctl` answer with. A second threshold in JavaScript
        # would drift the day `STALE_AFTER_SECONDS` moves.
        cursor.execute("SELECT * FROM master_accounts ORDER BY master_id")
        masters = [dict(r) | {"status": fleet.node_status(r["last_ping"])}
                   for r in cursor.fetchall()]

        # Telemetry says the master's TERMINAL is alive; this says whether its
        # trades are reaching us. They fail separately -- an EA posting
        # heartbeats through a 401 on every trade looks perfectly healthy -- so
        # the page shows both and calls the second one informational: a quiet
        # master is a trader not trading, which is not a fault.
        # By arrival, not by step -- a pending order that has not filled has no
        # step yet, and it is exactly the signal this panel exists to show.
        cursor.execute("SELECT seq, symbol, kind, status, received_at "
                       "FROM signal ORDER BY signal_id DESC LIMIT 1")
        row = cursor.fetchone()
        last_signal = dict(row) if row else None

        cursor.execute("SELECT * FROM slave_accounts ORDER BY slave_id")
        slaves = [dict(r) for r in cursor.fetchall()]
        # Served rather than derived in the browser, so the terminals table and
        # the fleet table cannot disagree about which terminal is alive. The
        # threshold is `fleet.STALE_AFTER_SECONDS` and there is one of it.
        for slave in slaves:
            slave["status"] = fleet.node_status(slave.get("last_ping"))

        cursor.execute("SELECT * FROM master_live_trades ORDER BY master_id, ticket")
        master_lived = [dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT * FROM active_trades WHERE status = 'Open' ORDER BY master_ticket")
        active_signals = [dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT * FROM pending_orders WHERE status = 'Pending' ORDER BY master_ticket")
        pending_signals = [dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT * FROM slave_trades ORDER BY slave_id, slave_ticket")
        slave_execs = [dict(r) for r in cursor.fetchall()]

        risk = read_risk(conn)
        # The header badge, on the poll the page already makes. The News tab's
        # own list is a separate call because it is fourteen days of rows and
        # nobody watching the fleet table needs them every two seconds.
        try:
            news_state = news.guard(conn, router.current_policy(conn)).describe()
        except router.NoPolicy:
            news_state = None

        # **WHAT TO DO NEXT, ON THE POLL THE PAGE ALREADY MAKES.** The badge
        # it feeds sits in the header, which is on every tab, so it cannot be
        # gated behind `/factory/state` -- that is fetched only while the
        # Factory tab is open, which is the one place the operator would have
        # seen the condition anyway. Same reasoning as the halt switch below.
        #
        # A failure here must not take the whole poll down: the dashboard is
        # how an operator sees a halted fleet, and an advisory list is the
        # least important thing on it.
        try:
            factory_next = factory.state(conn)["next_step"]
        except Exception:
            factory_next = []

        return {
            # WHOSE FLEET THIS IS, for the header and the browser tab title.
            #
            # **IT WAS ONLY ON `/admin/status`, WHICH THE PAGE NEVER ASKS
            # FOR** -- so the surface an operator actually looks at could not
            # say which fleet it was showing, which is the entire point of
            # having an id. Here and not on a dedicated endpoint because this
            # is the payload the page already fetches: it does not change, but
            # a second request for one constant string is a second failure
            # mode. Empty when unset, and the page then draws nothing.
            "operator": operator.operator_id(conn),
            "master_accounts": masters,
            "last_signal": last_signal,
            "news": news_state,
            "factory_next_step": factory_next,
            "slave_accounts": slaves,
            "master_live_trades": master_lived,
            "active_signals": active_signals,
            "pending_signals": pending_signals,
            "slave_executions": slave_execs,
            "risk": {
                "is_halted": bool(risk["is_halted"]),
                "halt_reason": risk["halt_reason"],
                # WHO stopped it and WHEN, on the poll the page already makes.
                # The header switch is on every tab, so it has to answer "who
                # turned this off" without a second request -- on a fleet with
                # more than one operator that is the first question, and
                # `/admin/status` is not something the page polls.
                "halted_at": risk["halted_at"],
                "halted_by": risk["halted_by"],
                "consecutive_losses": risk["consecutive_losses"],
                "current_risk_pct": current_risk_pct(risk),
            },
        }

# ======================== HEALTH & ADMIN ========================
#
# `/admin/reset` and `/admin/db` are DELETED, not disabled.
#   * reset truncated all six tables of a live fleet on one unauthenticated POST.
#   * db interpolated row values straight into HTML with no escaping -- a broker
#     or symbol string was enough for stored XSS -- and rendered the whole
#     database to anyone who asked.
# Neither belongs in a process that manages real accounts. Use a SQLite client
# over SSH; that path is already authenticated and already audited.

@app.get("/health")
def health():
    """Deliberately public and deliberately thin.

    An uptime monitor has to reach it without a credential, so it says whether
    the service is up and nothing about the fleet. Detail lives behind
    `/admin/status`.
    """
    try:
        with get_db() as conn:
            conn.execute("SELECT 1").fetchone()
        database = "ok"
    except Exception:
        database = "unreachable"

    critical, halted = 0, False
    # **Reported separately from `halted`, and that is not tidiness.** A halt is
    # an operator's decision about the world and `db.py` is explicit that one
    # which clears itself is worse than none at all. A news window clears itself
    # by design. Folding the two into one flag would make the kill switch look
    # like it had let go on its own.
    news_state = "off"
    if database == "ok":
        with get_db() as conn:
            critical = conn.execute(
                "SELECT COUNT(*) FROM alert WHERE cleared_at IS NULL AND severity='critical'"
            ).fetchone()[0]
            halted = bool(read_risk(conn)["is_halted"])
            try:
                news_state = news.guard(conn, router.current_policy(conn)).phase()
            except router.NoPolicy:
                news_state = "off"

    # An unguarded control centre is degraded, not ok: on a public host it is
    # the one credential that guards anything, so a missing key has to be
    # visible somewhere an uptime monitor already looks.
    dashboard_auth = "enforced" if key_configured() else "OPEN"
    # The master posts from off the VPS, so its endpoints are published and its
    # key guards the ability to open positions across the whole fleet. Unset is
    # degraded for the same reason the dashboard's is.
    master_auth = "enforced" if master_key_configured() else "OPEN"
    # A channel with failed rows in it is degraded, because the failure mode
    # that matters is silent: the fleet keeps trading and the announcements stop.
    # `unconfigured` is NOT degraded -- it is the shipped state and saying
    # otherwise would make the flag meaningless on a box that never wanted one.
    channel = notify.health(conn) if database == "ok" else {"status": "unknown"}
    degraded = (database != "ok" or not key_configured()
                or not master_key_configured() or critical or halted
                or channel["status"] == "degraded")
    return JSONResponse(
        status_code=200 if database == "ok" else 503,
        content={"status": "degraded" if degraded else "ok",
                 "database": database,
                 "dashboard_auth": dashboard_auth,
                 "master_auth": master_auth,
                 # Counts and a flag, never which account or why: this endpoint
                 # is public so an uptime monitor can reach it.
                 "critical_alerts": critical,
                 "halted": halted,
                 "news": news_state,
                 "notify": channel["status"],
                 "notify_failed": channel.get("failed", 0),
                 # **A CRITICAL THAT WAS NEVER EVEN ATTEMPTED.** `enqueue`
                 # writes `state='dropped'` when the channel is not configured
                 # in this process's environment, and one critical is already
                 # in the table that way. A failed send is on the Channel tab;
                 # a dropped one was never tried, so this count is the only
                 # place it can be seen. A count, not a reason, like the rest
                 # of this endpoint -- `notify` carries whether it is a fault.
                 "notify_dropped_critical": channel.get(
                     "dropped_critical", 0),
                 # **WHICH CODE THIS PROCESS ACTUALLY LOADED.** A stale
                 # API serves old handlers and looks perfectly healthy;
                 # an evening went into reading source that was already
                 # correct on disk while the running server was not it.
                 "build": build.build_id(),
                 "code_changed": build.stale()},
    )


@app.get("/admin/status")
def admin_status(node: str = ACTOR):
    with get_db() as conn:
        risk = read_risk(conn)
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("active_trades", "pending_orders", "master_accounts",
                          "slave_accounts", "master_live_trades", "slave_trades")
        }
        counts.update({
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("execution", "execution_close", "account_snapshot",
                          "signal_event", "prop_account", "signal",
                          "routing_decision", "occupancy")
        })
        boot = safety.booted_at(conn)
        try:
            policy = dict(router.current_policy(conn))
            routing = "enforced"
            news_status = news.guard(conn, policy).describe()
        except router.NoPolicy:
            # Not a mode -- a fault. Every slave is being refused with a 503
            # until a policy exists, and health is where that must be visible.
            policy, routing = None, "no policy -- slaves are being refused"
            news_status = None
        open_executions = conn.execute(
            "SELECT COUNT(*) FROM execution WHERE status='open'").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        counts.update({
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("reconciliation", "alert", "audit_log")
        })
        alerts = safety.open_alerts(conn)
        locked = [dict(r) for r in conn.execute(
            "SELECT account_id, label, routing_lock_reason FROM prop_account "
            "WHERE routing_locked=1")]
        awaiting = conn.execute(
            "SELECT COUNT(*) FROM prop_account WHERE closed_at IS NULL").fetchone()[0]             - len(safety.reconciled_since_boot(conn))
        # **HERE AND NOT ON `/health`, WHICH IS PUBLIC.** The plan said
        # `/health`, and that was wrong: that endpoint is reachable without a
        # credential so an uptime monitor can poll it, and its own docstring is
        # that it says nothing about the fleet. An operator id is identity --
        # it ties this domain to a named person -- which is a worse thing to
        # publish than the alert counts it deliberately omits, not a better
        # one. Empty when unset, which is the normal state for one fleet.
        whose = operator.operator_id(conn)
    return {
        "operator": whose,
        "dashboard_auth": "enforced" if key_configured() else "OPEN",
        "master_auth": "enforced" if master_key_configured() else "OPEN",
        "schema_version": version,
        "open_executions": open_executions,
        "routing": routing,
        "policy": policy,
        "news": news_status,
        # Which seating code this box is running is a question with an answer,
        # not an assumption -- see seating_bridge.py.
        "seating_source": seating_bridge.source_fingerprint(),
        "booted_at": boot,
        "accounts_awaiting_reconciliation": max(0, awaiting),
        "locked_accounts": locked,
        "open_alerts": {"critical": sum(1 for a in alerts if a["severity"] == "critical"),
                        "warn": sum(1 for a in alerts if a["severity"] == "warn"),
                        "info": sum(1 for a in alerts if a["severity"] == "info")},
        "notifications": notify.health(conn),
        "asked_by": node,
        "risk": {
            "is_halted": bool(risk["is_halted"]),
            "halt_reason": risk["halt_reason"],
            "halted_at": risk["halted_at"],
            "halted_by": risk["halted_by"],
            "consecutive_losses": risk["consecutive_losses"],
            "current_risk_pct": current_risk_pct(risk),
        },
        "row_counts": counts,
    }


class HaltCommand(BaseModel):
    reason: str = "manual"


@app.post("/admin/halt")
def admin_halt(cmd: HaltCommand, node: str = ACTOR):
    """Trip the kill switch. Persisted, so a restart does not clear it.

    **The implementation is `control.halt`, and this is the older spelling of
    it.** It used to set the flag and nothing else, which stopped the router
    deciding but left every decision already written to be collected on the next
    poll -- so the fleet took one more trade after the stop. Two routes tripping
    one switch two different ways is exactly the drift `control.py` exists to
    prevent, and here the weaker of the two was the one with `curl` examples in
    the README.
    """
    with get_db() as conn:
        result = control.halt(conn, reason=cmd.reason, actor=node)
        conn.commit()
    print(f"[risk] HALTED by {node}: {cmd.reason} "
          f"({len(result['withdrawn'])} instruction(s) withdrawn, "
          f"{len(result['stay_open'])} position(s) left open)", flush=True)
    return {"message": "System halted", "reason": cmd.reason, **result}


@app.post("/admin/unhalt")
def admin_unhalt(node: str = ACTOR):
    with get_db() as conn:
        result = control.unhalt(conn, actor=node)
        conn.commit()
    print(f"[risk] halt cleared by {node}", flush=True)
    return {"message": "Halt cleared", **result}


# ---------------------------------------------------------------------------
# THE PAGE AND ITS TWO ASSETS.
#
# The page was one 13,056-line file with its CSS and JavaScript inline; it is
# `web/index.html` + `web/css/dashboard.css` + `web/js/dashboard.js` now, so
# there are three routes where there was one.
#
# **EACH IS CLASSIFIED DELIBERATELY, AND THEY ARE THE SHELL.** This file's own
# rule is that a new endpoint must be classified rather than inherit a
# prefix's answer by accident -- so these are named paths, not a StaticFiles
# mount. A mount would publish a directory behind a wildcard and add a
# path-traversal surface to the one route that takes no key; two named routes
# take no parameter at all, so there is nothing to traverse.
#
# They carry NO DATA, exactly as `/` never did: markup, rules and script. The
# key is what `/dashboard/data` wants, and the page asks for one before it
# calls anything. Caddy publishes them with `/` for the same reason.
#
# The URL mirrors the path on disk -- `/js/dashboard.js` IS `web/js/dashboard.js`.
# A shorter `/dashboard.js` is one more mapping to hold in your head, and the
# node probe resolves the shell's own tags against the directory, so a URL that
# did not mirror the layout simply failed to open.
#
# `no-store` because the three now arrive as separate requests. A browser
# holding yesterday's `dashboard.js` against today's `index.html` is a page
# that is half-updated and looks fine, which is the worst shape a failure
# here can take -- and this page re-fetches its data every two seconds, so
# there is nothing to gain from caching the shell.
# ---------------------------------------------------------------------------
WEB = os.path.join(os.path.dirname(__file__), "web")
NO_STORE = {"Cache-Control": "no-store"}


def _shell(*parts: str, media_type: str) -> Response:
    """One of the page's own files, or a 404 that says which one is missing."""
    path = os.path.join(WEB, *parts)
    if not os.path.exists(path):
        rel = "web/" + "/".join(parts)
        return Response(f"{rel} is missing", status_code=404,
                        media_type="text/plain", headers=NO_STORE)
    with open(path, "r", encoding="utf-8") as handle:
        return Response(handle.read(), media_type=media_type, headers=NO_STORE)


@app.get("/", response_class=HTMLResponse)
async def read_dashboard():
    """The UI shell only. It carries no data -- `/dashboard/data` is what needs
    the key, and the page asks for one before it calls anything."""
    # No charset here: Starlette appends one for every text/* media type, and
    # passing it as well served `text/html; charset=utf-8; charset=utf-8`.
    return _shell("index.html", media_type="text/html")


@app.get("/css/dashboard.css")
async def read_dashboard_css():
    """The stylesheet. No data, no key, same as the page above."""
    return _shell("css", "dashboard.css", media_type="text/css")


@app.get("/js/dashboard.js")
async def read_dashboard_js():
    """The page's script. No data, no key, same as the page above."""
    return _shell("js", "dashboard.js", media_type="text/javascript")


#: The languages that have a dictionary. A LIST, not a pattern, and that is
#: the point: this is the only shell route that takes a parameter at all, and
#: the note above says there is nothing to traverse because the others take
#: none. A regex would let `..%2f` and friends be somebody else's problem; an
#: exact membership test keeps the promise.
I18N_LANGS = ("ar",)


@app.get("/i18n/{lang}.json")
async def read_dictionary(lang: str):
    """The translation dictionary. Part of the shell, like the CSS and the
    script: words, no data, no key. English is the source language and is its
    own key, so there is deliberately no `en.json` -- the page fetches nothing
    at all in English."""
    if lang not in I18N_LANGS:
        return Response('{}', status_code=404, media_type="application/json",
                        headers=NO_STORE)
    return _shell("i18n", f"{lang}.json", media_type="application/json")

# ======================== TELEGRAM COPIER & RISK ENGINE ========================
#
# The risk ladder now reads and writes `risk_state` in SQLite. It used to be
# class attributes on an in-process object, with `Restart=always` in the systemd
# unit -- so a crash silently reset the loss streak and cleared the halt.

class TelegramSignal(BaseModel):
    master_ticket: int
    symbol: str
    order_type: int
    open_price: float
    sl: float
    tp: float

class TelegramPendingSignal(BaseModel):
    master_ticket: int
    symbol: str
    order_type: int
    price: float
    sl: float
    tp: float

class TelegramTradeResult(BaseModel):
    master_ticket: int
    pnl_amount: float

class TelegramCommand(BaseModel):
    master_ticket: int

@app.post("/telegram/signal")
def telegram_signal(signal: TelegramSignal, node: str = NODE):
    with get_db() as conn:
        risk = read_risk(conn)
        if risk["is_halted"]:
            return {"message": "System is halted due to DD limits.",
                    "reason": risk["halt_reason"]}

        current = current_risk_pct(risk)
        # The risk percent is ALSO written into `active_trades.lot_size`, which
        # is a column with two meanings and is how a wrong number reaches a live
        # order. It stays only because the EAs read that column; `signal.risk_pct`
        # below is the honest copy, and it is what Phase 3's router sizes from.
        lot_size = current

        executions.log_signal_event(
            conn, signal.master_ticket, "open", node,
            symbol=signal.symbol, order_type=signal.order_type,
            price=signal.open_price, sl=signal.sl, tp=signal.tp)
        # A Telegram signal is a signal. Without this it got no `seq` and no
        # routing decision, so `routed_instructions` matched nothing and the trade
        # copied to NOBODY -- silently. Phase 3 wired only the Master EA path
        # and this one was missed.
        routed = _record_signal(
            conn, signal.master_ticket, "market", signal.symbol, signal.order_type,
            signal.open_price, signal.sl, signal.tp, None,
            origin="telegram", issued_by=node, risk_pct=current)
        conn.execute("""
            INSERT OR REPLACE INTO active_trades (master_ticket, symbol, order_type, lot_size, open_price, sl, tp, status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Open', ?)
        """, (signal.master_ticket, signal.symbol, signal.order_type, lot_size, signal.open_price, signal.sl, signal.tp, now()))
        conn.commit()
    return {"message": "Signal accepted", "calculated_risk": current, "routing": routed}

@app.post("/telegram/pending")
def telegram_pending(signal: TelegramPendingSignal, node: str = NODE):
    with get_db() as conn:
        risk = read_risk(conn)
        if risk["is_halted"]:
            return {"message": "System is halted due to DD limits.",
                    "reason": risk["halt_reason"]}

        current = current_risk_pct(risk)
        lot_size = current      # same two-meanings column as above; same reason

        executions.log_signal_event(
            conn, signal.master_ticket, "place", node,
            symbol=signal.symbol, order_type=signal.order_type,
            price=signal.price, sl=signal.sl, tp=signal.tp)
        routed = _record_signal(
            conn, signal.master_ticket, "pending", signal.symbol, signal.order_type,
            signal.price, signal.sl, signal.tp, None,
            origin="telegram", issued_by=node, risk_pct=current)
        conn.execute("""
            INSERT OR REPLACE INTO pending_orders (master_ticket, symbol, order_type, lot_size, price, sl, tp, status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
        """, (signal.master_ticket, signal.symbol, signal.order_type, lot_size, signal.price, signal.sl, signal.tp, now()))
        conn.commit()
    return {"message": "Pending signal accepted", "calculated_risk": current, "routing": routed}

@app.post("/telegram/trade_result")
def telegram_trade_result(result: TelegramTradeResult):
    with get_db() as conn:
        streak = record_result(conn, result.pnl_amount)
    return {"message": "Trade result processed", "consecutive_losses": streak}

@app.post("/telegram/close")
def telegram_close(trade: TradeClose, node: str = NODE):
    return _close_trade(trade.master_ticket, node)

@app.post("/telegram/breakeven")
def telegram_breakeven(cmd: TelegramCommand, node: str = NODE):
    with get_db() as conn:
        cursor = conn.cursor()
        executions.log_signal_event(conn, cmd.master_ticket, "breakeven", node)
        cursor.execute("UPDATE active_trades SET status = 'Move_BE' WHERE master_ticket = ?", (cmd.master_ticket,))
        conn.commit()
    return {"message": "Break-even command logged"}

@app.post("/telegram/force_entry")
def telegram_force_entry(cmd: TelegramCommand, node: str = NODE):
    with get_db() as conn:
        cursor = conn.cursor()
        if cmd.master_ticket == 0:
            cursor.execute("SELECT * FROM pending_orders WHERE status = 'Pending' ORDER BY master_ticket DESC LIMIT 1")
        else:
            cursor.execute("SELECT * FROM pending_orders WHERE master_ticket = ? AND status = 'Pending'", (cmd.master_ticket,))
        row = cursor.fetchone()
        if row:
            orig_type = row["order_type"]
            new_type = 0 if orig_type in (2, 4) else 1

            executions.log_signal_event(
                conn, row["master_ticket"], "force_entry", node,
                symbol=row["symbol"], order_type=new_type, price=row["price"],
                sl=row["sl"], tp=row["tp"], volume=row["lot_size"])
            cursor.execute("""
                INSERT OR REPLACE INTO active_trades (master_ticket, symbol, order_type, lot_size, open_price, sl, tp, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'Open', ?)
            """, (row["master_ticket"], row["symbol"], new_type, row["lot_size"], row["price"], row["sl"], row["tp"], now()))

            cursor.execute("UPDATE pending_orders SET status = 'Forced' WHERE master_ticket = ?", (row["master_ticket"],))
            conn.commit()
            return {"message": f"Forced entry for ticket {row['master_ticket']}"}
    return {"message": "Pending order not found"}

@app.post("/telegram/reset_risk")
def reset_risk(node: str = ACTOR):
    """Clears the loss ladder AND the halt. Admin-only: it is the one call that
    can un-stop a stopped system, and it used to be open to the internet."""
    with get_db() as conn:
        conn.execute("UPDATE risk_state SET consecutive_losses = 0, updated_at = ? WHERE id = 1",
                     (now(),))
        set_halt(conn, False, None, node)
        safety.audit(conn, node, "reset_risk", "fleet")
        conn.commit()
    print(f"[risk] reset by {node}", flush=True)
    return {"message": "Risk reset"}

@app.get("/telegram/status")
def telegram_status():
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM active_trades WHERE status = 'Open' ORDER BY master_ticket DESC")
        signals = [dict(row) for row in cursor.fetchall()]
        risk = read_risk(conn)

    return {
        "risk": {
            "consecutive_losses": risk["consecutive_losses"],
            "current_risk_pct": current_risk_pct(risk),
            "is_halted": bool(risk["is_halted"]),
        },
        "signals": signals
    }

@app.get("/telegram/dashboard", response_class=HTMLResponse)
async def read_telegram_dashboard():
    dashboard_path = os.path.join(os.path.dirname(__file__), "Telegram_Copy", "dashboard_telegram.html")
    if os.path.exists(dashboard_path):
        with open(dashboard_path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>Telegram Dashboard Not Found</h1>"
