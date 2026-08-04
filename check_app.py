"""Exception sweep over dashboard states.

Uses Streamlit's own harness, which actually executes the script and surfaces
exceptions -- curl-ing the port does not. Every defect this has caught was one
that no unit test would have found: a duplicate element ID, an unsupported
selection on a layered chart, a widget fighting session state.

Writes to a temporary ledger, never the repo copy.

    python check_app.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ["WWA_DB"] = str(Path(tempfile.mkdtemp()) / "apptest.db")

from streamlit.testing.v1 import AppTest  # noqa: E402

APP = str(HERE / "dashboard.py")
failures: list[tuple[str, str]] = []


def report(name: str, at: AppTest) -> None:
    if at.exception:
        message = str(at.exception[0].message)[:300]
        failures.append((name, message))
        print(f"  FAIL  {name}\n        {message}")
    else:
        print(f"  ok    {name}")


def fresh() -> AppTest:
    at = AppTest.from_file(APP, default_timeout=600)
    at.run()
    return at


def click(at: AppTest, label: str) -> AppTest:
    for button in at.button:
        if label in button.label:
            return button.click().run()
    raise AssertionError(f"button {label!r} not found among {[b.label for b in at.button]}")


print("== baseline ==")
at = fresh()
report("initial load", at)

print("\n== stepping ==")
at = click(at, "Step 1")
report("after 1 step", at)
at = click(at, "Step 10")
report("after 11 steps", at)
at = click(at, "Run Complete")
report("complete run", at)

print("\n== cursor transport ==")
for glyph, name in [("⏮", "first"), ("◀", "back"), ("▶", "forward"), ("⏭", "latest")]:
    at = click(at, glyph)
    report(f"transport {name}", at)

print("\n== cursor slider extremes ==")
sliders = [s for s in at.slider if "Step cursor" in s.label]
if not sliders:
    failures.append(("cursor slider", "not rendered"))
    print("  FAIL  cursor slider not rendered")
else:
    slider = sliders[0]
    for value in [0, 1, slider.max // 2, slider.max]:
        at = slider.set_value(value).run()
        report(f"cursor = {value}", at)
        slider = [s for s in at.slider if "Step cursor" in s.label][0]

print("\n== analyst mode ==")
at = fresh()
at.radio[0].set_value("Analyst").run()
report("analyst load", at)
at = click(at, "Run Complete")
report("analyst complete run", at)

print("\n== display + pipeline extremes ==")
for label, value in [
    ("Max lanes per band", 2), ("Max lanes per band", 40),
    ("Lane padding (steps)", 0), ("Lane padding (steps)", 10),
    ("Gap threshold (trades)", 1), ("Gap threshold (trades)", 40),
    ("Accounts bought at the start", 1), ("Accounts bought at the start", 10),
    ("Max Concurrent Phase 1", 1), ("Max Concurrent Phase 1", 10),
    ("Max Concurrent Phase 2", 10),
    ("Phase 2 buffer depth", 1), ("Funded buffer depth", 20),
    ("Max R:R per trade", 2.0), ("Max R:R per trade", 15.0),
    ("Trades between deployments", 0), ("Trades between deployments", 60),
    ("Execution dispersion (R jitter)", 0.0),
]:
    at = fresh()
    at.radio[0].set_value("Analyst").run()
    match = [s for s in at.slider if s.label == label]
    if not match:
        failures.append((f"{label}={value}", "slider not found"))
        print(f"  FAIL  slider {label!r} not found")
        continue
    at = match[0].set_value(value).run()
    at = click(at, "Reset / Apply")
    at = click(at, "Run Complete")
    report(f"{label} = {value}", at)

print("\n== toggles ==")
at = fresh()
at = click(at, "Run Complete")
at = [c for c in at.checkbox if "Show individual trades" in c.label][0].set_value(False).run()
report("show_trades off", at)
at = fresh()
at = [c for c in at.checkbox if "Stagger replacement" in c.label][0].set_value(False).run()
at = click(at, "Reset / Apply")
at = click(at, "Run Complete")
report("stagger off", at)
at = fresh()
at = [c for c in at.checkbox if "Duty-cycle rotation" in c.label][0].set_value(False).run()
at = click(at, "Reset / Apply")
at = click(at, "Run Complete")
report("rotation off", at)

print("\n== multi-sim ==")
at = fresh()
at = click(at, "Run Multi-Sim")
report("multi-sim", at)

print("\n== run library ==")
at = fresh()
at = click(at, "Run Complete")
at = click(at, "Save current run")
report("save run", at)
at = click(at, "Load")
report("load run", at)
if any("Step 1" in b.label for b in at.button):
    failures.append(("read-only guard", "step buttons still rendered on a loaded run"))
    print("  FAIL  read-only guard: step buttons still rendered")
else:
    print("  ok    read-only guard hides the transport")
for glyph in ("⏮", "▶"):
    at = click(at, glyph)
report("cursor on a loaded run", at)
at.radio[0].set_value("Analyst").run()
report("analyst view of a loaded run", at)
at = click(at, "Reset / Apply")
report("reset back to live", at)
at = click(at, "Run Complete")
at = click(at, "Save current run")
at = click(at, "Delete")
report("delete run", at)

print("\n== multi-sim with ledger auto-save ==")
at = fresh()
at = [c for c in at.checkbox if "Save each run" in c.label][0].set_value(True).run()
at = click(at, "Run Multi-Sim")
report("multi-sim + auto-save", at)

print("\n" + "=" * 60)
if failures:
    print(f"{len(failures)} FAILURE(S)")
    for name, message in failures:
        print(f"  - {name}: {message}")
    sys.exit(1)
print("NO EXCEPTIONS ACROSS ALL STATES")
