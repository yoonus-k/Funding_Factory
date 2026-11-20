"""Where the control centre's page lives, in one place.

**IT USED TO BE ONE FILE AND FOUR READERS EACH KNEW THAT.** `dashboard.html`
carried 2,882 lines of CSS and 7,761 of JavaScript inline, so `checks/css.py`
sliced `<style>...</style>` out of it, `controlcheck` ran two regexes over
`<script>` blocks, and `pagerender.js` evaluated the concatenation. Splitting
the page into `index.html` + `css/` + `js/` would have broken all four
silently -- the regexes still match, they just match nothing, and a stylesheet
check with no stylesheet PASSES.

So the layout is stated once, here, and the readers ask. A future split into
more files changes this module and nothing else.
"""

from __future__ import annotations

from pathlib import Path

import tradesync as _ts

WEB = Path(_ts.__file__).resolve().parent / "live" / "web"
INDEX = WEB / "index.html"
CSS = WEB / "css" / "dashboard.css"
JS = WEB / "js" / "dashboard.js"


def html() -> str:
    """The shell: markup, the pre-paint theme script, and the asset tags."""
    return INDEX.read_text(encoding="utf-8")


def stylesheet() -> str:
    """Every rule the page loads."""
    return CSS.read_text(encoding="utf-8")


def script() -> str:
    """Every line of script the page runs, in load order.

    The inline blocks come first because that is where they sit in the shell --
    the theme is set before the first paint on purpose, and a check that read
    the external file alone would miss it entirely.
    """
    import re
    inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                        html(), re.S)
    return "\n".join([*inline, JS.read_text(encoding="utf-8")])
