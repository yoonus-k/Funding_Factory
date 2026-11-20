"""Two secrets, one per thing that is reachable from off the box.

**What used to be here.** A per-node key table (`api_key`), four roles, SHA-256
hashes, a 5-second lookup cache, a bootstrap key written to disk, and a
`keys.py` CLI to mint and revoke. Every EA carried an `API_KEY` input and every
endpoint a `require(<role>)` dependency.

**Why it is gone.** The terminals and the API run on the same box and talk over
`http://127.0.0.1:8080`, so those keys never crossed a network — the whole
apparatus authenticated a loopback call to itself, and its real cost was
operational: six secrets to mint, distribute, paste into five terminals and
re-issue on every rebuild, plus a split-brain failure mode where the keys landed
in one database and the service read another. The one credential that guards
something reachable is the browser's, because the control centre is served over
the public domain.

**What replaced it.**

  * `DASHBOARD` guards the control centre and every write. One key, from
    `TRADESYNC_DASHBOARD_KEY` in the environment. Entered once in the browser and kept
    in `localStorage`; there is nothing to rotate on the terminal side.
  * `ACTOR` is `DASHBOARD` plus a name for the audit log.
  * `NODE` is **identity, not authentication**. `/trades/active` has to know
    which slave is asking or it cannot route — that used to fall out of the key
    the caller presented, so removing keys would have silently turned the fleet
    back into copy-all. The EA now states its id in `X-Node-Id`, which is a
    claim and is trusted as one. It is safe here precisely because it is the
    loopback path.

The slave endpoints are therefore open, and `deploy.sh` refuses them at Caddy so
nothing outside the box can reach them.

**Then the master moved off the VPS, and that is why there is a second key.**
The trader places trades in their own terminal, wherever they are, so the
endpoints the master posts to — `/trades/open`, `/trades/modify`,
`/trades/close`, `/orders/*`, `/master/sync` — have to answer the public domain.
The loopback argument does not cover them, and a write endpoint that opens
positions across a five-account fleet is the last thing to leave unauthenticated
on the internet.

`MASTER` guards exactly those, on `TRADESYNC_MASTER_KEY`. It is deliberately **not**
the dashboard key, even though one secret is fewer than two:

  * The dashboard key halts the fleet, promotes accounts, sets risk and resets
    the database. The master key opens and closes trades. Putting the first one
    into an MT5 input on the trader's laptop would give a terminal — and anyone
    who reads its inputs over someone's shoulder — the power to wipe the record
    the ROI is measured against.
  * They rotate on different schedules for different reasons, and a shared
    secret has to be re-pasted into every holder whenever any one of them leaks.

This is two keys, not the six that were deleted. The distinction that matters is
that each one now guards something that is genuinely reachable, which is what
none of the node keys did.
"""

from __future__ import annotations

import hmac
import os
import secrets

from fastapi import Depends, Header, HTTPException, status

KEY_HEADER = "X-API-Key"
NODE_HEADER = "X-Node-Id"

# Set in tradesync.env by deploy.sh, which mints one on a virgin install. Empty
# means no key at all: the control centre is open. That is the sane default for
# a laptop and a loud one on a server, so `/health` reports it as degraded.
DASHBOARD_KEY = (os.environ.get("TRADESYNC_DASHBOARD_KEY") or "").strip()

# The master EA's key. Unset means the master posts unauthenticated, which is
# only tolerable while it is on the box; `/health` says so either way.
MASTER_KEY = (os.environ.get("TRADESYNC_MASTER_KEY") or "").strip()


def key_configured() -> bool:
    return bool(DASHBOARD_KEY)


def master_key_configured() -> bool:
    return bool(MASTER_KEY)


def new_key() -> str:
    """256 bits. Used by deploy.sh on a virgin install."""
    return secrets.token_urlsafe(32)


if not key_configured():
    print("[auth] *** TRADESYNC_DASHBOARD_KEY is unset -- the control centre is OPEN. "
          "Fine locally; on a public host set it in tradesync.env.", flush=True)

if not master_key_configured():
    print("[auth] *** TRADESYNC_MASTER_KEY is unset -- the master post endpoints are "
          "OPEN. Fine while the master is on this box; set it before pointing "
          "an off-site terminal at the public domain.", flush=True)


def _check(presented: str | None, expected: str, what: str) -> None:
    if not expected:
        return
    # compare_digest wants two str/bytes of the same kind; a missing header is
    # rejected before it can be compared against anything.
    if not presented or not hmac.compare_digest(presented, expected):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            f"missing or invalid {what} key",
            headers={"WWW-Authenticate": KEY_HEADER},
        )


def _dashboard(x_api_key: str | None = Header(default=None, alias=KEY_HEADER)) -> None:
    _check(x_api_key, DASHBOARD_KEY, "dashboard")


def _master(x_api_key: str | None = Header(default=None, alias=KEY_HEADER),
            x_node_id: str | None = Header(default=None, alias=NODE_HEADER)) -> str:
    """The signal source, and it is off the VPS.

    Returns the node id for the audit trail exactly as `NODE` does — the
    difference is that this one is checked first, because these endpoints are
    published rather than loopback-only.

    The dashboard key is accepted as well, and only here. `checks/`, the
    rehearsal and `curl` from the operator's own machine all post trades, and
    making them carry a second secret to exercise the wire would mean the master
    key ends up pasted into more places than the terminal that needs it.
    """
    if MASTER_KEY and x_api_key and DASHBOARD_KEY \
            and hmac.compare_digest(x_api_key, DASHBOARD_KEY):
        pass
    else:
        _check(x_api_key, MASTER_KEY, "master")
    return (x_node_id or "unknown").strip() or "unknown"


def _actor(x_api_key: str | None = Header(default=None, alias=KEY_HEADER),
           x_node_id: str | None = Header(default=None, alias=NODE_HEADER)) -> str:
    """Guarded, and returns who to write in `audit_log`.

    The audit log is worth nothing if every row says 'operator', so the caller
    may name itself — but it is named *after* the key check, never instead of
    it.
    """
    _check(x_api_key, DASHBOARD_KEY, "dashboard")
    return (x_node_id or "dashboard").strip() or "dashboard"


def _node(x_node_id: str | None = Header(default=None, alias=NODE_HEADER)) -> str:
    """Which terminal is calling. Unauthenticated by design — see the module
    docstring. `unknown` routes to nothing, which is the safe direction: a
    misconfigured EA copies no trades rather than every trade."""
    return (x_node_id or "unknown").strip() or "unknown"


DASHBOARD = Depends(_dashboard)
ACTOR = Depends(_actor)
NODE = Depends(_node)
MASTER = Depends(_master)
