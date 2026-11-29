"""SQLite connection handling and the persisted risk state.

Two Phase-0 fixes live here.

**WAL and a busy timeout.** The original opened a default-journal connection per
request with no timeout. Under N slaves polling at 500 ms plus 5-second telemetry
from every terminal, a writer holding the database lock made every concurrent
reader fail outright with `database is locked` -- an error the EAs report as a
generic HTTP failure, so it looked like a network problem. WAL lets readers run
during a write; `busy_timeout` makes a blocked writer wait instead of raising.
`tradesync/store/ledger.py` has set WAL since it was written; this side never did.

**Risk state is a row, not a Python class attribute.** It used to be
`class RiskState: consecutive_losses = 0; is_halted = False`, and the systemd
unit says `Restart=always`. A crash therefore reset the loss ladder to zero and
silently cleared the halt. **A halt that clears itself on a crash is worse than
no halt**, because you believe you have one.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tradesync import paths

_ENV_DB = os.environ.get("TRADESYNC_DB")
# From a checkout this is `storage/live/tradesync.db`; off one -- which is
# every deployed process -- it is still the file beside this module, because
# changing where an unset TRADESYNC_DB lands would make a footgun this repo
# already documents ("silently creates a second database") unfamiliar too.
DB_PATH = paths.env_or_storage(
    "TRADESYNC_DB", "live", "tradesync.db",
    fallback=Path(__file__).resolve().parent / "tradesync.db")

# The fallback is a developer convenience that becomes a trap on a server.
#
# systemd hands the service `TRADESYNC_DB` out of `tradesync.env`, so it
# opens /opt/tradesync/tradesync.db. A CLI command typed over SSH inherits no
# such variable, silently lands on this fallback -- /opt/tradesync/tradesync/live/
# tradesync.db -- and CREATES IT. You then have two databases: the fleet policy
# and the API keys in one, the running service reading the other, and the only
# symptom is that every slave is refused with a 503 for "no policy" while
# `keys list` cheerfully shows the keys you just minted.
#
# It is worse than a split brain, because the fallback lives inside the package
# directory that `deploy.sh` replaces on every redeploy: that state was never
# going to survive anyway. Hence a warning rather than a quiet default. Use the
# `tradesync` wrapper the deploy installs, which sources the env file.
if not _ENV_DB:
    import sys
    print(f"[db] TRADESYNC_DB is unset -- falling back to {DB_PATH}. "
          "If a service is running against a different file, this process is "
          "writing to the wrong database.", file=sys.stderr, flush=True)

# How long a blocked writer waits before giving up, in ms. Generous: a stalled
# request is recoverable, a dropped trade signal is not.
BUSY_TIMEOUT_MS = 10_000


def now() -> str:
    """UTC, in the exact format the existing rows already use.

    `datetime.utcnow()` is deprecated and returns a naive value that claims
    nothing about its zone. This is timezone-aware at the source and then
    stripped, so it stays byte-compatible with every timestamp already on disk --
    mixing `...123456` and `...123456+00:00` in one TEXT column would break the
    lexicographic ordering the dashboard relies on. The column becomes a real
    TIMESTAMPTZ in Phase 1, where the migration can rewrite both.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


# ---------------------------------------------------------------------------
#  THE DESK'S CLOCK
# ---------------------------------------------------------------------------
#  **STORAGE IS UTC AND DISPLAY IS RIYADH, AND THE SPLIT ONLY WORKS IF THE
#  SERVER NEVER SHIPS A FORMATTED CLOCK TIME.** The dashboard converts every
#  timestamp it is handed (see `DISPLAY_TZ` in dashboard.html), but it can only
#  convert a TIMESTAMP -- the moment a payload carries the string "18:40 UTC"
#  the conversion has already been lost, and the page prints a time the
#  operator's own clock disagrees with by three hours. That is what the news
#  row did: "shut until 18:40z" on a desk where it was 21:40.
#
#  So anything that must bake a clock time into a sentence bakes the LOCAL one,
#  through here. Asia/Riyadh is UTC+03:00 all year -- no daylight saving, ever
#  -- which is the only reason this is integer arithmetic instead of zoneinfo.
RIYADH_UTC_OFFSET = 3
DISPLAY_TZ_LABEL = "Riyadh"


