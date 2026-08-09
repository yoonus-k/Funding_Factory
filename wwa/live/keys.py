"""Mint, list and revoke API keys. Run it on the VPS, over SSH.

Deliberately a CLI and not an HTTP endpoint. Key minting over the network needs
its own credential, which is the problem it was meant to solve; SSH is already
authenticated, already audited and already the thing you would have to
compromise anyway.

    python keys.py add    --node Master_01 --role master
    python keys.py add    --node Slv_1     --role slave
    python keys.py add    --node browser   --role dashboard
    python keys.py list
    python keys.py revoke --node bootstrap

A key is printed ONCE, at creation. Only its SHA-256 hash is stored, so a lost
key is replaced, never recovered -- revoke the node and mint it a new one.
"""

from __future__ import annotations

import argparse
import sys

from .auth import ROLES, ensure_key_table, hash_key, new_key
from .db import get_db, now


def cmd_add(args) -> int:
    if args.role not in ROLES:
        print(f"role must be one of {', '.join(ROLES)}", file=sys.stderr)
        return 2

    raw = new_key()
    with get_db() as conn:
        existing = conn.execute(
            "SELECT COUNT(*) FROM api_key WHERE node_id = ? AND revoked_at IS NULL",
            (args.node,)).fetchone()[0]
        if existing and not args.extra:
            print(f"{args.node!r} already has {existing} live key(s). "
                  "Revoke it first, or pass --extra to add a second for rotation.",
                  file=sys.stderr)
            return 1
        conn.execute(
            "INSERT INTO api_key (key_hash, node_id, role, created_at) VALUES (?,?,?,?)",
            (hash_key(raw), args.node, args.role, now()))
        conn.commit()

    print(f"\n  node : {args.node}\n  role : {args.role}\n  key  : {raw}\n")
    print("  Shown once. Paste it into the EA's API_KEY input now.\n")
    return 0


def cmd_list(_args) -> int:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT node_id, role, created_at, last_used, revoked_at FROM api_key "
            "ORDER BY revoked_at IS NOT NULL, node_id").fetchall()
    if not rows:
        print("no keys")
        return 0
    print(f"{'node':<16}{'role':<12}{'created':<28}{'state'}")
    for r in rows:
        state = "revoked " + (r["revoked_at"] or "") if r["revoked_at"] else "live"
        print(f"{r['node_id']:<16}{r['role']:<12}{r['created_at']:<28}{state}")
    return 0


def cmd_revoke(args) -> int:
    with get_db() as conn:
        changed = conn.execute(
            "UPDATE api_key SET revoked_at = ? WHERE node_id = ? AND revoked_at IS NULL",
            (now(), args.node)).rowcount
        conn.commit()
    if not changed:
        print(f"no live key for {args.node!r}", file=sys.stderr)
        return 1
    # The API caches lookups for auth.CACHE_TTL seconds and this is a separate
    # process, so revocation lands within that window rather than instantly.
    print(f"revoked {changed} key(s) for {args.node} -- effective within ~5s")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="mint a key for a node")
    add.add_argument("--node", required=True, help="Master_01, Slv_1, browser, ...")
    add.add_argument("--role", required=True, choices=ROLES)
    add.add_argument("--extra", action="store_true",
                     help="allow a second live key on this node, for rotation")
    add.set_defaults(func=cmd_add)

    listing = sub.add_parser("list", help="show every key, live and revoked")
    listing.set_defaults(func=cmd_list)

    revoke = sub.add_parser("revoke", help="revoke every live key for a node")
    revoke.add_argument("--node", required=True)
    revoke.set_defaults(func=cmd_revoke)

    args = parser.parse_args()
    with get_db() as conn:
        ensure_key_table(conn)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
