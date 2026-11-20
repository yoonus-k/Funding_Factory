"""The Streamlit dashboard.

A thin renderer. Every number and every frame on this page comes from an engine
`get_*` method or from `tradesync.viz`; nothing is derived here. That split is what
keeps the dashboard and the CLI from drifting into two different models, which
is exactly what happened the last time derivations lived in the UI.

**Layout: one header, three views, no sidebar.**

    ┌──────────────────────────────────────────────────────────────┐
    │ FUNDING FACTORY   bleeder · reference · seed 41 · trade 37/250        │
    │                            ⚙ Settings   💾 Runs   ↻ New run   │
    │ Net Equity   Locked   Bankroll   Paid/Bought   Overlap        │
    ├──────────────────────────────────────────────────────────────┤
    │ 🗓 Rotation Calendar │ 💵 Money │ 🔀 Market │ 🔬 Account │ …    │
    │                                                              │
    │   ⏮ ◀ ▶ ⏭   ▶ Step 1   ▶▶ Step 10   ⏭ Run to end   [cursor]  │
    │   ┌────────────────── the calendar, full width ───────────┐   │
    │   │ 🔍 Live at trade N │ 🩺 Fleet health │ 🪑 Seat history │   │
    └──────────────────────────────────────────────────────────────┘

**One job, one place.** Six top-level tabs run one-run-then-many: the calendar's
shape, its money, its market, one account of it, every trade of it, then N runs
of the same settings. An account is traced in exactly one of them -- the
Account Inspector -- and the calendar page's step table selects into it rather
than drawing its own smaller copy. A number shown twice on one page reads as two
measurements, which is why Lifetime Overlap is a header KPI and appears nowhere
below it.

The sidebar is gone. It held thirty controls permanently beside a chart whose
whole grain is one trade per column, so the chart -- the thing the simulator is
*for* -- got whatever pixels were left. Settings and the run library are now
views you navigate to (`tradesync.app.controls`), reached from the header.

**The step transport lives on the calendar page**, not in a global chrome, next
to the cursor it moves. Advancing the run and scrubbing the cursor are the same
motion in two tenses and they belong in the same row.

**The split between the settings page and the controls on a chart is a rule.**
If it changes the model it is on the settings page and takes effect on Apply,
because there is no way to re-deal 250 trades under new rules half way through.
If it only changes pixels it sits next to what it draws and applies at once.
"""

from __future__ import annotations

import random
import sqlite3
from pathlib import Path

import pandas as pd
import streamlit as st

from tradesync.app import controls as settings
from tradesync.app.controls import Controls
from tradesync.engine import Simulator
from tradesync.models.enums import Action, Phase
from tradesync.store import RunStore, live
from tradesync.viz import charts, palette
from tradesync.viz.calendar import BAND_TITLE, readable_window, rotation_calendar

SESSION_DEFAULTS = {
    "simulator": None, "mc_results": None, "inspect_account": None,
    "grid_pick": None, "loaded_run": None, "controls": None,
    "view": "run", "pipeline_first": False, "chart_expanded": False,
}

CSS = """
<style>
  /* Streamlit's own top bar is a FIXED strip floating over the page: 3.5rem of
     chart spent on a Deploy button, and it cropped the transport row in
     expanded view. The whole header goes -- flattening it to height:0 was
     worse than either option, because the bar kept painting over content that
     had moved up underneath it. There is no sidebar to collapse from it and
     nothing to deploy; the cost is the running-status widget, which lives
     inside it. Hide the element itself, not its children: only this selector
     is reliable across versions, and the children's testids are not. */
  header[data-testid="stHeader"] {display: none !important;}
  .block-container {padding-top: 2rem; padding-bottom: 3rem;}
  /* Streamlit's own fullscreen button renders the chart element and NOTHING
     else -- no transport, no cursor, no way to step -- which is precisely the
     complaint it was meant to answer. The calendar carries its own ⛶ Expand
     that keeps the controls on screen, so the native one is hidden rather than
     left there to disappoint. Plotly charts keep their modebar zoom/pan, so no
     other chart loses a capability. Two selectors because 1.44 labels the
     button and later versions give it a testid. */
  [data-testid="StyledFullScreenButton"],
  button[title="View fullscreen"], button[title="Exit fullscreen"] {display: none !important;}
  [data-testid="stMetricValue"] {font-size: 1.4rem;}
  [data-testid="stMetricLabel"] p {font-size: 0.78rem; color: #8b949e;}
  .ts-rule {border-bottom: 1px solid #262d3a; margin: 0.35rem 0 0.9rem 0;}
  .ts-title {font-size: 1.45rem; font-weight: 700; letter-spacing: 0.02em;
              line-height: 1.1; margin: 0;}
  .ts-id {font-size: 0.8rem; color: #8b949e; font-family: ui-monospace, monospace;
           margin: 0.25rem 0 0 0;}
  .ts-id b {color: #c9d1d9; font-weight: 600;}
  .ts-dirty {color: #d29922;}
</style>
"""


@st.cache_resource
def get_store() -> RunStore:
    """One ledger per process. Cached because opening it runs the migration."""
    return RunStore()


# ===========================================================================
# Run lifecycle
# ===========================================================================
def start_run(panel: Controls, seed: int | None = None) -> None:
    """Discard the current simulation and build a fresh one.

    Interactive runs are deliberately NOT reproducible -- only the Multi-Sim
    path uses a deterministic seed -- so an unspecified seed is a random one.
    """
    st.session_state.simulator = Simulator(
        panel.config(random.randint(1, 999999) if seed is None else seed))
    st.session_state.inspect_account = None
    st.session_state.grid_pick = None
    st.session_state.loaded_run = None
    st.session_state.pop("cursor", None)


def _goto(view: str) -> None:
    st.session_state.view = view


