"""checks/operator.py — the repository must not belong to one operator.

**IT DID, AND TWO OF THE FILES WERE TRACKED WITH REAL BROKER LOGINS IN THEM.**
`agents/prop.yaml` and `agents/hedge.yaml` carried live account numbers and a
live `control_url`; `agents/run-prop.bat` passes that file straight to the
agent with **no Save step**, so a fresh clone's first double-click ran against
the committer's accounts and posted at the committer's control host. Four more
files carried the same operator's address or logins, and the worst of them was
`Trade_M.mq5`, whose `API_URL` default would have had a new operator's master
EA posting every trade the trader placed at somebody else's fleet.

Nothing failed loudly, because it all *works* -- for the person who committed
it. That is why this is a check and not a convention: a rule with nothing
asserting it decays, and this one decays silently and in the direction of a
live order on the wrong account.

Three invariants:

    1. no operator literal appears in tracked source
    2. the `.example` files exist, and the real ones are not tracked
    3. `operator_id` is REPORTED, never joined on

The third is the one that is easy to lose. The `profile_id`-on-every-table
design this replaces was costed at ~230 scoped SQL statements and rejected,
and its single dangerous property was that a missed `WHERE profile_id` routes
a trade to the wrong person's account. One `meta` row carries the same
labelling value with none of that risk -- but only while nothing filters by
it, so that is asserted rather than trusted.

**WHAT IS DELIBERATELY NOT A FAILURE HERE.** Prose that recounts a real
incident ("the real 474724154 that reading landed mid-trade") is history, not
configuration -- `checks/factorycheck.py`'s fixtures and `ops/migrations/`'s
record of what was done to the money are the same. A literal is a fault when
something READS it, which is what the file list below is for: it names the
files whose values are used, not every file a number appears in.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_root))
sys.path.insert(0, str(_root / "src"))

failures: list[str] = []


def check(label: str, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}: {got!r}"
          + ("" if ok else f"  (want {want!r})"))
    if not ok:
        failures.append(label)


# ---------------------------------------------------------------------------
# 1. no operator literal in a file that READS it
# ---------------------------------------------------------------------------
# The patterns are shapes rather than one operator's values, so this keeps
# working for whoever installs it next. An MT5 login is 6-10 digits; a bare
# IPv4; and the two host shapes the deploy path uses.
#
# `127.0.0.1` and `0.0.0.0` are excluded because they are not an address, they
# are a policy: loopback is what the agents talk to on the VPS and what
# `deploy.sh` binds uvicorn to.
LOGIN = re.compile(r"(?<![\d.])\d{6,10}(?![\d.])")
IPV4 = re.compile(r"(?<![\d.])(?!127\.0\.0\.1|0\.0\.0\.0)"
                  r"(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
DOMAIN = re.compile(r"https?://(?!127\.0\.0\.1|localhost)[a-z0-9.-]+\.[a-z]{2,}",
                    re.I)

# **A PATTERN ALONE IS TOO BLUNT, AND THE FIRST VERSION OF THIS PROVED IT.**
# Matching any 6-10 digit number flagged `m/1000000` in `install_vps.sh`'s
# uptime arithmetic, and matching any URL flagged `https://api.ipify.org` and
# `https://dl.cloudsmith.io` in `deploy.sh` -- a public IP probe and a package
# repository, neither of which is anybody's identity.
#
# So a literal only counts when the LINE is one that assigns the thing. That
# is also the honest statement of the invariant: the fault is not a number
# appearing, it is a number being *used* as this operator's login or control
# address. A new way to assign one has to be named here, which is a line of
# maintenance rather than a silent hole.
ASSIGNS_LOGIN = re.compile(r"\blogins?\b", re.I)
ASSIGNS_HOST = re.compile(
    r"control_url|API_URL|DEFAULT_CONTROL|DASHBOARD_URL|"
    r"\bDOMAIN\b|-Domain|VpsHost|VPS_HOST|VPS_DOMAIN|\bhost\b.*[:=]",
    re.I)
#: which gate each pattern sits behind
GATE = {LOGIN: ASSIGNS_LOGIN, IPV4: ASSIGNS_HOST, DOMAIN: ASSIGNS_HOST}

#: Files whose literals are USED -- config written to disk, a default a deploy
#: reads, an EA input compiled into a terminal. Each maps to the patterns that
#: must not appear in it.
#:
#: `checks/` and `tests/` are absent on purpose: a fixture login is a test
#: input and changing it proves nothing. `ops/migrations/` is absent because it
#: is the record of what was already done to the money, and `docs/` because it
#: is prose.
WATCHED: dict[str, tuple[re.Pattern, ...]] = {
    "agents/prop.example.yaml": (LOGIN, IPV4, DOMAIN),
    "agents/hedge.example.yaml": (LOGIN, IPV4, DOMAIN),
    "tasks.py": (IPV4, DOMAIN),
    "src/tradesync/live/pull_db.ps1": (IPV4, DOMAIN),
    "src/prop_hedge/gui/system.py": (IPV4, DOMAIN),
    "mql5/copier/Trade_M.mq5": (IPV4, DOMAIN),
    "mql5/copier/Trade_S.mq5": (IPV4, DOMAIN),
    "deploy/install_vps.sh": (LOGIN, IPV4, DOMAIN),
    "src/tradesync/live/deploy.sh": (IPV4, DOMAIN),
}

#: Shapes that are not an operator's identity and appear in these files for
#: their own reasons: a port, a year, a balance, a schema version, a timeout.
#: Matched against the whole LINE, not the token, so the exemption is about
#: what the line is for.
EXEMPT_LINE = re.compile(
    r"starting_balance|poll_interval|_ms\b|port|timeout|version|"
    r"20\d\d|balance|retry|delay|seconds|chmod|0600|0644",
    re.I)


def _scan() -> None:
    print("\n1. no operator literal in a file that reads one")
    for name, patterns in WATCHED.items():
        target = _root / name
        if not target.is_file():
            check(f"{name} exists", False)
            continue
        hits: list[str] = []
        for lineno, line in enumerate(
                target.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if EXEMPT_LINE.search(line):
                continue
            for pattern in patterns:
                if not GATE[pattern].search(line):
                    continue
                for found in pattern.findall(line):
                    hits.append(f"{name}:{lineno} {found}")
        check(f"{name}", hits, [])


# ---------------------------------------------------------------------------
# 2. the templates are tracked and the real files are not
# ---------------------------------------------------------------------------

def _tracked() -> set[str]:
    done = subprocess.run(["git", "ls-files"], cwd=_root,
                          capture_output=True, text=True)
    return set(done.stdout.split()) if done.returncode == 0 else set()


def _templates() -> None:
    print("\n2. templates tracked, real files not")
    tracked = _tracked()
    if not tracked:
        print("  skip  not a git checkout, or git is not on PATH")
        return
    for name in ("operator/operator.example.yaml",
                 "operator/operators.example.yaml",
                 "agents/prop.example.yaml", "agents/hedge.example.yaml"):
        check(f"{name} is tracked", name in tracked)
    # **THE REAL FILES MUST NOT BE.** This is the invariant that was broken,
    # and it is broken by `git add -A` on a clone that has filled them in --
    # an ignore rule does nothing for a path already in the index.
    for name in ("operator/operator.yaml", "operator/operators.yaml",
                 "agents/prop.yaml", "agents/hedge.yaml"):
        check(f"{name} is NOT tracked", name in tracked, False)


# ---------------------------------------------------------------------------
# 3. the id is reported, never joined on
# ---------------------------------------------------------------------------

def _never_joined() -> None:
    print("\n3. operator_id is reported, never joined on")
    from tradesync import operator as op

    # **IT IS A PREDICATE THAT IS FORBIDDEN, NOT THE NAME.** The first version
    # flagged every `operator.operator_id(conn)` call site, which is the thing
    # working correctly. What must never exist is the id inside a WHERE, a
    # JOIN or a GROUP BY -- that is the shape that routes a trade to the wrong
    # person's account, and it is the only shape worth asserting against.
    sql = re.compile(r"\b(WHERE|JOIN|GROUP\s+BY|ORDER\s+BY|HAVING)\b", re.I)
    live = _root / "src" / "tradesync" / "live"
    offenders: list[str] = []
    for path in sorted(live.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if op.META_KEY not in line or line.strip().startswith("#"):
                continue
            if sql.search(line):
                offenders.append(f"{path.relative_to(_root)}:{lineno}")
    check("it is never in a WHERE/JOIN under live/", offenders, [])

    # And the row it uses is in `meta`, which the reset KEEPS. A reset that
    # took it would leave a rebuilt box reporting as nobody while still
    # belonging to someone.
    from tradesync.live.copier import control as ctl
    plan = {name: disposition for name, disposition, *_ in ctl.RESET_TABLES}
    check("meta is on the reset's KEEP side", plan.get("meta"), "keep")


def main() -> int:
    print("=" * 60)
    print("checks/operator.py -- the repo must not belong to one operator")
    print("=" * 60)
    _scan()
    _templates()
    _never_joined()

    print("\n" + "=" * 60)
    if failures:
        print(f"{len(failures)} OPERATOR CHECK(S) FAILED")
        for item in failures:
            print("  -", item)
        return 1
    print("ALL OPERATOR CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
