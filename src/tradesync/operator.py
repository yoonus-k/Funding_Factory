"""Who this installation belongs to.

`operator/operator.yaml`, gitignored, with `operator/operator.example.yaml`
tracked beside it. It holds the values that used to be literals in tracked
source: a VPS address, a public domain, a control URL, two broker logins.

**IT IS A DEVELOPER-SIDE FILE AND THE CONTROL HOST DOES NOT GET IT.**
`push.ps1` tars the `tradesync` package by name, so a root-level YAML never
ships -- which is correct, because the deployed service does not need to know
an SSH target. What the control host needs is the *id*, and that lives in
`meta` where `system_reset` keeps it (`fleetctl operator <id>` writes it).
So there are two readers for two questions:

    operator()            the YAML. Developer tooling: tasks.py, pull_db.ps1.
    operator_id(conn)     the database. Anything the running service reports.

**THE ID IS REPORTED, NEVER JOINED ON.** Nothing filters by it, and
`checks/operator.py` asserts that no SQL in `tradesync/live/` mentions it. The
`profile_id`-on-every-table design this replaces was dangerous for one reason
-- a missed `WHERE profile_id` routes a trade to the wrong person's account --
and a column that is never in a predicate cannot be missing from one.

`fallback` is a required argument on `value()` for the same reason it is on
`paths.storage()`: every caller states what it does without the file, so that
adding this never silently changes where a deployed process points.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from tradesync import paths

#: The file, beside `pyproject.toml`. None when not running from a checkout.
DIRNAME = "operator"
FILENAME = "operator/operator.yaml"
EXAMPLE = "operator/operator.example.yaml"

_MISSING = """no {name} found at the checkout root.

This installation has not been told who it belongs to. Copy the example and
fill it in -- nothing in it is secret:

    cp {example} {name}