def _apply(wanted: Controls) -> None:
    """Adopt the settings page's answer and restart under it.

    A callback, not an `st.rerun()` at the bottom of the page. Tearing the
    settings view down mid-script leaves the widgets that built `wanted` half
    registered -- Streamlit garbage-collects the state of anything the aborted
    run did not finish drawing, and the next interaction then asks for a key
    that no longer exists. Callbacks run *before* the script, so the page is
    built once, in the view it is going to end up in.
    """
    st.session_state.controls = wanted
    st.session_state.pending = wanted
    start_run(wanted)
    st.session_state.view = "run"


def _advance(count: int) -> None:
    """Step the run, then park the cursor on the new live edge.

    A callback rather than inline, so the whole page re-derives from a simulator
    that has already moved. Stepping inline left every frame on the page one
    trade behind the caption above it.
    """
    sim = st.session_state.simulator
    for _ in range(count):
        sim.step()
    st.session_state.cursor = max(int(sim.current_step) - 1, 0)


def _run_to_end() -> None:
    sim = st.session_state.simulator
    sim.run_all()
    st.session_state.cursor = max(int(sim.current_step) - 1, 0)


def _toggle_expand() -> None:
    """Our own fullscreen, because Streamlit's drops the controls.

    The native expand renders one element into an overlay -- the chart and
    nothing else -- so the transport buttons and the cursor slider are simply
    not in it, and there is no API to put them there. This instead hides the
    page *around* the chart: header, tabs and the panels below all go, the
    transport stays, and the chart gets the whole viewport. It is a plain
    session flag, so `checks/app.py` can sweep both states.
    """
    st.session_state.chart_expanded = not st.session_state.chart_expanded


# ===========================================================================
# Header
# ===========================================================================
def header(sim, panel: Controls, wanted: Controls, state, funnel, diag,
           read_only: bool) -> None:
    """Title, run identity, navigation and the five numbers that matter.

    Rendered into a container reserved before the body but *filled after it*, so
    the "settings changed" badge reflects what the settings page says on this
    rerun rather than on the previous one. A header that lags the widgets under
    it by one interaction is worse than no header.
    """
    pending = _pending_changes(sim, wanted, read_only)
    identity = (f"<b>{panel.profile}</b> · {panel.firm} · seed <b>{sim.config.seed}</b> · "
                f"trade <b>{state['current_step']}</b>/{state['total_steps']}")
    if pending:
        identity += (f" · <span class='ts-dirty'>⚙ {len(pending)} setting(s) changed — "
                     "Apply to take effect</span>")

    left, nav = st.columns([7, 3], vertical_alignment="center")
    left.markdown(f"<p class='ts-title'>FUNDING FACTORY SIMULATOR</p>"
                  f"<p class='ts-id'>{identity}</p>", unsafe_allow_html=True)

    buttons = nav.columns(3)
    buttons[0].button("⚙ Settings", use_container_width=True, on_click=_goto,
                      args=("settings",), type="primary" if pending else "secondary")
    buttons[1].button("💾 Runs", use_container_width=True, on_click=_goto, args=("library",),
                      help="Save this run to the ledger, or reopen a stored one.")
    buttons[2].button("↻ New run", use_container_width=True,
                      help="Same settings, a fresh random seed.",
                      on_click=start_run, args=(panel,))

    st.markdown("<div class='ts-rule'></div>", unsafe_allow_html=True)

    blown = funnel["blown_p1"] + funnel["blown_p2"] + funnel["blown_funded"]
    overlap = diag["avg_lifetime_overlap"]
    k = st.columns(5)
    k[0].metric("Net Equity", f"${state['net_equity']:,.0f}",
                help="Note: double-counts payouts (added to bankroll AND locked total).")
    k[1].metric("Locked Payouts", f"${state['locked_payout_total']:,.0f}")
    k[2].metric("Fee Bankroll", f"${state['bankroll']:,.0f}")
    k[3].metric("Accounts Paid / Bought", f"{funnel['paid_accounts']} / {funnel['entered']}",
                delta=f"{blown} blown", delta_color="inverse")
    k[4].metric("Lifetime Overlap", "n/a" if pd.isna(overlap) else f"{overlap:.1%}",
                delta=None if pd.isna(overlap) else f"≈{diag['effective_accounts']:.1f} independent",
                delta_color="off",
                help="Share of the average account's trading life spent live alongside "
                     "another. Co-live accounts take the SAME trade, so this — not return "
                     "correlation — is what decides whether the fleet is diversified.")

    if read_only:
        st.info(f"📂 Stored run: **{st.session_state.loaded_run}** — every chart below is "
                "rebuilt from the ledger by the same engine methods that render a live run. "
                "Start a new run to step again.")
        dropped = getattr(sim, "meta", {}).get("unknown_config_fields") or []
        if dropped:
            st.warning("This run was saved by a newer build. Config fields this code cannot "
                       f"model were dropped: {', '.join(dropped)}. Comparisons against it may "
                       "not be like-for-like.")
    if not funnel["conserved"]:
        st.error(f"Funnel conservation check FAILED: {funnel['conservation_detail']}. "
                 "Every purchased account must land on exactly one path.")


def _pending_changes(sim, panel: Controls, read_only: bool) -> dict[str, tuple]:
    """Settings that differ from the ones the live run was built with.

    The badge this feeds is the honest answer to "is what I am looking at what
    the settings page says?", which a sidebar could never give -- there, the
    widgets and the chart were on screen together and silently disagreed.
    """
    if read_only:
        return {}
    live = sim.config.with_(seed=0)
    wanted = panel.base.with_(seed=0)
    if live == wanted:
        return {}
    return {f: (getattr(live, f), getattr(wanted, f))
            for f in live.__dataclass_fields__
            if getattr(live, f) != getattr(wanted, f)}