def to_local(ts) -> datetime | None:
    """A stored naive-UTC stamp (or a datetime) as a naive LOCAL one."""
    if ts is None:
        return None
    if not isinstance(ts, datetime):
        try:
            ts = datetime.fromisoformat(str(ts).strip().replace(" ", "T"))
        except ValueError:
            return None
    if ts.tzinfo is not None:
        ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
    return ts + timedelta(hours=RIYADH_UTC_OFFSET)


def local_hhmm(ts) -> str:
    """`18:40` UTC -> `21:40`. Empty string on anything unreadable, so a
    sentence loses a clock rather than gaining the word None."""
    d = to_local(ts)
    return "" if d is None else d.strftime("%H:%M")


def local_stamp(ts, *, seconds: bool = False) -> str:
    """Date and time, local. For "last refreshed" and the like."""
    d = to_local(ts)
    if d is None:
        return ""
    return d.strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


# One connection per THREAD, opened once and kept.
#
# This used to open a fresh connection, run three PRAGMAs and close it again on
# every single call. The fleet polls at 500 ms and every poll is two requests,
# so that was twenty connections and sixty PRAGMA statements a second, all day,
# to answer a question that is usually "nothing has changed".
#
# It has to be thread-local rather than one shared connection, because FastAPI
# runs `def` endpoints in a threadpool and a SQLite connection carries the
# TRANSACTION. Two requests sharing one connection would share one transaction:
# a rollback in either discards the other's work, and `control.py`'s multi-
# statement writes would interleave. Thread-local gives each worker its own.
# 8 MB, which is 2x the 1000-page auto-checkpoint threshold -- enough that an
# ordinary checkpoint is not fighting a truncation, small enough that the log
# cannot quietly become the largest file in the deployment.
WAL_SIZE_LIMIT_BYTES = int(os.environ.get("TRADESYNC_WAL_SIZE_LIMIT", str(8 * 1024 * 1024)))

_local = threading.local()


def _connect() -> sqlite3.Connection:
    # **A WARNING WAS NOT ENOUGH, AND THIS IS THE PROOF.** The comment above
    # predicted "silently creates a second database" and answered it with a
    # line on stderr. On 2026-11-29 a `fleetctl unlock` typed over SSH with no
    # env did exactly that: the warning scrolled past under NINETEEN lines of
    # `[schema] migrated to v2 ... v20` -- the migrator cheerfully building the
    # phantom database the warning was about -- and the command then reported
    # success. Nothing was unlocked. An `unlock` that writes to the wrong file
    # is a wasted minute; `cash_add`, `promote`, `account_close` or
    # `system_reset` down the same path is a confident report about money that
    # did not move.
    #
    # So the rule is about CREATION, not about the path. An explicitly named
    # `TRADESYNC_DB` may be created -- that is a deployment making a new box.
    # An UNSET one landing on the fallback may only be OPENED: a file that is
    # not there means this process is pointed at a database nobody else uses,
    # and the one thing it must not do is bring it into existence. The
    # developer convenience survives untouched, because in a checkout
    # `storage/live/tradesync.db` is already there.
    #
    # It lives in `_connect` rather than at import so that `checks/` -- which
    # build their own tempfile connections and merely import this module for
    # `now()` and `init_risk()` -- are unaffected.
    if not _ENV_DB and not Path(DB_PATH).exists():
        raise SystemExit(os.linesep.join([
            f"[db] REFUSING to create {DB_PATH}.",
            "      TRADESYNC_DB is unset, so this is the fallback path, and "
            "the file does not exist -- which means this",
            "      process is about to invent a database nobody else reads.",
            "      On the control host use the wrapper, which sources "
            "tradesync.env:",
            "          tradesync fleetctl <command> [args...]",
            "      Elsewhere, name the file: "
            "TRADESYNC_DB=/path/to/tradesync.db",
        ]))
    conn = sqlite3.connect(DB_PATH, check_same_thread=False,
                           timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")
    # NORMAL is the WAL-safe setting: a crash can lose the last committed
    # transaction but cannot corrupt the file. FULL costs an fsync per
    # commit, which telemetry at 5s x N terminals does not justify.
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    # THE WAL GREW TO 69 MB AGAINST A 22 MB DATABASE, and nothing was wrong
    # with the writes -- it is what the rest of this file's design costs. The
    # connections are per-thread and held open for the life of the process, and
    # five terminals polling twice a second means a read snapshot is open almost
    # every instant, so the auto-checkpointer copies pages into the main file
    # but never finds the quiet moment it needs to RESET the log. Without a
    # limit the file only ever ratchets up. With one, the first checkpoint that
    # does get a clear run truncates it back.
    conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT_BYTES};")
    return conn


