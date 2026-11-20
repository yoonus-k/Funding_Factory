"""Exception sweep over dashboard states.

Uses Streamlit's own harness, which actually executes the script and surfaces
exceptions -- curl-ing the port does not. Every defect this has caught was one
no unit test would have found: a duplicate element ID, an unsupported selection
on a layered chart, a widget fighting session state.

**The dashboard is three views behind one header**, so every settings sweep here
is navigate -> set -> Apply -> back, via `open_settings()`. That is more steps
than the old sidebar needed and it is the point: a settings page only exists
while it is open, which is exactly the property that lets its widgets be keyed
and survive the trip.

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
sys.path.insert(0, str(ROOT / "src"))
os.environ["TRADESYNC_SIM_DB"] = str(Path(tempfile.mkdtemp()) / "apptest.db")

from streamlit.testing.v1 import AppTest  # noqa: E402

from tradesync.models import presets  # noqa: E402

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


def check(at: AppTest, label: str):
    match = [c for c in at.checkbox if label in c.label]
    return match[0] if match else None


def open_settings(at: AppTest) -> AppTest:
    return click(at, "⚙ Settings")


def apply(at: AppTest) -> AppTest:
    return click(at, "Apply & restart")


print("== baseline ==")
at = fresh()
report("initial load", at)

print("\n== the ladder is on screen before anything has traded ==")
# The complaint this whole feature answers: at trade 0 only one account has
# traded, so a boxes-only grid showed a single row and the ladder was invisible.
at = click(at, "Step 1")
report("after 1 step", at)
captions = " ".join(block.value for block in at.caption)
if "waiting for a rung" not in captions:
    failures.append(("ladder caption", "step caption does not mention waiting accounts"))
    print("  FAIL  step caption does not mention the waiting accounts")
else:
    print("  ok    step caption names the accounts still waiting to start")

print("\n== stepping ==")
at = click(at, "Step 10")
report("after 11 steps", at)
at = click(at, "Run to end")
report("complete run", at)

print("\n== cursor transport ==")
for glyph, name in [("⏮", "first"), ("◀", "back"), ("▶", "forward"), ("⏭", "latest")]:
    at = click(at, glyph)
    report(f"transport {name}", at)

print("\n== cursor slider extremes ==")
bar = slider(at, "Trade cursor")
if bar is None:
    failures.append(("cursor slider", "not rendered"))
    print("  FAIL  cursor slider not rendered")
else:
    for value in [0, 1, bar.max // 2, bar.max]:
        at = bar.set_value(value).run()
        report(f"cursor = {value}", at)
        bar = slider(at, "Trade cursor")

print("\n== navigation ==")
# Three views behind one header. Each has to render on its own and get back.
at = fresh()
at = open_settings(at)
report("settings view", at)
at = click(at, "← Back")
report("back to the run", at)
at = click(at, "💾 Runs")
report("library view", at)
at = click(at, "← Back")
report("back from the library", at)
at = click(at, "↻ New run")
report("new run", at)

print("\n== the settings badge tracks unapplied edits ==")
at = fresh()
at = open_settings(at)
control = slider(at, "P1 seats")
at = control.set_value(control.value + 1).run()
markdown = " ".join(block.value for block in at.markdown)
if "setting(s) changed" not in markdown:
    failures.append(("dirty badge", "header does not flag the unapplied change"))
    print("  FAIL  header does not flag the unapplied change")
else:
    print("  ok    header flags the unapplied change on the same rerun")
at = apply(at)
markdown = " ".join(block.value for block in at.markdown)
if "setting(s) changed" in markdown:
    failures.append(("dirty badge", "header still flags a change after Apply"))
    print("  FAIL  header still flags a change after Apply")
else:
    print("  ok    the badge clears on Apply")
report("apply from the settings page", at)

print("\n== every trader profile ==")
for name in presets.profile_names():
    at = fresh()
    at = open_settings(at)
    picker = [box for box in at.selectbox if box.label == "Profile"]
    if not picker:
        failures.append((f"profile {name}", "Profile selectbox not found"))
        print("  FAIL  Profile selectbox not found")
        continue
    at = picker[0].set_value(name).run()
    at = apply(at)
    at = click(at, "Run to end")
    report(f"profile {name}", at)

print("\n== seat counts, risk and deployment extremes ==")
# Every level gets the same four controls, so every level gets swept the same
# way -- a level with an untested extreme is a level that behaves differently by
# accident, which is the thing the restructure exists to prevent.
level_sweeps = [(f"{short} {control}", value)
                for short in ("P1", "P2", "Funded")
                for control, value in [("seats", 1), ("seats", 10),
                                       ("ladder rung (trades)", 0),
                                       ("ladder rung (trades)", 50),
                                       ("duty ON (trades)", 0),
                                       ("duty OFF (trades)", 50)]]
for label, value in [
    ("Evaluations bought at the start", 1), ("Evaluations bought at the start", 10),
    *level_sweeps,
    ("Phase 2 buffer depth", 1), ("Funded buffer depth", 20),
    ("Max R:R per trade", 2.0), ("Max R:R per trade", 15.0),
    ("Bin threshold (%)", 15.0), ("Profit split kept (%)", 80.0),
    ("Phase 1 Risk (%)", 6.0), ("Hard risk cap (%)", 0.5),
    ("Execution dispersion (R jitter)", 0.0),
]:
    at = fresh()
    at = open_settings(at)
    control = slider(at, label)
    if control is None:
        failures.append((f"{label}={value}", "slider not found"))
        print(f"  FAIL  slider {label!r} not found")
        continue
    at = control.set_value(value).run()
    at = apply(at)
    at = click(at, "Run to end")
    report(f"{label} = {value}", at)

print("\n== horizon ==")
at = fresh()
at = open_settings(at)
at = [n for n in at.number_input if n.label == "Blocks"][0].set_value(2).run()
at = apply(at)
at = click(at, "Run to end")
report("two blocks", at)

print("\n== toggles ==")
at = fresh()
at = open_settings(at)
at = check(at, "Override the profile").set_value(True).run()
at = apply(at)
at = click(at, "Run to end")
report("trader override on", at)

at = fresh()
at = open_settings(at)
at = check(at, "Ladder every entry").set_value(False).run()
at = apply(at)
at = click(at, "Run to end")
report("ladder off (copy-all)", at)

at = fresh()
at = open_settings(at)
for short in ("P1", "P2", "Funded"):
    at = slider(at, f"{short} duty OFF (trades)").set_value(0).run()
at = apply(at)
at = click(at, "Run to end")
report("rotation off at every level", at)

# A chart option, so it is ON the chart and takes effect without an Apply.
at = fresh()
at = click(at, "Run to end")
at = check(at, "P1 at the top").set_value(True).run()
report("band order flipped, no restart", at)

# Cell size is a chart option too. Both ends of both sliders, because the box
# width also decides the window: at 30px the window is a few dozen trades, at
# 3px it is the whole run, and those are different code paths through
# `readable_window`.
for label, value in [("Box width (px)", 3), ("Box width (px)", 30),
                     ("Row height (px)", 12), ("Row height (px)", 64)]:
    at = fresh()
    at = click(at, "Run to end")
    at = slider(at, label).set_value(value).run()
    report(f"{label} = {value}", at)

print("\n== expand keeps the transport, unlike the native fullscreen ==")
# The whole point of the in-page expand: the step buttons and the cursor come
# with it. If they ever stop rendering in this state it is the native
# fullscreen's failure mode reproduced in our own code.
at = fresh()
at = click(at, "Step 10")
at = click(at, "⛶ Expand chart")
labels = [b.label for b in at.button]
missing = [want for want in ("▶ Step 1", "▶▶ Step 10", "◀", "▶") if want not in labels]
if missing:
    failures.append(("expand transport", f"missing in expanded view: {missing}"))
    print(f"  FAIL  expanded view lost {missing}")
elif any("Trade cursor" == s.label for s in at.slider) is False:
    failures.append(("expand transport", "cursor slider not rendered in expanded view"))
    print("  FAIL  expanded view lost the cursor slider")
else:
    print("  ok    expanded view keeps the step buttons and the cursor")
if any("⚙ Settings" == b.label for b in at.button):
    failures.append(("expand chrome", "header still drawn in expanded view"))
    print("  FAIL  expanded view still draws the header")
else:
    print("  ok    expanded view drops the header and the tabs")
at = click(at, "▶ Step 1")
report("stepping while expanded", at)
at = click(at, "⤡ Exit expand")
if not any("⚙ Settings" == b.label for b in at.button):
    failures.append(("expand exit", "header did not come back"))
    print("  FAIL  the header did not come back on exit")
else:
    print("  ok    exit restores the page")
report("back from expanded", at)

print("\n== one job, one place ==")
# The calendar page used to carry its own account trace: a second "Trace an
# account" selectbox and an expander drawing the same `charts.account_balance`
# figure as the Account Inspector, off the same session key. Two controls
# writing one value, one of them showing less -- and the duplicate Plotly figure
# is why the two needed distinct keys to stop Streamlit raising on the ID.
at = fresh()
at = click(at, "Run to end")
tracers = [box.label for box in at.selectbox if "trace" in box.label.lower()]
if len(tracers) != 1:
    failures.append(("duplicate tracer", f"expected one account tracer, found {tracers}"))
    print(f"  FAIL  {len(tracers)} account tracers on the run view: {tracers}")
else:
    print(f"  ok    exactly one account tracer ({tracers[0]})")
overlaps = [m for m in at.metric if "Lifetime Overlap" in m.label]
if len(overlaps) != 1:
    failures.append(("duplicate metric", f"Lifetime Overlap rendered {len(overlaps)} times"))
    print(f"  FAIL  Lifetime Overlap rendered {len(overlaps)} times")
else:
    print("  ok    Lifetime Overlap is a header KPI and appears nowhere below it")
report("run view after the de-duplication", at)

print("\n== the preset reset clears derived widgets ==")
# Picking a new firm must re-seed the risk numbers, not keep the old firm's.
at = fresh()
at = open_settings(at)
before = slider(at, "Phase 1 Risk (%)").value
at = slider(at, "Phase 1 Risk (%)").set_value(1.0).run()
at = [box for box in at.selectbox if box.label == "Profile"][0].set_value("rocket").run()
after = slider(at, "Phase 1 Risk (%)").value
if after != before:
    failures.append(("preset reset", f"risk stayed at {after}, expected {before}"))
    print(f"  FAIL  changing the profile kept the edited risk ({after})")
else:
    print(f"  ok    changing the profile re-seeded risk to {after}")
report("profile change after an edit", at)

print("\n== multi-sim ==")
at = fresh()
at = click(at, "Run Multi-Sim")
report("multi-sim", at)

print("\n== run library ==")
at = fresh()
at = click(at, "Run to end")
at = click(at, "💾 Runs")
at = click(at, "Save current run")
report("save run", at)
at = click(at, "📂 Load")
report("load run", at)
if any("Step 1" in b.label for b in at.button):
    failures.append(("read-only guard", "step buttons still rendered on a loaded run"))
    print("  FAIL  read-only guard: step buttons still rendered")
else:
    print("  ok    read-only guard hides the transport")
for glyph in ("⏮", "▶"):
    at = click(at, glyph)
report("cursor on a loaded run", at)
at = click(at, "↻ New run")
report("new run back from read-only", at)
at = click(at, "Run to end")
at = click(at, "💾 Runs")
at = click(at, "Save current run")
at = click(at, "🗑 Delete")
report("delete run", at)

print("\n== multi-sim with ledger auto-save ==")
at = fresh()
at = check(at, "Save each run").set_value(True).run()
at = click(at, "Run Multi-Sim")
report("multi-sim + auto-save", at)

print("\n" + "=" * 60)
if failures:
    print(f"{len(failures)} FAILURE(S)")
    for name, message in failures:
        print(f"  - {name}: {message}")
    sys.exit(1)
print("NO EXCEPTIONS ACROSS ALL STATES")