# ===========================================================================
# Views
# ===========================================================================
def settings_view(sim, panel: Controls, read_only: bool) -> Controls:
    """The settings page. Returns what the widgets currently say."""
    st.markdown("### ⚙ Settings")
    st.caption("Nothing here takes effect until **Apply**, because changing a model "
               "parameter restarts the run — there is no way to re-deal a horizon of "
               "trades under new rules half way through. Chart options are not here; "
               "they sit next to the chart and apply at once.")
    wanted = settings.render(panel)

    st.markdown("<div class='ts-rule'></div>", unsafe_allow_html=True)
    pending = _pending_changes(sim, wanted, read_only)
    act = st.columns([2, 2, 6], vertical_alignment="center")
    act[0].button("✔ Apply & restart run", type="primary", use_container_width=True,
                  on_click=_apply, args=(wanted,))
    act[1].button("← Back", use_container_width=True, on_click=_goto, args=("run",))
    act[2].caption(f"**{len(pending)} field(s)** differ from the running simulation."
                   if pending else "These settings match the running simulation.")

    provenance(wanted, pending)
    return wanted


def provenance(wanted: Controls, pending: dict) -> None:
    """Exactly what is yours and what came out of the YAML.

    Traceability is the point: `from_preset` composes defaults + profile + firm
    in that order, so re-composing at the same seed and diffing says which of
    these numbers you chose. A run you cannot account for is a run you cannot
    quote.
    """
    from_yaml = settings.overrides_against_yaml(wanted.base, wanted.firm)
    with st.expander(f"🧾 Provenance — {len(from_yaml)} field(s) overridden, "
                     f"{len(pending)} not yet applied", expanded=False):
        st.caption("Left: what `tradesync/config/` ships for this profile and firm. "
                   "Right: what this page would run.")
        if from_yaml:
            st.dataframe(
                pd.DataFrame([{"field": name, "shipped": str(was), "this page": str(now)}
                              for name, (was, now) in sorted(from_yaml.items())]),
                use_container_width=True, hide_index=True, height=min(38 * len(from_yaml) + 40, 320))
        else:
            st.caption("Nothing overridden — this is `defaults.yaml` + "
                       f"`profiles/{wanted.profile}.yaml` + `firms/{wanted.firm}.yaml` exactly.")
        if pending:
            st.caption("**Not yet applied** — the live run still uses the left column here:")
            st.dataframe(
                pd.DataFrame([{"field": name, "running": str(live), "would become": str(now)}
                              for name, (live, now) in sorted(pending.items())]),
                use_container_width=True, hide_index=True)


def library_view(read_only: bool) -> None:
    """Save, reopen and delete stored runs."""
    st.markdown("### 💾 Run Library")
    st.caption("Runs are computed in memory and saved here on demand. Simulated and live "
               "runs share one schema, so the same charts render either — a `RunView` is a "
               "`Simulator` and every `get_*` works on it unchanged.")
    st.button("← Back", on_click=_goto, args=("run",))
    store = get_store()

    save = st.columns([4, 2, 4], vertical_alignment="bottom")
    label = save[0].text_input("Label for this run", value="",
                               placeholder="e.g. rung 1, five seats, bleeder")
    if save[1].button("💾 Save current run", disabled=read_only, use_container_width=True):
        sim = st.session_state.simulator
        state, diag = sim.get_state(), sim.get_diagnostics()
        saved = store.save_run(sim, label=label or None, metrics={
            "net_equity": state["net_equity"],
            "locked_payout_total": state["locked_payout_total"],
            "bankroll": state["bankroll"],
            "avg_lifetime_overlap": diag["avg_lifetime_overlap"],
            "realized_r_per_trade": diag["realized_r_per_trade"]})
        st.success(f"Saved {saved[:8]}")

    _live_section()

    catalogue = store.list_runs(limit=100)
    if catalogue.empty:
        st.caption("Nothing saved yet.")
        return

    def describe(run_id: str) -> str:
        row = catalogue.loc[catalogue["run_id"] == run_id].iloc[0]
        name = row["label"] or row["run_id"][:8]
        return f"{name} · seed {row['seed']} · {row['events']} events · {row['created_at'][:16]}"

    st.markdown("<div class='ts-rule'></div>", unsafe_allow_html=True)
    pick = st.columns([6, 2, 2], vertical_alignment="bottom")
    pick[0].selectbox("Stored runs", catalogue["run_id"].tolist(), format_func=describe,
                      key="library_pick")
    # Callbacks, and they read the selection out of session state rather than
    # closing over it -- see _apply() for why an st.rerun() here was worse.
    pick[1].button("📂 Load", use_container_width=True, on_click=_load_run, args=(describe,))
    pick[2].button("🗑 Delete", use_container_width=True, on_click=_delete_run)

    st.dataframe(catalogue, use_container_width=True, hide_index=True)


def _live_section() -> None:
    """Open the real fleet in the same charts.

    `LiveView` subclasses `RunView` subclasses `Simulator`, so every `get_*`
    the page calls works unchanged -- the calendar cannot tell a live fleet from
    a simulated one, which is what `run.source` was put in the ledger for.
    """
    st.markdown("<div class='ts-rule'></div>", unsafe_allow_html=True)
    st.markdown("##### 📡 Live fleet")
    st.caption("The trade copier's own database, rendered by these charts. Read-only: "
               "the transport is disabled because a live fleet is advanced by the "
               "market, not by this page.")

    row = st.columns([6, 2, 2], vertical_alignment="bottom")
    path = row[0].text_input(
        "Path to `tradesync.db`", value=str(live.DEFAULT_LIVE_DB), key="live_path",
        help="Usually a copy pulled down from /var/backups/tradesync on the VPS.")
    row[1].button("📡 Open live", use_container_width=True,
                  on_click=_load_live, args=(path,))

    if st.session_state.get("live_error"):
        st.warning(st.session_state.pop("live_error"))


