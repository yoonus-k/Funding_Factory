"""Design tokens, and the one place tkinter is told about them.

A dark, flat, bordered surface language. No gradients and no fake rounded
corners -- tk cannot round a corner without drawing the whole widget on a
canvas, and a bad rounded corner reads worse than a clean square one.

Three rules the rest of the package depends on:

* **Colour means one thing.** `OK`/`WARN`/`BAD` are the entire status
  vocabulary, used identically by preflight rows, probe results, agent cards
  and the nav dots. `ACCENT` means "this is the action", and is used nowhere
  decorative.
* **Spacing is a 4px grid.** `PAD` is the unit; every gap is a multiple.
* **ttk is only for the widgets we cannot replace** -- scrollbars, the
  combobox popdown. Everything else is plain `tk`, because `tk` honours
  `bg`/`fg` on Windows and ttk's native themes ignore them.
"""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

# ---------------------------------------------------------------------------
# DPI
# ---------------------------------------------------------------------------
#
# Tk 8.6 is not DPI aware, so on a 125% display Windows renders the window at
# 96dpi and then BITMAP-STRETCHES it. Every edge and every glyph goes soft --
# which is most of why a tk window reads as cheap next to anything native, and
# no amount of palette fixes it. Declaring awareness makes Tk draw at the real
# resolution; the scale factor then has to be applied by us, to the fonts (via
# `tk scaling`, in install()) and to every pixel constant below.
#
# This runs at IMPORT, before any widget exists, because a widget resolves its
# options once and a constant imported by value cannot be changed afterwards.


def _dpi_scale() -> float:
    try:
        import ctypes
    except ImportError:
        return 1.0
    try:                                    # per-monitor would need Tk's help
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            return 1.0
    try:
        dpi = ctypes.windll.user32.GetDpiForSystem()
    except (AttributeError, OSError):
        dpi = 96
    return max(1.0, min(3.0, dpi / 96.0))


SCALE = _dpi_scale()


def px(n: float) -> int:
    """A pixel constant, in real pixels on this display."""
    return int(round(n * SCALE))

# ---------------------------------------------------------------------------
# Colour
# ---------------------------------------------------------------------------

BG = "#0E1116"          # the window
SURFACE = "#151A21"     # a card
RAISED = "#1B222B"      # an input, a hover
SUNKEN = "#0A0D11"      # the log, the one place that should read as a hole
LINE = "#262E3A"        # 1px borders
LINE_SOFT = "#1E2530"   # separators inside a card

TEXT = "#E6EAF0"
DIM = "#97A3B4"         # labels, secondary values
FAINT = "#6B7888"       # hints, timestamps

ACCENT = "#4C8DFF"
ACCENT_HI = "#6BA2FF"
ACCENT_DIM = "#1E3357"  # accent at card weight, for a selected segment

OK = "#35C77D"
WARN = "#F5B544"
BAD = "#FF5F57"

STATE_COLOUR = {"ok": OK, "warn": WARN, "bad": BAD, "idle": FAINT}
STATE_MARK = {"ok": "✓", "warn": "!", "bad": "✗", "idle": "·"}

# ---------------------------------------------------------------------------
# Spacing
# ---------------------------------------------------------------------------

PAD = px(4)
GAP = px(8)              # between controls
GUTTER = px(16)          # card padding
SECTION = px(24)         # between cards

LABEL_W = px(140)        # form labels, so every page lines up on one column
LABEL_CH = 20            # ...measured in characters, because that is what tk
                         # takes; a scaled pixel width divided by a guessed
                         # character width is how label columns drift apart
SIDEBAR_W = px(212)

# ---------------------------------------------------------------------------
# Type
# ---------------------------------------------------------------------------

#: filled by install(); a dict so callers can write FONT["body"].
FONT: dict[str, tkfont.Font] = {}


def _family(root: tk.Misc, *names: str) -> str:
    have = set(tkfont.families(root))
    for n in names:
        if n in have:
            return n
    return "TkDefaultFont"


def install(root: tk.Misc) -> None:
    """Build the font ladder and restyle the handful of ttk widgets we keep.

    Must run before any widget is created, because tk resolves a widget's
    options once, at creation.
    """
    ui = _family(root, "Segoe UI Variable Text", "Segoe UI", "Helvetica Neue")
    mono = _family(root, "Cascadia Mono", "Consolas", "DejaVu Sans Mono", "Courier New")

    FONT.update(
        display=tkfont.Font(family=ui, size=17, weight="bold"),
        title=tkfont.Font(family=ui, size=12, weight="bold"),
        head=tkfont.Font(family=ui, size=10, weight="bold"),
        body=tkfont.Font(family=ui, size=10),
        bodyb=tkfont.Font(family=ui, size=10, weight="bold"),
        small=tkfont.Font(family=ui, size=9),
        tiny=tkfont.Font(family=ui, size=8),
        mono=tkfont.Font(family=mono, size=9),
        monob=tkfont.Font(family=mono, size=9, weight="bold"),
        # The status mark. Its own font so the tick, the bang and the cross
        # share a width and the detail column does not shuffle sideways.
        mark=tkfont.Font(family=mono, size=10, weight="bold"),
    )

    # Fonts are sized in points; `tk scaling` is what turns a point into a
    # pixel. Setting it from the real DPI is the other half of _dpi_scale().
    try:
        root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72.0)
    except tk.TclError:
        pass

    root.configure(bg=BG)
    root.option_add("*background", BG)
    root.option_add("*foreground", TEXT)
    root.option_add("*Font", FONT["body"])
    # The combobox popdown and tk.Menu are toplevels we do not own; these are
    # the only way to colour them.
    for pattern, value in (
            ("*TCombobox*Listbox.background", RAISED),
            ("*TCombobox*Listbox.foreground", TEXT),
            ("*TCombobox*Listbox.selectBackground", ACCENT),
            ("*TCombobox*Listbox.selectForeground", "#FFFFFF"),
            ("*Menu.background", RAISED),
            ("*Menu.foreground", TEXT),
            ("*Menu.activeBackground", ACCENT),
            ("*Menu.activeForeground", "#FFFFFF"),
            ("*Menu.relief", "flat"),
            ("*Menu.borderWidth", 0),
            ("*Menu.activeBorderWidth", 0)):
        root.option_add(pattern, value)

    st = ttk.Style(root)
    # clam is the only bundled theme that honours background on every element;
    # vista and winnative draw from the OS and ignore us.
    st.theme_use("clam")
    st.configure("TFrame", background=BG)
    # clam draws a 3D bevel out of `lightcolor`/`darkcolor`, and those default
    # to near-white. Setting background alone leaves a pale raised scrollbar
    # sitting in the dark -- the one widget that still looked like 1998.
    for orient in ("Vertical", "Horizontal"):
        st.configure(f"{orient}.TScrollbar", background=LINE, troughcolor=BG,
                     bordercolor=BG, arrowcolor=FAINT, lightcolor=LINE,
                     darkcolor=LINE, relief="flat", borderwidth=0,
                     arrowsize=px(12), width=px(11))
        st.map(f"{orient}.TScrollbar",
               background=[("pressed", ACCENT), ("active", "#3A4553")],
               lightcolor=[("pressed", ACCENT), ("active", "#3A4553")],
               darkcolor=[("pressed", ACCENT), ("active", "#3A4553")],
               arrowcolor=[("active", TEXT)])
