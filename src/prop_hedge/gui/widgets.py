"""The widget kit.

Small composed widgets that `pack` their own children, rather than one large
hand-numbered `grid`. The old window kept `grid(row=N)` numbers by hand across
a hundred lines, and inserting one row into the Mode box put two widgets in the
same cell -- the layout bug that is the reason this file exists.

Everything here is plain `tk`. On Windows, `tk` honours `bg`/`fg`/`relief` and
the native ttk themes do not, so a themed look means owning the drawing. The
only ttk left in the package is the scrollbar and the combobox popdown.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable, Iterable, Sequence

from .theme import (px, LABEL_CH, ACCENT, ACCENT_DIM, ACCENT_HI, BG, DIM, FAINT, FONT, GAP,
                    GUTTER, LABEL_W, LINE, LINE_SOFT, OK, PAD, RAISED,
                    STATE_COLOUR, STATE_MARK, SUNKEN, SURFACE, TEXT, WARN)


# ---------------------------------------------------------------------------
# Primitives
# ---------------------------------------------------------------------------

def hline(parent: tk.Misc, colour: str = LINE_SOFT, pady: int = 0) -> tk.Frame:
    f = tk.Frame(parent, bg=colour, height=1)
    f.pack(fill="x", pady=pady)
    return f


def label(parent: tk.Misc, text: str = "", *, font: str = "body",
          fg: str = TEXT, bg: str | None = None, wrap: int = 0,
          **kw) -> tk.Label:
    return tk.Label(parent, text=text, font=FONT[font], fg=fg,
                    bg=bg or parent["bg"], wraplength=wrap,
                    justify="left", anchor="w", **kw)


def para(parent: tk.Misc, text: str = "", *, slack: int = 0, font: str = "small",
         fg: str = FAINT, bg: str | None = None, **kw) -> tk.Label:
    """A paragraph that wraps to whatever width it is given.

    `wraplength` is a fixed pixel count, so a constant chosen for one window
    size clips at another -- and at 125% display scaling it clips at EVERY
    size, which is how the account pages came to end sentences mid-word. This
    binds the parent's width instead. The parent must be one whose width does
    not depend on this label (a `fill="x"` row), or the two argue forever.
    """
    lbl = label(parent, text, font=font, fg=fg, bg=bg, **kw)

    def resize(event) -> None:
        want = max(px(160), event.width - slack)
        if abs(int(lbl.cget("wraplength") or 0) - want) > 4:
            lbl.configure(wraplength=want)

    parent.bind("<Configure>", resize, add="+")
    return lbl


class Button(tk.Button):
    """Flat, hover-lit, three weights.

    `primary` is the one action a screen wants you to take; there is at most
    one per screen. `danger` is for the irreversible ones. Everything else is
    `ghost`.
    """

    KINDS = {
        "primary": (ACCENT, "#FFFFFF", ACCENT_HI),
        "ghost": (RAISED, TEXT, "#242D38"),
        "quiet": (SURFACE, DIM, RAISED),
        "danger": ("#3A1D1F", "#FF8A84", "#4A2326"),
    }

    def __init__(self, parent: tk.Misc, text: str, command: Callable | None = None,
                 *, kind: str = "ghost", small: bool = False, width: int = 0,
                 **kw):
        self._bg, fg, self._hover = self.KINDS[kind]
        super().__init__(
            parent, text=text, command=command, bg=self._bg, fg=fg,
            activebackground=self._hover, activeforeground=fg,
            font=FONT["small" if small else "body"], relief="flat", bd=0,
            highlightthickness=0, cursor="hand2",
            padx=GAP if small else GUTTER - PAD,
            pady=PAD if small else PAD + 2,
            disabledforeground=FAINT,
            **({"width": width} if width else {}), **kw)
        self.bind("<Enter>", lambda _e: self["state"] == "normal"
                  and self.configure(bg=self._hover))
        self.bind("<Leave>", lambda _e: self.configure(bg=self._bg))

    def set_kind(self, kind: str) -> None:
        self._bg, fg, self._hover = self.KINDS[kind]
        self.configure(bg=self._bg, fg=fg, activebackground=self._hover,
                       activeforeground=fg)


class Dot(tk.Label):
    """The status vocabulary, as four pixels. Same four states everywhere."""

    def __init__(self, parent: tk.Misc, state: str = "idle", size: str = "body"):
        super().__init__(parent, text="●", font=FONT[size],
                         fg=STATE_COLOUR[state], bg=parent["bg"])
        self.state = state

    def set(self, state: str) -> None:
        self.state = state
        self.configure(fg=STATE_COLOUR.get(state, FAINT))


# ---------------------------------------------------------------------------
# Containers
# ---------------------------------------------------------------------------

class Card(tk.Frame):
    """A bordered surface with an optional head. Content goes in `.body`.

    The border is a 1px frame with the card packed inside it, because tk has
    no per-side border and `highlightthickness` draws on all four.
    """

    def __init__(self, parent: tk.Misc, title: str = "", hint: str = "",
                 *, accent: str = "", pad: int = GUTTER):
        super().__init__(parent, bg=LINE, padx=1, pady=1)
        self.inner = tk.Frame(self, bg=SURFACE)
        self.inner.pack(fill="both", expand=True)
        self.accent_bar = None
        if accent:
            self.accent_bar = tk.Frame(self.inner, bg=accent, width=px(3))
            self.accent_bar.pack(side="left", fill="y")
        wrap = tk.Frame(self.inner, bg=SURFACE)
        wrap.pack(fill="both", expand=True)

        self.head = None
        if title:
            self.head = tk.Frame(wrap, bg=SURFACE)
            self.head.pack(fill="x", padx=pad, pady=(pad, 0))
            self.title_label = label(self.head, title, font="head", bg=SURFACE)
            self.title_label.pack(side="left")
            self.hint_label = label(self.head, hint, font="small", fg=FAINT,
                                    bg=SURFACE)
            self.hint_label.pack(side="right")
        self.body = tk.Frame(wrap, bg=SURFACE)
        self.body.pack(fill="both", expand=True, padx=pad,
                       pady=(GAP if title else pad, pad))

    def set_accent(self, colour: str) -> None:
        if self.accent_bar is not None:
            self.accent_bar.configure(bg=colour)


class ScrollPage(tk.Frame):
    """A vertically scrolling page. Content goes in `.body`.

    The wheel is bound on enter and released on leave rather than globally --
    a `bind_all` that outlives the page scrolls whichever page is showing.
    """

    def __init__(self, parent: tk.Misc):
        super().__init__(parent, bg=BG)
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.body = tk.Frame(self.canvas, bg=BG)
        self._win = self.canvas.create_window((0, 0), window=self.body,
                                              anchor="nw")
        self.body.bind("<Configure>", lambda _e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            self._win, width=e.width))
        self.bind("<Enter>", lambda _e: self.canvas.bind_all(
            "<MouseWheel>", self._wheel))
        self.bind("<Leave>", lambda _e: self.canvas.unbind_all("<MouseWheel>"))

    def _wheel(self, event) -> None:
        if self.canvas.bbox("all") and \
                self.canvas.bbox("all")[3] > self.canvas.winfo_height():
            self.canvas.yview_scroll(-int(event.delta / 120), "units")


# ---------------------------------------------------------------------------
# Form
# ---------------------------------------------------------------------------

def _is_text(w) -> bool:
    return isinstance(w, tk.Text)


def _locked(w) -> bool:
    return str(w.cget("state")) in ("disabled", "readonly")


def edit(w, what: str) -> None:
    """Copy, cut, paste or select-all on one box.

    Ours rather than Tk's, for two reasons. Tk binds the LETTER, so Ctrl+V
    under an Arabic (or any non-Latin) layout is Ctrl+<another letter> and
    does nothing. And a pasted login or password arrives with the newline or
    space it was copied with, which a one-line box shows as nothing at all.
    """
    if what == "all":
        if _is_text(w):
            w.tag_add("sel", "1.0", "end-1c")
        else:
            w.select_range(0, "end")
            w.icursor("end")
        return
    if what in ("copy", "cut"):
        try:
            got = (w.get("sel.first", "sel.last") if _is_text(w)
                   else w.selection_get() if w.selection_present() else "")
        except tk.TclError:
            got = ""
        # A hidden password is not handed back out of the box.
        if not got or (not _is_text(w) and w.cget("show")):
            return
        w.clipboard_clear()
        w.clipboard_append(got)
        if what == "cut" and not _locked(w):
            w.delete("sel.first", "sel.last")
        return
    if what == "paste" and not _locked(w):
        try:
            got = w.clipboard_get()
        except tk.TclError:
            return                        # empty, or not text
        if not _is_text(w):
            got = "".join(got.splitlines()).strip()
        try:
            w.delete("sel.first", "sel.last")
        except tk.TclError:
            pass
        w.insert("insert", got)


#: Windows virtual-key codes: the KEY, whatever letter is printed on it.
_KEYS = {65: "all", 67: "copy", 86: "paste", 88: "cut"}
_CHARS = {"\x01": "all", "\x03": "copy", "\x16": "paste", "\x18": "cut"}


def _on_key(e):
    if int(e.state) & 0x20000:            # Alt held: AltGr, not Ctrl
        return None
    what = _CHARS.get(e.char) or _KEYS.get(e.keycode)
    if what is None:
        return None
    edit(e.widget, what)
    return "break"


def _on_menu(e):
    w = e.widget
    w.focus_set()
    m = tk.Menu(w, tearoff=0)
    ro = _locked(w)
    for text, what, off in (("Cut", "cut", ro), ("Copy", "copy", False),
                            ("Paste", "paste", ro), ("Select all", "all", False)):
        m.add_command(label=text, command=lambda k=what: edit(w, k),
                      state="disabled" if off else "normal")
    try:
        m.tk_popup(e.x_root, e.y_root)
    finally:
        m.grab_release()
    return "break"


def install_clipboard(root: tk.Misc) -> None:
    """Copy and paste in every box this window has or will have."""
    for cls in ("Entry", "Text"):
        for seq in ("<Control-KeyPress>", "<<Paste>>", "<<Copy>>", "<<Cut>>"):
            fn = _on_key if seq.startswith("<Control") else (
                lambda e, k=seq.strip("<>").lower(): (edit(e.widget, k),
                                                      "break")[1])
            root.bind_class(cls, seq, fn)
        root.bind_class(cls, "<Button-3>", _on_menu)


class Field(tk.Frame):
    """Label, entry, optional reveal, optional trailing buttons.

    The focus ring is the border frame recoloured. tk has no focus ring of its
    own and the dotted default is invisible on a dark background, so without
    this you cannot tell which box you are typing in.
    """

    def __init__(self, parent: tk.Misc, text: str, var: tk.StringVar, *,
                 secret: bool = False, width: int = 0, hint: str = "",
                 trailing: Sequence[tuple[str, Callable]] = ()):
        super().__init__(parent, bg=parent["bg"])
        self.var, self.secret = var, secret

        row = tk.Frame(self, bg=self["bg"])
        row.pack(fill="x")
        # A fixed character width, not a pixel width: it is what makes every
        # field on every page share one left edge without a grid.
        self.label = label(row, text, font="body", fg=DIM, bg=self["bg"],
                           width=LABEL_CH)
        self.label.pack(side="left", anchor="w")

        self.ring = tk.Frame(row, bg=LINE, padx=1, pady=1)
        self.ring.pack(side="left", fill="x", expand=True)
        self.entry = tk.Entry(
            self.ring, textvariable=var, bg=RAISED, fg=TEXT, relief="flat",
            bd=0, highlightthickness=0, insertbackground=ACCENT,
            font=FONT["body"], show="•" if secret else "",
            selectbackground=ACCENT_DIM, selectforeground=TEXT,
            disabledbackground=SURFACE, disabledforeground=FAINT,
            **({"width": width} if width else {}))
        self.entry.pack(fill="x", expand=True, ipady=px(5), padx=GAP, pady=1)
        self.entry.bind("<FocusIn>", lambda _e: self._ring(ACCENT))
        self.entry.bind("<FocusOut>", lambda _e: self._ring(LINE))

        if secret:
            self._eye = Button(row, "\U0001f441", self._toggle, kind="quiet",
                               small=True)
            self._eye.pack(side="left", padx=(PAD, 0))
        for caption, cmd in trailing:
            Button(row, caption, cmd, kind="ghost", small=True)\
                .pack(side="left", padx=(PAD, 0))

        self.hint = None
        if hint:
            self.hint = para(self, hint, slack=LABEL_W + GAP, bg=self["bg"])
            self.hint.pack(fill="x", padx=(LABEL_W, 0), pady=(PAD, 0))

    def _ring(self, colour: str) -> None:
        # A field marked bad keeps its red ring until it is edited, so losing
        # focus does not hide the thing that stopped the save.
        if getattr(self, "_bad", False) and colour == LINE:
            colour = STATE_COLOUR["bad"]
        self.ring.configure(bg=colour)

    def _toggle(self) -> None:
        shown = self.entry.cget("show") == ""
        self.entry.configure(show="•" if shown else "")

    def mark_bad(self, why: str = "") -> None:
        self._bad = True
        self.ring.configure(bg=STATE_COLOUR["bad"])
        if why and self.hint is not None:
            self.hint.configure(text=why, fg=STATE_COLOUR["bad"])

    def clear_bad(self) -> None:
        self._bad = False
        self.ring.configure(bg=LINE)

    def focus(self) -> None:          # type: ignore[override]
        self.entry.focus_set()


class Segmented(tk.Frame):
    """One control for one n-state choice.

    Two checkboxes for three states is how `execute`/`require_confirm` came to
    have a fourth combination that means nothing, and how "why do I have to
    approve each hedge" became a question with no answer on screen.
    """

    def __init__(self, parent: tk.Misc, options: Sequence[tuple[str, str]],
                 value: str, command: Callable[[str], None] | None = None):
        super().__init__(parent, bg=LINE, padx=1, pady=1)
        self.command, self.value = command, value
        self.buttons: dict[str, tk.Label] = {}
        strip = tk.Frame(self, bg=RAISED)
        strip.pack()
        for i, (key, caption) in enumerate(options):
            if i:
                tk.Frame(strip, bg=LINE, width=px(1)).pack(side="left", fill="y")
            b = tk.Label(strip, text=caption, font=FONT["body"], bg=RAISED,
                         fg=DIM, padx=GUTTER, pady=PAD + 2, cursor="hand2")
            b.pack(side="left")
            b.bind("<Button-1>", lambda _e, k=key: self.set(k, notify=True))
            b.bind("<Enter>", lambda _e, k=key: self._hover(k, True))
            b.bind("<Leave>", lambda _e, k=key: self._hover(k, False))
            self.buttons[key] = b
        self.set(value)

    def _hover(self, key: str, on: bool) -> None:
        if key != self.value:
            self.buttons[key].configure(bg="#232B35" if on else RAISED)

    def set(self, key: str, *, notify: bool = False) -> None:
        if key not in self.buttons:
            return
        self.value = key
        for k, b in self.buttons.items():
            on = k == key
            b.configure(bg=ACCENT if on else RAISED,
                        fg="#FFFFFF" if on else DIM,
                        font=FONT["bodyb" if on else "body"])
        if notify and self.command:
            self.command(key)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

class ResultList(tk.Frame):
    """The one way this window reports a list of facts.

    Preflight rows, probe results, save validation -- all the same shape, so
    the vocabulary is learned once: a mark, a label, a value, and when it
    fails, the fix rather than the symptom.
    """

    def __init__(self, parent: tk.Misc, bg: str = SURFACE):
        super().__init__(parent, bg=bg)
        self._bg = bg
        self._empty = label(self, "nothing to report yet", font="small",
                            fg=FAINT, bg=bg)
        self._empty.pack(anchor="w")
        self._rows: list[tk.Frame] = []

    def clear(self) -> None:
        for r in self._rows:
            r.destroy()
        self._rows.clear()

    def set(self, rows: Iterable[dict], empty: str = "nothing to report yet") -> None:
        self.clear()
        rows = list(rows)
        self._empty.configure(text=empty)
        self._empty.pack_forget()
        if not rows:
            self._empty.pack(anchor="w")
            return
        for i, r in enumerate(rows):
            self._rows.append(self._row(r, first=i == 0))

    def _row(self, r: dict, first: bool) -> tk.Frame:
        state = r.get("state", "idle")
        holder = tk.Frame(self, bg=self._bg)
        holder.pack(fill="x")
        if not first:
            tk.Frame(holder, bg=LINE_SOFT, height=1).pack(fill="x")
        line = tk.Frame(holder, bg=self._bg)
        line.pack(fill="x", pady=PAD + 1)
        tk.Label(line, text=STATE_MARK.get(state, "·"), font=FONT["mark"],
                 fg=STATE_COLOUR.get(state, FAINT), bg=self._bg,
                 width=2).pack(side="left")
        label(line, r.get("label", ""), font="body", fg=DIM, bg=self._bg)\
            .pack(side="left", padx=(0, GAP))
        para(line, str(r.get("detail", "")), slack=px(190), font="body",
             fg=STATE_COLOUR["bad"] if state == "bad" else TEXT,
             bg=self._bg).pack(side="left", fill="x", expand=True)
        if r.get("fix"):
            para(holder, "→ " + r["fix"], slack=px(40), fg=WARN,
                 bg=self._bg).pack(fill="x", padx=(px(28), 0), pady=(0, PAD + 1))
        return holder


class Verdict(tk.Frame):
    """The headline. One sentence, in the colour of the answer.

    This is the question the operator actually has -- *will the next prop trade
    be hedged* -- and until now the window could not answer it at all.
    """

    def __init__(self, parent: tk.Misc):
        super().__init__(parent, bg=LINE, padx=1, pady=1)
        self.inner = tk.Frame(self, bg=SURFACE)
        self.inner.pack(fill="both", expand=True)
        self.bar = tk.Frame(self.inner, bg=FAINT, width=4)
        self.bar.pack(side="left", fill="y")
        box = tk.Frame(self.inner, bg=SURFACE)
        box.pack(fill="both", expand=True, padx=GUTTER + PAD, pady=GUTTER)

        top = tk.Frame(box, bg=SURFACE)
        top.pack(fill="x")
        self.dot = Dot(top, "idle", size="title")
        self.dot.configure(bg=SURFACE)
        self.dot.pack(side="left", padx=(0, GAP))
        self.headline = label(top, "checking…", font="display", bg=SURFACE)
        self.headline.pack(side="left")
        self.stamp = label(top, "", font="small", fg=FAINT, bg=SURFACE)
        self.stamp.pack(side="right")
        self.detail = para(box, "", font="body", fg=DIM, bg=SURFACE)
        self.detail.pack(fill="x", pady=(PAD, 0))

    def set(self, state: str, headline: str, detail: str = "",
            stamp: str = "") -> None:
        colour = STATE_COLOUR.get(state, FAINT)
        self.bar.configure(bg=colour)
        self.dot.set(state)
        self.headline.configure(text=headline, fg=colour)
        self.detail.configure(text=detail)
        self.stamp.configure(text=stamp)


class LogView(tk.Frame):
    """The agents' output, with the things you need when it goes wrong.

    Filter, colour by level, search, pause, copy, save. It was a black box
    with no scrollback management; a long session grew it without bound and
    the only evidence of a problem was the least usable surface in the window.
    """

    MAX_LINES = 4000
    #: Overshoot before trimming. Trimming to the line costs a full redraw PER
    #: LINE once the buffer is full -- four thousand Text inserts to add one.
    #: At twenty lines a second that is eighty thousand inserts a second, and
    #: on 18 Oct it is what turned a noisy agent into a frozen window. Trimming
    #: in blocks makes the redraw amortised: one per TRIM, not one per line.
    TRIM = 500

    def __init__(self, parent: tk.Misc):
        super().__init__(parent, bg=BG)
        self.role = tk.StringVar(value="all")
        self.follow = True
        self._buffer: list[tuple[str, str]] = []
        self.query = tk.StringVar()

        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", pady=(0, GAP))
        self.filter = Segmented(
            bar, [("all", "Both"), ("prop", "Prop"), ("hedge", "Hedge")],
            "all", lambda _k: self.redraw())
        self.filter.pack(side="left")

        label(bar, "🔍", font="small", fg=FAINT)            .pack(side="left", padx=(GAP + PAD, PAD))
        ring = tk.Frame(bar, bg=LINE, padx=1, pady=1)
        ring.pack(side="left")
        e = tk.Entry(ring, textvariable=self.query, bg=RAISED, fg=TEXT,
                     relief="flat", bd=0, highlightthickness=0, width=24,
                     insertbackground=ACCENT, font=FONT["body"])
        e.pack(ipady=px(4), padx=GAP, pady=1)
        e.bind("<FocusIn>", lambda _ev: ring.configure(bg=ACCENT))
        e.bind("<FocusOut>", lambda _ev: ring.configure(bg=LINE))
        self.query.trace_add("write", lambda *_a: self.redraw())

        self.pause_btn = Button(bar, "Pause", self._toggle_follow, kind="ghost",
                                small=True)
        self.pause_btn.pack(side="right")
        Button(bar, "Clear", self.clear, kind="quiet", small=True)\
            .pack(side="right", padx=PAD)
        Button(bar, "Copy", self.copy, kind="quiet", small=True)\
            .pack(side="right", padx=(0, PAD))

        holder = tk.Frame(self, bg=LINE, padx=1, pady=1)
        holder.pack(fill="both", expand=True)
        self.text = tk.Text(holder, bg=SUNKEN, fg=DIM, relief="flat", bd=0,
                            highlightthickness=0, wrap="none",
                            font=FONT["mono"], padx=GAP + PAD, pady=GAP,
                            insertbackground=ACCENT, selectbackground=ACCENT_DIM)
        bar2 = ttk.Scrollbar(holder, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=bar2.set, state="disabled")
        bar2.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        for tag, colour in (("bad", STATE_COLOUR["bad"]), ("warn", WARN),
                            ("ok", OK), ("dim", FAINT), ("role", ACCENT)):
            self.text.tag_configure(tag, foreground=colour)

    # -- api ---------------------------------------------------------------
    def append(self, role: str, line: str) -> None:
        self._buffer.append((role, line))
        if len(self._buffer) > self.MAX_LINES + self.TRIM:
            del self._buffer[:len(self._buffer) - self.MAX_LINES]
            self.redraw()
            return
        if self._shows(role, line):
            self._write(role, line)

    def extend(self, lines) -> None:
        """A batch of lines, scrolled once.

        `append` moves the view to the end after every line, which makes Tk
        recompute it. One line at a time that is invisible; five hundred of
        them inside a single UI callback, with no repaint in between, is a
        window that stops answering. Written with following off, moved once
        at the end.
        """
        was, self.follow = self.follow, False
        try:
            for role, line in lines:
                self.append(role, line)
        finally:
            self.follow = was
        if self.follow:
            self.text.see("end")

    def clear(self) -> None:
        self._buffer.clear()
        self.redraw()

    def copy(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.text.get("1.0", "end-1c"))

    def redraw(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")
        for role, line in self._buffer:
            if self._shows(role, line):
                self._write(role, line)

    # -- internals ---------------------------------------------------------
    def _toggle_follow(self) -> None:
        self.follow = not self.follow
        self.pause_btn.configure(text="Pause" if self.follow else "Follow")
        if self.follow:
            self.text.see("end")

    def _shows(self, role: str, line: str) -> bool:
        if self.filter.value != "all" and not role.startswith(
                self.filter.value):
            return False
        q = self.query.get().strip().lower()
        return not q or q in line.lower() or q in role

    @staticmethod
    def _tag(line: str) -> str:
        low = line.lower()
        if any(w in low for w in ("error", "traceback", "refus", "failed",
                                 "cannot", "blocked")):
            return "bad"
        if any(w in low for w in ("warn", "stale", "retry", "expired",
                                  "unreachable")):
            return "warn"
        if any(w in low for w in ("placed", "started", "connected", "ok ")):
            return "ok"
        return "dim"

    def _write(self, role: str, line: str) -> None:
        self.text.configure(state="normal")
        self.text.insert("end", f"{role:<5} ", "role")
        self.text.insert("end", line + "\n", self._tag(line))
        self.text.configure(state="disabled")
        if self.follow:
            self.text.see("end")