def _load_live(path: str) -> None:
    try:
        view = live.LiveView.open(path)
    except (live.LiveDataMissing, sqlite3.Error) as error:
        st.session_state.live_error = str(error)
        return
    st.session_state.simulator = view
    st.session_state.loaded_run = (
        f"{view.meta['label']} · {view.steps} signals · "
        f"{Path(view.meta['fetched_from']).name}")
    st.session_state.inspect_account = None
    st.session_state.grid_pick = None
    st.session_state.pop("cursor", None)
    st.session_state.view = "run"


def _load_run(describe) -> None:
    picked = st.session_state.library_pick
    st.session_state.simulator = get_store().load_run(picked)
    st.session_state.loaded_run = describe(picked)
    st.session_state.inspect_account = None
    st.session_state.grid_pick = None
    st.session_state.pop("cursor", None)
    st.session_state.view = "run"


def _delete_run() -> None:
    get_store().delete_run(st.session_state.library_pick)


def run_view(sim, panel: Controls, state, diag, read_only: bool,
             expanded: bool = False) -> None:
    if expanded:
        # No tabs either -- a tab bar above a full-viewport chart is chrome
        # competing with the thing it introduces.
        calendar_tab(sim, state, diag, read_only, expanded=True)
        return

    trade_df = sim.get_trades()
    # One set of tabs, always all of them. There was an Executive/Analyst
    # toggle here that hid the last three; a mode switch that only decides
    # whether a tab exists is a second page state to reason about and to
    # sweep, in exchange for hiding tabs nobody has to click.
    # Named for the question each answers, and ordered one run -> many runs:
    # this run's shape, this run's money, this run's market, one account of it,
    # every trade of it -- then N runs of the same settings. "Distribution" said
    # what the tab drew rather than what it does, and it drew nothing until a
    # batch had been run.
    tabs = st.tabs(["🗓 Rotation Calendar", "💵 Money", "🔀 Market & Diversification",
                    "🔬 Account Inspector", "📋 Trade Log", "🎲 Multi-Sim"])

    with tabs[0]:
        calendar_tab(sim, state, diag, read_only)
    with tabs[1]:
        money_tab(sim, state)
    with tabs[2]:
        diversification_tab(sim, trade_df)
    with tabs[3]:
        inspector_tab(sim, state["accounts"])
    with tabs[4]:
        trade_log_tab(trade_df)
    with tabs[5]:
        distribution_tab(panel)


# ===========================================================================
# The calendar page -- the lead chart, and the whole width
# ===========================================================================
def transport(sim, state, read_only: bool) -> int:
    """Advance the run and scrub the cursor. One row, because it is one motion.

    The cursor is a real control, not a live-edge marker: `get_step_slice` can
    answer for any trade, so the buttons that move the run and the slider that
    moves the reading head sit together and the reading head follows the run.
    """
    last_step = max(int(state["current_step"]) - 1, 0)
    # Buttons write the cursor; the slider is rendered from it and has no key of
    # its own, so the two controls can never fight over ownership.
    st.session_state.cursor = min(st.session_state.get("cursor", last_step), last_step)

    widths = ([0.5, 0.5, 0.5, 0.5, 8.0] if read_only
              else [0.5, 0.5, 0.5, 0.5, 0.3, 1.0, 1.1, 1.5, 4.1])
    bar = st.columns(widths, vertical_alignment="bottom")
    if bar[0].button("⏮", help="First trade", use_container_width=True):
        st.session_state.cursor = 0
    if bar[1].button("◀", help="Back one trade", use_container_width=True):
        st.session_state.cursor = max(0, st.session_state.cursor - 1)
    if bar[2].button("▶", help="Forward one trade", use_container_width=True):
        st.session_state.cursor = min(last_step, st.session_state.cursor + 1)
    if bar[3].button("⏭", help="Latest trade", use_container_width=True):
        st.session_state.cursor = last_step

    if not read_only:
        # Left enabled at the horizon rather than disabled: `step()` already
        # no-ops past the last trade, and a disabled button is one more state
        # for `checks/app.py` to have to know about.
        bar[5].button("▶ Step 1", use_container_width=True, on_click=_advance, args=(1,))
        bar[6].button("▶▶ Step 10", use_container_width=True, on_click=_advance, args=(10,))
        bar[7].button("⏭ Run to end", use_container_width=True, type="primary",
                      on_click=_run_to_end)

    if last_step > 0:
        st.session_state.cursor = bar[-1].slider(
            "Trade cursor", min_value=0, max_value=last_step, value=st.session_state.cursor,
            label_visibility="collapsed",
            help="Highlights one column. Everything on the page below reads at this trade.")
    return int(st.session_state.cursor)


