#!/usr/bin/env python
"""One place that knows how to run things.

    python tasks.py            list the tasks
    python tasks.py test       the fast suite
    python tasks.py check      lint + every check suite (several minutes)

**WHY THIS AND NOT JUST THE MAKEFILE.** `make` is not installed on the Windows
box this is developed on, so a Makefile alone would describe commands that
cannot be run where the work happens. Python is the one interpreter guaranteed
to be on every machine here -- the control host, the Wine agent host and the
dev box -- so the recipes live here and `Makefile` delegates to them. One
definition, reachable three ways:

    python tasks.py test        anywhere
    make test                   where make exists
    the CI workflow             calls the same commands

Two places that each knew half the answer is how "how do I test this" ends up
with five answers and no complete one, which is what this replaces.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable

# **THERE IS ONE RUNNER NOW, AND IT IS PYTEST.** This held a hand-written list
# of the ten check suites, with a comment admitting what the list was for:
# "what keeps `check` complete rather than the ones somebody remembered". It
# is gone, and so is `checks/run_all.py`, which kept the same list a second
# time and drifted from it -- two of the ten were missing from that file for
# long enough to earn a paragraph of apology in its own source.
#
# `tests/test_check_suites.py` reaches all eight flow suites by parametrize,
# and `tests/test_factory_invariants.py` / `tests/test_hedge_parity.py` adopt
# the 72 scenarios of the two that were already pytest-shaped. So pytest
# collects every assertion this repository has, and the list that could go
# stale does not exist any more.
def run(*cmd: str, allow_fail: bool = False) -> int:
    print(f"\n$ {' '.join(cmd)}", flush=True)
    code = subprocess.run(cmd, cwd=ROOT).returncode
    if code and not allow_fail:
        sys.exit(code)
    return code


# -- tasks -------------------------------------------------------------------

def install() -> None:
    """Dev dependencies: ruff, mypy, pytest."""
    run(PY, "-m", "pip", "install", "-e", ".[dev]")


def lint() -> None:
    """Ruff: syntax errors, undefined names, dead stores."""
    run(PY, "-m", "ruff", "check", ".")


def typecheck() -> None:
    """Mypy. A REPORT, not a gate -- it is lenient on purpose."""
    run(PY, "-m", "mypy", "src/prop_hedge", "src/tradesync", allow_fail=True)


def test() -> None:
    """The fast suite. No MetaTrader5, no VPS, no desktop session."""
    run(PY, "-m", "pytest", "tests", "-q",
        "-m", "not slow and not live and not gui")


def test_all() -> None:
    """Everything pytest can see, including the GUI window tests."""
    run(PY, "-m", "pytest", "tests", "-q")


def audit() -> None:
    """The 83 wiring claims from the edge-case audit."""
    run(PY, "ops/audit_benchmark.py")


def check() -> None:
    """Lint, then EVERY test and check suite, then the audit. Minutes."""
    lint()
    # No marker filter: this is the gate, so the slow and live ones run too.
    run(PY, "-m", "pytest", "tests", "-q")
    audit()
    print("\nEverything passed.")

def deploy() -> None:
    """Ship tradesync/ to the control host."""
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        sys.exit("powershell not found -- run tradesync/live/push.ps1 by hand")
    run(ps, "-NoProfile", "-File", "src/tradesync/live/push.ps1",
        "-VpsHost", "31.97.125.105")


def clean() -> None:
    """Remove caches and build output."""
    for pattern in ("build", "dist", ".pytest_cache", ".ruff_cache",
                    ".mypy_cache"):
        shutil.rmtree(ROOT / pattern, ignore_errors=True)
    for egg in ROOT.glob("*.egg-info"):
        shutil.rmtree(egg, ignore_errors=True)
    for cache in ROOT.rglob("__pycache__"):
        if ".venv" not in cache.parts:
            shutil.rmtree(cache, ignore_errors=True)
    print("cleaned")


TASKS = {"install": install, "lint": lint, "typecheck": typecheck,
         "test": test, "test-all": test_all, "check": check,
         "audit": audit, "deploy": deploy, "clean": clean}


def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else None
    if name not in TASKS:
        if name is not None:
            print(f"unknown task: {name}\n")
        width = max(len(k) for k in TASKS)
        print("python tasks.py <task>\n")
        for key, fn in TASKS.items():
            print(f"  {key:<{width}}  {(fn.__doc__ or '').splitlines()[0]}")
        sys.exit(0 if name is None else 2)
    TASKS[name]()


if __name__ == "__main__":
    main()
