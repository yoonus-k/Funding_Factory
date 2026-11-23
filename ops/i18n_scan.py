#!/usr/bin/env python3
"""What the dashboard says in English, and what the Arabic file has no word for.

**"NOT EVERYTHING IS TRANSLATED" IS NOT ACTIONABLE AND THIS MAKES IT SO.** The
dictionary is keyed by the English source string, which is what makes a partial
one safe to ship -- a missing entry renders in English rather than as
`factory.tab.now`. The cost of that design is that nothing anywhere says which
strings are missing, so coverage drifts down a few words at a time and nobody
notices for a month. That is exactly how it reached 40%.

This reads the page the way the translator in `dashboard.js` does and reports
the gap:

  * TEXT NODES in `index.html`, under the same rules `translateTree` applies --
    skipped inside `<td>`, `<script>`, `<style>`, and skipped when the string
    carries a digit, because every figure on this page is data.
  * THE THREE ATTRIBUTES the walk also translates: `title`, `placeholder` and
    `aria-label`. On this page `title` carries most of the explanation, so
    leaving them out would report a coverage figure that is not the one a
    reader experiences.
  * UI STRINGS BUILT IN JAVASCRIPT, from the handful of call shapes that are
    always a label: a card title, a stat caption, a `<th>`, a toast. This part
    is deliberately narrow. A regex over an 8,200-line script will either miss
    things or sweep up every SQL fragment and CSS class in it, and a coverage
    number inflated by noise is worse than one that admits its scope -- so it
    reports what it scanned and what it skipped.

    The exact figure for the rendered page comes from `checks/pagerender.js`,
    which runs every renderer in Arabic against real payloads. This tool is for
    working through the list; that one is for the number that gates a release.

Usage
-----
    python ops/i18n_scan.py                 # report
    python ops/i18n_scan.py --write         # seed the missing keys into ar.json
    python ops/i18n_scan.py --lang ar       # (the only language so far)

`--write` seeds a missing key with its own English text, which is a NO-OP at
runtime -- `translateTree` only replaces a node when the dictionary has an
entry, and an entry equal to its key changes nothing. The point is that the
file then lists every string that exists, so translating is editing values
rather than hunting for keys. `checks/pagerender.js` reports those
same-as-English entries so they cannot be mistaken for finished work.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "tradesync" / "live" / "web"
PAGE = WEB / "index.html"
SCRIPT = WEB / "js" / "dashboard.js"

#: Mirrors `translateTree`'s own refusals. A string with a digit in it is a
#: figure, and a figure is data; a `<td>` is a value, not a label.
HAS_DIGIT = re.compile(r"\d")
HAS_LATIN = re.compile(r"[A-Za-z]")
#: A template hole, a stray brace, an entity: all signs that what was matched
#: is a fragment of markup rather than a sentence somebody reads.
NOT_A_PHRASE = re.compile(r"[{}<>$]|&[a-z]+;")

ATTRS = ("title", "placeholder", "aria-label")

#: The JS call shapes that are always a label. Each group 1 is the string.
JS_LABELS = (
    # fCard('Hedge ratio', ...) / card('Flow', ...) / spec('Stage', ...)
    re.compile(r"\b(?:fCard|card|spec|specCard)\(\s*'([^'\\]{2,60})'"),
    # stat(value, 'caption')
    re.compile(r"\bstat\([^,]+,\s*'([^'\\]{2,40})'"),
    # toast('...', 'good')
    re.compile(r"\btoast\(\s*'([^'\\]{2,80})'"),
    # <th>label</th> inside a template literal
    re.compile(r"<th[^>]*>([^<>{}$]{2,40})</th>"),
    # section and detail headings written from JS
    re.compile(r'class="(?:detail-head|section-title|panel-title|metric-title)"[^>]*>'
               r"([^<>{}$]{2,60})<"),
)


def clean(text: str) -> str:
    return " ".join(text.split())


def translatable(text: str) -> bool:
    text = clean(text)
    if len(text) < 2:
        return False
    if HAS_DIGIT.search(text) or NOT_A_PHRASE.search(text):
        return False
    return bool(HAS_LATIN.search(text))


def from_page(html: str) -> dict[str, str]:
    """Every string the walk would offer the dictionary, and where it is."""
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    html = re.sub(r"<script.*?</script>", "", html, flags=re.S)
    html = re.sub(r"<style.*?</style>", "", html, flags=re.S)
    # `<td>` is skipped by the walk, so it is skipped here or the gap reads
    # bigger than it is.
    html = re.sub(r"<td[^>]*>.*?</td>", "<td></td>", html, flags=re.S)

    found: dict[str, str] = {}
    for match in re.finditer(r">([^<]+)<", html):
        text = clean(match.group(1))
        if translatable(text):
            found.setdefault(text, "index.html text")
    for attr in ATTRS:
        for match in re.finditer(attr + r'="([^"]+)"', html):
            text = clean(match.group(1))
            if translatable(text):
                found.setdefault(text, f"index.html {attr}")
    return found


def from_script(js: str) -> dict[str, str]:
    """Label-shaped literals only. See the module docstring on why narrow."""
    # The dictionary itself lives in a JSON file now, but comments in here
    # quote plenty of English; only the call shapes above are read.
    found: dict[str, str] = {}
    for pattern in JS_LABELS:
        for match in pattern.finditer(js):
            text = clean(match.group(1))
            if translatable(text):
                found.setdefault(text, "dashboard.js label")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lang", default="ar")
    parser.add_argument("--write", action="store_true",
                        help="seed missing keys into the dictionary, English "
                             "as their own value")
    parser.add_argument("--limit", type=int, default=40,
                        help="how many missing strings to print")
    args = parser.parse_args()

    path = WEB / "i18n" / f"{args.lang}.json"
    if not path.exists():
        print(f"no dictionary at {path}")
        return 1
    dictionary = json.loads(path.read_text(encoding="utf-8"))

    # **SOME STRINGS MUST NOT BE TRANSLATED, AND COUNTING THEM AS MISSING
    # MAKES THE COVERAGE FIGURE A LIE.** `i18n/ignore.json` says which and
    # why: sentence fragments the walk sees because prose is split by an
    # inline tag, and identifiers that would be wrong in any language. They
    # come out of the denominator, not just out of the list, or coverage
    # could never reach 100% and would stop being something to aim at.
    ignore_path = WEB / "i18n" / "ignore.json"
    ignored: set[str] = set()
    if ignore_path.exists():
        blob = json.loads(ignore_path.read_text(encoding="utf-8"))
        for group, items in blob.items():
            if not group.startswith("_"):
                ignored.update(items)

    strings = from_page(PAGE.read_text(encoding="utf-8"))
    strings.update(from_script(SCRIPT.read_text(encoding="utf-8")))
    strings = {k: v for k, v in strings.items() if k not in ignored}

    missing = {k: v for k, v in strings.items() if k not in dictionary}
    untranslated = [k for k, v in dictionary.items() if k == v]
    total = len(strings)
    covered = total - len(missing)
    pct = 100.0 * covered / total if total else 100.0

    out = sys.stdout
    out.reconfigure(encoding="utf-8", errors="replace")
    print(f"dictionary        {path.relative_to(ROOT)}  ({len(dictionary)} entries)")
    print(f"strings scanned   {total}")
    print(f"covered           {covered}  ({pct:.1f}%)")
    print(f"missing           {len(missing)}")
    if untranslated:
        print(f"seeded, not yet translated   {len(untranslated)}")
    if ignored:
        print(f"deliberately untranslated    {len(ignored)}  (i18n/ignore.json)")
    stale = sorted(k for k in dictionary if k in ignored)
    if stale:
        print(f"\nIN THE DICTIONARY AND ON THE IGNORE LIST -- remove {len(stale)}:")
        for key in stale[:10]:
            print(f"  {key!r}")
    print()
    for key in sorted(missing)[: args.limit]:
        print(f"  [{missing[key]}] {key}")
    if len(missing) > args.limit:
        print(f"  ... and {len(missing) - args.limit} more")

    if args.write and missing:
        dictionary.update({k: k for k in missing})
        path.write_text(
            json.dumps(dictionary, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8")
        print(f"\nseeded {len(missing)} key(s) into {path.relative_to(ROOT)} "
              f"with their English text -- a no-op at runtime, so the page is "
              f"unchanged until the values are filled in.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