def calendar_tab(sim, state, diag, read_only: bool, expanded: bool = False) -> None:
    calendar = sim.get_calendar()
    cells, seating = calendar["cells"], calendar["seating"]
    cursor = transport(sim, state, read_only)

    if seating.empty:
        st.info("No accounts yet — step the simulation.")
        # The way out has to exist on every path, or an empty calendar is a
        # page with no header, no tabs and no exit.
        if expanded:
            st.button("⤡ Exit expand", on_click=_toggle_expand)
        return

    step_slice = sim.get_step_slice(cursor)
    trading = int((step_slice["action"] == Action.TRADE).sum()) if not step_slice.empty else 0
    waiting = int((step_slice["action"] == Action.PENDING).sum()) if not step_slice.empty else 0
    duty = {phase: sim.get_duty(cursor, phase) for phase in Phase.ORDER}

    # The cell grain is one trade, so a long run is scrolled, not squashed --
    # and the window follows what has actually happened, so the opening ladder
    # is drawn at a readable size instead of crushed against the left edge of an
    # otherwise empty horizon.
    # Chart options, so they live on the chart and apply at once. Box width is
    # the only honest zoom this chart has: a cell is one trade, so wider boxes
    # means fewer trades on screen and the window narrows to match.
    sizing = st.columns([3.4, 1.7, 1.7, 1.5, 1.7], vertical_alignment="center")
    box_px = sizing[1].slider("Box width (px)", 3, 30, 4, 1, key="box_px",
                              help="A cell is one trade. Wider cells, fewer trades in view — "
                                   "the window narrows around the cursor.")
    row_px = sizing[2].slider("Row height (px)", 12, 64, 24, 2, key="row_px",
                              help="Taller seat rows. The chart grows down the page.")
    st.session_state.pipeline_first = sizing[3].checkbox(
        "P1 at the top", value=st.session_state.pipeline_first,
        help="Default puts the funded fleet first — it is the money. Flip it to watch an "
             "account fall down the page as it progresses.")
    sizing[4].button("⤡ Exit expand" if expanded else "⛶ Expand chart",
                     use_container_width=True, on_click=_toggle_expand,
                     type="primary" if expanded else "secondary",
                     help="Give the calendar the whole page — and unlike the browser's own "
                          "fullscreen, keep the step buttons and the cursor with it.")

    window = readable_window(calendar["total_steps"], cursor, drawn_to=calendar["drawn_to"],
                             cell_px=box_px)
    scope = (f" · showing trades {window[0]}–{window[1]}"
             if window != (0, calendar["total_steps"] - 1) else "")
    sizing[0].caption(
        f"**Trade {cursor}** of {calendar['total_steps']} — {trading} account(s) trading, "
        f"{waiting} seated and waiting for a rung · on duty: "
        + " · ".join(f"{Phase.label(p)} {len(duty[p]['trading'])}/{len(duty[p]['occupied'])}"
                     for p in Phase.ORDER) + scope)

    st.altair_chart(
        rotation_calendar(calendar, cursor=cursor, window=window,
                          pipeline_first=st.session_state.pipeline_first,
                          row_height=row_px),
        use_container_width=True, key="rotation_calendar_chart")

    if expanded:
        # Everything below is the page the expand was asked to get rid of.
        st.caption("Drag to pan · scroll to zoom · double-click to reset. "
                   "◆ locked a payout · ✕ binned · ▲ passed to the next level.")
        return

    st.caption(
        "**A row is a seat, not an account.** Each level holds a fixed number of seats; when "
        "an account is binned the row goes quiet until a replacement is seated in it. The "
        "staircase in every band is the ladder — seat *k* opens at *k* × rung, once — and the "
        "duty phase comes from the *seat*, so seats rest in turn rather than a whole level "
        "resting together. An account that progresses reappears in the band above. "
        "◆ locked a payout · ✕ binned · ▲ passed to the next level. Seats — "
        + " · ".join(f"{BAND_TITLE[p]}: {calendar['seats'].get(p, 0)}" for p in Phase.ORDER)
        + ". **Drag the chart to pan, scroll to zoom**, double-click to reset. The green column "
          "is the cursor; ◀ ▶ move it one trade at a time, and **⛶ Expand chart** gives the "
          "calendar the whole page without leaving those buttons behind.")

    st.markdown("<div class='ts-rule'></div>", unsafe_allow_html=True)
    # 🔀 belonged to the top-level "Market & Diversification" tab; two tabs on one
    # page wearing the same glyph is a page you have to read twice.
    below = st.tabs([f"🔍 Live at trade {cursor}", "🩺 Fleet health", "🪑 Seat history"])
    with below[0]:
        step_detail(step_slice, duty, cursor)
    with below[1]:
        health_check(sim, state, diag)
    with below[2]:
        seat_history(seating)


def step_detail(step_slice, duty, cursor: int) -> None:
    """Who was alive at the cursor, and which seats were on duty.

    **This panel does not trace an account.** It used to: a "Trace an account"
    selectbox sat in the right column and an expander below drew the balance
    curve and the transitions table -- both a strict subset of the Account
    Inspector tab, off the same `get_account_trace` and the same
    `charts.account_balance` figure, which is why the two had to be given
    different Plotly keys to stop Streamlit raising on the duplicate ID. Two
    controls writing one session key, one of them showing less. Selecting a row
    here now sets the Inspector's account and says so.
    """
    left, right = st.columns([3, 2])
    with left:
        st.caption(f"Every account alive at trade {cursor}. "
                   "Select a row to load it into the Account Inspector.")
        if step_slice.empty:
            st.caption("Nothing was trading at this trade.")
        else:
            view = step_slice.copy()
            view["account"] = "A" + view["account_id"].astype(str)
            view["level"] = view["phase"].map(palette.PHASE_LABEL).fillna(view["phase"])
            view["action"] = view["action"].map(Action.LABEL).fillna(view["action"])
            view["balance"] = view["balance"].map("${:,.0f}".format)
            view["pnl"] = view["pnl"].map("{:+,.0f}".format)
            view["pct_of_target"] = view["pct_of_target"].map("{:.0f}%".format)
            # Row selection is the drill-down: Streamlit rejects on_select for
            # layered Altair charts, so the calendar itself cannot be the click
            # target.
            picked = st.dataframe(
                view[["account", "level", "action", "pnl", "balance", "pct_of_target", "regime"]]
                .rename(columns={"pct_of_target": "of target", "pnl": "P&L", "regime": "note"}),
                use_container_width=True, hide_index=True, height=260,
                key="step_slice_table", on_select="rerun", selection_mode="single-row")
            rows = (picked.get("selection", {}) or {}).get("rows", []) if isinstance(picked, dict) else []
            if rows:
                chosen = int(step_slice.iloc[rows[0]]["account_id"])
                # Apply only on change, so a stale selection cannot override the
                # dropdown beside it on every rerun.
                if chosen != st.session_state.grid_pick:
                    st.session_state.grid_pick = chosen
                    st.session_state.inspect_account = chosen
                    st.rerun()
        if st.session_state.inspect_account is not None:
            st.caption(f"Selected **A{int(st.session_state.inspect_account)}** — open the "
                       "**🔬 Account Inspector** tab for its balance curve, every trade it "
                       "took and every state it passed through.")
    with right:
        st.markdown("###### Duty at this trade")
        for phase in Phase.ORDER:
            reading = duty[phase]
            if not reading["occupied"]:
                continue
            st.caption(
                f"**{Phase.label(phase)}** — on duty: "
                + (", ".join(f"S{i + 1}" for i in reading["trading"]) or "nobody")
                + (" · resting: " + ", ".join(f"S{i + 1}" for i in reading["resting"])
                   if reading["resting"] else " · nobody resting"))
        if not any(duty[phase]["occupied"] for phase in Phase.ORDER):
            st.caption("No level is occupied yet.")