See docs/plans/scaling/profile_layer_plan.md section 2.1."""


def path() -> Path | None:
    """Where `operator.yaml` is: an override, a checkout, or the deployed tree.

    **IT USED TO BE CHECKOUT-ONLY, AND THAT BROKE `fleetctl bootstrap` ON THE
    ONE HOST IT MATTERS ON.** `onboard.py` stage 4 copies the `fleet:` block to
    `/opt/tradesync/operator.yaml` and then runs `bootstrap` there -- and
    `bootstrap` reported *"operator.yaml has no fleet: block"* about a file
    sitting right beside it. `paths.checkout()` finds the repository by walking
    up for `pyproject.toml`, which the deployed tree does not have (that is the
    whole point of the marker: it answers "am I running from source"), so this
    returned None and `load()` returned `{}`.

    Three places, in the order `paths.env_or_storage` already establishes:

        TRADESYNC_OPERATOR      an explicit override, which wins
        <checkout>/operator/    running from source
        <package>/../           deployed: `/opt/tradesync/tradesync/` is the
                                package, so this is `/opt/tradesync/`

    The third is a *sibling* of the package rather than a path inside it,
    deliberately: `push.ps1` tars the `tradesync` directory by name and swaps
    it in whole, so anything stored inside would be destroyed on the next
    deploy. Beside it is where `tradesync.env` and `tradesync.db` already live
    for exactly that reason.
    """
    override = os.environ.get("TRADESYNC_OPERATOR")
    if override:
        return Path(override)
    root = paths.checkout()
    if root is not None:
        return root / FILENAME
    return Path(__file__).resolve().parent.parent / "operator.yaml"


def load() -> dict[str, Any]:
    """The whole file, or `{}` when it is absent or empty.

    Absent is not an error here -- the control host legitimately has no copy.
    `require()` is for the callers that cannot proceed without one.
    """
    target = path()
    if target is None or not target.is_file():
        return {}
    # **NO ImportError GUARD HERE, AND THAT IS DELIBERATE.** One was written
    # and then removed: `tradesync/__init__.py` imports the engine and the
    # models, `models.presets` imports yaml at module scope, so by the time
    # anything can call this function PyYAML has already imported or the
    # process is already dead. A try/except here would be unreachable code
    # carrying a confident comment, which is worse than no guard at all.
    #
    # The guard belongs where it CAN fire -- before `tradesync` is imported.
    # `tasks.py` and `onboard.py` each have one, and `onboard.py` offers to
    # install it, because an installer that stops over a missing package has
    # misunderstood its job.
    import yaml
    with target.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def value(*keys: str, fallback: Any) -> Any:
    """One dotted value out of the file, else `fallback`.

    `value("control", "domain", fallback="")`. An empty string in the file
    counts as unset, because that is what the example ships and a half-filled
    file must not read as a decision.
    """
    node: Any = load()
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return fallback
        node = node[key]
    return fallback if node is None or node == "" else node


def prop_accounts(fleet: dict | None = None) -> list[dict]:
    """Every prop account in `fleet:`, normalised to a list.

    **ONE ACCOUNT WAS THE ORIGINAL SHAPE AND IT RAN OUT IMMEDIATELY.**
    `fleet.prop` was a single mapping, so `bootstrap` seeded one account and
    `onboard.py` configured one terminal -- and the first real question asked
    of it was *"later we may use MT5-3 for another prop account"*, which fell
    straight out of the automated path into eight hand-typed commands.

    `fleet.accounts` is a list now and `fleet.prop` is still read as a
    one-element one, because a config format that breaks every existing
    install to gain a feature has charged for it twice.

    Each entry carries its own `terminal` and `node_id`, which is what lets
    one `operator.yaml` describe a box with several of them. `firm` defaults
    to `fleet.firm.id`, since the ordinary case is several accounts at one
    firm.
    """
    block = fleet if fleet is not None else value("fleet", fallback={}) or {}
    rows = block.get("accounts")
    if not rows:
        single = block.get("prop")
        rows = [single] if isinstance(single, dict) and single else []
    default_firm = ((block.get("firm") or {}).get("id")) or ""
    out = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not row.get("login"):
            continue
        entry = dict(row)
        entry.setdefault("firm", default_firm)
        entry.setdefault("terminal", index + 1)
        entry.setdefault("phase", "eval1")
        entry["login"] = str(entry["login"])
        out.append(entry)
    return out


def require(*keys: str, what: str) -> Any:
    """One value, or exit with what to do about it.

    For developer tooling only -- `tasks.py deploy` cannot usefully guess an
    SSH target, and guessing the *previous* operator's is the failure this
    whole file exists to prevent.
    """
    import sys
    found = value(*keys, fallback=None)
    if found is not None:
        return found
    target = path()
    if target is None or not target.is_file():
        sys.exit(_MISSING.format(name=FILENAME, example=EXAMPLE))
    sys.exit(f"{FILENAME} has no {'.'.join(keys)} -- {what}")


# ---------------------------------------------------------------------------
# the id, which is the only part the running service has
# ---------------------------------------------------------------------------

#: `meta` key. `meta` is on `system_reset`'s keep side, so this survives a
#: rebuild of the trade record -- which is right: who owns the box does not
#: change because its trades were cleared.
META_KEY = "operator_id"


def operator_id(conn) -> str:
    """The operator this database belongs to, or `""` when unset.

    Empty is a normal state, not a fault: a single-operator install has
    nothing to disambiguate against. Every reader treats it as "say nothing"
    rather than as "unknown", because a prefix reading `[unknown]` on every
    message is worse than no prefix at all.
    """
    row = conn.execute("SELECT value FROM meta WHERE key = ?",
                       (META_KEY,)).fetchone()
    return "" if row is None else str(row[0] or "").strip()


def set_operator_id(conn, value: str) -> str:
    """Write it. Returns what was stored."""
    clean = str(value or "").strip().lower()
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (META_KEY, clean))
    conn.commit()
    return clean