@contextmanager
def get_db():
    """A connection for the calling thread, reused across calls.

    **Exit rolls back anything uncommitted**, which is the one behaviour the
    close() this replaced was quietly providing. A handler that raises half way
    through a write used to have its partial transaction discarded by the close;
    keeping the connection alive without this would carry those statements into
    the NEXT request on that thread and commit them under it.

    The depth counter is for a caller that opens a second `get_db()` while one
    is already open on the same thread. It is the same connection, so the inner
    exit must not roll back the outer's work.
    """
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _local.conn = _connect()
        _local.depth = 0
    _local.depth += 1
    try:
        yield conn
    finally:
        _local.depth -= 1
        if _local.depth == 0 and conn.in_transaction:
            conn.rollback()


def close_db() -> None:
    """Drop this thread's connection. For tests and for the CLI, which points
    `DB_PATH` at one file per invocation."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


def enable_wal() -> None:
    """Set the journal mode once, at startup. It is a persistent file property,
    not a per-connection one, so setting it on every connect is wasted work."""
    with get_db() as conn:
        mode = conn.execute("PRAGMA journal_mode=WAL;").fetchone()[0]
        if str(mode).lower() != "wal":
            print(f"[db] WARNING: journal_mode is {mode!r}, not WAL. "
                  "Concurrent polling will contend.", flush=True)


# ---------------------------------------------------------------------------
# Risk state
# ---------------------------------------------------------------------------

# One row, id=1. A table rather than a file so it participates in the same
# transaction and the same backup as everything else.
RISK_DDL = """
CREATE TABLE IF NOT EXISTS risk_state (
    id                 INTEGER PRIMARY KEY CHECK (id = 1),
    consecutive_losses INTEGER NOT NULL DEFAULT 0,
    base_risk_pct      REAL    NOT NULL DEFAULT 1.0,
    risk_multiplier    REAL    NOT NULL DEFAULT 1.2,
    max_risk_pct       REAL    NOT NULL DEFAULT 3.0,
    is_halted          INTEGER NOT NULL DEFAULT 0,
    halt_reason        TEXT,
    halted_at          TEXT,
    halted_by          TEXT,
    updated_at         TEXT    NOT NULL
)
"""


def init_risk(conn: sqlite3.Connection) -> None:
    conn.execute(RISK_DDL)
    conn.execute(
        "INSERT OR IGNORE INTO risk_state (id, updated_at) VALUES (1, ?)", (now(),))
    conn.commit()


def read_risk(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM risk_state WHERE id = 1").fetchone()


def current_risk_pct(row: sqlite3.Row) -> float:
    """The loss-ladder risk, capped. Same shape as the simulator's `risk_for`:
    base x multiplier^streak, clipped to the maximum."""
    ladder = row["base_risk_pct"] * (row["risk_multiplier"] ** row["consecutive_losses"])
    return round(min(ladder, row["max_risk_pct"]), 2)


def set_halt(conn: sqlite3.Connection, halted: bool, reason: str | None,
             actor: str) -> None:
    """Trip or clear the kill switch. Always an audited write.

    Nothing trips this automatically yet -- automatic drawdown halts are Phase 4.
    Until then it is a manual switch that actually survives a restart, which is
    strictly more than existed before.
    """
    conn.execute(
        "UPDATE risk_state SET is_halted=?, halt_reason=?, halted_at=?, halted_by=?, "
        "updated_at=? WHERE id = 1",
        (1 if halted else 0, reason, now() if halted else None,
         actor if halted else None, now()),
    )
    conn.commit()


def record_result(conn: sqlite3.Connection, pnl: float) -> int:
    """Advance or reset the loss ladder. Returns the new streak."""
    row = read_risk(conn)
    streak = 0 if pnl > 0 else (row["consecutive_losses"] + 1 if pnl < 0
                                else row["consecutive_losses"])
    conn.execute("UPDATE risk_state SET consecutive_losses=?, updated_at=? WHERE id = 1",
                 (streak, now()))
    conn.commit()
    return streak