def seat_history(seating) -> None:
    turnover = seating.groupby("phase").size().to_dict()
    st.caption(" · ".join(f"{palette.PHASE_LABEL[p]}: {turnover.get(p, 0)} tenancies"
                          for p in Phase.ORDER)
               + ". A tenancy is one account's stint in one seat; `start` is the rung it "
                 "was scheduled to open on, which is later than `seated` only on the ladder.")
    st.dataframe(
        seating[["phase", "seat", "account_id", "from_step", "start_step", "to_step",
                 "exit_reason"]]
        .rename(columns={"phase": "level", "account_id": "account", "from_step": "seated",
                         "start_step": "start", "to_step": "left", "exit_reason": "because"}),
        use_container_width=True, hide_index=True, height=320)


def health_check(sim, state, diag) -> None:
    """Two questions, in this order: is the pipeline full, and is it decorrelated.

    Eight metrics in two unlabelled rows of four read as eight equal numbers.
    They are not: the first four say how much of the structure is in use, the
    last three say whether the structure is doing the one thing it exists for.
    Lifetime Overlap used to open the second row and is gone from here -- it is
    a header KPI, on screen at all times, and printing it twice on one page
    invites the reading that they are two different measurements.
    """
    config = sim.config
    accounts = state["accounts"]
    live = {phase: sum(1 for a in accounts if a.status == phase) for phase in Phase.ORDER}
    pending = sum(1 for a in accounts if a.pending(state["current_step"]))

    st.markdown("###### Seats in use")
    c = st.columns(4)
    c[0].metric("Phase 1", f"{live[Phase.EVAL1]} / {config.seats_for(Phase.EVAL1)}",
                delta=f"{pending} waiting for a rung" if pending else None, delta_color="off",
                help="Evaluations holding a seat. Bankroll can bind before the seats do. "
                     "Accounts seated but still waiting for their rung are counted here and "
                     "drawn as reserved dashes on the calendar.")
    c[1].metric("Phase 2", f"{live[Phase.EVAL2]} / {config.seats_for(Phase.EVAL2)}")
    c[2].metric("Funded Fleet", f"{live[Phase.FUNDED]} / {config.seats_for(Phase.FUNDED)}")
    c[3].metric("Queues (P2 / Funded)",
                f"{state['p2_waiting_count']} / {state['funded_waiting_count']}",
                help=f"Passed accounts waiting for a seat. Buffer caps: "
                     f"{config.p2_buffer_cap} / {config.funded_buffer_cap}.")

    overlap = diag["avg_lifetime_overlap"]
    eff_n = diag["effective_accounts"]
    corr = diag["avg_pairwise_correlation"]
    st.markdown("###### Is the fleet actually revolving?")
    d = st.columns(3)
    d[0].metric("Effective Accounts",
                "n/a" if pd.isna(eff_n) else f"{eff_n:.1f} of {diag['compared_accounts']}",
                help="Derived from the header's Lifetime Overlap. 1.0 means the fleet behaves "
                     "as one account however many seats are open.")
    d[1].metric("Accounts per Trade", f"{diag['avg_concurrent_accounts']:.1f}",
                help="Mean accounts taking the SAME trade at the same moment. P1 ladder rung = "
                     f"{diag['stagger_trades']} trades (the diagnostic reports P1's; each "
                     "level has its own).")
    d[2].metric("Realized Edge",
                "n/a" if pd.isna(diag["realized_r_per_trade"])
                else f"{diag['realized_r_per_trade']:+.3f} R",
                help="Fleet-weighted per-trade expectancy in R. Check it against the profile "
                     "label before trusting any payout figure.")

    if not pd.isna(overlap):
        if overlap > 0.6:
            st.error(f"Accounts overlap {overlap:.0%} of their lives (≈{eff_n:.1f} independent "
                     f"of {diag['compared_accounts']}). They take the same trades, so the fleet "
                     "is one account many times over. Use fewer seats, or longer ladder rungs.")
        elif overlap > 0.3:
            st.warning(f"Accounts overlap {overlap:.0%} of their lives — partial "
                       "diversification. Lengthen the ladder rungs or use fewer seats.")
        else:
            st.success(f"Accounts overlap only {overlap:.0%} of their lives across "
                       f"{diag['compared_accounts']} accounts (≈{eff_n:.1f} independent). The "
                       "fleet genuinely revolves — accounts take turns rather than clone.")

    if not pd.isna(corr) and corr < 0.8:
        st.error(f"Model invariant broken: co-live accounts agree only {corr:+.2f} of the time. "
                 "One trader placing one trade must give every live account the same result.")

    if not pd.isna(diag["realized_r_per_trade"]) and diag["realized_r_per_trade"] > 0.02:
        st.info(f"This trader's realized edge is {diag['realized_r_per_trade']:+.3f} R per trade "
                f"(win rate {diag['realized_win_rate']:.1%}) — a **profitable** trader. These "
                "payouts therefore do not demonstrate that structure alone extracts money. "
                "Lower win probability / R:R to test the zero-EV claim.")


