"""Draw the Funding Factory icon, the same mark the window wears.

    python ops/make_icon.py

Two bars -- the prop leg and its mirror -- on the app's own surface colour.
`gui/app.py::_icon` paints the same thing into the taskbar at runtime; this
writes it to a .ico so the DESKTOP SHORTCUT has it too, because a shortcut
carrying the generic batch-file icon is one nobody can find at a glance.

Regenerate after changing the palette in `gui/theme.py`. Pillow is a dev-time
dependency only: the result is committed, and neither agent nor window needs it.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

# gui/theme.py. Kept as literals rather than imported, because importing the
# theme pulls in tkinter and a DPI call, and this script has no window.
SURFACE = "#151A21"
ACCENT = "#4C8DFF"       # the prop leg
OK = "#35C77D"           # and its mirror
LINE = "#262E3A"

OUT = Path(__file__).resolve().parents[1] / "desktop" / "factory.ico"
SIZES = (16, 24, 32, 48, 64, 128, 256)


def draw(px: int) -> Image.Image:
    """One square of the mark, at any size. Everything scales off `px`."""
    # Drawn at 4x and reduced, so the rounded corners and bar edges are smooth
    # at 16px instead of stair-stepped.
    s = px * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    radius = int(s * 0.22)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=radius, fill=SURFACE,
                        outline=LINE, width=max(1, s // 64))

    # Two bars, same proportions as the in-app mark: 8/32 wide, 22/32 tall,
    # starting at 5/32 and 19/32.
    top, bottom = s * 5 // 32, s * 27 // 32
    bar = max(2, s * 8 // 32)
    gap = int(bar * 0.35)
    for x0, colour in ((s * 5 // 32, ACCENT), (s * 19 // 32, OK)):
        d.rounded_rectangle((x0, top, x0 + bar, bottom),
                            radius=gap, fill=colour)

    return img.resize((px, px), Image.LANCZOS)


def main() -> int:
    # Pillow DOWNSAMPLES the image it is given to each requested size, so it has
    # to be handed the largest one. Passing the 16px frame first wrote a 554-byte
    # file containing nothing but a 16px icon, and Windows then scaled that up
    # for the desktop.
    draw(max(SIZES)).save(OUT, format="ICO",
                          sizes=[(n, n) for n in SIZES])
    print(f"wrote {OUT}  ({OUT.stat().st_size:,} bytes, "
          f"{len(SIZES)} sizes: {', '.join(str(n) for n in SIZES)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
