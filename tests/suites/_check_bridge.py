"""Expose a check suite's `test_*` functions to pytest, failures and all.

**TWO OF THE TEN SUITES WERE ALREADY PYTEST AND NOBODY HAD NOTICED.**
`checks/factorycheck.py` is 68 `test_*` functions called in order from a
`main()`, and `checks/hedgeparity.py` is 4 more. The only reason pytest could
not run them is that `check()` APPENDS to a module-level `FAILURES` list
instead of raising, so every test "passed" and the verdict arrived at the end
of the process as an exit code.

So the conversion is not a rewrite. It is this file: import the module, re-bind
its test functions into the importer's namespace, and turn the list into a
per-test assertion. What that buys over `python -m checks.factorycheck`:

  * a failure names the TEST, not just the label, and the 67 after it still run
  * `-k` selects one scenario out of 72 instead of running all of them
  * markers, so CI can take the fast ones and leave the rest
  * one runner for the whole repository

**The accumulate-then-assert shape is kept deliberately.** Raising on the first
mismatch would throw away the other findings in that scenario, and these suites
are read as reports -- "K is wrong AND the daily line is wrong" is a different
diagnosis from either alone. Collecting within a test and asserting at teardown
is the soft-assertion pattern, and it keeps the output these files were written
to produce.
"""

from __future__ import annotations

import pytest


def adopt(module, namespace: dict) -> None:
    """Re-bind `module`'s test functions into `namespace`."""
    for name in dir(module):
        if name.startswith("test_") and callable(getattr(module, name)):
            namespace[name] = getattr(module, name)


def failure_guard(module):
    """An autouse fixture asserting a test added nothing to `FAILURES`.

    Indexed rather than cleared: the suites print a running report and another
    test may legitimately be mid-list, so this asks only what THIS test added.
    """
    @pytest.fixture(autouse=True)
    def _guard():
        before = len(module.FAILURES)
        yield
        added = module.FAILURES[before:]
        assert not added, "\n".join(["", *(f"  - {f}" for f in added)])
    return _guard