# ===========================================================================
# The other pages
# ===========================================================================
def money_tab(sim, state) -> None:
    cash_df = pd.DataFrame([c.__dict__ for c in state["cash_events"]])
    equity_df = pd.DataFrame([e.__dict__ for e in state["equity_events"]])
    if cash_df.empty:
        st.info("No cash movements yet.")
    else:
        st.plotly_chart(charts.money_waterfall(cash_df, float(sim.config.initial_fee_bankroll)),
                        use_container_width=True)
    if not equity_df.empty:
        st.plotly_chart(charts.equity_curves(equity_df), use_container_width=True)


def distribution_tab(panel: Controls) -> None:
    """N runs of the same settings at deterministic seeds, and their spread.

    The controls that produce the distribution sit above the distribution. They
    used to be three expanders apart in the sidebar, so the seed base a chart
    was drawn at was not visible from the chart.
    """
    st.caption("Every run below uses these settings and a **deterministic** seed "
               "(`seed base + i`), unlike the interactive run, which is randomly seeded.")
    row = st.columns([1.5, 1.5, 2, 2, 2], vertical_alignment="bottom")
    runs = int(row[0].number_input("Runs (N)", value=10, min_value=2, max_value=200))
    seed_base = int(row[1].number_input("Seed base", value=42))
    save_batch = row[2].checkbox("Save each run to the ledger", value=False,
                                 help="Persists all N runs so the batch can be reopened later.")
    batch_label = row[3].text_input("Batch label", value="", disabled=not save_batch,
                                    placeholder="e.g. rung 1, five seats")
    if row[4].button("📊 Run Multi-Sim", type="primary", use_container_width=True):
        run_batch(panel, runs, seed_base, save_batch, batch_label)

    if st.session_state.mc_results is None:
        st.info("Run a Multi-Sim to see the outcome distribution across N runs.")
        return
    frame = st.session_state.mc_results
    st.markdown("<div class='ts-rule'></div>", unsafe_allow_html=True)
    m = st.columns(4)
    m[0].metric("Median Payouts", f"${frame['Locked Payouts'].median():,.0f}")
    m[1].metric("5th Percentile", f"${frame['Locked Payouts'].quantile(0.05):,.0f}",
                help="The ladder shows up here, not in the median.")
    m[2].metric("95th Percentile", f"${frame['Locked Payouts'].quantile(0.95):,.0f}")
    m[3].metric("Runs paying $0", f"{int((frame['Locked Payouts'] <= 0).sum())} / {len(frame)}",
                help="The number that decides whether the ladder is doing its job.")
    st.plotly_chart(charts.outcome_distribution(frame["Locked Payouts"], "Locked Payouts"),
                    use_container_width=True)
    st.dataframe(frame.sort_values("Locked Payouts", ascending=False),
                 use_container_width=True, hide_index=True)


def run_batch(panel: Controls, runs: int, seed_base: int, save: bool, label: str) -> None:
    rows = []
    progress_text = st.empty()
    progress_bar = st.progress(0)
    for i in range(runs):
        progress_text.caption(f"Running iteration {i + 1}/{runs}...")
        sim = Simulator(panel.config(seed_base + i))
        sim.run_all()
        state, diag, funnel = sim.get_state(), sim.get_diagnostics(), sim.get_funnel()
        if save:
            get_store().save_run(
                sim, label=f"{label or 'multi-sim'} #{i + 1}",
                metrics={"net_equity": state["net_equity"],
                         "locked_payout_total": state["locked_payout_total"],
                         "avg_lifetime_overlap": diag["avg_lifetime_overlap"],
                         "paid_rate": funnel["paid_rate"]},
            )
        rows.append({
            "Run": i + 1,
            "Seed": seed_base + i,
            "Net Equity": state["net_equity"],
            "Locked Payouts": state["locked_payout_total"],
            "Bankroll": state["bankroll"],
            "Accts Purchased": funnel["entered"],
            "Accts Funded": funnel["passed_p2"],
            "Accts Blown": funnel["blown_p1"] + funnel["blown_p2"] + funnel["blown_funded"],
            "Accts Paid": funnel["paid_accounts"],
            "Paid Rate (%)": funnel["paid_rate"] * 100,
            "Lifetime Overlap": diag["avg_lifetime_overlap"],
            "Effective Accts": diag["effective_accounts"],
        })
        progress_bar.progress((i + 1) / runs)
    st.session_state.mc_results = pd.DataFrame(rows)
    progress_text.caption("Multi-Sim complete.")
    progress_bar.empty()


def diversification_tab(sim, trade_df) -> None:
    if trade_df.empty:
        st.info("No trades yet.")
        return
    st.plotly_chart(charts.deployment_overlap(trade_df), use_container_width=True)
    st.plotly_chart(charts.regime_ribbon(trade_df), use_container_width=True)
    st.plotly_chart(charts.correlation_heatmap(sim.get_correlation_matrix()),
                    use_container_width=True)


