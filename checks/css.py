"""checks/css.py — the stylesheet's own invariants.

**A CSS CUSTOM PROPERTY FAILS SILENTLY, AND THAT IS THE WHOLE REASON THIS FILE
EXISTS.** There is no error, no console warning and no visual hint that
anything is wrong with the rule itself: an undeclared or self-referential
`var()` is invalid at computed-value time, so the declaration is simply
discarded and the property falls back to `inherit`. A border vanishes. A label
turns the colour of the text above it. The page still renders, still passes
every server-side check, and still looks broadly right in a screenshot taken
from the theme that happens to work.

27 Oct 2026: tokenising the palette inserted the token block BEFORE running the
literal-to-token substitution, so the substitution rewrote the new declarations
into `--good: var(--good)`. Twenty-eight custom properties named themselves.
Every rule using one of them lost its value, the page title disappeared, panel
borders went, and it shipped -- because nothing in this repo reads the
stylesheet and the only way to see it was to open the page in the theme that
broke.

So: three invariants, each of which that incident would have failed.

    1. no custom property may reference itself
    2. every `var(--x)` without a fallback must be declared
    3. every themed token must exist in BOTH themes

The third is what stops a light theme shipping with a dark-only token in it --
the same bug one layer along, where the value is valid and simply never
changes.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_root))
sys.path.insert(0, str(_root / "src"))

# The package directory, found through the import. Counting levels from this
# file encodes the repo layout, which is exactly what broke when the packages
# moved under src/.
import tradesync as _ts
PKG = Path(_ts.__file__).resolve().parent

# The page is three files now; `checks/page.py` is the one place that knows
# which. Slicing <style> out of the HTML would still "work" here -- it would
# find nothing, and a stylesheet check with no stylesheet PASSES.
from checks import page as _page

#: Tokens that are deliberately theme-independent. A font stack does not have a
#: light variant, and pretending it might would make rule 3 noise.
# Tokens with no light counterpart BY DESIGN. Geometry is not a colour: the
# header is 58px tall and the rail 216px wide in both themes, so demanding a
# light variant would be demanding a duplicate that can only ever drift.
THEME_FREE = {"--font-family", "--hdr-h", "--rail-w"}

failures: list[str] = []


def check(label: str, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}: {got!r}"
          + ("" if ok else f"  (want {want!r})"))
    if not ok:
        failures.append(label)


def _block(css: str, pattern: str) -> dict[str, str]:
    """Every declaration under rules matching `pattern`, as {token: value}.

    **IT USED TO READ ONE RULE, AND THE PAGE HAS MORE THAN ONE.** The old
    body was a single `re.search` for a block closing with a newline and
    eight spaces, so it found the first MULTI-LINE `:root` and nothing else.
    The layout tokens are declared compactly beside the rules that use them,

        :root { --hdr-h:58px; }
        :root { --rail-w:216px; }
        :root.rail-collapsed { --rail-w:62px; }

    and all three were invisible to it. Check 3 then reported `--hdr-h` and
    `--rail-w` as read-but-never-declared -- a FALSE alarm against a page
    that is correct. A stylesheet check that cries wolf is one nobody reads,
    which is how 28 self-referential tokens shipped in the first place.

    `finditer` takes both shapes, and a later rule wins, as the cascade does.
    """
    found: dict[str, str] = {}
    for m in re.finditer(pattern + r"\s*\{(.*?)\}", css, re.S):
        found.update({k: v.strip() for k, v in
                      re.findall(r"(--[a-z0-9-]+)\s*:([^;]*);", m.group(1))})
    return found

def main() -> int:
    css = _page.stylesheet()

    dark = _block(css, r":root(?!\[)")
    light = _block(css, r':root\[data-theme="light"\]')
    print(f"\n1. the palette: {len(dark)} tokens dark, {len(light)} light")
    check("the dark theme declares a palette", len(dark) > 40, True)
    check("...and the light theme answers it", len(light) > 40, True)

    # -- 1. nothing names itself ---------------------------------------------
    #
    # `--good: var(--good)` is not a fallback to some earlier value. There is
    # no earlier value; a custom property cannot refer to its own cascade.
    print("\n2. no property references itself")
    circular = sorted(t for t, v in list(dark.items()) + list(light.items())
                      if f"var({t})" in v)
    check("no token is defined as itself", circular, [])

    # -- 2. every var() resolves ---------------------------------------------
    #
    # Only those WITHOUT a fallback: `var(--mono, monospace)` is a deliberate
    # optional, and demanding a declaration for it would be demanding a token
    # nobody wants.
    print("\n3. every var() without a fallback is declared")
    used = set(re.findall(r"var\((--[a-z0-9-]+)\s*\)", css))
    undeclared = sorted(used - set(dark))
    check("no rule reads a token that does not exist", undeclared, [])

    # -- 3. a theme is not half a theme --------------------------------------
    print("\n4. every token the page uses exists in both themes")
    themed = (used & set(dark)) - THEME_FREE
    only_dark = sorted(themed - set(light))
    check("no token is dark-only", only_dark, [])
    stray = sorted(set(light) - set(dark))
    check("...and none is light-only", stray, [])

    # -- 4. the toggle is wired ----------------------------------------------
    #
    # Cheap, and it is the difference between a theme that exists and one that
    # can be reached. The <head> script matters as much as the button: set from
    # the end of the body it works and flashes the wrong theme on every load.
    print("\n5. the toggle")
    full = _page.html()
    # The theme is set before the first paint, so that script stays INLINE in
    # the shell -- the stylesheet moved out from under it, so there is no
    # <style> to cut at any more. The shell is all head and markup now.
    head = full[:full.index("</head>")]
    check("the theme is set before the first paint",
          "dataset.theme" in head, True)
    check("a stored choice outranks the OS",
          "localStorage.getItem('tradesync-theme')" in head, True)
    check("the button exists", full.count('id="theme-switch"'), 1)
    # The BUTTON is in the shell and its LISTENER is in the script, so these
    # two checks now read two different files -- which is the split working,
    # not an inconvenience. Asking the shell for the listener would have found
    # nothing and reported the toggle as dead.
    check("...and is wired", 'getElementById("theme-switch").addEventListener'
          in _page.script(), True)
    check("color-scheme is declared for both",
          css.count("color-scheme:"), 2)

    print("\n" + "=" * 60)
    if failures:
        print(f"{len(failures)} STYLESHEET CHECK(S) FAILED")
        for f in failures:
            print("  -", f)
        return 1
    print("ALL STYLESHEET CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
