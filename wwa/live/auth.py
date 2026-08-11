"""One secret, and it belongs to the browser.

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
    `WWA_DASHBOARD_KEY` in the environment. Entered once in the browser and kept
    in `localStorage`; there is nothing to rotate on the terminal side.
  * `ACTOR` is `DASHBOARD` plus a name for the audit log.
  * `NODE` is **identity, not authentication**. `/trades/active` has to know
    which slave is asking or it cannot route — that used to fall out of the key
    the caller presented, so removing keys would have silently turned the fleet
    back into copy-all. The EA now states its id in `X-Node-Id`, which is a
    claim and is trusted as one. It is safe here precisely because it is the
    loopback path.

The EA wire endpoints are therefore open, and `deploy.sh` refuses them at Caddy
so nothing outside the box can reach them. If the terminals ever move off the
VPS, that is the point at which node keys have to come back — not before.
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
DASHBOARD_KEY = (os.environ.get("WWA_DASHBOARD_KEY") or "").strip()


def key_configured() -> bool:
    return bool(DASHBOARD_KEY)


def new_key() -> str:
    """256 bits. Used by deploy.sh on a virgin install."""
    return secrets.token_urlsafe(32)


if not key_configured():
    print("[auth] *** WWA_DASHBOARD_KEY is unset -- the control centre is OPEN. "
          "Fine locally; on a public host set it in tradesync.env.", flush=True)


def _check(presented: str | None) -> None:
    if not key_configured():
        return
    # compare_digest wants two str/bytes of the same kind; a missing header is
    # rejected before it can be compared against anything.
    if not presented or not hmac.compare_digest(presented, DASHBOARD_KEY):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "missing or invalid dashboard key",
            headers={"WWW-Authenticate": KEY_HEADER},
        )


def _dashboard(x_api_key: str | None = Header(default=None, alias=KEY_HEADER)) -> None:
    _check(x_api_key)


def _actor(x_api_key: str | None = Header(default=None, alias=KEY_HEADER),
           x_node_id: str | None = Header(default=None, alias=NODE_HEADER)) -> str:
    """Guarded, and returns who to write in `audit_log`.

    The audit log is worth nothing if every row says 'operator', so the caller
    may name itself — but it is named *after* the key check, never instead of
    it.
    """
    _check(x_api_key)
    return (x_node_id or "dashboard").strip() or "dashboard"


def _node(x_node_id: str | None = Header(default=None, alias=NODE_HEADER)) -> str:
    """Which terminal is calling. Unauthenticated by design — see the module
    docstring. `unknown` routes to nothing, which is the safe direction: a
    misconfigured EA copies no trades rather than every trade."""
    return (x_node_id or "unknown").strip() or "unknown"


DASHBOARD = Depends(_dashboard)
ACTOR = Depends(_actor)
NODE = Depends(_node)