def inspector_tab(sim, accounts) -> None:
    if not accounts:
        st.info("No accounts yet.")
        return
    ids = sorted(a.account_id for a in accounts)
    # Lookup rather than a generator: the stored selection can name an account
    # that no longer exists after a reset, and next() would raise.
    status_by_id = {a.account_id: a.status for a in accounts}

    def label(account_id: int) -> str:
        status = status_by_id.get(account_id, "unknown")
        return f"A{account_id} — {palette.STATUS_ICON.get(status, '●')} {status}"

    st.caption("The one place an account is traced. Selecting a row in the calendar page's "
               "**🔍 Live at trade N** table lands here with that account already chosen.")
    index = ids.index(st.session_state.inspect_account) \
        if st.session_state.inspect_account in ids else len(ids) - 1
    chosen = st.selectbox("Account to trace", ids, index=index, format_func=label)
    st.session_state.inspect_account = chosen
    trace = sim.get_account_trace(chosen)
    account = trace["account"]

    a = st.columns(4)
    a[0].metric("Balance", f"${account.balance:,.0f}")
    a[1].metric("Total Paid Out", f"${account.total_payout:,.0f}")
    a[2].metric("Record (W/L)", f"{account.wins} / {account.losses}")
    a[3].metric("Max Drawdown", f"{account.max_drawdown_pct * 100:.1f}%")
    st.caption(f"Bought at trade {account.purchased_step}, scheduled to start at "
               f"{account.start_step} — {account.wait_steps} trade(s) on the shelf.")

    st.plotly_chart(charts.account_balance(trace, sim.config),
                    use_container_width=True, key="inspector_account_balance")

    st.markdown("##### State changes")
    transitions = trace["transitions"]
    if transitions.empty:
        st.caption("This account never changed state.")
    else:
        st.dataframe(
            transitions[["step", "status_before", "status_after", "reason", "pnl", "balance_after"]]
            .rename(columns={"status_before": "from", "status_after": "to"}),
            use_container_width=True, hide_index=True)

    st.markdown("##### Every trade this account took")
    if trace["trades"].empty:
        st.caption("This account has not traded yet.")
    else:
        cols = ["step", "phase", "was_trade_taken", "win", "rr", "risk_amount",
                "pnl", "balance_after", "reason", "regime"]
        st.dataframe(trace["trades"][cols].sort_values("step", ascending=False),
                     use_container_width=True, hide_index=True)

    st.markdown("##### Account matrix — every account this run")
    frame = pd.DataFrame([a.__dict__ for a in accounts])
    frame["waited"] = frame["start_step"] - frame["purchased_step"]
    cols = ["account_id", "phase", "status", "purchased_step", "start_step", "waited",
            "seat", "rotation_offset", "trade_count", "balance", "locked_payout",
            "wins", "losses", "max_drawdown_pct"]
    st.dataframe(
        frame[cols].style.format({
            "balance": "${:,.2f}", "locked_payout": "${:,.2f}", "max_drawdown_pct": "{:.1%}"}),
        use_container_width=True, hide_index=True)


def trade_log_tab(trade_df) -> None:
    if trade_df.empty:
        st.info("No trades yet.")
        return
    f1, f2, f3 = st.columns(3)
    phases = sorted(trade_df["phase"].unique())
    reasons = sorted(trade_df["reason"].unique())
    phase_filter = f1.multiselect("Phase", phases, default=phases)
    reason_filter = f2.multiselect("Reason", reasons, default=reasons)
    top = max(int(trade_df["step"].max()), 1)
    lo, hi = f3.slider("Trade range", 0, top, (0, top))
    view = trade_df[trade_df["phase"].isin(phase_filter)
                    & trade_df["reason"].isin(reason_filter)
                    & trade_df["step"].between(lo, hi)]
    st.caption(f"{len(view):,} of {len(trade_df):,} events — includes skipped and "
               "rotation-rest rows.")
    cols = ["step", "account_id", "phase", "was_trade_taken", "win", "rr", "risk_amount",
            "pnl", "balance_after", "locked_payout", "reason", "regime"]
    st.dataframe(view[cols].sort_values(["step", "account_id"], ascending=[False, True]),
                 use_container_width=True, hide_index=True)
    st.download_button("Download filtered log (CSV)", view.to_csv(index=False),
                       "trade_log.csv", "text/csv")


# ===========================================================================
# Page
# ===========================================================================
def main() -> None:
    st.set_page_config(page_title="the reference architecture Simulator", layout="wide",
                       initial_sidebar_state="collapsed")
    st.markdown(CSS, unsafe_allow_html=True)
    for key, default in SESSION_DEFAULTS.items():
        st.session_state.setdefault(key, default)

    if st.session_state.controls is None:
        st.session_state.controls = settings.initial()
    panel: Controls = st.session_state.controls
    if st.session_state.simulator is None:
        start_run(panel)

    sim = st.session_state.simulator
    # A run read back from the ledger has no market stream behind it, so it
    # cannot be advanced. Guard the transport rather than letting step() raise.
    # Duck-typed, never isinstance: under some entry points the engine module can
    # load twice and an isinstance guard would quietly report False.
    read_only = getattr(sim, "read_only", False)

    state, diag, funnel = sim.get_state(), sim.get_diagnostics(), sim.get_funnel()

    # The header is positioned here and drawn last -- see header(). The body
    # decides what the header has to say.
    banner = st.container()
    view = st.session_state.view
    # Expanded is the run view with the page around it removed. The header is
    # part of "around it", so the reserved container is simply left unfilled --
    # the transport that replaces it is inside the calendar, where it can still
    # be clicked.
    expanded = view == "run" and bool(st.session_state.chart_expanded)
    if expanded:
        st.markdown("<style>.block-container{padding-top:1rem;padding-bottom:1rem;}</style>",
                    unsafe_allow_html=True)
    if view == "settings":
        wanted = settings_view(sim, panel, read_only)
        st.session_state.pending = wanted
    else:
        wanted = st.session_state.get("pending") or panel
        if view == "library":
            library_view(read_only)
        else:
            run_view(sim, panel, state, diag, read_only, expanded)
    if not expanded:
        with banner:
            header(sim, panel, wanted, state, funnel, diag, read_only)


if __name__ == "__main__":
    main()
