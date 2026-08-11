"""SQLite connection handling and the persisted risk state.

Two Phase-0 fixes live here.

**WAL and a busy timeout.** The original opened a default-journal connection per
request with no timeout. Under N slaves polling at 500 ms plus 5-second telemetry
from every terminal, a writer holding the database lock made every concurrent
reader fail outright with `database is locked` -- an error the EAs report as a
generic HTTP failure, so it looked like a network problem. WAL lets readers run
during a write; `busy_timeout` makes a blocked writer wait instead of raising.
`wwa/store/ledger.py` has set WAL since it was written; this side never did.

**Risk state is a row, not a Python class attribute.** It used to be
`class RiskState: consecutive_losses = 0; is_halted = False`, and the systemd
unit says `Restart=always`. A crash therefore reset the loss ladder to zero and
silently cleared the halt. **A halt that clears itself on a crash is worse than
no halt**, because you believe you have one.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

_ENV_DB = os.environ.get("WWA_TRADESYNC_DB")
DB_PATH = Path(_ENV_DB or Path(__file__).resolve().parent / "tradesync.db")

# The fallback is a developer convenience that becomes a trap on a server.
#
# systemd hands the service `WWA_TRADESYNC_DB` out of `tradesync.env`, so it
# opens /opt/tradesync/tradesync.db. A CLI command typed over SSH inherits no
# such variable, silently lands on this fallback -- /opt/tradesync/wwa/live/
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
    print(f"[db] WWA_TRADESYNC_DB is unset -- falling back to {DB_PATH}. "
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


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False,
                           timeout=BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")
        # NORMAL is the WAL-safe setting: a crash can lose the last committed
        # transaction but cannot corrupt the file. FULL costs an fsync per
        # commit, which telemetry at 5s x N terminals does not justify.
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        yield conn
    finally:
        conn.close()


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
