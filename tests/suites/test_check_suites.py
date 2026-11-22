"""The eight check suites that are ONE FLOW, run as one test each.

**THESE ARE NOT CONVERTIBLE THE WAY THE OTHER TWO WERE, AND THAT IS A FACT
ABOUT THEM RATHER THAN A SHORTFALL HERE.** `factorycheck` and `hedgeparity`
were already sequences of independent scenarios, so `tests/_check_bridge.py`
adopts their functions directly. These eight execute top to bottom at import
and carry state forward: `controlcheck` starts a real server and walks the
control centre through 421 assertions on one evolving database -- account ids,
signal sequence numbers and seat tenancies all flow from one section into the
next. Splitting that into independent tests is a re-architecture of the code
that guards real money, not a mechanical port, and nothing would be proved by
doing it badly.

What this file is for is the thing the conversion was actually wanted for: ONE
RUNNER, and markers. `pytest` now reaches every suite in the repository, `-m
"not slow"` leaves the minutes-long ones behind, and a failure arrives with the
suite's own report attached rather than as an exit code in a loop.

Each runs as a subprocess on purpose. They set environment variables, chdir,
bind ports and open databases at import; importing eight of them into one
pytest process would have them fighting over all four.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: suite -> markers. `slow` is "minutes, and it simulates or serves something".
#: `live` is "needs data or a service this repository does not carry" -- which
#: for livecheck means a trade-copier database; it SKIPS cleanly without one,
#: and the marker is so a run can decline to even ask.
SUITES = {
    # Fast and has no fixtures: it reads tracked files and asks git what is
    # tracked. Unmarked, so it runs in `tasks.py test` -- which is the point,
    # since the thing it catches is a literal creeping back into a config
    # somebody is about to deploy.
    "operator": (),
    "parity": ("slow",),
    "grid": ("slow",),
    "doctrine": ("slow",),
    "store": (),
    "app": ("slow",),
    "css": (),
    "livecheck": ("live",),
    "controlcheck": ("slow",),
}


@pytest.mark.parametrize("suite", [
    pytest.param(name, marks=[getattr(pytest.mark, m) for m in marks])
    for name, marks in SUITES.items()
])
def test_check_suite(suite: str) -> None:
    done = subprocess.run([sys.executable, "-m", f"checks.{suite}"],
                          cwd=ROOT, capture_output=True, text=True, timeout=1800)
    if done.returncode:
        # The suite's own report IS the diagnosis -- it names every failing
        # label. Truncated from the END, because that is where the summary is.
        tail = (done.stdout or done.stderr or "no output")[-4000:]
        pytest.fail(f"checks/{suite}.py exited {done.returncode}\n{tail}",
                    pytrace=False)
