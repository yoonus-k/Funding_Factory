"""Exception sweep over dashboard states.

Uses Streamlit's own harness, which actually executes the script and surfaces
exceptions -- curl-ing the port does not. Every defect this has caught was one
no unit test would have found: a duplicate element ID, an unsupported selection
on a layered chart, a widget fighting session state.

Writes to a temporary ledger, never the repo copy.

    python checks/app.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["WWA_DB"] = str(Path(tempfile.mkdtemp()) / "apptest.db")

from streamlit.testing.v1 import AppTest  # noqa: E402

from wwa.models import presets  # noqa: E402

APP = str(ROOT / "dashboard.py")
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


def slider(at: AppTest, label: str):
    match = [s for s in at.slider if s.label == label]
    return match[0] if match else None


print("== baseline ==")
at = fresh()
report("initial load", at)

print("\n== the ladder is on screen before anything has traded ==")
# The complaint this whole feature answers: at step 0 only one account has
# traded, so a boxes-only grid showed a single row and the ladder was invisible.
at = click(at, "Step 1")
report("after 1 step", at)
captions = " ".join(block.value for block in at.caption)
if "bought and waiting to start" not in captions:
    failures.append(("ladder caption", "step caption does not mention waiting accounts"))
    print("  FAIL  step caption does not mention the waiting accounts")
else:
    print("  ok    step caption names the accounts still waiting to start")

print("\n== stepping ==")
at = click(at, "Step 10")
report("after 11 steps", at)
at = click(at, "Run Complete")
report("complete run", at)

print("\n== cursor transport ==")
for glyph, name in [("⏮", "first"), ("◀", "back"), ("▶", "forward"), ("⏭", "latest")]:
    at = click(at, glyph)
    report(f"transport {name}", at)

print("\n== cursor slider extremes ==")
bar = slider(at, "Step cursor")
if bar is None:
    failures.append(("cursor slider", "not rendered"))
    print("  FAIL  cursor slider not rendered")
else:
    for value in [0, 1, bar.max // 2, bar.max]:
        at = bar.set_value(value).run()
        report(f"cursor = {value}", at)
        bar = slider(at, "Step cursor")

print("\n== analyst mode ==")
at = fresh()
at.radio[0].set_value("Analyst").run()
report("analyst load", at)
at = click(at, "Run Complete")
report("analyst complete run", at)

print("\n== every trader profile ==")
for name in presets.profile_names():
    at = fresh()
    picker = [box for box in at.selectbox if box.label == "Profile"]
    if not picker:
        failures.append((f"profile {name}", "Profile selectbox not found"))
        print(f"  FAIL  Profile selectbox not found")
        continue
    at = picker[0].set_value(name).run()
    at = click(at, "Reset / Apply")
    at = click(at, "Run Complete")
    report(f"profile {name}", at)

print("\n== seat counts, risk and deployment extremes ==")
for label, value in [
    ("Accounts bought at the start", 1), ("Accounts bought at the start", 10),
    ("Tier 3 seats (Phase 1)", 1), ("Tier 3 seats (Phase 1)", 10),
    ("Tier 2 seats (Phase 2)", 1), ("Tier 2 seats (Phase 2)", 10),
    ("Tier 1 seats (Funded)", 1), ("Tier 1 seats (Funded)", 10),
    ("Phase 2 buffer depth", 1), ("Funded buffer depth", 20),
    ("Max R:R per trade", 2.0), ("Max R:R per trade", 15.0),
    ("Weeks between entries", 0.0), ("Weeks between entries", 4.0),
    ("Weeks ON", 1.0), ("Weeks OFF", 4.0),
    ("Bin threshold (%)", 15.0), ("Profit split kept (%)", 80.0),
    ("Phase 1 Risk (%)", 6.0), ("Hard risk cap (%)", 0.5),
    ("Execution dispersion (R jitter)", 0.0),
]:
    at = fresh()
    at.radio[0].set_value("Analyst").run()
    control = slider(at, label)
    if control is None:
        failures.append((f"{label}={value}", "slider not found"))
        print(f"  FAIL  slider {label!r} not found")
        continue
    at = control.set_value(value).run()
    at = click(at, "Reset / Apply")
    at = click(at, "Run Complete")
    report(f"{label} = {value}", at)

print("\n== toggles ==")
at = fresh()
at = click(at, "Run Complete")
at = [c for c in at.checkbox if "Show individual trades" in c.label][0].set_value(False).run()
report("show_trades off", at)
at = fresh()
at = [c for c in at.checkbox if "Override the profile" in c.label][0].set_value(True).run()
at = click(at, "Reset / Apply")
at = click(at, "Run Complete")
report("trader override on", at)
at = fresh()
at = [c for c in at.checkbox if "Ladder the opening batch" in c.label][0].set_value(False).run()
at = click(at, "Reset / Apply")
at = click(at, "Run Complete")
report("ladder off (copy-all)", at)
at = fresh()
at = [c for c in at.checkbox if "Duty-cycle rotation" in c.label][0].set_value(False).run()
at = click(at, "Reset / Apply")
at = click(at, "Run Complete")
report("rotation off", at)
at = fresh()
at = [c for c in at.checkbox if "Pipeline at the top" in c.label][0].set_value(True).run()
at = click(at, "Run Complete")
report("band order flipped", at)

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
