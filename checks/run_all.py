"""Run every check, in the order a failure is cheapest to diagnose.

There is no pytest here on purpose: these are not unit tests, they are
invariants over whole simulated runs and over a live Streamlit script. Each one
is also useful to read on its own -- the output is the report.

    python checks/run_all.py
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUITES = [
    ("parity", "the CLI and the dashboard are one model with one set of defaults"),
    ("grid", "model and calendar invariants: the fleet revolves, one trader / one trade"),
    ("doctrine", "the field guide's own numbers -- thresholds, rotation, archetypes"),
    ("store", "ledger round-trip, migrations, cascade delete"),
    ("app", "exception sweep over every dashboard state"),
    # The page itself, not the server behind it. A broken custom property
    # renders without an error anywhere, which is how 28 self-referential
    # tokens shipped on 27 Oct.
    ("css", "the stylesheet: tokens resolve, and both themes are whole"),
    # Needs a trade-copier database, which the repository does not carry, so it
    # SKIPS cleanly rather than failing. Listed anyway: a suite you have to
    # remember to run is a suite that stops being run.
    ("livecheck", "a live fleet renders through the simulator's own derivations"),
    ("controlcheck", "the control centre, end to end -- every button, over HTTP"),
    # BOTH OF THESE WERE MISSING, which is the exact failure the comment above
    # names: "a suite you have to remember to run is a suite that stops being
    # run". They cover the half of the system that handles real money -- the
    # hedge factory's ledger, K, the daily line, the alert lifecycle -- and
    # neither was in this list.
    ("factorycheck", "the hedge factory: the ledger, K, the daily line, alerts"),
    ("hedgeparity", "the live ledger and the agent agree with the workbook"),
]

results = []
for name, blurb in SUITES:
    print(f"\n{'#' * 78}\n#  checks/{name}.py — {blurb}\n{'#' * 78}")
    started = time.time()
    completed = subprocess.run([sys.executable, str(ROOT / "checks" / f"{name}.py")],
                               cwd=str(ROOT))
    results.append((name, completed.returncode, time.time() - started))

print(f"\n{'=' * 78}")
for name, code, elapsed in results:
    print(f"  {'PASS' if code == 0 else 'FAIL'}  checks/{name}.py   ({elapsed:.1f}s)")
failed = [name for name, code, _ in results if code != 0]
if failed:
    print(f"\n{len(failed)} SUITE(S) FAILED: {', '.join(failed)}")
    sys.exit(1)
print("\nALL SUITES PASSED")
