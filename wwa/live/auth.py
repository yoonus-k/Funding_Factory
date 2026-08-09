"""API keys, roles and the auth dependency.

Phase 0 of docs/production_plan.md. Before this file existed every endpoint was
open on plain HTTP: `POST /admin/reset` truncated all six tables with no
credential, and `POST /trades/open` accepted a fabricated signal from anyone.

Three decisions worth knowing:

  * **Keys are stored as a SHA-256 hash, not with argon2/bcrypt.** Those exist to
    make *low-entropy* secrets expensive to brute force. A key here is 32 random
    bytes from `secrets.token_urlsafe`, so there is nothing to brute force and a
    slow KDF would only add latency to the hot path -- every slave presents its
    key on every poll. If a human ever gets to choose a key, this changes.
  * **Comparison is `hmac.compare_digest`.** Both sides are already fixed-length
    digests, so the timing channel is small, but it costs nothing to close.
  * **Lookups are cached for `CACHE_TTL` seconds.** N slaves polling at 500 ms
    would otherwise be N x 2 SQLite reads per second purely to authenticate.
    Revocation is therefore effective within `CACHE_TTL`; `invalidate()` makes it
    immediate for changes made through this process.

Roles are coarse on purpose -- one axis, four values, checked with `in`:

    master      may emit signals and sync master telemetry
    slave       may poll instructions and sync slave telemetry
    dashboard   read-only; the UI shell is public, its data is not
    admin       key management and the halt switch
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, Header, HTTPException, status

ROLES = ("master", "slave", "dashboard", "admin")

# How long an authenticated key stays cached. Short enough that a revoked key
# stops working within seconds, long enough that polling does not hammer SQLite.
CACHE_TTL = 5.0

# `enforce` rejects an unauthenticated request. `warn` allows it through and logs
# it loudly -- the migration setting, for the window between deploying this
# backend and re-attaching every EA. It is NOT a supported steady state, and the
# health endpoint reports it as degraded so you cannot forget it is on.
AUTH_MODE = os.environ.get("WWA_AUTH_MODE", "enforce").lower()

KEY_HEADER = "X-API-Key"
BOOTSTRAP_FILE = Path(__file__).resolve().parent / "bootstrap_admin_key.txt"

_cache: dict[str, tuple[float, str, str]] = {}   # hash -> (expires_at, node_id, role)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_key() -> str:
    """A key with 256 bits of entropy. Shown once, never recoverable."""
    return secrets.token_urlsafe(32)


def ensure_key_table(conn: sqlite3.Connection) -> None:
    """The DDL alone, with no bootstrap. `keys.py` calls this so managing keys
    before the server has ever run gives a useful result rather than
    `no such table: api_key`."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS api_key (
            key_hash    TEXT PRIMARY KEY,
            node_id     TEXT NOT NULL,
            role        TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            last_used   TEXT,
            revoked_at  TEXT
        )
    """)
    conn.commit()


def init_auth(conn: sqlite3.Connection) -> None:
    """Create the key table and, on a virgin install, mint a bootstrap admin key.

    The bootstrap key is written to a file rather than only logged: journald is
    not somewhere you want a live credential sitting, and a key you cannot find
    after the deploy scrolls past is a locked door with the key inside.
    """
    ensure_key_table(conn)

    live = conn.execute("SELECT COUNT(*) FROM api_key WHERE revoked_at IS NULL").fetchone()[0]
    if live:
        return

    raw = new_key()
    # Same timestamp format as db.now(), spelled out rather than imported so this
    # module keeps no dependency on the connection layer it is handed.
    stamp = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    conn.execute(
        "INSERT INTO api_key (key_hash, node_id, role, created_at) VALUES (?,?,?,?)",
        (hash_key(raw), "bootstrap", "admin", stamp),
    )
    conn.commit()
    BOOTSTRAP_FILE.write_text(raw + "\n", encoding="utf-8")
    try:
        os.chmod(BOOTSTRAP_FILE, 0o600)
    except OSError:
        pass    # Windows dev boxes; the VPS is what matters
    print("=" * 70, flush=True)
    print("NO API KEYS FOUND -- minted a bootstrap admin key.", flush=True)
    print(f"  written to: {BOOTSTRAP_FILE}", flush=True)
    print("  use it to mint per-node keys, then revoke it:", flush=True)
    print("    python keys.py add --node Master_01 --role master", flush=True)
    print("=" * 70, flush=True)


def invalidate() -> None:
    """Drop the cache. Called after any key is added or revoked in-process."""
    _cache.clear()


def _lookup(conn_factory, raw: str) -> tuple[str, str] | None:
    """(node_id, role) for a presented key, or None. Cached for CACHE_TTL."""
    digest = hash_key(raw)
    now = time.monotonic()

    hit = _cache.get(digest)
    if hit and hit[0] > now:
        return hit[1], hit[2]

    with conn_factory() as conn:
        row = conn.execute(
            "SELECT key_hash, node_id, role FROM api_key WHERE revoked_at IS NULL"
        ).fetchall()

    for stored, node_id, role in ((r[0], r[1], r[2]) for r in row):
        # Constant-time even though both operands are public-length digests.
        if hmac.compare_digest(stored, digest):
            _cache[digest] = (now + CACHE_TTL, node_id, role)
            return node_id, role
    return None


class Principal:
    """Who made this request. Attached to the route for logging and, later, for
    binding a slave's telemetry to the account it is allowed to touch."""

    __slots__ = ("node_id", "role", "authenticated")

    def __init__(self, node_id: str, role: str, authenticated: bool = True):
        self.node_id = node_id
        self.role = role
        self.authenticated = authenticated

    def __repr__(self) -> str:      # shows up in logs
        mark = "" if self.authenticated else " UNAUTHENTICATED"
        return f"<{self.node_id}/{self.role}{mark}>"


def make_guard(conn_factory):
    """Build the `require(...)` dependency factory over a connection source.

    Takes the factory rather than importing it, so this module has no dependency
    on `main` and can be unit-tested against a scratch database.
    """

    def require(*roles: str):
        allowed = set(roles) or set(ROLES)
        bad = allowed - set(ROLES)
        if bad:
            raise ValueError(f"unknown role(s): {sorted(bad)}")

        def dependency(x_api_key: str | None = Header(default=None, alias=KEY_HEADER)) -> Principal:
            if x_api_key:
                found = _lookup(conn_factory, x_api_key)
                if found:
                    node_id, role = found
                    # admin is a superset: it can reach every route, so a locked
                    # -out operator can always drive the system by hand.
                    if role in allowed or role == "admin":
                        return Principal(node_id, role)
                    raise HTTPException(
                        status.HTTP_403_FORBIDDEN,
                        f"role {role!r} may not use this endpoint",
                    )

            if AUTH_MODE == "warn":
                print(f"[auth] WARN mode: allowing unauthenticated request "
                      f"(needs one of {sorted(allowed)})", flush=True)
                return Principal("unknown", "unauthenticated", authenticated=False)

            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "missing or invalid API key",
                headers={"WWW-Authenticate": KEY_HEADER},
            )

        return Depends(dependency)

    return require
