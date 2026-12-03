"""Local durable state on each host: the replay queue and the pair map.

Two jobs, both about surviving a restart:

1. **Outbox** -- events waiting to reach the control host. A home connection WILL
   drop (plan 4.8), and a lost fill is a hedge that never happened. Rows are
   keyed on `Event.key` so a replay cannot double-deliver.

2. **Pair map** -- which hedge belongs to which prop trade. This is the thing
   PairGuard reads to notice a one-legged position, so it has to outlive the
   process that created it. A hedge role that restarted with an empty map would
   see its own live hedges as strangers.

SQLite in WAL mode, same choice as `tradesync/live/db.py`, for the same reason: a
reader (the dashboard poller) must not block the writer.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from prop_hedge.core.events import Event, OrderType, Side

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    key        TEXT PRIMARY KEY,          -- Event.key: dedupe lives here
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at    TEXT,
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS outbox_unsent ON outbox (sent_at) WHERE sent_at IS NULL;

CREATE TABLE IF NOT EXISTS pair (
    -- **THE KEY IS BOTH.** Two firms' brokers number tickets from their own
    -- counters. Keyed on the ticket alone, the second account's trade found
    -- the first one's row, read as already handled, and ran unhedged; its
    -- close then closed the wrong hedge. The server has been keyed on both
    -- since v47. An older store is rebuilt by `_rebuild_pair_key`.
    prop_ticket   INTEGER NOT NULL,
    hedge_ticket  INTEGER,
    lineage_id    TEXT NOT NULL DEFAULT '',
    symbol        TEXT NOT NULL,
    prop_side     TEXT NOT NULL,
    hedge_side    TEXT NOT NULL,
    order_type    TEXT NOT NULL,
    lots          REAL NOT NULL,
    k_at_open     REAL NOT NULL,
    prop_entry    REAL,
    hedge_entry   REAL,
    basis_points  REAL,
    prop_sl       REAL, prop_tp  REAL,
    hedge_sl      REAL, hedge_tp REAL,
    -- pending  : hedge order resting, prop order resting
    -- open     : both legs live. The only healthy steady state.
    -- closing  : PairGuard has decided this must go; retried every poll
    -- closed   : settled, kept for the ledger and the basis statistics
    -- refused  : no hedge was placed, and it is not going to be. PERMANENT:
    --            no mandate, the wrong account, an unmapped symbol, a size
    --            over the ceiling. Retrying any of those is pointless.
    -- unhedged : no hedge was placed YET, and the reason was transient -- a
    --            requote, a busy server, a shut venue, not enough margin for
    --            the moment. The prop leg is live and uncovered, so this is
    --            the most dangerous state in the table and it is LIVE on
    --            purpose: `PairGuard` keeps trying until it lands or the prop
    --            leg goes away. See LIVE_STATES.
    state         TEXT NOT NULL,
    note          TEXT,
    -- **LOTS THE HEDGE STILL HAS TO SHED, AND HAS NOT.** A partial prop close
    -- is matched by a partial hedge close, and the result of that close was
    -- never checked: `pair.lots` was decremented whether or not the broker
    -- took the order. A requote or a shut venue therefore left the hedge at
    -- the broker unchanged while the record said it was smaller -- silently
    -- OVER-hedged for the rest of the trade, with the final close sized from
    -- the wrong figure, and nothing anywhere reconciling volume.
    --
    -- So the reduction is recorded as an unfinished job instead, and
    -- `PairGuard` retries it on the same back-off ladder as everything else.
    -- `pair.lots` only moves when the broker has actually said yes.
    reduce_lots   REAL NOT NULL DEFAULT 0,
    opened_at     TEXT,
    closed_at     TEXT,
    detect_latency_ms REAL,
    fill_latency_ms   REAL,
    PRIMARY KEY (prop_ticket, lineage_id)
);
CREATE INDEX IF NOT EXISTS pair_state ON pair (state);

CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

#: Columns added to `pair` after the first agent shipped. `CREATE TABLE IF NOT
#: EXISTS` builds a new database correctly and does NOTHING to one that
#: already exists -- so without this an upgraded agent opens the live store,
#: finds no `reduce_lots`, and every read of a pair raises. The agent that
#: holds the live hedges is the one place where "it works on a fresh install"
#: is worth nothing at all.
#:
#: Each entry is tried on its own and a duplicate-column error is the expected
#: outcome on a store that already has it.
MIGRATIONS = (
    "ALTER TABLE pair ADD COLUMN reduce_lots REAL NOT NULL DEFAULT 0",
)

#: The states `PairGuard` still has work to do in.
#:
#: **`unhedged` IS IN HERE AND `refused` IS NOT, AND THAT IS THE WHOLE POINT.**
#: A failed send used to write `refused`, which is not a live state -- so the
#: guard iterated `live_pairs()`, never saw the pair again, and the prop
#: position ran uncovered for the rest of its life on the strength of one
#: requote. `OrderResult.retryable` existed the whole time and nothing called
#: it. The two now mean different things: `refused` is a decision, `unhedged`
#: is an unfinished job.
LIVE_STATES = ("pending", "open", "closing", "unhedged")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(slots=True)
class Pair:
    prop_ticket: int
    symbol: str
    prop_side: Side
    hedge_side: Side
    order_type: OrderType
    lots: float
    k_at_open: float
    state: str
    hedge_ticket: int | None = None
    lineage_id: str | None = None
    prop_entry: float | None = None
    hedge_entry: float | None = None
    basis_points: float | None = None
    prop_sl: float | None = None
    prop_tp: float | None = None
    hedge_sl: float | None = None
    hedge_tp: float | None = None
    note: str | None = None
    #: See the column comment: lots the hedge owes the prop leg, because a
    #: partial close was refused. Zero on a healthy pair.
    reduce_lots: float = 0.0
    opened_at: str | None = None
    closed_at: str | None = None
    detect_latency_ms: float | None = None
    fill_latency_ms: float | None = None

    @property
    def pk(self) -> tuple[int, str]:
        return (self.prop_ticket, self.lineage_id or "")


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        for ddl in MIGRATIONS:
            try:
                self.conn.execute(ddl)
            except sqlite3.OperationalError:
                pass            # already there: the common case by far
        self._rebuild_pair_key()

    def _rebuild_pair_key(self) -> None:
        """Move a store keyed on the ticket alone to (ticket, lineage)."""
        keyed = [r["name"] for r in self.conn.execute("PRAGMA table_info(pair)")
                 if r["pk"]]
        if "lineage_id" in keyed:
            return
        ddl = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS pair ("):]
        ddl = ddl[:ddl.index(");") + 2].replace(
            "CREATE TABLE IF NOT EXISTS pair (", "CREATE TABLE pair_new (")
        have = [r["name"] for r in self.conn.execute("PRAGMA table_info(pair)")]
        take = ", ".join("COALESCE(lineage_id, '')" if c == "lineage_id" else c
                         for c in have)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(ddl)
            self.conn.execute(f"INSERT INTO pair_new ({', '.join(have)}) "
                              f"SELECT {take} FROM pair")
            self.conn.execute("DROP TABLE pair")
            self.conn.execute("ALTER TABLE pair_new RENAME TO pair")
            self.conn.execute("CREATE INDEX IF NOT EXISTS pair_state "
                              "ON pair (state)")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def row_key(self, ev: Event) -> str:
        """The key this event is stored under.

        `Event.key` is kind and ticket, and two accounts can share a ticket.
        Only then is the lineage added: the first event keeps the plain key,
        so nothing already stored is orphaned and no replay looks new.
        """
        lid = str(ev.lineage_id or "")
        if not lid:
            return ev.key
        r = self.conn.execute("SELECT payload FROM outbox WHERE key=?",
                              (ev.key,)).fetchone()
        if r is None:
            return ev.key
        theirs = str(json.loads(r["payload"]).get("lineage_id") or "")
        return ev.key if theirs in ("", lid) else f"{ev.key}@{lid}"

    def close(self) -> None:
        self.conn.close()

    # -- outbox -----------------------------------------------------------
    def enqueue(self, ev: Event) -> bool:
        """Queue an event. False means we have seen this key before.

        The INSERT OR IGNORE is the whole idempotency guarantee: a replayed
        PROP_ORDER_FILLED cannot open a second hedge because it never reaches a
        handler twice.
        """
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO outbox (key, kind, payload, created_at) "
            "VALUES (?,?,?,?)",
            (self.row_key(ev), ev.kind.value, json.dumps(ev.to_dict()), _now()))
        inserted = cur.rowcount > 0
        # A snapshot is STATE, not a transition: it must always be applied even
        # if an identically-keyed row somehow exists. See Event.dedupe.
        return inserted or not ev.dedupe

    def note_inbound(self, ev: Event) -> bool:
        """Record an event we RECEIVED, for dedupe only. False = already seen.

        Inbound events used to go through `enqueue`, which leaves `sent_at`
        NULL -- the flag that means "still to be delivered". So everything the
        hedge role was sent by the control host joined its own outbound queue
        and was posted straight back, and the agent reported hundreds of
        unsent items while being perfectly up to date. Marked sent on arrival:
        there is nothing to send, and the row exists only so the same event
        cannot be handled twice.
        """
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO outbox (key, kind, payload, created_at, "
            "sent_at) VALUES (?,?,?,?,?)",
            (self.row_key(ev), ev.kind.value, json.dumps(ev.to_dict()),
             _now(), _now()))
        return cur.rowcount > 0 or not ev.dedupe

    def unsent(self, limit: int = 200) -> list[Event]:
        """The queue, in the order it was written.

        `created_at, rowid` rather than `created_at` alone: the stamp is an ISO
        string and two events enqueued in the same microsecond tie, which
        leaves SQLite free to return them either way round. That is now load
        bearing -- `HttpBus.publish` drains in this order rather than posting a
        new event past the backlog, so a tie decided the wrong way would be
        the out-of-order delivery the drain exists to prevent. `rowid` is
        insertion order and breaks it for nothing.
        """
        rows = self.conn.execute(
            "SELECT payload FROM outbox WHERE sent_at IS NULL "
            "ORDER BY created_at, rowid LIMIT ?", (limit,)).fetchall()
        return [Event.from_dict(json.loads(r["payload"])) for r in rows]

    def mark_event_sent(self, ev: Event) -> None:
        self.mark_sent([self.row_key(ev)])

    def mark_sent(self, keys: list[str]) -> None:
        if not keys:
            return
        self.conn.executemany("UPDATE outbox SET sent_at=? WHERE key=?",
                              [(_now(), k) for k in keys])

    def mark_failed(self, key: str, error: str) -> None:
        self.conn.execute(
            "UPDATE outbox SET attempts=attempts+1, last_error=? WHERE key=?",
            (error[:500], key))

    def prune_sent(self, keep_days: int = 30) -> int:
        cur = self.conn.execute(
            "DELETE FROM outbox WHERE sent_at IS NOT NULL "
            "AND created_at < datetime('now', ?)", (f"-{keep_days} days",))
        return cur.rowcount

    # -- pairs ------------------------------------------------------------
    def upsert_pair(self, p: Pair) -> None:
        # Stamped on INSERT and preserved by the COALESCE below, so a pair
        # always knows when it was created. PairGuard needs that to tell a
        # prop leg that has gone from one that has not arrived yet.
        if p.opened_at is None:
            p.opened_at = _now()
        self.conn.execute("""
            INSERT INTO pair (prop_ticket, hedge_ticket, lineage_id, symbol,
                prop_side, hedge_side, order_type, lots, k_at_open, prop_entry,
                hedge_entry, basis_points, prop_sl, prop_tp, hedge_sl, hedge_tp,
                state, note, reduce_lots, opened_at, closed_at,
                detect_latency_ms, fill_latency_ms)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(prop_ticket, lineage_id) DO UPDATE SET
                hedge_ticket=excluded.hedge_ticket,
                lots=excluded.lots,
                prop_entry=excluded.prop_entry,
                hedge_entry=excluded.hedge_entry,
                basis_points=excluded.basis_points,
                prop_sl=excluded.prop_sl, prop_tp=excluded.prop_tp,
                hedge_sl=excluded.hedge_sl, hedge_tp=excluded.hedge_tp,
                state=excluded.state, note=excluded.note,
                reduce_lots=excluded.reduce_lots,
                opened_at=COALESCE(pair.opened_at, excluded.opened_at),
                closed_at=excluded.closed_at,
                detect_latency_ms=COALESCE(excluded.detect_latency_ms, pair.detect_latency_ms),
                fill_latency_ms=COALESCE(excluded.fill_latency_ms, pair.fill_latency_ms)
        """, (p.prop_ticket, p.hedge_ticket, p.lineage_id or "", p.symbol,
              p.prop_side.value, p.hedge_side.value, p.order_type.value, p.lots,
              p.k_at_open, p.prop_entry, p.hedge_entry, p.basis_points,
              p.prop_sl, p.prop_tp, p.hedge_sl, p.hedge_tp, p.state, p.note,
              p.reduce_lots, p.opened_at, p.closed_at, p.detect_latency_ms,
              p.fill_latency_ms))

    def get_pair(self, prop_ticket: int,
                 lineage_id: str | None = None) -> Pair | None:
        """The pair for this ticket ON THIS LINEAGE.

        No lineage named, or a row that names none, is a single-account box or
        an older agent, and the ticket is enough. Two rows and no lineage to
        choose by is None: the wrong one's hedge is the one that gets closed.
        """
        rows = self.conn.execute("SELECT * FROM pair WHERE prop_ticket=?",
                                 (prop_ticket,)).fetchall()
        lid = str(lineage_id or "")
        if lid:
            rows = ([r for r in rows if r["lineage_id"] == lid]
                    or [r for r in rows if not r["lineage_id"]])
        return _row_to_pair(rows[0]) if len(rows) == 1 else None

    def pair_by_hedge(self, hedge_ticket: int) -> Pair | None:
        r = self.conn.execute("SELECT * FROM pair WHERE hedge_ticket=?",
                              (hedge_ticket,)).fetchone()
        return _row_to_pair(r) if r else None

    def live_pairs(self) -> list[Pair]:
        q = ",".join("?" * len(LIVE_STATES))
        rows = self.conn.execute(
            f"SELECT * FROM pair WHERE state IN ({q}) ORDER BY prop_ticket",
            LIVE_STATES).fetchall()
        return [_row_to_pair(r) for r in rows]

    def set_state(self, pair: "Pair | int", state: str,
                  note: str | None = None) -> None:
        ticket, lid = ((pair.prop_ticket, pair.lineage_id or "")
                       if isinstance(pair, Pair) else (pair, None))
        self.conn.execute(
            "UPDATE pair SET state=?, note=COALESCE(?, note), "
            "closed_at=CASE WHEN ?='closed' THEN ? ELSE closed_at END "
            "WHERE prop_ticket=? AND (? IS NULL OR lineage_id=?)",
            (state, note, state, _now(), ticket, lid, lid))

    # -- kv ---------------------------------------------------------------
    def put(self, k: str, v: str) -> None:
        self.conn.execute("INSERT INTO kv (k,v) VALUES (?,?) "
                          "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    def get(self, k: str, default: str | None = None) -> str | None:
        r = self.conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default


def _row_to_pair(r: sqlite3.Row) -> Pair:
    return Pair(
        prop_ticket=r["prop_ticket"], hedge_ticket=r["hedge_ticket"],
        lineage_id=r["lineage_id"], symbol=r["symbol"],
        prop_side=Side(r["prop_side"]), hedge_side=Side(r["hedge_side"]),
        order_type=OrderType(r["order_type"]), lots=r["lots"],
        k_at_open=r["k_at_open"], prop_entry=r["prop_entry"],
        hedge_entry=r["hedge_entry"], basis_points=r["basis_points"],
        prop_sl=r["prop_sl"], prop_tp=r["prop_tp"],
        hedge_sl=r["hedge_sl"], hedge_tp=r["hedge_tp"],
        state=r["state"], note=r["note"],
        # `or 0.0`: a row written by an older build has NULL here even though
        # the migration gives the column a default, because the default only
        # applies to rows inserted after it.
        reduce_lots=float(r["reduce_lots"] or 0.0),
        opened_at=r["opened_at"],
        closed_at=r["closed_at"], detect_latency_ms=r["detect_latency_ms"],
        fill_latency_ms=r["fill_latency_ms"])
