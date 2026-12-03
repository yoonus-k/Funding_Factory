"""The setup window, where it can be checked without a person looking at it.

A GUI test cannot tell you a window is handsome. It can tell you that every
page builds, that no two widgets land in the same cell, that the YAML written
is the YAML the old window wrote, and that the rules which exist because they
were once broken still hold:

* **blank password means unchanged**, never erase;
* **nothing blocks the UI thread** -- every probe goes through the worker;
* **Save writes the mode flags from the controls**, rather than hardcoding
  shadow and silently disarming a live hedge.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

# Builds a real window offscreen, so it needs tkinter and a desktop session.
# CI is headless, so this is excluded there; `make test-all` runs it locally.
pytestmark = pytest.mark.gui

# The package directory, found through the import -- it moved under src/
# and every path that walked up from this file went stale.
from pathlib import Path

import prop_hedge as _ph
PKG = Path(_ph.__file__).resolve().parent

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

tk = pytest.importorskip("tkinter")

from prop_hedge.gui import system as sysmod          # noqa: E402
from prop_hedge.gui.system import REPO               # noqa: E402


@pytest.fixture(autouse=True)
def _no_modal_dialogs(monkeypatch):
    """**A MODAL DIALOG IN A HEADLESS RUN WAITS FOR A CLICK NOBODY MAKES.**

    On Windows these happened to return; on the VPS's XFCE display they open a
    real window and the suite stops dead. `tkinter.messagebox._show` blocking
    inside `test_opening_a_challenge_does_not_pin_an_auto_agent` is what found
    it -- the run reached 30 tests and hung there for as long as it was given.

    Recorded rather than silenced, so a test can still assert on what the
    window tried to say. `askyesno` answers the conservative way, and a test
    needing a yes overrides it afterwards, which monkeypatch ordering allows.
    """
    said: list[tuple[str, str, str]] = []
    for kind in ("showinfo", "showerror", "showwarning"):
        monkeypatch.setattr(f"tkinter.messagebox.{kind}",
                            lambda title="", message="", _k=kind, **kw:
                                said.append((_k, title, message)))
    monkeypatch.setattr("tkinter.messagebox.askyesno", lambda *a, **k: False)
    return said


def _new_app(App, attempts: int = 6):
    """Build the window, retrying a transient Tcl read.

    Creating two dozen interpreters in one run makes Windows real-time AV
    briefly lock files under `tcl/tk8.6/ttk/`, and Tk fails with

        couldn't read file ".../ttk/winTheme.tcl": no such file or directory

    for a file that is sitting right there. It is the machine, not the code,
    so a bounded retry is right -- but ONLY for that signature. Everything
    else is re-raised, because swallowing every TclError is what let two
    tests report "no display" on a machine that had one and quietly stop
    testing anything.
    """
    for attempt in range(attempts):
        try:
            a = App()
            a.withdraw()
            return a
        except tk.TclError as exc:
            text = str(exc)
            if "display" in text.lower():
                pytest.skip("no display")
            if "couldn't read file" not in text or attempt == attempts - 1:
                raise
            # Escalating backoff: a scanner holding the ttk directory open
            # outlasts a fixed 0.25s pause under full-suite load, where the
            # earlier tests have just touched several hundred files.
            time.sleep(0.2 * 2 ** attempt)
    raise AssertionError("unreachable")


@pytest.fixture
def app(tmp_path, monkeypatch):
    """A real window, pointed at a temporary agents/ directory.

    One Tk per test and no more. The fixture used to build a throwaway root
    first and destroy it, so every test created and tore down two
    interpreters; roughly one run in twenty then failed to create the second
    and reported itself as "no display" on a machine that had one.
    """
    monkeypatch.setattr(sysmod, "AGENTS", tmp_path)
    monkeypatch.setattr(sysmod, "SETTINGS", tmp_path / ".setup.json")
    monkeypatch.setattr(sysmod, "find_terminals", lambda: [])
    monkeypatch.setattr(sysmod, "store_secret", lambda *a: None)
    monkeypatch.setattr(sysmod, "stored_secret", lambda _n: "")
    from prop_hedge.gui.app import App
    a = _new_app(App)
    # The window must not reach the network while a test is running.
    a._refresh_preflight = lambda *_a, **_k: None
    yield a
    try:
        a.destroy()
    except tk.TclError:
        pass


# ---------------------------------------------------------------------------
# The shell
# ---------------------------------------------------------------------------

def test_every_page_builds_and_shows(app):
    from prop_hedge.gui.app import PAGES
    for key, _caption, _glyph in PAGES:
        app.show(key)
        app.update()
        # `winfo_ismapped` is false for everything under a withdrawn window,
        # so ask the geometry manager instead: exactly one page is packed.
        packed = [k for k, p in app.pages.items() if p.winfo_manager() == "pack"]
        assert packed == [key]
        assert app.current == key


def test_no_two_widgets_share_a_grid_cell(app):
    """The Mode box once had a checkbox and a paragraph both at row 2.

    Hand-numbered grids do that every time a row is inserted, which is why
    this package packs instead. The check is kept because `grid` is still
    reachable and the failure is invisible until someone looks at the window.
    """
    def walk(w):
        yield w
        for child in w.winfo_children():
            yield from walk(child)

    for widget in walk(app):
        taken: dict[tuple[int, int], str] = {}
        for child in widget.winfo_children():
            if child.winfo_manager() != "grid":
                continue
            info = child.grid_info()
            for r in range(int(info["row"]), int(info["row"])
                           + int(info.get("rowspan", 1))):
                for c in range(int(info["column"]), int(info["column"])
                               + int(info.get("columnspan", 1))):
                    assert (r, c) not in taken, (
                        f"{child} collides with {taken[(r, c)]} at {(r, c)}")
                    taken[(r, c)] = str(child)


def test_the_verdict_degrades_honestly_when_the_host_is_silent(app):
    """A blank health panel reads as healthy. That is the failure mode."""
    app._draw_verdict(None, why="HTTP 401")
    assert "Cannot confirm" in app.verdict.headline.cget("text")
    assert "401" in app.verdict.detail.cget("text")
    assert app.page_state["cockpit"] != "ok"


def test_a_bad_preflight_row_names_itself_in_the_headline(app):
    app._draw_verdict({"state": "bad", "rows": [
        {"label": "symbol map", "state": "bad", "detail": "XAUUSDr missing",
         "fix": "fix the name in Factory settings"},
        {"label": "mode", "state": "ok", "detail": "executing"}]})
    assert "1 thing" in app.verdict.headline.cget("text")
    assert "symbol map" in app.verdict.detail.cget("text")


def test_shadow_mode_is_never_a_green_tick(app):
    """A green tick beside 'nothing reaches a broker' is how you come to
    believe you are hedged when you are not."""
    app._draw_verdict({"state": "warn", "rows": [
        {"label": "mode", "state": "warn", "detail": "SHADOW"}]})
    assert app.verdict.headline.cget("text") == "Hedged, with caveats"
    assert app.page_state["cockpit"] == "warn"


# ---------------------------------------------------------------------------
# Arming
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key,execute,confirm", [
    ("shadow", False, False), ("confirm", True, True), ("live", True, False)])
def test_three_named_states_not_four_combinations(app, key, execute, confirm):
    app._set_arming(key)
    assert (app.execute, app.confirm) == (execute, confirm)


def test_the_arming_note_says_what_the_server_says_too(app):
    """'I ticked execute and nothing happens' needs the other half of the
    answer on screen, because both switches must agree and the cautious one
    wins. That question was asked out loud."""
    app._set_arming("live")
    app.mandate = {"execute": False, "require_confirm": False}
    app._describe_modes()
    assert "dashboard says SHADOW" in app.arming_note.cget("text")

    app.mandate = {"execute": True, "require_confirm": True}
    app._describe_modes()
    note = app.arming_note.cget("text")
    assert "holding every hedge for a click" in note


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def _fill(app):
    for k, val in (("control", "https://host"), ("key", "mk-dontleak"),
                   ("lineage", "auto"), ("p_symbol", "XAUUSDm"),
                   ("symbol", "XAUUSDr"),
                   ("p_path", r"C:\p\terminal64.exe"), ("p_login", "1"),
                   ("p_server", "Prop-Server"), ("p_pass", "ppw"),
                   ("h_path", r"C:\h\terminal64.exe"), ("h_login", "2"),
                   ("h_server", "Hedge-Server"), ("h_pass", "hpw")):
        app.v[k].set(val)


def test_save_refuses_and_marks_the_field_rather_than_prosing_at_you(app):
    _fill(app)
    app.v["h_server"].set("")
    app._save()
    assert app.fields["h_server"].ring.cget("bg") == "#FF5F57"
    assert app.current == "hedge"                 # and it takes you there
    assert not (sysmod.AGENTS / "hedge.yaml").exists()


def test_save_writes_the_mode_from_the_controls(app, tmp_path):
    """It used to hardcode `execute: false` on every save, so editing anything
    on any page silently disarmed a live hedge."""
    _fill(app)
    app._set_arming("live")
    app._set_transport("direct")
    app._save()

    hedge = (tmp_path / "hedge.yaml").read_text(encoding="utf-8")
    assert "execute: true" in hedge
    assert "require_confirm: false" in hedge
    assert "bus: direct" in hedge
    assert f"poll_interval_ms: {sysmod.LOCAL_POLL_MS}" in hedge
    assert f"direct_bind: 127.0.0.1:{sysmod.HEDGE_PORT}" in hedge
    # The hedge role is the consumer and only listens; a peer on both sides is
    # a loop.
    assert "direct_peer" not in hedge

    prop = (tmp_path / "prop.yaml").read_text(encoding="utf-8")
    assert f"direct_peer: http://127.0.0.1:{sysmod.HEDGE_PORT}" in prop
    assert "execute" not in prop                  # the prop side never trades


def test_online_mode_leaves_no_stale_loopback_address(app, tmp_path):
    _fill(app)
    app._set_transport("http")
    app._save()
    for name in ("prop.yaml", "hedge.yaml"):
        text = (tmp_path / name).read_text(encoding="utf-8")
        assert "direct_bind" not in text
        assert "direct_peer" not in text
        assert "bus: http" in text


def test_no_password_ever_reaches_the_yaml_or_the_settings_file(app, tmp_path):
    _fill(app)
    app._save()
    for name in ("prop.yaml", "hedge.yaml", ".setup.json"):
        text = (tmp_path / name).read_text(encoding="utf-8")
        for secret in ("ppw", "hpw", "mk-dontleak"):
            assert secret not in text, f"{secret} leaked into {name}"
    assert "password_env: PH_PROP_PASSWORD" in \
        (tmp_path / "prop.yaml").read_text(encoding="utf-8")


def test_a_blank_secret_means_unchanged_never_erase(monkeypatch, tmp_path):
    """Re-saving after opening the window would otherwise wipe the passwords
    it did not display. The guard is in `store_secret`, so that is where it is
    checked -- and it has to hold on BOTH hosts, which write to different
    places and only one of which is a registry.

    **ENV_FILE IS REDIRECTED BEFORE ANYTHING ELSE HAPPENS.** On the VPS the
    real one is `/opt/prop_hedge/prop_hedge.env`, and the first un-isolated run
    of this test there put a junk hedge password straight into the live
    secrets file. `setx` does not exist on that host, so nothing failed loudly;
    it just wrote.
    """
    monkeypatch.setattr(sysmod, "ENV_FILE", tmp_path / "prop_hedge.env")
    # store_secret also pokes os.environ. Claiming the names through
    # monkeypatch first means teardown puts them back.
    for name in sysmod.SECRETS:
        monkeypatch.setenv(name, os.environ.get(name, ""))

    # the PC: setx, and a blank must never reach it
    monkeypatch.setattr(sysmod, "ON_FLEET_HOST", False)
    calls: list[list[str]] = []
    monkeypatch.setattr(sysmod.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd))
    sysmod.store_secret("PH_HEDGE_PASSWORD", "")
    assert calls == []
    sysmod.store_secret("PH_HEDGE_PASSWORD", "hpw")
    assert calls and calls[0][:2] == ["setx", "PH_HEDGE_PASSWORD"]

    # the fleet host: the env file, and a blank must never reach that either
    monkeypatch.setattr(sysmod, "ON_FLEET_HOST", True)
    sysmod.store_secret("PH_PROP_PASSWORD", "")
    assert not sysmod.ENV_FILE.exists(), "a blank created the file"
    sysmod.store_secret("PH_PROP_PASSWORD", "ppw")
    assert "PH_PROP_PASSWORD=ppw" in sysmod.ENV_FILE.read_text(encoding="utf-8")


def test_editing_marks_the_window_dirty_and_saving_clears_it(app):
    _fill(app)
    app._save()
    assert app.dirty is False
    app.v["h_login"].set("999")
    assert app.dirty is True
    assert "unsaved" in app.dirty_label.cget("text")


def test_starting_with_unsaved_changes_asks_first(app, monkeypatch):
    """Start used to run the PREVIOUS yaml, silently, and look like it had
    worked."""
    _fill(app)
    app._save()
    app.v["h_login"].set("999")

    asked: list[str] = []
    monkeypatch.setattr("tkinter.messagebox.askyesno",
                        lambda title, msg, **k: asked.append(title) and False)
    started: list[str] = []
    monkeypatch.setattr(app.hedge_agent, "start",
                        lambda: started.append("started"))
    app._start(app.hedge_agent)
    assert asked == ["Unsaved changes"]
    assert started == []


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------

def test_nothing_that_can_block_runs_on_the_ui_thread(app, monkeypatch):
    """A 60s probe on the UI thread paints 'Not Responding' over the window
    about twenty seconds in, and a user who has seen that once does not trust
    the next button."""
    import threading
    where: list[int] = []
    monkeypatch.setattr(sysmod, "probe",
                        lambda *a: where.append(threading.get_ident()) or
                        {"ok": False, "error": "no"})
    main = threading.get_ident()
    app._test_mt5("h")
    for _ in range(200):                           # the worker is a thread
        app.update()
        if where:
            break
        app.after(10)
    assert where and where[0] != main


def test_a_worker_that_explodes_does_not_take_the_window_with_it(app):
    def boom() -> dict:
        raise RuntimeError("broker said no")

    seen: list[dict] = []
    app.work(boom, seen.append)
    for _ in range(200):
        app.update()
        if seen:
            break
    assert seen and "broker said no" in seen[0]["error"]


def test_the_preflight_timer_does_not_fork(app):
    """F5 used to call the function that schedules itself, so every press
    doubled the polling rate for the rest of the session."""
    import inspect
    src = inspect.getsource(app._refresh_preflight.__func__) \
        if hasattr(app._refresh_preflight, "__func__") else ""
    from prop_hedge.gui.app import App
    assert "self.after" not in inspect.getsource(App._refresh_preflight)
    assert "self.after" in inspect.getsource(App._preflight_loop)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def test_a_failing_probe_row_carries_the_fix_not_the_symptom(app):
    app._show_mt5("h", "XAUUSDm", {
        "ok": True, "login": 1, "server": "S", "balance": 1.0, "equity": 1.0,
        "currency": "USD", "positions": 0, "trade_allowed": False,
        "leverage": 100, "symbol": None})
    rendered = _text_of(app.h_list)
    assert "Expert Advisors" in rendered       # the fix for trade_allowed
    assert "XAUUSDr" in rendered               # the fix for the missing symbol
    assert app.page_state["hedge"] == "bad"


def test_a_read_only_prop_login_is_the_pass_not_the_warning(app):
    """The prop side is read-only by construction. A login that CAN trade is
    the thing to flag, not the other way round."""
    base = {"ok": True, "login": 1, "server": "S", "balance": 1.0,
            "equity": 1.0, "currency": "USD", "positions": 0,
            "leverage": 100, "symbol": None}
    app._show_mt5("p", "XAUUSD", {**base, "trade_allowed": False})
    assert app.page_state["prop"] == "bad"     # only because symbol is missing
    assert "cannot place an order" in _text_of(app.p_list)

    app._show_mt5("p", "XAUUSD", {**base, "trade_allowed": True})
    assert "INVESTOR" in _text_of(app.p_list)


def test_the_log_colours_a_refusal_red(app):
    app.logview.append("hedge", "HEDGE_REFUSED ticket 1: unknown symbol")
    app.logview.append("prop", "watch: 2 positions at start")
    assert app.logview._tag("HEDGE_REFUSED ticket 1: unknown symbol") == "bad"
    assert app.logview._tag("mt5: connected 1 on S") == "ok"


def test_the_log_filter_and_search_narrow_it(app):
    app.logview.append("prop", "alpha")
    app.logview.append("hedge", "beta")
    app.logview.filter.set("prop", notify=True)
    app.update()
    shown = app.logview.text.get("1.0", "end")
    assert "alpha" in shown and "beta" not in shown

    app.logview.filter.set("all", notify=True)
    app.logview.query.set("bet")
    app.update()
    shown = app.logview.text.get("1.0", "end")
    assert "beta" in shown and "alpha" not in shown


def test_the_log_buffer_is_bounded(app):
    app.logview.MAX_LINES = 50
    app.logview.TRIM = 10
    for i in range(300):
        app.logview.append("prop", f"line {i}")
    assert len(app.logview._buffer) <= 60
    assert app.logview._buffer[-1] == ("prop", "line 299")


def test_a_full_log_does_not_redraw_itself_once_per_line(app):
    """What froze the window on 18 Oct.

    Trimming to the line meant every line after the buffer filled threw the
    whole Text away and re-inserted MAX_LINES of it -- four thousand inserts
    to add one line, twenty times a second. Trimming in blocks makes that
    amortised, which is the difference between a noisy log and a dead UI.
    """
    app.logview.MAX_LINES = 50
    app.logview.TRIM = 10
    redraws = [0]
    real = app.logview.redraw

    def counted():
        redraws[0] += 1
        real()

    app.logview.redraw = counted
    for i in range(300):
        app.logview.append("prop", f"line {i}")
    # 300 lines past a 50-line buffer: 25 trims, not 250 redraws.
    assert redraws[0] <= 30


def _text_of(result_list) -> str:
    out = []

    def walk(w):
        if isinstance(w, tk.Label):
            out.append(w.cget("text"))
        for child in w.winfo_children():
            walk(child)

    walk(result_list)
    return " ".join(out)


# ---------------------------------------------------------------------------
# The launcher
# ---------------------------------------------------------------------------

# The shim either re-execs into the venv or falls through to runpy. Both are
# stubbed so the window never opens, and the EXEC branch is made to answer the
# only question that matters about it: can a FRESH interpreter, started with the
# environment the shim just built, actually find the module it is being told to
# run? It could not when the answer depended on the working directory, and
# pythonw.exe has no console to say so.
_DRIVER = (
    "import os, runpy, subprocess, sys" + chr(10) +
    "def fake_execv(path, argv):" + chr(10) +
    "    probe = [sys.executable, '-c', 'import importlib.util as u, sys; "
    "sys.exit(0 if u.find_spec(" + chr(34) + "prop_hedge.setup_gui" + chr(34) +
    ") else 1)']" + chr(10) +
    "    rc = subprocess.run(probe, env=os.environ.copy()).returncode" + chr(10) +
    "    print('EXEC resolves=' + ('yes' if rc == 0 else 'NO'))" + chr(10) +
    "    raise SystemExit(0)" + chr(10) +
    "os.execv = fake_execv" + chr(10) +
    "runpy.run_module = lambda *a, **k: print('RUNPY ' + str(a[0]))" + chr(10) +
    "runpy.run_path(sys.argv[1], run_name='__main__')" + chr(10)
)


def _launch_from(cwd, target) -> str:
    out = subprocess.run([sys.executable, "-c", _DRIVER, str(target)],
                         cwd=str(cwd), capture_output=True, text=True,
                         timeout=120)
    assert "attempted relative import" not in out.stderr, out.stderr
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


@pytest.mark.parametrize("where", ["repo", "package", "elsewhere"])
def test_running_the_file_directly_works_from_any_directory(where, tmp_path):
    """`python prop_hedge\\setup_gui.py` is what anyone types.

    A file run directly gets no package, so the relative imports in the shim
    raise "attempted relative import with no known parent package" -- an error
    naming a cause nobody outside the language would guess from a window that
    did not open. The shim re-enters through the package instead.

    FROM ANY DIRECTORY. The re-exec used to inherit the working directory and
    resolve `-m prop_hedge.setup_gui` from there, so running the file from
    inside `prop_hedge\\` re-entered an interpreter that could not see the
    package -- and the error went to a console pythonw.exe does not have, so
    the command did nothing whatsoever. This is the test that says so: the
    previous one read the source for the word "execv" and passed throughout.
    """
    target = PKG / "setup_gui.py"
    cwd = {"repo": REPO, "package": PKG,
           "elsewhere": tmp_path}[where]
    out = _launch_from(cwd, target)
    assert out, "the shim neither re-exec'd nor re-entered"
    if out.startswith("EXEC"):
        # Into the project's own interpreter, which is the one that has
        # MetaTrader5. Without it the window opens and every probe fails.
        assert "resolves=yes" in out, out
    else:
        assert "prop_hedge.setup_gui" in out, out


def test_the_relaunch_cannot_loop(monkeypatch):
    """One hop, guaranteed by a marker in the environment.

    The alternative is comparing `sys.prefix` to the venv path, which is string
    equality against a Windows path -- case, 8.3 names and symlinks all make it
    answerable both ways, and getting it wrong is an infinite exec loop rather
    than a wrong answer.
    """
    source = (PKG / "setup_gui.py").read_text(encoding="utf-8")
    assert "PH_RELAUNCHED" in source
    env = dict(os.environ, PH_RELAUNCHED="1")
    out = subprocess.run([sys.executable, "-c", _DRIVER,
                          str(PKG / "setup_gui.py")],
                         cwd=str(REPO), capture_output=True, text=True,
                         env=env, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().startswith("RUNPY"), out.stdout


def test_the_launcher_uses_the_module_form_and_leaves_no_console():
    """The .bat is what the desktop shortcut points at.

    `pythonw`, not `python`: the window IS the program, and a console behind it
    is a second taskbar entry that does nothing except get closed by mistake,
    taking both agents with it.
    """
    bat = (REPO / "desktop" / "Funding Factory.bat").read_text(encoding="utf-8")
    assert "-m prop_hedge.setup_gui" in bat, "must not run the file by path"
    assert "pythonw.exe" in bat
    # ONE place, and pyproject is now it. This asked for requirements.txt,
    # which held `MetaTrader5` plus `-e .` -- exactly the `agent` extra, kept
    # in a second file that could disagree with the first.
    assert '-e ".[agent]"' in bat, "first run should install from one place"
    # It must point INSIDE the repo, so a `git pull` keeps the shortcut working.
    # `..` because the launcher lives in desktop/ and .venv is a level up.
    assert 'cd /d "%~dp0.."' in bat


def test_the_shortcut_installer_points_at_the_repository():
    ps1 = (REPO / "desktop" / "install_shortcut.ps1").read_text(encoding="utf-8")
    assert "Funding Factory.bat" in ps1
    assert "factory.ico" in ps1
    assert "WindowStyle" in ps1, "the console must start minimised"
    assert (REPO / "desktop" / "factory.ico").exists(), "run: python desktop/make_icon.py"



class TestAutoStaysAuto:
    """'auto' is an instruction, not an unset value.

    This is where the pin kept coming back. Opening a challenge from the window
    wrote the new id into the Lineage field, Save wrote it to both YAMLs, and
    the agents were pinned again -- so the next challenge settled the old one
    and the hedge stopped. The hint beside the field said "three times"; the
    fourth was 14 Oct, with attempt 15 running and the hedge agent still
    holding attempt 14's revoked mandate, K 0.00. A prop trade placed in that
    window would not have been hedged.
    """

    def test_opening_a_challenge_does_not_pin_an_auto_agent(self, app):
        app.v["lineage"].set("auto")
        app._opened_lineage({"ok": True, "account_id": 15, "k_per_percent": 68.5,
                             "expected_fail_gain": 600.0,
                             "expected_pass_cost": 666.0})
        assert app.v["lineage"].get() == "auto"

    def test_an_explicitly_pinned_agent_still_follows_along(self, app):
        """Pinning is a real choice -- for a second host watching one lineage
        -- and the window must still move the pin when it is set."""
        app.v["lineage"].set("14")
        app._opened_lineage({"ok": True, "account_id": 15, "k_per_percent": 68.5,
                             "expected_fail_gain": 600.0,
                             "expected_pass_cost": 666.0})
        assert app.v["lineage"].get() == "15"

    def test_a_blank_field_is_left_blank(self, app):
        """It is written out as 'auto', so filling it in would pin a host that
        had asked for nothing."""
        app.v["lineage"].set("")
        app._opened_lineage({"ok": True, "account_id": 15, "k_per_percent": 68.5,
                             "expected_fail_gain": 600.0,
                             "expected_pass_cost": 666.0})
        assert app.v["lineage"].get() == ""


# ---------------------------------------------------------------------------
# Copy and paste
# ---------------------------------------------------------------------------

class _E:
    def __init__(self, widget, keycode, char="", state=4):
        self.widget, self.keycode, self.char, self.state = (
            widget, keycode, char, state)


def test_paste_works_under_an_arabic_layout(app):
    """Tk binds the letter, so Ctrl+V was Ctrl+<Arabic letter> and nothing."""
    from prop_hedge.gui import widgets
    e = app.fields["p_login"].entry
    e.delete(0, "end")
    app.clipboard_clear()
    app.clipboard_append(" 473124555\r\n")
    assert widgets._on_key(_E(e, 86, "\u0631")) == "break"
    assert app.v["p_login"].get() == "473124555"
    assert widgets._on_key(_E(e, 71)) is None
    assert widgets._on_key(_E(e, 86, state=4 | 0x20000)) is None   # AltGr


def test_paste_replaces_the_selection_and_the_binding_is_installed(app):
    from prop_hedge.gui import widgets
    e = app.fields["p_server"].entry
    app.v["p_server"].set("old")
    app.clipboard_clear()
    app.clipboard_append("new")
    widgets.edit(e, "all")
    e.event_generate("<<Paste>>")
    assert app.v["p_server"].get() == "new"
    assert app.bind_class("Entry", "<Button-3>")
    assert app.bind_class("Entry", "<Control-KeyPress>")


def test_a_hidden_password_is_not_copied_out(app):
    from prop_hedge.gui import widgets
    app.clipboard_clear()
    app.clipboard_append("untouched")
    app.v["p_pass"].set("secret")
    e = app.fields["p_pass"].entry
    widgets.edit(e, "all")
    widgets.edit(e, "copy")
    assert app.clipboard_get() == "untouched"


# ---------------------------------------------------------------------------
# One lineage per prop account
# ---------------------------------------------------------------------------

def test_each_account_keeps_its_own_lineage_and_the_hedge_has_none(app, tmp_path):
    app.v["control"].set("http://h")
    for k in ("p_path", "p_login", "p_server", "h_path", "h_login", "h_server"):
        app.v[k].set("1" if k[0] == "p" else "9")
    app.v["lineage"].set("2")
    app._add_slot()
    assert app.v["lineage"].get() == "auto"
    for k in ("p_path", "p_login", "p_server"):
        app.v[k].set("5")
    app._save()
    import yaml
    def lin(p):
        return yaml.safe_load(p.read_text(encoding="utf-8"))["lineage_id"]
    assert lin(sysmod.prop_config(1)) == 2
    assert lin(sysmod.prop_config(2)) == "auto"
    assert lin(tmp_path / "hedge.yaml") == "auto"


def test_the_account_test_says_whether_it_is_linked(app):
    claim = {"login": "5"}
    ok = app._match_row({"account_id": 2, "state": "ok", "how": "login",
                         "reason": "", "options": [
                             {"account_id": 2, "phase": "eval1"}]}, claim)
    assert ok["state"] == "ok" and "lineage 2" in ok["detail"]
    bad = app._match_row({"account_id": None, "reason": "why"}, claim)
    assert bad["state"] == "bad" and "why" in bad["detail"]
    assert app._match_row({"_http": 404}, claim)["state"] == "warn"
    base = {"ok": True, "login": 5, "server": "s", "balance": 1.0,
            "currency": "USD", "equity": 1.0, "positions": 0,
            "trade_allowed": False, "leverage": 100, "symbol": None,
            "claim": claim}
    app._show_mt5("p", "", {**base, "match": {"account_id": None,
                                              "reason": "why"}})
    assert app.page_state["prop"] == "bad"


# ---------------------------------------------------------------------------
# Several agents: closing closes all of them
# ---------------------------------------------------------------------------

class _Fake:
    def __init__(self, n, stubborn=False):
        self.cfg = sysmod.prop_config(n)
        self.tag, self.role = f"prop{n}", "prop"
        self.running, self.stubborn, self.foreign = True, stubborn, None
        self.uptime, self.last_exit = "1s", ""

    def stop(self):
        self.running = self.stubborn


def test_closing_stops_every_account_not_just_the_one_on_screen(
        app, monkeypatch):
    app.has_hedge = False
    app.slots = [1, 2, 3]
    app.prop_agents = {n: _Fake(n) for n in app.slots}
    monkeypatch.setattr("tkinter.messagebox.askyesno", lambda *a, **k: True)
    gone = []
    monkeypatch.setattr(app, "destroy", lambda: gone.append(1))
    app._close()
    assert gone and not any(a.running for a in app.prop_agents.values())


def test_a_removed_accounts_agent_is_still_stopped(app):
    app.prop_agents = {1: _Fake(1), 7: _Fake(7)}
    app.slots = [1]
    app._stop_all()
    assert not app.prop_agents[7].running


def test_an_agent_that_will_not_stop_is_named(app, monkeypatch):
    app.has_hedge, app.slots = False, [1]
    app.prop_agents = {1: _Fake(1, stubborn=True)}
    assert [a.tag for a in app._stop_all()] == ["prop1"]
    asked = []
    monkeypatch.setattr("tkinter.messagebox.askyesno",
                        lambda title, *a, **k: asked.append(title) or True)
    monkeypatch.setattr(app, "destroy", lambda: None)
    app._close()
    assert "Still running" in asked


def test_every_account_has_its_own_row(app):
    app.slots = [1, 2]
    app._draw_agent_rows()
    assert list(app.agent_rows) == ["prop 1", "prop 2", "hedge"]


def test_a_leftover_is_adopted_and_only_the_launcher_is_held(app):
    cfg = sysmod.prop_config(1)
    procs = [{"ProcessId": 10, "ParentProcessId": 1, "CommandLine":
              f'python -u -m prop_hedge --role prop --config "{cfg}"'},
             {"ProcessId": 11, "ParentProcessId": 10, "CommandLine":
              f"python -u -m prop_hedge --role prop --config {cfg}"},
             {"ProcessId": 12, "ParentProcessId": 1, "CommandLine":
              "python -u -m prop_hedge --role prop --config C:\other\prop.yaml"}]
    assert sysmod.match_leftovers(procs) == {"prop.yaml": 10}
    app._adopt_leftovers({"prop.yaml": os.getpid()})
    assert app.prop_agents[1].running
    app.prop_agents[1].foreign = None          # not stopping this process


def test_a_leftover_really_stops(app):
    import subprocess as sp
    p = sp.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    ag = app.prop_agents[1]
    ag.foreign = p.pid
    assert ag.running
    ag.stop()
    assert not ag.running and p.wait(5) is not None


def test_two_accounts_may_not_share_a_terminal_or_login():
    a = dict(p_path="C:/a", p_login="1", p_server="s", p_node="x")
    b = dict(p_path="C:/b", p_login="2", p_server="s", p_node="y")
    assert sysmod.slot_conflict({1: a, 2: b}) == ""
    assert "terminal" in sysmod.slot_conflict({1: a, 2: {**b, "p_path": "c:/A"}})
    assert "login" in sysmod.slot_conflict({1: a, 2: {**b, "p_login": "1"}})
    assert "hedge" in sysmod.slot_conflict({1: a}, {"h_path": "C:/a"})


def test_save_does_not_write_the_screen_over_an_unopened_account(app):
    for k in ("p_path", "p_login", "p_server", "h_path", "h_login", "h_server"):
        app.v[k].set("1" if k[0] == "p" else "9")
    app._add_slot()
    for k in ("p_path", "p_login", "p_server"):
        app.v[k].set("5")
    app._save()
    app.slot_values.pop(1)                     # as on a fresh launch
    app._save()
    assert "login: 1" in sysmod.prop_config(1).read_text(encoding="utf-8")


def test_one_process_per_name(tmp_path):
    from prop_hedge.core import instance
    import subprocess as sp
    db = tmp_path / "prop-x.db"
    code = ("import sys,time;sys.path.insert(0,%r);"
            "from prop_hedge.core import instance;"
            "print(instance.claim(%r),flush=True);time.sleep(60)"
            % (str(PKG.parent), str(db)))
    p = sp.Popen([sys.executable, "-c", code], stdout=sp.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "None"
        assert instance.claim(db) not in (None, 0)
        assert instance.running(db)
    finally:
        p.kill()
        p.wait()
    assert instance.running(db) is None        # a crash leaves nothing behind
