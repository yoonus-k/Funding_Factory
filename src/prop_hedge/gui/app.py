"""The window.

Five pages behind one shell. The shell owns three things the old window did
not have and needed:

* a **verdict** -- the answer to the only question an operator actually has,
  which is whether the next prop trade will be hedged;
* a **worker**, because every probe and every HTTP call here can block for the
  better part of a minute and none of them may touch the UI thread;
* a **dirty bar**, because the most dangerous sequence this window allows is
  editing a login and then pressing Start, which used to run the old YAML
  silently and look like it had worked.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox
from typing import Callable

from prop_hedge.gui import system as sys_
from .theme import (px, ACCENT, BAD, BG, DIM, FAINT, FONT, GAP, GUTTER, LINE,
                    OK, PAD, RAISED, SECTION, SIDEBAR_W, STATE_COLOUR, SURFACE,
                    TEXT, WARN, install)
from .widgets import (install_clipboard, Button, Card, Dot, Field, LogView, ResultList, ScrollPage,
                      Segmented, Verdict, hline, label, para)

PAGES = (("cockpit", "Cockpit", "◉"),
         ("control", "Control host", "☁"),
         ("prop", "Prop account", "◎"),
         ("hedge", "Hedge account", "⚖"),
         ("logs", "Logs", "≡"))



PREFLIGHT_EVERY_MS = 6000


class App(tk.Tk):

    # -- construction ------------------------------------------------------
    def __init__(self) -> None:
        super().__init__()
        self.withdraw()
        install(self)
        self.title("Funding Factory")

        # **ONE WINDOW, EVERY PROP ACCOUNT.** Multi-hedge means two or
        # three prop accounts on one machine against one shared float, so
        # "which account is running and which is misconfigured" is the
        # question this window exists to answer -- and a window each put
        # the comparison on different screens.
        #
        # The Prop account page carries a strip of accounts; the fields
        # below it edit whichever is selected. `slots` is the list that
        # exists, `slot` is the one on screen, and `slot_values` holds
        # what the others are set to while they are not.
        # **DOES THIS MACHINE HOLD THE SHARED FLOAT?** One hedge account
        # serves the whole factory, and multi-hedge spreads prop accounts
        # over several boxes -- so every machine but one runs prop roles
        # only. Demanding a hedge terminal there demanded a thing that
        # does not exist, and the second machine could not be saved at
        # all.
        self.has_hedge: bool = sys_.machine_has_hedge()
        self.slots: list[int] = sys_.existing_prop_slots()
        self.slot: int = self.slots[0]
        self.slot_values: dict[int, dict[str, str]] = {}
        self.slot_strip = None
        self.minsize(px(900), px(620))
        self._icon()
        self._dark_titlebar()

        self.logq: queue.Queue = queue.Queue()
        self.jobq: queue.Queue = queue.Queue()
        # `make_agent`, not `Agent`: on the VPS these are systemd units, so
        # closing this window must not take the hedge down with it.
        # One agent per prop account, created on demand so adding an
        # account does not need a restart. `prop_agent` stays as the name
        # for the SELECTED one, because everything that reports status
        # reads it.
        self.prop_agents: dict[int, object] = {
            n: sys_.make_agent("prop", sys_.prop_config(n), self.logq)
            for n in self.slots}
        self.hedge_agent = sys_.make_agent("hedge", sys_.AGENTS / "hedge.yaml",
                                           self.logq)
        self.terminals: list[str] = []

        self.v = {k: tk.StringVar() for k in (
            "control", "key", "lineage", "symbol", "p_symbol", "p_node",
            "p_path", "p_login", "p_pass", "p_server",
            "h_path", "h_login", "h_pass", "h_server")}
        self.v["control"].set(sys_.DEFAULT_CONTROL)
        self.v["symbol"].set("XAUUSD")        # as the HEDGE broker names it
        self.v["p_symbol"].set("XAUUSD")      # as the PROP broker names it

        # Mode. Read back from agents/hedge.yaml on open and written from here
        # on save -- they used to be hardcoded to shadow in the save path, so
        # changing anything on any tab silently disarmed a live hedge and the
        # only evidence was `execute=False` in the agent's banner.
        self.execute, self.confirm, self.local = False, True, False
        self.mandate: dict = {}
        self.preflight: dict = {}
        self.dirty = False
        self.busy = 0
        self.fields: dict[str, Field] = {}
        self.dots: dict[str, Dot] = {}
        self.pages = (PAGES if self.has_hedge
                      else tuple(p for p in PAGES if p[0] != "hedge"))
        self.page_state: dict[str, str] = {k: "idle" for k, _l, _i in self.pages}

        self._build()
        self._load()
        self.after(120, self._drain)
        self.after(400, self._tick)
        self.after(600, self._preflight_loop)
        self.work(sys_.find_terminals, self._got_terminals)
        self.work(sys_.find_leftovers, self._adopt_leftovers)
        self.protocol("WM_DELETE_WINDOW", self._close)
        install_clipboard(self)
        self.bind("<Control-s>", lambda _e: self._save())
        self.bind("<F5>", lambda _e: self._refresh_preflight())
        self.deiconify()

    def _icon(self) -> None:
        """A mark of our own, so the taskbar is not a bare tk feather."""
        try:
            img = tk.PhotoImage(width=32, height=32)
            img.put(SURFACE, to=(0, 0, 32, 32))
            img.put(ACCENT, to=(5, 5, 13, 27))       # the prop leg
            img.put(OK, to=(19, 5, 27, 27))          # and its mirror
            # False, not True: True makes this image the DEFAULT for every
            # toplevel created afterwards, including ones belonging to a later
            # interpreter. Destroy the window that owns the image and the next
            # Tk() in the same process can fail outright -- which is what made
            # two GUI tests skip themselves with "no display".
            self.iconphoto(False, img)
            self._iconimg = img                      # or tk frees it
        except tk.TclError:
            pass

    def _dark_titlebar(self) -> None:
        """Windows draws the caption, and it draws it light.

        A light caption bar on a dark window is the single most obvious tell
        that an app is not finished. DWMWA_USE_IMMERSIVE_DARK_MODE is 20 on
        current Windows 11 and was 19 on early builds; both are tried and
        neither is fatal.
        """
        try:
            import ctypes
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            on = ctypes.c_int(1)
            for attr in (20, 19):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(on), ctypes.sizeof(on))
        except Exception:
            pass

    def _fit(self, want_w: int, want_h: int) -> str:
        """A default size that fits the display it opens on."""
        w = min(px(want_w), self.winfo_screenwidth() - px(80))
        h = min(px(want_h), self.winfo_screenheight() - px(120))
        return f"{int(w)}x{int(h)}"

    # ------------------------------------------------------------------
    # Shell
    # ------------------------------------------------------------------
    def _build(self) -> None:
        head = tk.Frame(self, bg=SURFACE, height=px(56))
        head.pack(fill="x")
        head.pack_propagate(False)
        tk.Frame(self, bg=LINE, height=1).pack(fill="x")

        brand = tk.Frame(head, bg=SURFACE)
        brand.pack(side="left", padx=GUTTER + PAD)
        label(brand, "Funding Factory", font="title", bg=SURFACE).pack(anchor="w")
        label(brand, "prop watched · personal hedged", font="tiny",
              fg=FAINT, bg=SURFACE).pack(anchor="w")

        self.head_pill = tk.Frame(head, bg=RAISED)
        self.head_pill.pack(side="right", padx=GUTTER)
        self.head_dot = Dot(self.head_pill, "idle")
        self.head_dot.configure(bg=RAISED)
        self.head_dot.pack(side="left", padx=(GAP + PAD, PAD))
        self.head_text = label(self.head_pill, "starting…", font="small",
                               fg=DIM, bg=RAISED)
        self.head_text.pack(side="left", padx=(0, GAP + PAD), pady=PAD + 2)

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True)

        side = tk.Frame(body, bg=SURFACE, width=SIDEBAR_W)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Frame(body, bg=LINE, width=1).pack(side="left", fill="y")

        self.nav: dict[str, tk.Frame] = {}
        for key, caption, glyph in self.pages:
            self.nav[key] = self._nav_item(side, key, caption, glyph)

        tk.Frame(side, bg=SURFACE).pack(fill="both", expand=True)
        run = tk.Frame(side, bg=SURFACE)
        run.pack(fill="x", padx=GUTTER - PAD, pady=GUTTER)
        self.run_btn = Button(run, "Start all agents", self._start_both,
                              kind="primary")
        self.run_btn.pack(fill="x")
        self.run_note = label(run, "", font="tiny", fg=FAINT, bg=SURFACE,
                              wrap=SIDEBAR_W - GUTTER * 2)
        self.run_note.pack(fill="x", pady=(GAP, 0))

        self.stack = tk.Frame(body, bg=BG)
        self.stack.pack(side="left", fill="both", expand=True)
        self.pages: dict[str, tk.Frame] = {
            "cockpit": self._page_cockpit(),
            "control": self._page_control(),
            "prop": self._page_account("p"),
            "hedge": self._page_account("h"),
            "logs": self._page_logs(),
        }

        tk.Frame(self, bg=LINE, height=1).pack(fill="x")
        foot = tk.Frame(self, bg=SURFACE, height=px(48))
        foot.pack(fill="x")
        foot.pack_propagate(False)
        self.status = label(foot, "ready", font="small", fg=FAINT, bg=SURFACE)
        self.status.pack(side="left", padx=GUTTER + PAD)
        self.save_btn = Button(foot, "Save", self._save, kind="quiet")
        self.save_btn.pack(side="right", padx=(GAP, GUTTER), pady=GAP)
        self.discard_btn = Button(foot, "Discard", self._load, kind="quiet",
                                  small=True)
        self.dirty_label = label(foot, "", font="small", fg=WARN, bg=SURFACE)

        for name, var in self.v.items():
            var.trace_add("write", lambda *_a, n=name: self._touched(n))
        self.show("cockpit")

    def _nav_item(self, side: tk.Misc, key: str, caption: str,
                  glyph: str) -> tk.Frame:
        row = tk.Frame(side, bg=SURFACE, cursor="hand2")
        row.pack(fill="x")
        bar = tk.Frame(row, bg=SURFACE, width=px(3))
        bar.pack(side="left", fill="y")
        inner = tk.Frame(row, bg=SURFACE)
        inner.pack(fill="x", padx=(GUTTER - PAD - 3, GUTTER - PAD),
                   pady=GAP + 1)
        tk.Label(inner, text=glyph, font=FONT["body"], fg=FAINT,
                 bg=SURFACE, width=2).pack(side="left")
        text = label(inner, caption, font="body", fg=DIM, bg=SURFACE)
        text.pack(side="left")
        dot = Dot(inner, "idle", size="small")
        dot.configure(bg=SURFACE)
        dot.pack(side="right")
        self.dots[key] = dot
        row._parts = (bar, inner, text, dot, inner.winfo_children()[0])  # type: ignore[attr-defined]
        for w in (row, inner, text, dot, inner.winfo_children()[0]):
            w.bind("<Button-1>", lambda _e, k=key: self.show(k))
        return row

    def show(self, key: str) -> None:
        self.current = key
        for k, row in self.nav.items():
            bar, inner, text, dot, icon = row._parts        # type: ignore[attr-defined]
            on = k == key
            bg = RAISED if on else SURFACE
            bar.configure(bg=ACCENT if on else SURFACE)
            for w in (row, inner, dot):
                w.configure(bg=bg)
            text.configure(bg=bg, fg=TEXT if on else DIM,
                           font=FONT["bodyb" if on else "body"])
            icon.configure(bg=bg, fg=ACCENT if on else FAINT)
        for k, page in self.pages.items():
            page.pack_forget()
        self.pages[key].pack(fill="both", expand=True)

    # ------------------------------------------------------------------
    # Worker. Nothing that can block touches the UI thread.
    # ------------------------------------------------------------------
    def work(self, fn: Callable[[], object],
             then: Callable[[object], None] | None = None,
             busy: str = "") -> None:
        if busy:
            self.busy += 1
            self.say(busy)

        def run() -> None:
            try:
                result: object = fn()
            except Exception as exc:                # a worker must never die
                result = {"error": f"{type(exc).__name__}: {exc}"}
            self.jobq.put((then, result, bool(busy)))

        threading.Thread(target=run, daemon=True).start()

    def say(self, msg: str) -> None:
        self.status.configure(text=msg)

    # ------------------------------------------------------------------
    # Cockpit
    # ------------------------------------------------------------------
    @property
    def prop_agent(self):
        """The SELECTED account's agent. Everything that draws one row of
        status reads this; everything that acts on the fleet uses
        `prop_agents`."""
        if self.slot not in self.prop_agents:
            self.prop_agents[self.slot] = sys_.make_agent(
                "prop", sys_.prop_config(self.slot), self.logq)
        return self.prop_agents[self.slot]

    def _any_prop_running(self) -> bool:
        return any(ag.running for ag in self.prop_agents.values())

    def _page_cockpit(self) -> tk.Frame:
        page = ScrollPage(self.stack)
        body = page.body
        pad = {"padx": SECTION, "pady": (0, GUTTER)}

        tk.Frame(body, bg=BG, height=SECTION).pack()
        self.verdict = Verdict(body)
        self.verdict.pack(fill="x", **pad)

        agents = Card(body, "Agents",
                      "one process per account, because MetaTrader5 binds one "
                      "process to one terminal")
        agents.pack(fill="x", **pad)
        self.agents_box = tk.Frame(agents.body, bg=SURFACE)
        self.agents_box.pack(fill="x")
        self.agent_rows = {}
        self._draw_agent_rows()

        arm = Card(body, "Arming", "both this machine and the dashboard must agree")
        arm.pack(fill="x", **pad)
        self.arming = Segmented(
            arm.body,
            [("shadow", "Shadow"), ("confirm", "Confirm"), ("live", "Live")],
            "shadow", self._set_arming)
        self.arming.pack(anchor="w")
        self.arming_note = para(arm.body, "", fg=DIM, bg=SURFACE)
        self.arming_note.pack(fill="x", pady=(GAP + PAD, 0))

        tr = Card(body, "Transport", "where a fill travels between the two roles")
        tr.pack(fill="x", **pad)
        self.transport = Segmented(
            tr.body, [("http", "Online"), ("direct", "Local")], "http",
            self._set_transport)
        self.transport.pack(anchor="w")
        self.transport_note = para(tr.body, "", fg=DIM, bg=SURFACE)
        self.transport_note.pack(fill="x", pady=(GAP + PAD, 0))

        pf = Card(body, "Preflight", "")
        pf.pack(fill="x", **pad)
        pf.hint_label.configure(text="refreshing…")
        self.pf_list = ResultList(pf.body)
        self.pf_list.pack(fill="x")
        self.pf_hint = pf.hint_label
        return page

    def _all_agents(self) -> list[tuple[str, object, str]]:
        """Every agent this machine runs: one per prop account, and the hedge
        where the hedge lives. The ONE list -- stop, close, the rows and the
        counts all read it, because each used to keep its own idea and the
        window closed leaving accounts running."""
        out = []
        for n in self.slots:
            if n not in self.prop_agents:
                self.prop_agents[n] = sys_.make_agent(
                    "prop", sys_.prop_config(n), self.logq)
            out.append((f"prop {n}" if len(self.slots) > 1 else "prop",
                        self.prop_agents[n],
                        "watches the challenge · read-only"))
        if self.has_hedge:
            out.append(("hedge", self.hedge_agent,
                        "places the mirror · trades"))
        return out

    def _running(self) -> list:
        known = [a for _n, a, _w in self._all_agents()]
        # And any whose account was removed, or a hedge switched off here.
        known += [a for a in (*self.prop_agents.values(), self.hedge_agent)
                  if a not in known]
        return [a for a in known if a.running]

    def _stop_all(self) -> list:
        """Stop every agent, together. Returns the ones that would not."""
        ags = self._running()
        ts = [threading.Thread(target=a.stop, daemon=True) for a in ags]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=15)
        return [a for a in ags if a.running]

    def _adopt_leftovers(self, found: object) -> None:
        """Agents an earlier window left running become this window's."""
        if not isinstance(found, dict) or "error" in found:
            return
        got = []
        for name, ag, _w in self._all_agents():
            pid = found.get(ag.cfg.name)
            if pid and not ag.running:
                ag.foreign = pid
                got.append(name)
        if got:
            self.say(f"{', '.join(got)} still running from an earlier window "
                     f"— Stop works on it")

    def _draw_agent_rows(self) -> None:
        box = getattr(self, "agents_box", None)
        if box is None:
            return
        for w in box.winfo_children():
            w.destroy()
        self.agent_rows = {}
        for i, (name, agent, what) in enumerate(self._all_agents()):
            if i:
                hline(box, pady=GAP)
            self.agent_rows[name] = self._agent_row(box, name, agent, what)

    def _agent_row(self, parent: tk.Misc, role: str, agent: sys_.Agent,
                   what: str) -> dict:
        row = tk.Frame(parent, bg=SURFACE)
        row.pack(fill="x")
        dot = Dot(row, "idle")
        dot.configure(bg=SURFACE)
        dot.pack(side="left", padx=(0, GAP + PAD))
        text = tk.Frame(row, bg=SURFACE)
        text.pack(side="left", fill="x", expand=True)
        label(text, role, font="bodyb", bg=SURFACE).pack(anchor="w")
        label(text, what, font="small", fg=FAINT, bg=SURFACE).pack(anchor="w")
        state = label(row, "stopped", font="small", fg=FAINT, bg=SURFACE)
        state.pack(side="left", padx=GUTTER)
        stop = Button(row, "Stop", agent.stop, kind="quiet", small=True,
                      width=6)
        stop.pack(side="right", padx=(PAD, 0))
        start = Button(row, "Start", lambda a=agent: self._start(a),
                       kind="ghost", small=True, width=6)
        start.pack(side="right")
        return {"dot": dot, "state": state, "start": start, "stop": stop,
                "agent": agent}

    # -- the two mode controls -------------------------------------------
    def _set_arming(self, key: str) -> None:
        self.execute = key != "shadow"
        self.confirm = key == "confirm"
        self._touched("arming")
        self._describe_modes()

    def _set_transport(self, key: str) -> None:
        self.local = key == "direct"
        self._touched("transport")
        self._describe_modes()

    def _describe_modes(self) -> None:
        """Say what the choice means, and what the OTHER switch says.

        Two independent switches guard a hedge and the cautious one wins, so
        "I ticked execute and nothing happened" needs the server's half of the
        answer on screen beside it. That question was asked out loud.
        """
        md = self.mandate or {}
        if not md:
            server = ("The dashboard has not been read yet — test the "
                      "control host to see its half of this.")
        elif not md.get("execute"):
            server = ("The dashboard says SHADOW, so nothing reaches a broker "
                      "whatever this says.")
        elif md.get("require_confirm"):
            server = ("The dashboard is holding every hedge for a click, so "
                      "that is what happens even on Live.")
        else:
            server = "The dashboard says live and unconfirmed."

        mine = {
            "shadow": "Nothing reaches a broker. Every hedge is logged and "
                      "priced, and none is placed.",
            "confirm": "Each hedge waits for a click on the dashboard before "
                       "it goes out.",
            "live": "A hedge goes out the moment a prop fill is seen.",
        }[self.arming.value]
        self.arming_note.configure(text=f"{mine}  {server}")

        self.transport_note.configure(text=(
            "Online, a fill goes prop → control host → hedge and waits "
            "on two polls: about 700ms end to end, measured. Local, it goes "
            "straight from one process to the other over loopback and the poll "
            "drops to 50ms: about 80ms. The control host still issues the "
            "mandate and still receives every event either way, so the "
            "dashboard and the ledger are unchanged — only the path between "
            "a fill and the hedge order moves."
            if self.local else
            "Both roles talk only to the control host: about 700ms from fill to "
            "hedge, measured. If both terminals are on THIS machine, Local cuts "
            "that to about 80ms and changes nothing else — the mandate and "
            "every event still go to the control host."))

    # ------------------------------------------------------------------
    # Control host
    # ------------------------------------------------------------------
    def _page_control(self) -> tk.Frame:
        page = ScrollPage(self.stack)
        body = page.body
        pad = {"padx": SECTION, "pady": (0, GUTTER)}
        tk.Frame(body, bg=BG, height=SECTION).pack()

        c = Card(body, "Where the ledger and dashboard live")
        c.pack(fill="x", **pad)
        Segmented(
            c.body,
            [("both", "hedge + prop accounts"), ("prop", "prop accounts only")],
            "both" if self.has_hedge else "prop",
            self._set_has_hedge).pack(anchor="w", pady=(0, GAP))
        para(c.body,
             "There is ONE hedge account for the whole factory — the "
             "shared float. Pick 'prop accounts only' on every machine that "
             "does not hold it: the Hedge page disappears, nothing asks for a "
             "hedge terminal, and Start runs the prop accounts alone."
             ).pack(anchor="w", fill="x", pady=(0, GAP))
        self.fields["control"] = Field(c.body, "Dashboard URL", self.v["control"])
        self.fields["control"].pack(fill="x", pady=(0, GAP))
        self.fields["key"] = Field(
            c.body, "Master key", self.v["key"], secret=True,
            hint="Authenticates the two agents. It is NOT the dashboard key — "
                 "that one can halt the fleet and reset the database. Stored in "
                 "your user environment, never in a file. Leave it blank to keep "
                 "what is already stored.")
        self.fields["key"].pack(fill="x")
        hline(c.body, pady=GUTTER)
        Button(c.body, "Test connection", self._test_control,
               kind="ghost").pack(anchor="w")
        self.control_list = ResultList(c.body)
        self.control_list.pack(fill="x", pady=(GUTTER, 0))

        li = Card(body, "Challenges", "each prop account has its own")
        li.pack(fill="x", **pad)
        para(li.body,
             "Which challenge an account is on is set on the Prop account "
             "page, per account. Test connection lists what is open and which "
             "of this machine's accounts matched.",
             bg=SURFACE).pack(fill="x", pady=(0, GAP))
        Button(li.body, "Open a new challenge…", self._open_lineage,
               kind="quiet").pack(anchor="w")
        return page

    def _test_control(self) -> None:
        url, key = self.v["control"].get().strip(), self.v["key"].get().strip()
        self.control_list.set([{"state": "idle", "label": "contacting",
                                "detail": url}])

        self._stash_slot()
        mine = [(n, self._slot_claim(n)) for n in self.slots]

        def go() -> dict:
            return {"health": sys_.api(url, key, "/health"),
                    "mandate": sys_.api(url, key, "/factory/mandate"),
                    "mandates": sys_.api(url, key, "/factory/mandates"),
                    "matches": [(n, c, sys_.api(url, key, "/factory/match", c))
                                for n, c in mine if c["login"]]}

        self.work(go, self._show_control, busy="testing the control host…")

    def _show_control(self, r: dict) -> None:
        h, m = r.get("health") or {}, r.get("mandate") or {}
        rows = []
        # An older control host has no `/factory/mandates` and answers 404.
        every = (r.get("mandates") or {}).get("mandates")
        every = every if isinstance(every, list) else []
        if h.get("status"):
            good = h["status"] == "ok"
            rows.append({"state": "ok" if good else "warn", "label": "host",
                         "detail": f"reachable · {h['status']}",
                         "fix": "" if good else "the host answers but reports "
                                                "itself degraded — see /health "
                                                "on the dashboard"})
        else:
            rows.append({"state": "bad", "label": "host",
                         "detail": h.get("error") or "no answer",
                         "fix": "check the URL, and that the VPS is up"})
        if m.get("_http") == 401:
            rows.append({"state": "bad", "label": "master key",
                         "detail": "rejected (401)",
                         "fix": "this is the agent key, not the dashboard key"})
        elif m.get("mandate"):
            md = m["mandate"]
            self.mandate = md
            rows += [
                {"state": "ok", "label": "master key", "detail": "accepted"},
                *[{"state": "ok", "label": f"lineage {x['lineage_id']}",
                   "detail": f"{x['stage']} · K {x['k_per_percent']:.2f} · "
                             f"{x.get('lots_per_prop_lot', 0):.4f} hedge "
                             f"lots per prop lot"} for x in (every or [md])],
                {"state": "ok" if md.get("execute") else "warn",
                 "label": "dashboard says",
                 "detail": ("live, unconfirmed" if md.get("execute")
                            and not md.get("require_confirm") else
                            "live, each hedge waits for a click"
                            if md.get("execute") else
                            "shadow — nothing reaches a broker")},
                {"state": "ok" if md.get("symbol_map") else "warn",
                 "label": "symbol map",
                 "detail": " · ".join(f"{a} → {b}" for a, b in
                                      sorted((md.get("symbol_map") or {}).items()))
                           or "empty — both brokers use the same names"},
            ]
        else:
            rows.append({"state": "bad", "label": "challenge",
                         "detail": m.get("reason") or m.get("error") or "none",
                         "fix": "" if m.get("error") else
                                "nothing is open on this control host -- open "
                                "a challenge there first. No setting here "
                                "can fix it."})
        if m.get("mandate"):
            for n, claim, hit in r.get("matches") or []:
                rows.append(self._match_row(hit, claim, f"account {n}"))
        self.control_list.set(rows)
        self._set_page_state("control", _worst(rows))
        self._describe_modes()
        self.say("control host checked")

    # ------------------------------------------------------------------
    # Which challenge an account is on
    # ------------------------------------------------------------------
    def _slot_claim(self, n: int) -> dict:
        """What account `n` would tell the control host about itself."""
        val = (self.slot_values.get(n) or (sys_.read_configs(n) or {})
               .get("values") or {})
        if n == self.slot:
            val = {k: self.v[k].get() for k in self.SLOT_FIELDS}
        return {"login": (val.get("p_login") or "").strip(),
                "lineage_id": (val.get("lineage") or "").strip(),
                "node_id": ((val.get("p_node") or "").strip()
                            or sys_.prop_node_id(n))}

    @staticmethod
    def _match_row(hit: dict, claim: dict, who: str = "lineage") -> dict:
        """One sentence: is this account on a challenge, and which."""
        if "account_id" not in (hit or {}):
            return {"state": "warn", "label": who,
                    "detail": ("the master key was refused"
                               if (hit or {}).get("_http") == 401 else
                               "this control host is older than this window"
                               if (hit or {}).get("_http") else
                               f"control host: {(hit or {}).get('error') or 'no answer'}"),
                    "fix": "check the Control host page"
                           if (hit or {}).get("_http") in (None, 401)
                           else "update the dashboard"}
        if hit["account_id"] is None:
            return {"state": "bad", "label": who,
                    "detail": f"NOT linked · {hit.get('reason')}",
                    "fix": "until it is, nothing this account trades is hedged"}
        opt = next((o for o in hit.get("options") or []
                    if o["account_id"] == hit["account_id"]), {})
        how = {"login": f"matched by login {claim['login']}",
               "picked": "picked here",
               "only one open": "the only one open"}.get(hit.get("how"), "")
        return {"state": hit.get("state") or "ok", "label": who,
                "detail": f"linked to lineage {hit['account_id']} · "
                          f"{opt.get('phase') or ''} · {how}",
                "fix": hit.get("reason") or ""}

    def _pick_lineage(self) -> None:
        url, key = self.v["control"].get().strip(), self.v["key"].get().strip()
        at = (self.winfo_pointerx(), self.winfo_pointery())
        claim = self._slot_claim(self.slot)
        self.work(lambda: sys_.api(url, key, "/factory/match", claim),
                  lambda r: self._lineage_menu(r, at),
                  busy="asking what is open…")

    def _lineage_menu(self, r: dict, at: tuple[int, int]) -> None:
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="auto — match by login (normal)",
                         command=lambda: self.v["lineage"].set("auto"))
        menu.add_separator()
        opts = (r or {}).get("options")
        if opts is None:
            menu.add_command(state="disabled", label="could not ask the "
                             "control host — test it on its own page")
        elif not opts:
            menu.add_command(state="disabled",
                             label="no challenge is open there yet")
        for o in opts or []:
            menu.add_command(
                label=f"{o['account_id']} — {o.get('label') or 'challenge'} · "
                      f"{o.get('phase')} · "
                      f"{o.get('login') or 'no login yet'}",
                command=lambda i=o["account_id"]: self.v["lineage"].set(str(i)))
        menu.tk_popup(*at)

    def _pin_lineage(self, account_id) -> None:
        """Point the agents at a lineage -- unless they are following whatever
        is open, in which case LEAVE THEM ALONE.

        This is where the pin kept coming back. Opening a challenge from this
        window wrote the new id into the field, Save wrote it to both YAMLs,
        and the agents were pinned again -- so the next challenge settled the
        old one and the hedge stopped. The hint beside this field said "three
        times"; the fourth was 14 Oct, with attempt 15 running and the hedge
        agent still holding attempt 14's revoked mandate.

        'auto' is an instruction, not an unset value. Overwriting it with the
        thing it was asked to follow automatically is the opposite of what it
        asked for.
        """
        if (self.v["lineage"].get() or "").strip().lower() in ("", "auto"):
            return
        self.v["lineage"].set(str(account_id))

    def _open_lineage(self) -> None:
        win = tk.Toplevel(self, bg=BG)
        win.title("Open a challenge")
        win.transient(self)
        win.grab_set()
        box = tk.Frame(win, bg=BG)
        box.pack(fill="both", expand=True, padx=SECTION, pady=SECTION)
        firm = tk.StringVar(value="fundednext-100k")
        fee = tk.StringVar(value="550")
        Field(box, "Firm id", firm).pack(fill="x", pady=(0, GAP))
        Field(box, "Fee you PAID", fee, width=14).pack(fill="x")
        para(box, "The firm's numbers ARE the stage parameters. The fee "
                  "becomes the sunk cost the hedge must recover.")            .pack(fill="x", pady=GUTTER)
        bar = tk.Frame(box, bg=BG)
        bar.pack(fill="x")

        def go() -> None:
            try:
                amount = float(fee.get() or 0)
            except ValueError:
                messagebox.showerror("Not a number", "The fee must be a number.",
                                     parent=win)
                return
            win.destroy()
            self.work(lambda: sys_.api(
                self.v["control"].get().strip(), self.v["key"].get().strip(),
                "/factory/lineage", {"firm_id": firm.get().strip(),
                                     "fee": amount}),
                self._opened_lineage, busy="opening a challenge…")

        Button(bar, "Cancel", win.destroy, kind="quiet").pack(side="right")
        Button(bar, "Open", go, kind="primary").pack(side="right", padx=GAP)

    def _opened_lineage(self, r: dict) -> None:
        if not (r or {}).get("ok"):
            messagebox.showerror("Refused", (r or {}).get("reason")
                                 or (r or {}).get("error") or str(r))
            return
        self._pin_lineage(r["account_id"])
        messagebox.showinfo(
            "Open",
            f"Lineage {r['account_id']}\n\n"
            f"K = {r['k_per_percent']:.2f} per 1%\n"
            f"A full max-loss returns {r['expected_fail_gain']:.2f}\n"
            f"Passing this stage costs {r['expected_pass_cost']:.2f}\n\n"
            f"That the recovery equals the fee IS the model.")

    # ------------------------------------------------------------------
    # The two accounts
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Several prop accounts, one page
    # ------------------------------------------------------------------
    #: The fields that belong to ONE prop account. Everything else on the
    #: form -- the control host, the key, the hedge -- is the machine's
    #: and is shared by all of them.
    SLOT_FIELDS = ("p_path", "p_login", "p_pass", "p_server", "p_symbol",
                   "lineage", "p_node")

    def _stash_slot(self) -> None:
        """Remember what is in the boxes before leaving this account."""
        self.slot_values[self.slot] = {
            k: self.v[k].get() for k in self.SLOT_FIELDS}

    def _slot_from_disk(self, n: int) -> dict[str, str]:
        """Account `n`'s own fields. Save writes every account, and one that
        had not been opened yet was written with the values of the one on
        screen -- its terminal, its login, its lineage."""
        vals = (sys_.read_configs(n) or {}).get("values") or {}
        got = {k: vals.get(k, "") for k in self.SLOT_FIELDS}
        got["p_pass"] = sys_.stored_secret(sys_.prop_password_env(n))
        got["lineage"] = got["lineage"] or "auto"
        self.slot_values[n] = got
        return got

    def _load_slot(self, n: int) -> None:
        """Put account `n` in the boxes.

        Values come from what is already held in memory if this account
        has been edited, and from its own files otherwise -- so switching
        back and forth never loses a half-typed entry, and a first visit
        shows what is actually on disk.
        """
        self._loading = True
        try:
            if n not in self.slot_values:
                self._slot_from_disk(n)
            for k, val in self.slot_values[n].items():
                if k in self.v:
                    self.v[k].set(val)
        finally:
            self._loading = False
        self.slot = n
        self._draw_slot_bar()
        self._draw_prop_status()

    def _switch_slot(self, n: int) -> None:
        if n == self.slot:
            return
        self._stash_slot()
        self._load_slot(n)
        self.say(f"prop account {n}")

    def _add_slot(self) -> None:
        n = sys_.next_prop_slot()
        # Reserve it in memory so the strip shows it immediately; the file
        # appears on Save, which is where every other change lands too.
        self.slots = sorted(set(self.slots) | {n})
        self.slot_values.setdefault(n, {
            k: "auto" if k == "lineage" else "" for k in self.SLOT_FIELDS})
        self._stash_slot()
        self._load_slot(n)
        self.dirty = True
        self._draw_dirty()
        self.say(f"prop account {n} added — fill it in and Save")

    def _remove_slot(self) -> None:
        if len(self.slots) <= 1:
            self.say("the machine needs at least one prop account")
            return
        n = self.slot
        ag = self.prop_agents.get(n)
        if ag is not None and ag.running:
            self.say(f"stop prop account {n} before removing it")
            return
        if not messagebox.askyesno(
                "Remove prop account",
                f"Remove prop account {n}?\n\n"
                f"Its config and remembered fields go. Its state database "
                f"stays — that holds what it hedged, and a removal by "
                f"mistake must not take the record with it."):
            return
        sys_.forget_prop_slot(n)
        self.prop_agents.pop(n, None)
        self.slot_values.pop(n, None)
        self.slots = [s for s in self.slots if s != n]
        self._load_slot(self.slots[0])
        self.say(f"prop account {n} removed")

    def _draw_slot_bar(self) -> None:
        if len(self.agent_rows) != len(self._all_agents()):
            self._draw_agent_rows()
        bar = getattr(self, "slot_bar", None)
        if bar is None:
            return
        for w in bar.winfo_children():
            w.destroy()
        for n in self.slots:
            ag = self.prop_agents.get(n)
            live = bool(ag is not None and ag.running)
            on = n == self.slot
            b = tk.Label(bar, text=f"{'● ' if live else ''}Account {n}",
                         font=FONT["body"],
                         bg=RAISED if on else SURFACE,
                         fg=TEXT if on else DIM,
                         padx=GUTTER, pady=PAD + 2, cursor="hand2")
            b.pack(side="left", padx=(0, px(2)))
            b.bind("<Button-1>", lambda _e, k=n: self._switch_slot(k))
        add = tk.Label(bar, text="＋ add account", font=FONT["body"],
                       bg=SURFACE, fg=DIM, padx=GUTTER, pady=PAD + 2,
                       cursor="hand2")
        add.pack(side="left", padx=(GAP, 0))
        add.bind("<Button-1>", lambda _e: self._add_slot())
        if len(self.slots) > 1:
            rm = tk.Label(bar, text="✕ remove this one", font=FONT["body"],
                          bg=SURFACE, fg=DIM, padx=GUTTER, pady=PAD + 2,
                          cursor="hand2")
            rm.pack(side="right")
            rm.bind("<Button-1>", lambda _e: self._remove_slot())

    def _draw_prop_status(self) -> None:
        """Hook for anything that shows the selected account's state."""
        try:
            self._draw_cockpit_state()
        except Exception:
            pass

    def _set_has_hedge(self, choice: str) -> None:
        """Turn the hedge role on or off FOR THIS MACHINE.

        Written immediately rather than on Save, because it decides which
        pages exist and what Save will then ask for -- a switch whose
        effect waits for a different button is a switch you press twice.
        """
        want = choice == "both"
        if want == self.has_hedge:
            return
        if (not want) and self.hedge_agent.running:
            self.say("stop the hedge agent before turning it off here")
            return
        sys_.set_machine_has_hedge(want)
        self.has_hedge = want
        self.say("this machine runs the hedge" if want else
                 "prop accounts only — the hedge lives on another machine")
        messagebox.showinfo(
            "Reopen the window",
            "The Hedge page is " + ("added" if want else "removed") +
            " when the window next opens.\n\nNothing else is affected, and "
            "nothing has been saved or started.")

    def _page_account(self, which: str) -> tk.Frame:
        prop = which == "p"
        page = ScrollPage(self.stack)
        body = page.body
        pad = {"padx": SECTION, "pady": (0, GUTTER)}
        tk.Frame(body, bg=BG, height=SECTION).pack()

        if prop:
            # **THE ACCOUNTS, ON ONE STRIP.** Multi-hedge is two or three
            # prop accounts against one shared float, so which of them is
            # running and which is misconfigured is the comparison this
            # page exists to make -- and it has to be on one screen.
            # The fields below edit whichever is selected.
            self.slot_bar = tk.Frame(body, bg=BG)
            self.slot_bar.pack(fill="x", padx=SECTION, pady=(0, GAP))
            self._draw_slot_bar()

        c = Card(body,
                 "The prop account — watched, never traded" if prop else
                 "The personal account — where the mirror is placed")
        c.pack(fill="x", **pad)

        path_var = self.v[f"{which}_path"]
        self.fields[f"{which}_path"] = f_path = Field(
            c.body, "Terminal", path_var,
            trailing=(("Detected ▾", lambda v=path_var: self._pick_terminal(v)),
                      ("Browse…", lambda v=path_var: self._browse(v))))
        f_path.pack(fill="x", pady=(0, GAP))
        for key, caption, secret in ((f"{which}_login", "Login", False),
                                     (f"{which}_pass",
                                      "INVESTOR password" if prop else "Password",
                                      True),
                                     (f"{which}_server", "Server", False)):
            self.fields[key] = Field(c.body, caption, self.v[key], secret=secret,
                                     width=24 if key.endswith("login") else 0)
            self.fields[key].pack(fill="x", pady=(0, GAP))
        if prop:
            # Here and not on the Control host page, where one box looked
            # like one lineage for the machine and quietly belonged to
            # whichever account was selected.
            self.fields["lineage"] = Field(
                c.body, "Lineage", self.v["lineage"], width=14,
                trailing=(("Choose ▾", self._pick_lineage),),
                hint=("the challenge THIS account trades. 'auto' matches it by "
                      "the login above, and is what this should normally say. "
                      "Pick a number only when the challenge has no login on "
                      "file yet; the dashboard then records it."))
            self.fields["lineage"].pack(fill="x", pady=(0, GAP))
            # **THE NAME THIS ACCOUNT REPORTS UNDER**, editable here
            # because it was only ever editable by hand in the YAML --
            # and the day it mattered, two machines were both calling
            # themselves `prop-pc-1` and appeared as ONE row on the
            # dashboard taking turns.
            self.fields["p_node"] = Field(
                c.body, "Agent name", self.v["p_node"], width=28,
                hint=("what this account calls itself on the dashboard's "
                      "Agents table. It must be unique across every machine "
                      "— two roles sharing a name are one row taking turns, "
                      "and the login you see is whichever reported last. "
                      "Leave it empty for the default, which has this "
                      "machine's name in it."))
            self.fields["p_node"].pack(fill="x", pady=(0, GAP))

        sym_key = "p_symbol" if prop else "symbol"
        self.fields[sym_key] = Field(
            c.body, "Symbol", self.v[sym_key], width=18,
            hint=("LEAVE IT EMPTY TO WATCH EVERY INSTRUMENT -- which is what "
                  "a factory hedging EURUSD and GBPUSD alongside gold needs. "
                  "A name here filters the watcher down to that one, so a "
                  "spelling this broker does not list means it sees no trades "
                  "at all and reports nothing wrong." if prop else
                  "THIS broker's name, suffix and all — Exness raw accounts "
                  "use XAUUSDr. It does not have to match the prop side; the "
                  "pair of names is exactly what the agent maps between."))
        self.fields[sym_key].pack(fill="x")

        hline(c.body, pady=GUTTER)
        para(c.body,
             "Use a SECOND MT5 install for this, not the one you trade in, and "
              "log it in with the INVESTOR (read-only) password. The agent then "
              "cannot place an order on the prop account even if something "
              "tried — which is the compliance argument, and it is structural "
              "rather than a promise." if prop else
              "This one needs Algo Trading ON (Tools → Options → Expert "
              "Advisors, and the toolbar button). The test below checks it, "
              "along with the leverage — the measured peak hedge is 5 lots of "
              "gold, which needs 1:500 and cannot be placed at 1:200.",
             bg=SURFACE).pack(fill="x")

        t = Card(body, "Connection test",
                 "a separate process, so it cannot steal the agent's link")
        t.pack(fill="x", **pad)
        Button(t.body, "Test this account",
               lambda: self._test_mt5(which), kind="ghost").pack(anchor="w")
        lst = ResultList(t.body)
        lst.pack(fill="x", pady=(GUTTER, 0))
        setattr(self, f"{which}_list", lst)
        return page

    def _pick_terminal(self, var: tk.StringVar) -> None:
        menu = tk.Menu(self, tearoff=0)
        if not self.terminals:
            menu.add_command(label="none found — use Browse…",
                             state="disabled")
        for p in self.terminals:
            menu.add_command(label=p, command=lambda q=p: var.set(q))
        menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())

    def _browse(self, var: tk.StringVar) -> None:
        p = filedialog.askopenfilename(
            title="Pick terminal64.exe",
            filetypes=[("MT5 terminal", "terminal64.exe")])
        if p:
            var.set(p)

    def _got_terminals(self, found: object) -> None:
        self.terminals = list(found) if isinstance(found, list) else []

    def _test_mt5(self, which: str) -> None:
        lst: ResultList = getattr(self, f"{which}_list")
        lst.set([{"state": "idle", "label": "connecting",
                  "detail": "a separate process is starting a terminal link"}])
        args = (self.v[f"{which}_path"].get().strip(),
                self.v[f"{which}_login"].get().strip(),
                self.v[f"{which}_pass"].get(),
                self.v[f"{which}_server"].get().strip(),
                (self.v["symbol"] if which == "h" else self.v["p_symbol"]).get().strip())
        url, key = self.v["control"].get().strip(), self.v["key"].get().strip()
        claim = self._slot_claim(self.slot)

        def go() -> dict:
            r = sys_.probe(*args)
            # The login the terminal is REALLY on, not the one in the box.
            if which == "p" and r.get("ok"):
                claim["login"] = str(r.get("login") or claim["login"])
                r["match"] = sys_.api(url, key, "/factory/match", claim)
                r["claim"] = claim
            return r

        self.work(go,
                  lambda r: self._show_mt5(which, args[4], r),
                  busy=f"connecting to the {'prop' if which == 'p' else 'hedge'} "
                       f"terminal…")

    def _show_mt5(self, which: str, want: str, r: dict) -> None:
        prop = which == "p"
        lst: ResultList = getattr(self, f"{which}_list")
        if not r.get("ok"):
            rows = [{"state": "bad", "label": "connection",
                     "detail": r.get("error", "could not connect"),
                     "fix": "check the terminal is open and logged in, and that "
                            "the login, password and server are this account's"}]
            lst.set(rows)
            self._set_page_state("prop" if prop else "hedge", "bad")
            self.say("could not connect")
            return

        rows = [
            {"state": "ok", "label": "connected",
             "detail": f"{r['login']} on {r['server']}"},
            {"state": "ok", "label": "balance",
             "detail": f"{r['balance']:,.2f} {r['currency']} · equity "
                       f"{r['equity']:,.2f} · {r['positions']} open"},
        ]
        if prop:
            if "match" in r:
                rows.append(self._match_row(r["match"], r["claim"]))
            ro = not r["trade_allowed"]
            rows.append({
                "state": "ok" if ro else "warn", "label": "read-only",
                "detail": "this login cannot place an order" if ro else
                          "this login CAN trade",
                "fix": "" if ro else "you are using the master password. Use the "
                                     "INVESTOR one: read-only by construction "
                                     "beats read-only by intention. It will still "
                                     "work, but the guarantee is weaker."})
        else:
            can = bool(r["trade_allowed"])
            rows.append({
                "state": "ok" if can else "bad", "label": "algo trading",
                "detail": "on" if can else "trading is NOT allowed here",
                "fix": "" if can else "Tools → Options → Expert Advisors, "
                                      "and the toolbar button. The agent refuses "
                                      "to start like this rather than run and "
                                      "hedge nothing."})
            lev = r.get("leverage") or 0
            rows.append({
                "state": "ok" if lev >= 500 else "warn", "label": "leverage",
                "detail": f"1:{lev}",
                "fix": "" if lev >= 500 else "the measured peak hedge is 5 lots "
                                             "of gold; that needs 1:500"})
        if (sym := r.get("symbol")):
            rows.append({"state": "ok", "label": "symbol",
                         "detail": f"{sym['name']} · point {sym['point']} · "
                                   f"min {sym['min_lot']} step {sym['lot_step']} "
                                   f"· ${sym['point_value']} per point per lot"})
        elif prop and not want:
            rows.append({"state": "ok", "label": "symbol",
                         "detail": "watching every instrument"})
        else:
            rows.append({"state": "bad", "label": "symbol",
                         "detail": f"{want!r} is not listed on this broker",
                         "fix": "check the exact name in Market Watch — Exness "
                                "raw accounts suffix gold as XAUUSDr"})
        lst.set(rows)
        self._set_page_state("prop" if prop else "hedge", _worst(rows))
        self.say("done")

    # ------------------------------------------------------------------
    # Logs
    # ------------------------------------------------------------------
    def _page_logs(self) -> tk.Frame:
        page = tk.Frame(self.stack, bg=BG)
        box = tk.Frame(page, bg=BG)
        box.pack(fill="both", expand=True, padx=SECTION, pady=SECTION)
        self.logview = LogView(box)
        self.logview.pack(fill="both", expand=True)
        bar = tk.Frame(box, bg=BG)
        bar.pack(fill="x", pady=(GAP, 0))
        label(bar, "Both agents, newest last. This is the only evidence when "
                   "something goes wrong — save it before restarting.",
              font="small", fg=FAINT).pack(side="left")
        Button(bar, "Save to file…", self._save_log, kind="quiet",
               small=True).pack(side="right")
        return page

    def _save_log(self) -> None:
        p = filedialog.asksaveasfilename(
            defaultextension=".log", initialfile="funding-factory.log",
            filetypes=[("Log", "*.log"), ("Text", "*.txt")])
        if not p:
            return
        with open(p, "w", encoding="utf-8") as fh:
            for role, line in self.logview._buffer:
                fh.write(f"{role:<5} {line}\n")
        self.say(f"log written to {p}")

    # ------------------------------------------------------------------
    # Preflight
    # ------------------------------------------------------------------
    def _preflight_loop(self) -> None:
        self._refresh_preflight()
        self.after(PREFLIGHT_EVERY_MS, self._preflight_loop)

    def _refresh_preflight(self) -> None:
        """One read. The timer owns the repeat -- F5 used to start a SECOND
        chain, so every press doubled the polling rate for the session."""
        url, key = self.v["control"].get().strip(), self.v["key"].get().strip()
        # One key. `/factory/preflight` sits on the AGENT guard precisely so
        # this window does not have to hold the dashboard key as well -- that
        # one can halt the fleet and reset the database.
        if url and key:
            self.work(lambda: {"pf": sys_.api(url, key, "/factory/preflight",
                                              timeout=8),
                               "md": sys_.api(url, key, "/factory/mandate",
                                              timeout=8)},
                      self._got_preflight)
        else:
            self._draw_verdict(None, why="no dashboard URL or master key yet")

    def _got_preflight(self, r: dict) -> None:
        pf = (r or {}).get("pf") or {}
        md = ((r or {}).get("md") or {}).get("mandate")
        if md:
            self.mandate = md
            self._describe_modes()
        self.preflight = pf if pf.get("rows") else {}
        why = pf.get("detail") or pf.get("error") or pf.get("_http") or ""
        if pf.get("_http") == 401:
            why = ("the dashboard key is missing or wrong — paste it on the "
                   "Control host page")
        self._draw_verdict(self.preflight or None, why=why)

    def _draw_verdict(self, pf: dict | None, why: object = "") -> None:
        """The headline, and the rows under it.

        When the control host cannot be read this falls back to what the window
        knows by itself and SAYS SO, rather than going blank -- a blank health
        panel reads as healthy, which is the failure mode that costs money.
        """
        if pf and pf.get("rows"):
            rows = pf["rows"]
            bad = [r for r in rows if r["state"] == "bad"]
            warn = [r for r in rows if r["state"] == "warn"]
            if bad:
                self.verdict.set("bad",
                                 f"{len(bad)} thing{'s' if len(bad) > 1 else ''} "
                                 f"would stop the next trade being hedged",
                                 bad[0]["label"] + " — " + str(bad[0]["detail"]),
                                 _clock())
            elif warn:
                self.verdict.set("warn", "Hedged, with caveats",
                                 "; ".join(f"{w['label']}: {w['detail']}"
                                           for w in warn[:2]), _clock())
            else:
                self.verdict.set("ok", "The next prop trade will be hedged",
                                 self._mandate_line(), _clock())
            self.pf_list.set(rows)
            self.pf_hint.configure(text="live, from the control host")
            self._set_page_state("cockpit", pf.get("state", "idle"))
        else:
            rows = self._local_rows()
            note = (str(why) if why else "the control host did not answer")
            worst = _worst(rows)
            self.verdict.set(
                worst if worst != "ok" else "warn",
                "Cannot confirm the hedge is armed",
                f"Preflight is unavailable — {note}. These are only the checks "
                f"this window can make by itself.", _clock())
            self.pf_list.set(rows)
            self.pf_hint.configure(text="local only — control host unreachable")
            self._set_page_state("cockpit", "warn")

    def _mandate_line(self) -> str:
        md = self.mandate
        if not md:
            return ""
        return (f"lineage {md['lineage_id']} · {md['stage']} · "
                f"K {md['k_per_percent']:.2f} · "
                f"{md.get('lots_per_prop_lot', 0):.4f} hedge lots per prop lot")

    def _local_rows(self) -> list[dict]:
        rows = []
        for name, agent, _w in self._all_agents():
            rows.append({
                "state": "ok" if agent.running else "bad",
                "label": f"{name} agent",
                "detail": (f"running · {agent.uptime}" if agent.running
                           else agent.last_exit or "not started"),
                "fix": "" if agent.running else "start it from the sidebar"})
        saved = all(a.cfg.exists() for _n, a, _w in self._all_agents())
        rows.append({"state": "ok" if saved and not self.dirty else "bad",
                     "label": "configuration",
                     "detail": "saved" if saved and not self.dirty else
                               ("unsaved changes" if saved else "never saved"),
                     "fix": "" if saved and not self.dirty else "press Save"})
        if not self.has_hedge:
            return rows                 # arming belongs to the hedge's machine
        rows.append({"state": "warn" if not self.execute else "ok",
                     "label": "arming",
                     "detail": {"shadow": "SHADOW — nothing reaches a broker",
                                "confirm": "each hedge waits for a click",
                                "live": "live"}[self.arming.value]})
        return rows

    # ------------------------------------------------------------------
    # Running
    # ------------------------------------------------------------------
    def _start(self, agent: sys_.Agent) -> bool:
        if not agent.cfg.exists():
            messagebox.showerror("No configuration",
                                 "Save the configuration first.")
            self.show("control")
            return False
        if self.dirty and not messagebox.askyesno(
                "Unsaved changes",
                "There are unsaved changes. Starting now runs the PREVIOUS "
                "configuration — the one on disk, not the one on screen.\n\n"
                "Start anyway?"):
            return False
        agent.start()
        self.say(f"{agent.role} starting…")
        return True

    def _start_both(self) -> None:
        """Every prop account and the hedge, together.

        **THE HEDGE BINDS FIRST AND THAT ORDER IS LOAD-BEARING** -- it is
        the consumer, and a prop role posting to a port nothing is
        listening on spends its first seconds retrying. With several prop
        accounts that is several roles retrying at once.
        """
        if self._running():
            left = self._stop_all()
            self.say("all agents stopped" if not left else
                     f"COULD NOT STOP: {', '.join(a.tag for a in left)}")
            return
        # On a prop-only machine there is no hedge to bind first, and
        # waiting for one that cannot start would stop the prop roles
        # starting at all.
        if (not self.has_hedge) or self._start(self.hedge_agent):
            for n in self.slots:
                if n not in self.prop_agents:
                    self.prop_agents[n] = sys_.make_agent(
                        "prop", sys_.prop_config(n), self.logq)
                self._start(self.prop_agents[n])
        self.show("logs")

    # ------------------------------------------------------------------
    # Saving
    # ------------------------------------------------------------------
    def _touched(self, _name: str) -> None:
        if getattr(self, "_loading", False):
            return
        self.dirty = True
        self._draw_dirty()

    def _draw_dirty(self) -> None:
        # Packed right to left, so they have to be laid out in that order for
        # the strip to READ left to right: "unsaved changes  Discard  Save".
        self.dirty_label.pack_forget()
        self.discard_btn.pack_forget()
        if self.dirty:
            self.dirty_label.configure(text="● unsaved changes")
            self.save_btn.set_kind("primary")
            self.discard_btn.pack(side="right", padx=(0, GAP))
            self.dirty_label.pack(side="right", padx=GAP)
        else:
            self.dirty_label.configure(text="")
            self.save_btn.set_kind("quiet")

    def _save(self) -> None:
        for f in self.fields.values():
            f.clear_bad()
        values = {k: v.get() for k, v in self.v.items()}
        missing = sys_.missing_fields(values,
                                      has_hedge=self.has_hedge)
        if missing:
            for key, _lbl in missing:
                if key in self.fields:
                    self.fields[key].mark_bad()
            key = missing[0][0]
            self.show("prop" if key.startswith("p_") else "hedge")
            if key in self.fields:
                self.fields[key].focus()
            self.say("cannot save — " +
                     ", ".join(lbl for _k, lbl in missing) + " still empty")
            return

        self._stash_slot()
        if (why := sys_.slot_conflict(
                {n: (self.slot_values.get(n)
                     or (sys_.read_configs(n) or {}).get("values") or {})
                 for n in self.slots},
                values if self.has_hedge else None)):
            self.show("prop")
            self.say("cannot save — " + why)
            messagebox.showerror("Cannot save", why)
            return

        # **EVERY ACCOUNT, NOT JUST THE ONE ON SCREEN.** The fields show
        # one at a time; the file set has to describe all of them, or
        # switching tabs and pressing Save would quietly drop whichever
        # was not selected. The hedge is written once, with the first.
        self._stash_slot()
        for i, n in enumerate(self.slots):
            per = dict(values)
            per.update(self.slot_values.get(n)
                       or self._slot_from_disk(n))
            sys_.write_configs(per, slot=n, prop_only=(i > 0),
                               execute=self.execute, confirm=self.confirm,
                               local=self.local)
        # A BLANK box leaves the stored value alone -- it means "unchanged",
        # never "erase it", or re-saving after opening the window would wipe
        # the passwords it did not display.
        sys_.store_secret("PH_MASTER_KEY", values["key"])
        sys_.store_secret("PH_HEDGE_PASSWORD", values["h_pass"])
        # One variable per account, matching the `password_env` each
        # config names -- a shared one would make the last account saved
        # the password every agent tries.
        for n in self.slots:
            per = dict(values)
            per.update(self.slot_values.get(n) or {})
            sys_.store_secret(sys_.prop_password_env(n), per.get("p_pass", ""))
        for n in self.slots:
            per = dict(values)
            per.update(self.slot_values.get(n) or {})
            sys_.remember(per, self.winfo_geometry(), slot=n)
        self.dirty = False
        self._draw_dirty()
        self.say(f"saved · {len(self.slots)} prop account(s) and the hedge "
                 f"written to agents\\, secrets stored in your user "
                 f"environment")
        self._refresh_preflight()

    def _load(self) -> None:
        self._loading = True
        try:
            # The secrets are not in .setup.json and never will be -- they live
            # in the user environment. Reading them back means they are typed
            # once rather than once per launch, and an empty box now honestly
            # means "nothing is stored" instead of "not reloaded".
            for name, var in (("PH_MASTER_KEY", "key"),
                              (sys_.prop_password_env(self.slot), "p_pass"),
                              ("PH_HEDGE_PASSWORD", "h_pass")):
                if (value := sys_.stored_secret(name)):
                    self.v[var].set(value)
                    os.environ[name] = value

            disk = sys_.read_configs(self.slot)
            for k, val in disk["values"].items():
                if k in self.v:
                    self.v[k].set(val)
            # Seed the selected account's memory from what was just put in
            # the boxes, so switching away and back does not re-read the
            # file over an edit that has not been saved yet.
            self.slot_values[self.slot] = {
                k: self.v[k].get() for k in self.SLOT_FIELDS}
            self.execute = disk["execute"]
            self.confirm = disk["confirm"]
            self.local = disk["local"]
            self.arming.set("shadow" if not self.execute else
                            ("confirm" if self.confirm else "live"))
            self.transport.set("direct" if self.local else "http")
            self._describe_modes()
            if disk["geometry"]:
                try:
                    self.geometry(disk["geometry"])
                except tk.TclError:
                    self.geometry(self._fit(1180, 820))
            else:
                self.geometry(self._fit(1180, 820))
        finally:
            self._loading = False
        self.dirty = False
        self._draw_dirty()

    # ------------------------------------------------------------------
    # Loops
    # ------------------------------------------------------------------
    #: Log lines accepted per pass. The window redraws between passes, so an
    #: agent that has gone wrong and is printing as fast as it can cannot hold
    #: this callback -- and therefore the whole UI thread -- indefinitely. At
    #: 120ms a pass this still carries four thousand lines a second, which is
    #: far more than any healthy agent produces; the rest simply waits in the
    #: queue and arrives next pass. Nothing is dropped: the log is the only
    #: evidence when something goes wrong.
    LOG_PER_PASS = 500

    def _drain(self) -> None:
        batch = []
        for _ in range(self.LOG_PER_PASS):
            try:
                batch.append(self.logq.get_nowait())
            except queue.Empty:
                break
        if batch:
            self.logview.extend(batch)
        while True:
            try:
                then, result, was_busy = self.jobq.get_nowait()
            except queue.Empty:
                break
            if was_busy:
                self.busy = max(0, self.busy - 1)
                if not self.busy:
                    self.say("ready")
            if then is not None:
                try:
                    then(result)
                except Exception as exc:          # never kill the loop
                    self.say(f"{type(exc).__name__}: {exc}")
        self.after(120, self._drain)

    def _tick(self) -> None:
        running = len(self._running())
        want = len(self._all_agents())
        for role, row in self.agent_rows.items():
            agent: sys_.Agent = row["agent"]
            alive = agent.running
            row["dot"].set("ok" if alive else
                           ("bad" if agent.last_exit.startswith("exited")
                            else "idle"))
            row["state"].configure(
                text=(f"running · {agent.uptime}" if alive
                      else agent.last_exit or "stopped"),
                fg=OK if alive else (BAD if agent.last_exit.startswith("exited")
                                     else FAINT))
            row["start"].configure(state="disabled" if alive else "normal")
            row["stop"].configure(state="normal" if alive else "disabled")

        both = running >= want
        self.run_btn.configure(text=("Stop all agents" if running else "Start all agents"))
        self.run_btn.set_kind("danger" if running else "primary")
        self.run_note.configure(
            text="all running" if both else
                 (f"{running} of {want} running" if running else
                  "nothing is watching the prop account"))
        self.dots["logs"].set("ok" if both else
                              ("warn" if running else "idle"))

        pf_state = self.page_state["cockpit"]
        self.head_dot.set(pf_state)
        self.head_text.configure(
            text={"ok": "armed", "warn": "check preflight",
                  "bad": "not hedging", "idle": "starting…"}[pf_state],
            fg=STATE_COLOUR.get(pf_state, DIM))
        self.after(500, self._tick)

    def _set_page_state(self, key: str, state: str) -> None:
        self.page_state[key] = state
        self.dots[key].set(state)

    # ------------------------------------------------------------------
    def _close(self) -> None:
        live = self._running()
        if live and not messagebox.askyesno(
                "Agents are running",
                f"Stop {len(live)} agent{'s' if len(live) > 1 else ''} and "
                f"close?\n\nAny live hedges keep their "
                "mirrored SL/TP and will still exit where the prop trade "
                "does — but nothing will be watching them."):
            return
        try:
            sys_.remember({k: v.get() for k, v in self.v.items()},
                          self.winfo_geometry(), slot=self.slot)
        except Exception:
            pass
        left = self._stop_all()
        if left and not messagebox.askyesno(
                "Still running",
                f"Could not stop: {', '.join(a.tag for a in left)}.\n\n"
                f"Close anyway and leave running?"):
            return
        self.destroy()


def _worst(rows: list[dict]) -> str:
    states = {r.get("state") for r in rows}
    return "bad" if "bad" in states else ("warn" if "warn" in states else "ok")


def _clock() -> str:
    return time.strftime("%H:%M:%S")


def main() -> int:
    App().mainloop()
    return 0
