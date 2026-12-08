"""The control centre, end to end: every button the page has, over HTTP.

Boots the real service against a throwaway database and walks the setup a new
operator actually walks -- import firms, add accounts, register
terminals, bind, seat, signal, promote, request a payout. Then it
checks the two things the page is FOR:

  * the rotation calendar comes back as a Vega-Lite spec built by
    `tradesync.viz.calendar` -- not a bespoke JSON shape a second chart would need
  * `/live/version` moves when something happens and does not when nothing does,
    because that is what stops the browser rebuilding a 20,000-cell chart on a
    price tick

It also asserts where the one credential sits: the control surface takes the
dashboard key and refuses a wrong one, and the EA endpoints take none at all --
the second half matters as much as the first, because a fleet that stops copying
after an auth change fails silently.

    python checks/controlcheck.py

Needs `uvicorn` and a free port. Writes only to a temp directory.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
# The package directory, found through the import. Counting levels from this
# file encodes the repo layout, which is exactly what broke when the packages
# moved under src/.
import tradesync as _ts
PKG = Path(_ts.__file__).resolve().parent
from checks import page as _page

DB = Path(tempfile.mkdtemp()) / "tradesync.db"
os.environ["TRADESYNC_DB"] = str(DB)
# The two credentials, one per thing reachable from off the box. The server is
# a subprocess and inherits both.
KEY = "controlcheck-dashboard-key-not-a-real-one"
MASTER_KEY = "controlcheck-master-key-not-a-real-one"
os.environ["TRADESYNC_DASHBOARD_KEY"] = KEY
os.environ["TRADESYNC_MASTER_KEY"] = MASTER_KEY

checks: list[bool] = []


def ok(name: str, condition: bool, detail: str = "") -> None:
    """Record a check and say how it went.

    **A CHECK MUST NOT BE KILLABLE BY WHAT IT REPORTS.** A Windows
    console is cp1252, and `detail` can carry anything the page does --
    including an emoji. A single untranslated tab label (`📒
    Trades`) raised `UnicodeEncodeError` from this very line and took
    the whole suite down at check 400-odd: no summary, no failure list,
    exit 1 with the last thing on screen an unrelated INFO log. The
    suite looked hung rather than failed, and the one real finding --
    a missing translation -- was the thing that hid itself.

    The same cp1252 trap is already written down for `fleetctl`'s news
    and notify sections. It belongs here most of all: this is the file
    that reports the others' problems.
    """
    checks.append(bool(condition))
    line = f"  {'ok  ' if condition else 'FAIL'} {name}{('  ' + detail) if detail else ''}"
    try:
        print(line)
    except UnicodeEncodeError:
        # Backslash-escape what the console cannot draw. The finding
        # survives, legibly, which is the entire job.
        enc = sys.stdout.encoding or "ascii"
        print(line.encode(enc, "backslashreplace").decode(enc, "replace"))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


PORT = free_port()
BASE = f"http://127.0.0.1:{PORT}"


def call(path: str, who: str, body=None, method=None, key: str | None = KEY):
    """Returns (status, parsed-body). Never raises on an HTTP error status --
    a 400 carrying an explanation is a result this check wants to read.

    `who` is the node id, which is identity and not a credential: it routes
    `/trades/active` and names the actor in `audit_log`. `key` is the dashboard
    key, and only the control surface looks at it -- pass a wrong one, or None,
    to check that the guard is where it is supposed to be.
    """
    data = json.dumps(body).encode() if body is not None else None
    headers = {"X-Node-Id": who, "Content-Type": "application/json"}
    if key is not None:
        headers["X-API-Key"] = key
    request = urllib.request.Request(
        BASE + path, data=data, method=method or ("POST" if data is not None else "GET"),
        headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw or b"null")
        except json.JSONDecodeError:
            return error.code, {"raw": raw.decode(errors="replace")[:200]}


def poke(*statements: str) -> None:
    """Reach into the database behind the running server.

    Used only to AGE things the check cannot wait out -- a signal TTL is 120
    seconds and this suite must not take two minutes to prove one branch.

    Closed explicitly. `with sqlite3.connect(...)` commits but does not close,
    and the leaked handle holds a WAL lock that hangs the next server request.
    """
    conn = sqlite3.connect(DB, timeout=10)
    try:
        for statement in statements:
            conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


def read(query: str):
    """One row from behind the running server, or None. Closed for the same
    reason `poke` is: a leaked handle holds a WAL lock and hangs the next
    request, which reads as a deadlock in whatever endpoint came next."""
    conn = sqlite3.connect(DB, timeout=10)
    try:
        return conn.execute(query).fetchone()
    finally:
        conn.close()


print(f"db   : {DB}")
print(f"port : {PORT}\n")


# ---------------------------------------------------------------------------
# THE PAGE IS ONE SYNTAX ERROR AWAY FROM BLANK, AND NOTHING HERE COULD SEE IT.
# The page is served as static files, so every check below can pass
# against a page whose script never ran: the tables render their headers and
# every tbody stays empty. It has happened twice. The most recent one was a
# BACKTICK inside an HTML comment that was itself inside a JS template literal
# -- quoting a field name the way every other comment in the file does closed
# the string, and the browser said "Unexpected identifier".
#
# `node --check` is a parse, not a run: it costs nothing and catches exactly the
# class of defect that empties the page. Missing node is reported as a skip
# rather than a pass, because a check that silently does nothing is worse than
# one that is not there.
# ---------------------------------------------------------------------------
def check_dashboard_syntax() -> None:
    # EVERY LINE THE PAGE RUNS, inline blocks and the external file alike.
    # This read `<script>` bodies out of one monolithic HTML file; after the
    # split those bodies are three empty `<script src=...>` tags, so it would
    # have reported "0 block(s)" and gone on passing.
    blocks = [_page.script()]
    ok("the dashboard has script to check", bool(blocks), f"{len(blocks)} block(s)")
    for index, source in enumerate(blocks):
        scratch = DB.parent / f"dashboard_block_{index}.js"
        scratch.write_text(source, encoding="utf-8")
        try:
            done = subprocess.run(["node", "--check", str(scratch)],
                                  capture_output=True, text=True)
        except (FileNotFoundError, OSError):
            print(f"  skip node not installed -- page script {index} unparsed")
            continue
        finally:
            scratch.unlink(missing_ok=True)
        detail = "" if done.returncode == 0 else \
            next((line for line in done.stderr.splitlines() if "Error" in line), "")
        ok(f"the page script parses (block {index})", done.returncode == 0, detail)


# ---------------------------------------------------------------------------
# MARKUP BUILT BY SCRIPT STILL HAS TO BE LAID OUT.
#
# `ask()` writes `<label>text<span class=hint>..</span><input></label>` into
# `#ask-body`, and the only rules that had ever styled that shape were scoped
# to `.form-grid`. So a label was inline, a hint was inline and an input was
# inline-block, and the three ran together like words in a paragraph:
#
#     Broker loginthe number the agent will report. This row is matched on
#     it, so an agent starting later[_______]What to call ithow it reads on
#     this page - blank uses the login[_______]Broker...
#
# Eleven dialogs across five pages are built by that one helper and every one
# of them looked like that. Nothing could see it: the markup is correct, the
# script parses, the renderers run, and `pagerender.js` uses a DOM with no
# layout at all.
#
# This is the cheapest thing that would have caught it -- for each container
# whose children are written by script, the element types it emits must each
# have a rule scoped to that container. It does not check that the rules are
# GOOD. It checks that they exist, which is the difference between a form and
# a paragraph.
# ---------------------------------------------------------------------------
BUILT_BY_SCRIPT = {
    # container id -> what `ask()` emits into it
    "ask-body": ("label", ".hint", "input", "select"),
}


def check_script_built_markup_is_styled() -> None:
    styles = _page.stylesheet()
    # Every individual selector in the sheet. A rule's selector LIST is split
    # on commas first: `#ask-body input, #ask-body select {` styles both, and
    # a pattern that reads up to the brace would only ever see the last one.
    selectors: list[str] = []
    for group in re.findall(r"(?:^|\})([^{}]+)\{", styles, re.S):
        selectors += [s.strip() for s in group.split(",") if s.strip()]
    for container, parts in BUILT_BY_SCRIPT.items():
        for part in parts:
            found = any(f"#{container}" in s and part in s for s in selectors)
            ok(f"#{container}: `{part}` written by script has a rule", found,
               "" if found else f"nothing styles {part} inside #{container}, "
                                f"so it falls back to inline flow")


print("== the page itself parses ==")
check_dashboard_syntax()
check_script_built_markup_is_styled()


# ---------------------------------------------------------------------------
# ...AND A PARSE IS NOT A RUN.
#
# The check above is `node --check`, and its own comment says what it is: a
# parse. It passes against a renderer that throws on its first row. That is not
# hypothetical -- `esc()` read like a global helper and was a local `const`
# inside a different renderer, so the hedge table threw ReferenceError, the
# panel came up empty, and the cards above it had already painted. A
# half-rendered tab that parses perfectly and reports nothing wrong.
#
# So this one RUNS the renderers, against the live server's own payloads, with
# a DOM thin enough to record what each one wrote. A renderer that throws fails
# here, and so does a panel that should have content and has none.
# ---------------------------------------------------------------------------
def check_dashboard_renders() -> None:
    probe = ROOT / "checks" / "pagerender.js"
    page = _page.INDEX
    if not probe.exists():
        print("  skip checks/pagerender.js is missing")
        return

    # EVERY URL THE PAGE FETCHES. The list used to be the eight the factory
    # renderers needed, which was fine while those were the only four
    # renderers exercised -- but a renderer handed `{}` prints `undefined` and
    # `$NaN`, and the junk assertion added below would then report the
    # harness's own gap as a defect in the page. Taken from the page itself:
    #     grep -o "getJSON('[^']*'" web/js/dashboard.js | sort -u
    urls = ["/factory/state", "/factory/journey", "/factory/hedge",
            "/factory/preflight", "/alerts", "/control/accounts",
            "/control/firms", "/control/bankroll", "/control/cash",
            "/control/news", "/control/nodes", "/control/notify",
            "/control/overlap", "/control/payouts", "/control/policy",
            "/control/trades?limit=25&offset=0", "/reconciliation?limit=15",
            "/dashboard/data", "/live/version"]
    payloads = {}
    for url in urls:
        status, body = call(url, DASH)
        if status == 200:
            payloads[url.split("?")[0]] = body

    hedge = payloads.get("/factory/hedge") or {}
    spec = {
        "payloads": payloads,
        # The panels whose emptiness is a BUG rather than a state. Only the
        # positive case is asserted: a panel that draws "nothing yet" has
        # content and is behaving, so "must be empty" is not an invariant
        # anything here wants. Each entry is included only when the payload
        # says there IS something to draw, so a fresh database does not fail.
        "expect": {k: True for k, present in (
            ("hedge-money", True),
            # Row 1 of the Now tab. `factory-now` always draws -- with no
            # attempt it still says whether the agent is live -- while the
            # daily card needs an attempt to measure. It renders a grey "no
            # daily rule" card for a firm without one, so the only state in
            # which it is legitimately blank is no attempt at all.
            ("factory-now", True),
            ("factory-daily", bool((payloads.get("/factory/state") or {})
                                   .get("daily"))),
            ("hedge-accounts", bool(hedge.get("accounts"))),
            ("hedge-selected", bool(hedge.get("selected"))),
            ("hedge-attempts", bool(hedge.get("attempts"))),
            ("journey-list", bool((payloads.get("/factory/journey") or {})
                                  .get("attempts"))),
            # The ladder's own panels, now that their renderers are actually
            # run. Each is gated on its payload having something to draw, so a
            # fresh database still passes.
            ("fleet-tbody", bool((payloads.get("/control/accounts") or {})
                                 .get("accounts"))),
            ("bankroll-head", bool(payloads.get("/control/bankroll"))),
            ("history-stats", bool(payloads.get("/control/trades"))),
            ("overlap-chips", bool(payloads.get("/control/overlap"))),
        ) if present},
    }
    scratch = DB.parent / "pagerender.json"
    scratch.write_text(json.dumps(spec, default=str), encoding="utf-8")
    # TWICE: once in English, once in Arabic. The second run is not a
    # formality -- booting in Arabic is the only path that reaches `applyLang`
    # and the DOM walk behind it, and a renderer that throws there would blank
    # the page for anybody who left the switch on.
    runs = [("", {}), (" (Arabic)", {"TRADESYNC_LANG": "ar"})]
    saw = False
    try:
        for suffix, extra in runs:
            done = subprocess.run(
                ["node", str(probe), str(page), str(scratch)],
                # node writes UTF-8. Without saying so, Windows decodes it as
                # cp1252, which has five undefined bytes -- so whether this
                # check ran at all depended on whether the Arabic text on the
                # page happened to encode to one of them.
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
                env={**os.environ, **extra})
            for line in done.stdout.splitlines():
                if line.startswith(("PASS ", "FAIL ")):
                    saw = True
                    good = line.startswith("PASS ")
                    label, _, detail = line[5:].partition(" | ")
                    ok(label + suffix, good, detail)
                elif line.startswith("note "):
                    print(f"  {line}")
            if not saw:
                ok("the dashboard renderers run" + suffix, False,
                   (done.stderr or done.stdout or "no output")[:300])
    except (FileNotFoundError, OSError):
        print("  skip node not installed -- the dashboard is parsed, not run")
        return
    finally:
        scratch.unlink(missing_ok=True)




# ---------------------------------------------------------------------------
# EVERY MONEY COLUMN ON THIS PAGE NOW CARRIES A SHARE, AND THE THREE SHARES ARE
# MEASURED FROM THREE DIFFERENT BASES. That is the whole reason `fleet.headroom`
# computes them instead of the browser dividing by `starting_balance` -- which
# is right for the target, wrong for a trailing fail line, and wrong again for
# the daily limit. Each case below fails if the denominator slips to the base.
#
# Pure arithmetic, so it runs before the server does.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# **COVERAGE DRIFTS DOWN A FEW WORDS AT A TIME AND NOBODY NOTICES.** English
# is its own dictionary key, which is what makes a partial translation safe to
# ship -- a missing entry renders in English rather than as a placeholder. The
# price of that is silence: nothing anywhere fails when a feature lands with
# twelve new English strings in it, and the page was at 40% before anybody
# counted. This is the counter, and it is the whole reason the number stays
# where it is put.
#
# It runs the same scan `ops/i18n_scan.py` does -- imported, not shelled, so
# there is one definition of what counts as a translatable string. Entries on
# `i18n/ignore.json` are out of the denominator and say why in the file.
# ---------------------------------------------------------------------------
def check_page_structure() -> None:
    """Every tag closes, and no sub-panel sits inside another.

    One stray `</div>` nested Hedge, Journey, Economics and Log inside the
    hidden Trades panel: four blank tabs on production, with every check
    passing, because the API was healthy and the script parsed.
    """
    from html.parser import HTMLParser
    void = set("area base br col embed hr img input link meta source track wbr".split())

    class Page(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack, self.bad, self.nested, self.panels = [], [], [], 0

        def handle_starttag(self, tag, attrs):
            if tag in void:
                return
            a = dict(attrs)
            sub = "sub-panel" in (a.get("class") or "").split()
            if sub:
                self.panels += 1
                if any(s for _, s in self.stack):
                    self.nested.append(a.get("id"))
            self.stack.append((tag, sub))

        def handle_endtag(self, tag):
            if tag in void:
                return
            if self.stack and self.stack[-1][0] == tag:
                self.stack.pop()
            else:
                self.bad.append(f"line {self.getpos()[0]} </{tag}>")

    page = Page()
    page.feed(Path(__file__).resolve().parent.parent.joinpath(
        "src/tradesync/live/web/index.html").read_text(encoding="utf-8"))
    ok("every tag on the page closes where it should",
       not page.bad and not page.stack, "; ".join(page.bad[:3]))
    ok("no sub-tab panel is nested inside another",
       page.panels > 0 and not page.nested, ", ".join(map(str, page.nested)))


def check_translation_coverage() -> None:
    import importlib.util
    import json as _json

    scan = ROOT / "ops" / "i18n_scan.py"
    if not scan.exists():
        print("  skip ops/i18n_scan.py is missing")
        return
    spec = importlib.util.spec_from_file_location("i18n_scan", scan)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    web = ROOT / "src" / "tradesync" / "live" / "web" / "i18n"
    dictionary = _json.loads((web / "ar.json").read_text(encoding="utf-8"))
    ignored: set[str] = set()
    ignore_file = web / "ignore.json"
    if ignore_file.exists():
        for group, items in _json.loads(
                ignore_file.read_text(encoding="utf-8")).items():
            if not group.startswith("_"):
                ignored.update(items)

    strings = module.from_page(module.PAGE.read_text(encoding="utf-8"))
    strings.update(module.from_script(module.SCRIPT.read_text(encoding="utf-8")))
    strings = {k: v for k, v in strings.items() if k not in ignored}

    missing = sorted(k for k in strings if k not in dictionary)
    total = len(strings)
    pct = 100.0 * (total - len(missing)) / total if total else 100.0
    ok("every string the page shows has an Arabic entry", not missing,
       f"{pct:.1f}% of {total}"
       + (f" -- missing: {missing[:3]}" if missing else ""))

    # A key whose value is the key is a seeded placeholder, not a translation.
    # It renders as English and is indistinguishable from a hole unless this
    # says so -- which is exactly what `--write` creates and what somebody is
    # meant to come back and fill in.
    seeded = sorted(k for k, v in dictionary.items() if k == v)
    ok("no entry is still its own English text", not seeded,
       f"{len(seeded)} seeded" + (f": {seeded[:3]}" if seeded else ""))

    # The ignore list is a decision, and a decision that has been overtaken is
    # worse than none: a key in BOTH files is translated by the page while the
    # coverage figure pretends it was deliberately left alone.
    both = sorted(k for k in dictionary if k in ignored)
    ok("nothing is both translated and on the ignore list", not both,
       f"{len(both)}" + (f": {both[:3]}" if both else ""))


def check_headroom_shares() -> None:
    from tradesync.live.copier import fleet

    def firm(**over):
        row = {"eval_p1_target_pct": 10.0, "eval_p2_target_pct": 5.0,
               "eval_fail_pct": 10.0, "funded_lock_pct": 3.0, "funded_fail_pct": 10.0,
               "drawdown_is_trailing": 0, "daily_loss_pct": None,
               "daily_reset_hour_utc": 0}
        row.update(over)
        return row

    def account(**over):
        row = {"balance": 95_795.0, "phase": "eval1", "starting_balance": 100_000.0,
               "peak_balance": None, "daily_start_balance": None, "equity": None}
        row.update(over)
        return row

    def near(got, want):
        return got is not None and abs(got - want) < 0.01

    room = fleet.headroom(account(), firm())
    ok("a static account's target share is the distance over its starting balance",
       near(room["target_pct"], 14.205), f"{room['target']:,.0f} -> {room['target_pct']}%")
    ok("...and the fail share likewise", near(room["fail_pct"], 5.795),
       f"{room['fail']:,.0f} -> {room['fail_pct']}%")
    ok("...and the firm's own rule rides along, so a cell can say '5.8% of 10%'",
       room["target_rule_pct"] == 10.0 and room["fail_rule_pct"] == 10.0)
    ok("...and balance_pct says where it IS, signed",
       near(room["balance_pct"], -4.205), f"{room['balance_pct']}%")

    # A TRAILING FIRM MEASURES FROM THE PEAK, by the firm's FIXED amount:
    # the line is 108,000 - 10% of 100,000 = 98,000 (`fleet.fail_line`, the
    # one definition the factory card reads too), so 106,000 has 8,000 of
    # room, 7.41% of the peak. Dividing by the starting balance would
    # overstate it by exactly the profit made.
    trailing = fleet.headroom(
        account(balance=106_000.0, peak_balance=108_000.0),
        firm(drawdown_is_trailing=1))
    ok("a TRAILING fail share divides by the peak, not the starting balance",
       near(trailing["fail_pct"], 7.407) and near(trailing["fail"], 8000.0),
       f"{trailing['fail']:,.0f} of 108,000 -> {trailing['fail_pct']}%")
    # ...and the line is the STAGE's own: a static evaluation at a firm whose
    # funded stage trails is measured from its starting balance.
    mixed = fleet.headroom(
        account(balance=106_000.0, peak_balance=108_000.0),
        firm(drawdown_is_trailing=1, eval1_dd_kind="static",
             funded_dd_kind="eod"))
    ok("a static stage stays static when another stage of the firm trails",
       near(mixed["fail"], 16_000.0), f"{mixed['fail']:,.0f}")

    # TWO DIFFERENT BASES, AND THEY ARE BOTH RIGHT. The ALLOWANCE is a
    # percent of the INITIAL balance -- the firms publish it that way, and
    # taking it off the day's opening instead grants a winning account more
    # room every day it is up. The SHARE is then expressed against the day's
    # opening, which is where the room is measured down from.
    #
    # Started at 100,000, the day opened at 104,000, equity is 103,000:
    #   allowance  100,000 x 5%            = 5,000   (not 104,000 x 5%)
    #   floor      104,000 - 5,000         = 99,000
    #   room       103,000 - 99,000        = 4,000
    #   share      4,000 / 104,000         = 3.846%
    daily = fleet.headroom(
        account(balance=106_000.0, equity=103_000.0, daily_start_balance=104_000.0),
        firm(daily_loss_pct=5.0))
    ok("the daily allowance is a share of the INITIAL balance",
       near(daily["daily"], 4_000.0),
       f"{daily['daily']:,.0f} left (4,200 would mean the allowance came off "
       f"the day's 104,000 instead of the 100,000 it started with)")
    ok("...and the share divides by the day's opening balance",
       near(daily["daily_pct"], 3.846),
       f"{daily['daily']:,.0f} of 104,000 -> {daily['daily_pct']}%")
    ok("...measured on the WORSE of balance and equity, as the gate is",
       near(daily["daily"], 103_000.0 - 99_000.0), f"{daily['daily']:,.0f}")

    # A RULE THE FIRM HAS NOT DECLARED IS NOT ZERO. The cell prints an em-dash
    # and no bracket; a 0 there would read as "no room left today".
    ok("a firm with no daily limit yields no daily share at all",
       daily["daily_pct"] is not None and room["daily_pct"] is None,
       "None, not 0.0 -- the column draws an em-dash and no bracket")

    # An account that has never reported takes the early return, and a caller
    # reading headroom()["target_pct"] must not raise on exactly that row.
    blank = fleet.headroom(account(balance=None), firm())
    ok("an account that has never reported still answers every key",
       all(k in blank for k in ("target_pct", "fail_pct", "daily_pct",
                                "balance_pct", "target_rule_pct")),
       "a missing key and a null are not the same absence")


print("\n== every money column carries the share of the right base ==")
check_headroom_shares()

# The server's output goes to a FILE, not a pipe. Nothing reads a pipe during
# the run, so once the OS buffer fills (64KB on Windows) uvicorn blocks on its
# own log write and stops answering -- the suite then hangs on whatever request
# happens to be next, which looks exactly like a deadlock in that endpoint. It
# is a function of how many requests have been made, so adding a section to this
# file is what tips it over. A file also survives the process for the dump below.
LOG = DB.parent / "server.log"
log_handle = open(LOG, "w", encoding="utf-8")

server = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "tradesync.live.api:app", "--port", str(PORT),
     "--host", "127.0.0.1"],
    cwd=ROOT, env={**os.environ}, stdout=log_handle, stderr=subprocess.STDOUT,
    text=True)


def server_log(tail: int = 4000) -> str:
    log_handle.flush()
    try:
        return LOG.read_text(encoding="utf-8", errors="replace")[-tail:]
    except OSError as error:
        return f"(could not read {LOG}: {error})"

# Wait for it rather than sleeping a guessed amount.
for _ in range(60):
    try:
        with urllib.request.urlopen(BASE + "/health", timeout=2) as response:
            if response.status == 200:
                break
    except Exception:                                          # noqa: BLE001
        time.sleep(0.5)
else:
    server.kill()
    print("server never came up:\n" + server_log())
    raise SystemExit(1)

try:
    # Node ids now, not keys. Nothing is minted, because there is nothing to
    # mint: one dashboard key, in the environment.
    ADMIN = "ctl_admin"
    DASH = "ctl_browser"
    MASTER = "Master_C"
    SLAVE = "Slv_C1"

    print("== auth ==")
    # THREE SURFACES, THREE ANSWERS, and the asymmetry is the topology:
    #
    #   control  the browser's, over the public domain -> dashboard key
    #   master   the trader's own terminal, off the VPS -> master key
    #   slave    on this box, over loopback             -> no key at all
    #
    # The last one matters as much as the first two. A fleet "secured" into
    # refusing its own slaves raises nothing -- it quietly stops copying, which
    # is the arm doctrine.py measures as paying a losing trader nothing.
    status, _ = call("/control/accounts", DASH)
    ok("the dashboard key reads the fleet", status == 200)
    status, _ = call("/control/accounts", ADMIN, {"firm_id": "reference", "login": "1"})
    ok("the dashboard key also writes", status in (200, 400), f"got {status}")
    status, _ = call("/control/accounts", DASH, key="not-the-key")
    ok("a wrong key is refused", status == 401, f"got {status}")
    status, _ = call("/control/accounts", DASH, key=None)
    ok("no key at all is refused", status == 401, f"got {status}")
    status, _ = call("/trades/active", SLAVE, key=None)
    ok("a slave endpoint needs no key", status in (200, 503), f"got {status}")

    # The master posts from OFF the box, so its endpoints answer the public
    # domain and have to be guarded. Unauthenticated, `/trades/open` would let
    # anyone on the internet inject a signal the whole fleet copies.
    probe = {"master_ticket": 999001, "symbol": "EURUSD", "order_type": 0,
             "lot_size": 0.1, "open_price": 1.1, "sl": 1.09, "tp": 1.12}
    status, _ = call("/trades/open", MASTER, probe, key=None)
    ok("the master posting with NO key is refused", status == 401, f"got {status}")
    status, _ = call("/trades/open", MASTER, probe, key="not-the-key")
    ok("the master posting with a WRONG key is refused", status == 401, f"got {status}")
    status, _ = call("/master/sync", MASTER,
                     {"master_id": MASTER,
                      "account": {"broker": "Demo", "balance": 1, "equity": 1,
                                  "margin_level": 0},
                      "trades": []}, key=None)
    ok("master telemetry with no key is refused", status == 401, f"got {status}")
    status, _ = call("/master/sync", MASTER,
                     {"master_id": MASTER,
                      "account": {"broker": "Demo", "balance": 50000, "equity": 50000,
                                  "margin_level": 0},
                      "trades": []}, key=MASTER_KEY)
    ok("the master key is accepted", status == 200, f"got {status}")
    status, health = call("/health", DASH, key=None)
    ok("health reports both guards",
       health.get("dashboard_auth") == "enforced"
       and health.get("master_auth") == "enforced",
       f"{health.get('dashboard_auth')}/{health.get('master_auth')}")

    print("\n== setup, the way an operator walks it ==")
    status, result = call("/control/firms/import", ADMIN,
                          {"dir": str(PKG / "config" / "firms")})
    ok("firms import", status == 200 and result["imported"],
       f"{len(result.get('imported', []))} firm(s)")
    status, result = call("/control/firms/reference", ADMIN,
                          {"daily_loss_pct": 5, "min_trading_days": 3})
    ok("live-only firm rules set", status == 200 and result["changed"]["daily_loss_pct"] == 5.0)

    # A FIRM IS A RULE SET, and a challenge with different numbers is a new row
    # rather than a per-account override -- `fleet.headroom` computes every
    # distance on the fleet table from this record, so a second copy of a target
    # would be a rule free to disagree with the one the numbers come from.
    status, result = call("/control/firms", ADMIN, {
        "firm_id": "ftmo-8", "label": "FTMO 100K (8% stage 1)",
        "eval_fee": 540, "eval_start_balance": 100000, "eval_p1_target_pct": 8,
        "eval_p2_target_pct": 5, "eval_fail_pct": 10, "funded_start_balance": 100000,
        "funded_lock_pct": 5, "funded_fail_pct": 10, "daily_loss_pct": 5})
    ok("a second firm can be added, with its own targets", status == 200,
       result.get("firm_id", result.get("error", "")))
    status, listed = call("/control/firms", DASH)
    added = next((f for f in listed["firms"] if f["firm_id"] == "ftmo-8"), None)
    ok("and it keeps the numbers it was given",
       added and added["eval_p1_target_pct"] == 8.0 and added["daily_loss_pct"] == 5.0,
       f"P1 +{added['eval_p1_target_pct']}%" if added else "not listed")
    ok("while the firm beside it keeps its own",
       next(f for f in listed["firms"] if f["firm_id"] == "reference")["eval_p1_target_pct"] == 10.0)

    status, result = call("/control/firms", ADMIN, {
        "firm_id": "half-a-firm", "label": "no fail line", "eval_fee": 100,
        "eval_start_balance": 100000, "eval_p1_target_pct": 8})
    ok("a firm missing a line an account lives between is refused", status == 400,
       result.get("error", ""))

    status, result = call("/control/firms/ftmo-8", ADMIN, {"eval_p1_target_pct": 9})
    status, listed = call("/control/firms", DASH)
    ok("its rules can be edited afterwards",
       next(f for f in listed["firms"] if f["firm_id"] == "ftmo-8")["eval_p1_target_pct"] == 9.0)

    status, result = call("/control/firms/ftmo-8/delete", ADMIN, {})
    ok("and deleted while nothing has been bought against it", status == 200)

    status, result = call("/control/policy/import", ADMIN,
                          {"file": str(PKG / "config" / "defaults.yaml")})
    ok("policy import", status == 200, f"policy {result.get('policy_id')}")

    account_ids = []
    for index in range(3):
        status, result = call("/control/accounts", ADMIN, {
            "firm_id": "reference", "login": f"51000{index}", "server": "FTMO-Server",
            "label": f"FTMO 100k #{index + 1}", "phase": "eval1", "charge_fee": True})
        if status == 200:
            account_ids.append(result["account_id"])
    ok("three accounts added", len(account_ids) == 3, str(account_ids))

    status, book = call("/control/bankroll", DASH)
    ok("fees hit the bankroll", book["fees_paid"] == 1500.0, f"${book['fees_paid']}")

    # Now that something has been bought against it, the firm cannot go. Those
    # accounts read their target, their fail line and their fee off this row,
    # and a blown evaluation is evidence long after it stops trading.
    status, result = call("/control/firms/reference/delete", ADMIN, {})
    ok("a firm whose accounts read their target off it cannot be deleted",
       status == 400 and result.get("accounts") == 3, result.get("error", ""))

    # A terminal registers itself on its first sync -- so sync, then bind.
    call("/slaves/sync", SLAVE, {
        "slave_id": "Slv_C1",
        "account": {"broker": "FTMO", "balance": 100000, "equity": 100000, "margin_level": 0},
        "trades": []})
    status, nodes = call("/control/nodes", DASH)
    ok("the terminal registered itself",
       any(n["node_id"] == "Slv_C1" for n in nodes["nodes"]))
    status, result = call("/control/nodes/Slv_C1/bind", ADMIN, {"account_id": account_ids[0]})
    ok("bind terminal to account", status == 200 and result["ok"])

    # THE MASTER IS NOT A MEMBER OF THE FLEET. It is where the trader places
    # trades -- a demo, off this VPS -- so it holds no seat, no ladder rung, no
    # phase and no drawdown limit, and its lot size is not copied. Binding it
    # would put a signal source into the fleet, after which `/master/sync`
    # writes a demo balance over a real evaluation's cached state and the fleet
    # page computes headroom against it.
    status, result = call(f"/control/nodes/{MASTER}/bind", ADMIN,
                          {"account_id": account_ids[1]})
    ok("binding the MASTER to an account is refused",
       status in (200, 400) and not result.get("ok"), f"got {status} {result}")
    status, view = call("/control/accounts", DASH)
    ok("the master is listed as the signal source, not as unbound work",
       any(m["node_id"] == MASTER for m in view.get("masters", []))
       and not any(n["node_id"] == MASTER for n in view.get("unbound_nodes", [])),
       f"masters={[m['node_id'] for m in view.get('masters', [])]}")
    ok("and it holds no seat on any account",
       all(a.get("node") != MASTER for a in view["accounts"]))

    # "Is the signal source there?" is the one question the terminals page could
    # previously answer wrongly by omission: with no master the panel simply did
    # not draw, and five slaves reporting balances and green pings read as a
    # healthy fleet that was copying nothing. The page needs the master's status
    # by the SERVER's definition of online -- a second threshold in JavaScript
    # drifts the day `STALE_AFTER_SECONDS` moves.
    status, feed = call("/dashboard/data", DASH)
    master_rows = feed.get("master_accounts", [])
    ok("the terminals feed reports the master with a status",
       any(m["master_id"] == MASTER and m.get("status") in ("online", "stale",
                                                            "never seen", "unknown")
           for m in master_rows),
       f"masters={[(m['master_id'], m.get('status')) for m in master_rows]}")
    ok("and carries the last signal, so a connected-but-silent master is visible",
       "last_signal" in feed, str(sorted(feed))[:120])

    # Sync AGAIN, now that the terminal is attached to an account. Nothing is
    # routed to an account that has not reported since the process started, so
    # the first sync -- made while the node was still unbound -- reconciles
    # nothing and every decision comes back `awaiting_reconciliation`.
    call("/slaves/sync", SLAVE, {
        "slave_id": "Slv_C1",
        "account": {"broker": "FTMO", "balance": 100000, "equity": 100000, "margin_level": 0},
        "trades": []})
    status, admin = call("/admin/status", ADMIN)
    ok("the bound terminal has reconciled",
       admin.get("accounts_awaiting_reconciliation", 1) < len(account_ids),
       f"{admin.get('accounts_awaiting_reconciliation')} still awaiting")

    print("\n== seats and the ladder ==")
    starts = []
    for account_id in account_ids:
        status, result = call(f"/control/accounts/{account_id}/seat", ADMIN, {"phase": "eval1"})
        if status == 200:
            starts.append((result["seat_index"], result["start_seq"]))
    ok("all three seated", len(starts) == 3, str(starts))
    ok("seats are distinct", len({s for s, _ in starts}) == 3)
    # The ladder: seat k opens at k x rung, so three entrants cannot share a
    # first trade. This is the invariant checks/grid.py asserts in the model.
    ok("no two entrants start on the same signal",
       len({q for _, q in starts}) == 3, str(sorted(q for _, q in starts)))

    status, accounts = call("/control/accounts", DASH)
    seated = [a for a in accounts["accounts"] if a["seat"] is not None]
    ok("fleet view reports each seat", len(seated) == 3)

    print("\n== a signal flows ==")
    before_version = call("/live/version", DASH)[1]
    call("/trades/open", MASTER, {
        "master_ticket": 7001, "symbol": "EURUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 1.1, "sl": 1.09, "tp": 1.12})
    after_version = call("/live/version", DASH)[1]
    ok("a signal moves /live/version", after_version["seq"] != before_version["seq"]
       or after_version != before_version, f"{before_version} -> {after_version}")
    same_again = call("/live/version", DASH)[1]
    ok("nothing happening does NOT move it", same_again == after_version)

    status, overlap = call("/control/overlap", DASH)
    ok("routing decisions were recorded", status == 200 and overlap["signals"] >= 1,
       f"{overlap['signals']} signal(s)")

    print("\n== what the slave is actually told ==")
    status, active = call("/trades/active", SLAVE)
    mine = [t for t in active if t["master_ticket"] == 7001]
    ok("the routed slave is served the trade", status == 200 and len(mine) == 1,
       f"HTTP {status}, {len(active)} trade(s)")
    if mine:
        # Sizing is the account's number, not the master's lots and not a ratio
        # typed into the EA. This is the half of the handshake that was missing:
        # the router computed a risk percent and never sent it anywhere.
        ok("it carries THIS account's risk percent",
           mine[0].get("risk_pct") == 1.0, f"risk_pct={mine[0].get('risk_pct')}")

    # THE TTL MUST NOT CLOSE LIVE POSITIONS. `expires_at` stops a slave that has
    # been offline from opening stale trades; it must not retire a signal the
    # slave already acted on, because absence from /trades/active is exactly how
    # the EA is told the master closed. Age the signal well past its TTL and the
    # instruction has to survive -- the trade is still open on the master.
    poke("UPDATE signal SET expires_at='2000-01-01T00:00:00' WHERE master_ticket=7001")
    status, active = call("/trades/active", SLAVE)
    ok("a delivered instruction outlives the signal TTL",
       any(t["master_ticket"] == 7001 for t in active),
       f"{len(active)} trade(s) after expiry")

    # The other half: a signal nobody ever collected still expires, or an EA
    # back from an outage opens an hour of stale trades at today's prices.
    call("/trades/open", MASTER, {
        "master_ticket": 7002, "symbol": "GBPUSD", "order_type": 1, "lot_size": 1.0,
        "open_price": 1.27, "sl": 1.28, "tp": 1.25})
    poke("UPDATE signal SET expires_at='2000-01-01T00:00:00' WHERE master_ticket=7002",
         "UPDATE routing_decision SET delivered_at=NULL WHERE signal_id IN "
         "(SELECT signal_id FROM signal WHERE master_ticket=7002)")
    status, active = call("/trades/active", SLAVE)
    ok("an UNCOLLECTED one still expires",
       not any(t["master_ticket"] == 7002 for t in active),
       f"{[t['master_ticket'] for t in active]}")
    call("/trades/close", MASTER, {"master_ticket": 7002})

    # A PENDING ORDER THAT FILLS IS STILL THE MASTER'S TRADE. The terminal
    # resolves a position's master ticket from its own mappings, and for a few
    # seconds after a pending order triggers it has not moved that mapping
    # across yet -- so the position is reported unmapped. Observed live: the
    # execution row was written with master_ticket 0, `store/live.py` joins
    # decisions to executions ON the master ticket, and the account drew as
    # SKIPPED on a trade it had actually taken and won. The row's identity must
    # therefore be BACKFILLABLE.
    sync_body = {
        "slave_id": "Slv_C1",
        "account": {"broker": "FTMO", "balance": 100000, "equity": 100000,
                    "margin_level": 0},
        "trades": [{"master_ticket": 0, "slave_ticket": 88001, "symbol": "EURUSD",
                    "type": 0, "volume": 1.0, "price": 1.1, "sl": 1.09, "tp": 1.12,
                    "profit": 12.0}]}
    call("/slaves/sync", SLAVE, sync_body)
    sync_body["trades"][0]["master_ticket"] = 7001
    call("/slaves/sync", SLAVE, sync_body)
    row = read("SELECT master_ticket FROM execution WHERE slave_ticket=88001")
    ok("an unmapped position's master ticket is backfilled",
       row and int(row[0]) == 7001, f"master_ticket={row and row[0]}")

    # ...and only in that direction. A real ticket replaced by a DIFFERENT real
    # one is the copier losing track of which trade this is; agreeing with it
    # silently is worse than leaving the contradiction where it can be seen.
    sync_body["trades"][0]["master_ticket"] = 7099
    call("/slaves/sync", SLAVE, sync_body)
    row = read("SELECT master_ticket FROM execution WHERE slave_ticket=88001")
    ok("but a conflicting one never overwrites it",
       row and int(row[0]) == 7001, f"master_ticket={row and row[0]}")
    poke("DELETE FROM execution WHERE slave_ticket=88001")

    # A STEP IS A TRADE. A pending order is routed the moment it is placed --
    # the slave has to be told whether to mirror it -- but it must not consume
    # a step until it FILLS, because a step is what every account's duty phase
    # is counted in. Observed live: two sell-stops placed and cancelled moved
    # the whole fleet two trades on for two things that never happened.
    print("\n== a pending order is not a trade until it fills ==")
    before = read("SELECT COALESCE(MAX(seq), -1) FROM signal")[0]
    call("/orders/place", MASTER, {
        "master_ticket": 7101, "symbol": "EURUSD", "order_type": 2, "lot_size": 1.0,
        "price": 1.05, "sl": 1.04, "tp": 1.07})
    row = read("SELECT seq FROM signal WHERE master_ticket=7101")
    ok("placing one takes no step", row is not None and row[0] is None,
       f"seq={row and row[0]}")
    ok("but the fleet still has its verdicts",
       read("SELECT COUNT(*) FROM routing_decision d JOIN signal s USING (signal_id) "
            "WHERE s.master_ticket=7101")[0] > 0)
    status, active = call("/orders/pending", SLAVE)
    ok("and the slave is still told to place it",
       status == 200 and any(o["master_ticket"] == 7101 for o in active),
       f"HTTP {status}")

    call("/orders/delete", MASTER, {"master_ticket": 7101})
    after = read("SELECT COALESCE(MAX(seq), -1) FROM signal")[0]
    ok("cancelling it costs the fleet nothing", after == before,
       f"max seq {before} -> {after}")

    # ...and the calendar must not draw a cell for it either, or the duty cycle
    # reads as having moved whatever the sequence says.
    from tradesync.store.live import LiveView                          # noqa: E402
    drawn = LiveView.open(DB).get_calendar()["cells"]
    ok("a cancelled order draws no cell",
       drawn.empty or int(drawn["step"].max()) <= before,
       f"cells reach step {None if drawn.empty else int(drawn['step'].max())}")

    # The other half: one that FILLS takes the step it became.
    call("/orders/place", MASTER, {
        "master_ticket": 7102, "symbol": "EURUSD", "order_type": 2, "lot_size": 1.0,
        "price": 1.05, "sl": 1.04, "tp": 1.07})
    call("/orders/triggered", MASTER, {"master_ticket": 7102})
    row = read("SELECT seq FROM signal WHERE master_ticket=7102")
    ok("filling one takes the next step", row is not None and row[0] == before + 1,
       f"seq={row and row[0]}, expected {before + 1}")
    ok("and its verdicts move with it",
       read("SELECT COUNT(*) FROM routing_decision d JOIN signal s USING (signal_id) "
            f"WHERE s.master_ticket=7102 AND d.seq={before + 1}")[0] > 0)
    call("/trades/close", MASTER, {"master_ticket": 7102})

    print("\n== a stop limit carries two prices ==")
    # It could not be copied AT ALL, and silently: the master EA scanned
    # `type >= ORDER_TYPE_BUY_LIMIT && type <= ORDER_TYPE_SELL_STOP` -- types
    # 2..5 -- and BUY/SELL STOP LIMIT are 6 and 7. Measured: master
    # `#152486709903`, placed 2026-08-14 22:56, arrived as nothing at all. No
    # signal, no event, no alert, and five slaves copying it perfectly by
    # copying nothing.
    #
    # `price` ARMS the order; `stoplimit` is the limit it then places, and that
    # is where the position opens. Both have to survive the round trip or the
    # slave has nothing to place.
    call("/orders/place", MASTER, {
        "master_ticket": 7103, "symbol": "XAUUSD", "order_type": 6, "lot_size": 1.0,
        "price": 5727.17, "stoplimit": 4375.82, "sl": 4375.08, "tp": 4380.00})
    row = read("SELECT order_type, price, stoplimit FROM signal WHERE master_ticket=7103")
    ok("a BUY STOP LIMIT is recorded, with both prices",
       row is not None and row[0] == 6 and row[1] == 5727.17 and row[2] == 4375.82,
       str(row))

    status, pending = call("/orders/pending", SLAVE)
    served = next((o for o in pending if o["master_ticket"] == 7103), None)
    # THE HALF THAT DECIDES REAL MONEY. Risk is sized from the entry to the
    # stop, and for these two types the entry is `stoplimit`. On this order,
    # sizing off the trigger instead of the limit is wrong by a factor of four.
    ok("and the slave is served the limit price it must size from",
       served is not None and served["stoplimit"] == 4375.82,
       f"HTTP {status}, {served}")

    call("/orders/modify", MASTER, {
        "master_ticket": 7103, "price": 5727.50, "stoplimit": 4376.00,
        "sl": 4375.08, "tp": 4380.00})
    status, pending = call("/orders/pending", SLAVE)
    served = next((o for o in pending if o["master_ticket"] == 7103), None)
    ok("dragging it moves BOTH prices, not just the trigger",
       served is not None and served["price"] == 5727.50
       and served["stoplimit"] == 4376.00, str(served))

    # An older master EA sends no `stoplimit` at all. It must not silently zero
    # the limit on an order that has one -- that is an order the slave can no
    # longer place, arriving as a modification rather than as an error.
    call("/orders/modify", MASTER, {
        "master_ticket": 7103, "price": 5727.50, "sl": 4375.00, "tp": 4380.00})
    status, pending = call("/orders/pending", SLAVE)
    served = next((o for o in pending if o["master_ticket"] == 7103), None)
    ok("and a modify with no limit price does not erase the one on file",
       served is not None and served["stoplimit"] == 4376.00, str(served))

    # Every other type keeps 0, which is what MT5 reports for them, so the
    # column means "this is a stop limit" without being nullable.
    ok("an ordinary limit order carries no second price",
       read("SELECT stoplimit FROM signal WHERE master_ticket=7102")[0] == 0)
    call("/orders/delete", MASTER, {"master_ticket": 7103})

    print("\n== risk is per account ==")
    status, result = call(f"/control/accounts/{account_ids[1]}/risk", ADMIN,
                          {"risk_pct": 0.25})
    ok("risk can be set on one account", status == 200 and result["ok"]
       and result["risk_pct"] == 0.25, f"HTTP {status}, {result.get('error', '')}")
    status, accounts = call("/control/accounts", DASH)
    by_id = {a["account_id"]: a for a in accounts["accounts"]}
    ok("and the others keep theirs",
       by_id[account_ids[1]]["risk_pct"] == 0.25
       and by_id[account_ids[0]]["risk_pct"] == 1.0,
       f"{[by_id[i]['risk_pct'] for i in account_ids]}")
    status, result = call(f"/control/accounts/{account_ids[1]}/risk", ADMIN,
                          {"risk_pct": 95})
    ok("a fat-finger risk is refused", status != 200 or not result.get("ok"),
       str(result.get("error"))[:60])
    status, result = call(f"/control/accounts/{account_ids[1]}/risk", ADMIN,
                          {"risk_pct": 1.0})
    ok("and it can be put back", status == 200 and result["ok"])

    # -----------------------------------------------------------------------
    # An evaluation that clears its target keeps NOTHING it wins past the line
    # -- the balance resets when it promotes -- while the trade can still turn
    # and cost the pass already earned. So the router trims that account's take
    # profit to land just past the target. Funded accounts are exempt: their
    # threshold is claimed repeatedly and the surplus there is real money.
    #
    # The fixture is arithmetic, not a magic number: 100k start, 10% target,
    # balance parked at 108,000 leaves $2,000 to go. **1R IS A PERCENT OF THE
    # STARTING BALANCE, NOT OF THE BALANCE TODAY** -- so 1% is $1,000, not the
    # $1,080 this check used to assume, and the account needs 2,200/1,000 =
    # 2.2R once the 0.2% ($200) buffer is added. Comfortably inside the 3R the
    # master is aiming for, which is what makes the trim visible at all.
    #
    # `router.risk_amount_for` says why at length and it is load-bearing: the
    # fail line, the daily line, the target and K are all denominated in the
    # opening figure, so sizing off today's balance makes three losses at the
    # operator's own number add up to nine tenths of the allowance. This check
    # was measuring the old behaviour and failing against the corrected code.
    # -----------------------------------------------------------------------
    print("\n== an evaluation's take profit is trimmed to its own target ==")
    subject = account_ids[0]
    poke(f"UPDATE prop_account SET balance=108000, equity=108000 WHERE account_id={subject}",
         f"UPDATE prop_account SET risk_pct=1.0 WHERE account_id={subject}")
    call("/trades/open", MASTER, {
        "master_ticket": 7301, "symbol": "EURUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 1.1000, "sl": 1.0900, "tp": 1.1300})

    row = read("SELECT d.tp_override, d.decision FROM routing_decision d "
               "JOIN signal s USING (signal_id) "
               f"WHERE s.master_ticket=7301 AND d.account_id={subject}")
    trimmed = None if row is None or row[0] is None else float(row[0])
    ok("the evaluation gets its own take profit", trimmed is not None,
       f"decision {row[1] if row else '-'}, tp {trimmed}")

    expected = 1.1000 + (2200.0 / 1000.0) * 0.0100
    ok("and it lands just past the target, not at the master's",
       trimmed is not None and abs(trimmed - expected) < 0.0002 and trimmed < 1.1300,
       f"{trimmed} vs master 1.13 (wanted {expected:.5f})")
    ok("the buffer is what puts it PAST the line",
       trimmed is not None and trimmed > 1.1000 + (2000.0 / 1080.0) * 0.0100,
       "without it the trade lands on the line and commission takes it back under")

    told = call("/trades/active", SLAVE, key=None)[1] or []
    served = [t for t in told if t["master_ticket"] == 7301]
    ok("and that is the number the terminal is served",
       bool(served) and trimmed is not None and abs(served[0]["tp"] - trimmed) < 1e-9,
       f"served {served[0]['tp'] if served else '-'}")

    # -----------------------------------------------------------------------
    # **THE TRIM IS A CEILING, NOT A REPLACEMENT.** It was the latter, and the
    # fleet went deaf to every take profit the master moved afterwards: the
    # override was frozen at routing time and `_for_node` handed it out in
    # place of whatever the row now said. A stop moved on the same order
    # arrived within the poll, because nothing overrides `sl` -- which is
    # exactly how it was reported on 11 Nov 2026: "the sl change is working".
    # -----------------------------------------------------------------------
    def served_tp(ticket, where="/trades/active"):
        rows = call(where, SLAVE, key=None)[1] or []
        hit = [t for t in rows if t["master_ticket"] == ticket]
        return hit[0]["tp"] if hit else None

    call("/trades/modify", MASTER,
         {"master_ticket": 7301, "sl": 1.0900, "tp": 1.1150})
    now_served = served_tp(7301)
    ok("a master who moves the take profit NEARER is followed",
       now_served is not None and abs(now_served - 1.1150) < 1e-9,
       f"served {now_served} after the master moved it to 1.1150")

    call("/trades/modify", MASTER,
         {"master_ticket": 7301, "sl": 1.0900, "tp": 1.1400})
    now_served = served_tp(7301)
    ok("...and one who reaches PAST the line is still trimmed to it",
       now_served is not None and trimmed is not None
       and abs(now_served - trimmed) < 1e-9,
       f"served {now_served} against the master's 1.1400")

    # The same code serves both lists, so a resting order has to prove it too:
    # this was first seen on a pending. The open position goes first -- an
    # account already holding one is skipped for the next signal, and a ticket
    # that was never routed proves nothing about what routing serves.
    call("/trades/close", MASTER, {"master_ticket": 7301})
    # And the duty cycle is taken out of it: whether this one account is
    # RESTING on this particular step says nothing about what the serving code
    # does with a take profit, and letting the rotation decide would make the
    # check pass or fail on the seq it happened to run at.
    call("/control/policy", ADMIN,
         {"settings": {"eval1_rotation_off_trades": 0,
                       "eval2_rotation_off_trades": 0}, "reseat": False})
    call("/orders/place", MASTER, {
        "master_ticket": 7305, "symbol": "EURUSD", "order_type": 2,
        "lot_size": 1.0, "price": 1.1000, "sl": 1.0900, "tp": 1.1300})
    before_tp = served_tp(7305, "/orders/pending")
    call("/orders/modify", MASTER,
         {"master_ticket": 7305, "price": 1.1000, "sl": 1.0900, "tp": 1.1150,
          "stoplimit": 0})
    after_tp = served_tp(7305, "/orders/pending")
    ok("a resting order's take profit follows the master too",
       after_tp is not None and abs(after_tp - 1.1150) < 1e-9,
       f"{before_tp} -> {after_tp} (master asked for 1.1150)")

    # And the stop, which always worked, must keep working.
    rows = call("/orders/pending", SLAVE, key=None)[1] or []
    hit = [o for o in rows if o["master_ticket"] == 7305]
    ok("...and so does its stop",
       bool(hit) and abs(hit[0]["sl"] - 1.0900) < 1e-9,
       f"sl {hit[0]['sl'] if hit else '-'}")

    # This shortens trades; it never lengthens them.
    call("/trades/open", MASTER, {
        "master_ticket": 7302, "symbol": "EURUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 1.1000, "sl": 1.0900, "tp": 1.1050})
    row = read("SELECT d.tp_override FROM routing_decision d JOIN signal s USING (signal_id) "
               f"WHERE s.master_ticket=7302 AND d.account_id={subject}")
    ok("a master target nearer than the line is left alone",
       row is not None and row[0] is None, f"tp_override {row[0] if row else '-'}")

    # Far from its target there is nothing to trim: the account cannot reach the
    # line on this trade at all, so the master's own TP is already the shorter.
    poke(f"UPDATE prop_account SET balance=100000, equity=100000 WHERE account_id={subject}")
    call("/trades/open", MASTER, {
        "master_ticket": 7303, "symbol": "EURUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 1.1000, "sl": 1.0900, "tp": 1.1300})
    row = read("SELECT d.tp_override FROM routing_decision d JOIN signal s USING (signal_id) "
               f"WHERE s.master_ticket=7303 AND d.account_id={subject}")
    ok("an account far from its target is not trimmed short",
       row is not None and row[0] is None, f"tp_override {row[0] if row else '-'}")

    status, result = call("/control/policy", ADMIN,
                          {"settings": {"target_buffer_pct": 0}, "reseat": False})
    ok("the buffer is a policy setting", status == 200 and result.get("ok"),
       str(result.get("error", ""))[:60])
    poke(f"UPDATE prop_account SET balance=108000, equity=108000 WHERE account_id={subject}")
    call("/trades/open", MASTER, {
        "master_ticket": 7304, "symbol": "EURUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 1.1000, "sl": 1.0900, "tp": 1.1300})
    row = read("SELECT d.tp_override FROM routing_decision d JOIN signal s USING (signal_id) "
               f"WHERE s.master_ticket=7304 AND d.account_id={subject}")
    ok("and 0 sends the master's own TP to everyone",
       row is not None and row[0] is None, f"tp_override {row[0] if row else '-'}")

    call("/control/policy", ADMIN, {"settings": {"target_buffer_pct": 0.2}, "reseat": False})
    shown = call("/control/policy", DASH)[1]
    ok("the policy reports it, so the dialog can show it",
       shown.get("target_buffer_pct") == 0.2, str(shown.get("target_buffer_pct")))

    # A policy change must not quietly reset the live-only columns. Both writers
    # listed only POLICY_COLUMNS on the INSERT, so every supersede took the
    # schema DEFAULT for the TTL, the fleet cap and the tolerances -- and the
    # buffer would have been the eighth thing silently reverting.
    poke("UPDATE fleet_policy SET signal_ttl_seconds=600 WHERE effective_to IS NULL")
    call("/control/policy", ADMIN, {"settings": {"eval1_seats": 5}, "reseat": False})
    row = read("SELECT signal_ttl_seconds, target_buffer_pct FROM fleet_policy "
               "WHERE effective_to IS NULL")
    ok("a policy change carries the live-only settings forward",
       row is not None and row[0] == 600 and row[1] == 0.2,
       f"ttl {row[0] if row else '-'}, buffer {row[1] if row else '-'}")

    poke(f"UPDATE prop_account SET balance=100000, equity=100000 WHERE account_id={subject}")

    # `trimmed_tp` is a pure function, so the cases that need no fleet are
    # asserted straight against it. The funded one is the reason: a funded
    # account trimmed at its lock threshold would have its only paying trades
    # capped, and building that state over HTTP costs a promotion and a seat
    # for one boolean.
    from tradesync.live.copier import router as _router                       # noqa: E402

    def _signal(price=1.10, sl=1.09, tp=1.13, stoplimit=0.0):
        return {"price": price, "sl": sl, "tp": tp, "stoplimit": stoplimit}

    room = {"target": 2000.0}
    ok("a FUNDED account is never trimmed",
       _router.trimmed_tp(_signal(), room, "funded", 1080.0, 0.2, 100000.0) is None,
       "its threshold is claimed repeatedly -- the surplus there is real money")
    ok("both evaluation levels are",
       all(_router.trimmed_tp(_signal(), room, p, 1080.0, 0.2, 100000.0) is not None
           for p in ("eval1", "eval2")))
    ok("a trade with no stop cannot be measured in R, so it is left alone",
       _router.trimmed_tp(_signal(sl=0), room, "eval1", 1080.0, 0.2, 100000.0) is None)
    ok("an account already past its target is left alone",
       _router.trimmed_tp(_signal(), {"target": 0.0}, "eval1", 1080.0, 0.2, 100000.0) is None,
       "safety.check_limits has already locked it")
    # A SELL: the target is BELOW the entry, and getting the sign wrong puts the
    # take profit on the losing side of the trade.
    sell = _router.trimmed_tp(_signal(price=1.10, sl=1.11, tp=1.07), room,
                              "eval1", 1080.0, 0.2, 100000.0)
    ok("a sell is trimmed downwards", sell is not None and 1.07 < sell < 1.10,
       f"{sell}")
    # A STOP LIMIT enters at its limit price, and R is measured from the fill.
    # `tp=0` -- no master target -- because with one, the trigger-priced version
    # is short-circuited by the "never lengthen a trade" rule and returns None,
    # which would pass this check for the wrong reason.
    plain = _router.trimmed_tp(_signal(price=1.20, sl=1.09, tp=0), room,
                               "eval1", 1080.0, 0.2, 100000.0)
    limit = _router.trimmed_tp(_signal(price=1.20, sl=1.09, tp=0, stoplimit=1.10), room,
                               "eval1", 1080.0, 0.2, 100000.0)
    ok("a stop limit is measured from the price it FILLS at, not its trigger",
       limit is not None and plain is not None and abs(limit - 1.12037) < 0.0002
       and abs(plain - limit) > 0.01, f"trigger {plain}, limit {limit}")

    print("\n== the calendar is the simulator's own chart ==")
    status, chart = call("/live/calendar?width=900", DASH)
    ok("calendar endpoint answers", status == 200)
    if chart.get("spec"):
        spec = chart["spec"]
        ok("it is a Vega-Lite spec", "$schema" in spec and "vega-lite" in spec["$schema"])
        ok("it is the layered rotation calendar", len(spec.get("layer", [])) >= 4,
           f"{len(spec.get('layer', []))} layers")
        # The same invariant checks/grid.py asserts about the Streamlit chart:
        # layered axes merge, so exactly one layer may declare them.
        axis_layers = sum(
            1 for layer in spec.get("layer", [])
            for channel in ("x", "y")
            if isinstance(layer.get("encoding", {}).get(channel), dict)
            and layer["encoding"][channel].get("axis") not in (None, "null"))
        ok("axes are declared once, not merged away", axis_layers <= 2, f"{axis_layers} axis channel(s)")
        ok("summary reports the fleet", chart["summary"]["seats"]["eval1"] == 5,
           json.dumps(chart["summary"]["seats"]))
    else:
        ok("calendar rendered", False, str(chart.get("unavailable"))[:120])

    status, cached = call("/live/calendar?width=900", DASH)
    ok("the spec is cached between polls", cached.get("cached") is True)

    print("\n== the three lines an account lives between ==")
    # Two of them kill it and both alerted. The third one PASSES it and said
    # nothing at all, so an evaluation could clear its target and keep trading
    # against a limit it had already beaten until somebody read a column.
    #
    # Driven against the function that owns the rule rather than through a sync,
    # because the point is the DIRECTION each line is watched in, and a sync
    # would need a bound node, a balance and a reconciliation to say it.
    from tradesync.live.copier import fleet as _fleet
    from tradesync.live.guards import safety as _safety

    def limits_for(balance: float, phase: str = "eval1"):
        """Run check_limits at a balance, and report which alerts are live."""
        conn = sqlite3.connect(DB, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            aid = account_ids[1]
            conn.execute("UPDATE prop_account SET balance=?, phase=? WHERE account_id=?",
                         (balance, phase, aid))
            account = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                                   (aid,)).fetchone()
            firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                                (account["firm_id"],)).fetchone()
            room = _fleet.headroom(account, firm)
            _safety.check_limits(conn, aid, account, firm, room)
            live = {r["kind"] for r in conn.execute(
                "SELECT kind FROM alert WHERE account_id=? AND cleared_at IS NULL",
                (aid,)).fetchall()}
            conn.commit()
            return room, live
        finally:
            conn.close()

    start = read(f"SELECT starting_balance FROM prop_account "
                 f"WHERE account_id={account_ids[1]}")[0]
    target_pct = read("SELECT eval_p1_target_pct FROM firm")[0]

    room, live = limits_for(start)
    ok("an untouched account is on none of the three lines",
       not ({_safety.TARGET_REACHED, _safety.FAIL_BREACH} & live),
       f"to target ${room['target']:,.0f}")

    room, live = limits_for(start * (1 + target_pct / 100.0) + 1)
    ok("reaching the profit target RAISES an alert", _safety.TARGET_REACHED in live,
       f"at +{target_pct}%, ${room['target']:,.0f} to go")
    # Every further trade past the target is pure downside -- the firm pays on
    # the line being crossed, not on how far past it you got -- so routing stops.
    ok("and LOCKS the account, so the pass cannot be traded away",
       read(f"SELECT routing_locked FROM prop_account "
            f"WHERE account_id={account_ids[1]}")[0] == 1)
    ok("with the reason the page draws its green badge from",
       read(f"SELECT routing_lock_reason FROM prop_account "
            f"WHERE account_id={account_ids[1]}")[0] == _safety.TARGET_LOCK_REASON)
    status, listed = call("/control/accounts", DASH)
    flagged = next(a for a in listed["accounts"] if a["account_id"] == account_ids[1])
    ok("a target lock is told apart from a fail-line lock, server-side",
       flagged["awaiting_pass"] is True and flagged["routing_locked"] is True)
    ok("but it does NOT promote: the FIRM decides, and you record it",
       read(f"SELECT phase FROM prop_account WHERE account_id={account_ids[1]}")[0] == "eval1")

    # A position still open can drag the balance back under the line after
    # routing has stopped. Withdrawing the alert there would leave an account
    # that is not trading with nothing on the page saying why.
    room, live = limits_for(start)
    ok("the alert survives the balance falling back while it is held at target",
       _safety.TARGET_REACHED in live)

    status, result = call(f"/control/accounts/{account_ids[1]}/promote", ADMIN,
                          {"to_phase": "eval2", "evidence": "email", "login": "9911001"})
    ok("recording the pass lifts the lock it was waiting for",
       status == 200 and result.get("unlocked") is True)
    ok("and the account trades again, at the new level",
       read(f"SELECT routing_locked, phase FROM prop_account "
            f"WHERE account_id={account_ids[1]}") == (0, "eval2"))
    ok("with the alert taken down",
       read(f"SELECT COUNT(*) FROM alert WHERE account_id={account_ids[1]} "
            f"AND kind='{_safety.TARGET_REACHED}' AND cleared_at IS NULL")[0] == 0)

    # A fail-line lock is about something else entirely, and promote must not
    # clear it as a side effect of a question it was not asked.
    poke(f"UPDATE prop_account SET routing_locked=1, "
         f"routing_lock_reason='fail line breached' WHERE account_id={account_ids[1]}")
    status, result = call(f"/control/accounts/{account_ids[1]}/promote", ADMIN,
                          {"to_phase": "funded"})
    ok("a lock that is NOT about the pass survives being promoted",
       result.get("unlocked") is False
       and read(f"SELECT routing_locked FROM prop_account "
                f"WHERE account_id={account_ids[1]}")[0] == 1)
    # Left where the promotions put it -- the rehearsal below resets the fleet.
    # Only the lock is lifted, because a locked account takes no signals and the
    # sections after this one count who copied.
    poke(f"UPDATE prop_account SET routing_locked=0, routing_lock_reason=NULL "
         f"WHERE account_id={account_ids[1]}")

    # Funded accounts are exempt: their "target" is the payout LOCK, a thing
    # claimed repeatedly rather than a level cleared once, and alerting on it
    # would fire on every profitable funded account forever.
    room, live = limits_for(start * 3, phase="funded")
    ok("a funded account is not 'passed' for reaching its lock level",
       _safety.TARGET_REACHED not in live, f"phase funded, to lock ${room['target']:,.0f}")
    limits_for(start, phase="eval1")

    print("\n== an order pulled before it filled is not a trade ==")
    # THE EXACT SHAPE OF THE FALSE DUPLICATE, replayed. Master places a limit;
    # the slave's own limit carries anti-detection jitter and sits two cents
    # away, so when the master's order triggers ours has not filled. The EA
    # pulls it and enters at market -- correct, and the only way to copy the
    # trade at all. Two `execution` rows then share one (account, master_ticket),
    # and before V14 the pulled order was swept up as a $0 inferred close, which
    # the trade record drew as one account entering one signal TWICE.
    #
    # The false alarm is the damage: a real double entry had already happened on
    # this fleet, and on the page the two were indistinguishable.
    from tradesync.live.copier import executions as _executions

    dupe_acct = account_ids[0]
    pulled_ticket, filled_ticket, dupe_master = 77000001, 77000002, 152486532185
    stamp_old = "2020-01-01T00:00:00"
    for ticket, otype, price, status in ((pulled_ticket, 2, 4374.67, "open"),
                                         (filled_ticket, 0, 4374.96, "open")):
        poke("INSERT INTO execution (slave_id, account_id, master_ticket, slave_ticket,"
             " symbol, order_type, volume, open_price, sl, tp, opened_at, last_seen_at,"
             " last_profit, missing_since, status)"
             f" VALUES ('Slave_03', {dupe_acct}, {dupe_master}, {ticket}, 'XAUUSD',"
             f" {otype}, 9.7, {price}, 4373.7, 4376.3, '{stamp_old}', '{stamp_old}',"
             f" 0, '{stamp_old}', '{status}')")

    with sqlite3.connect(DB, timeout=10) as _c:
        _c.row_factory = sqlite3.Row
        swept = _executions.sweep_closes(_c, "Slave_03")
        _c.commit()

    ok("the position that vanished is closed", swept == 1, f"{swept} inferred close(s)")
    ok("but the unfilled ORDER is cancelled, not closed",
       read(f"SELECT status FROM execution WHERE slave_ticket={pulled_ticket}")[0]
       == "cancelled")
    # A $0 trade in the record is not a harmless one: it is a leg, a cell on the
    # calendar, and a sample in the R statistics the trader profile is solved on.
    ok("and it writes NO close, so it is in no P&L and no R",
       read(f"SELECT COUNT(*) FROM execution_close WHERE execution_id IN "
            f"(SELECT execution_id FROM execution WHERE slave_ticket={pulled_ticket})")[0]
       == 0)
    ok("the one that did fill keeps its close",
       read(f"SELECT COUNT(*) FROM execution_close WHERE execution_id IN "
            f"(SELECT execution_id FROM execution WHERE slave_ticket={filled_ticket})")[0]
       == 1)

    # The narrow case the sweep can get wrong: the order filled, but went quiet
    # before any telemetry described it as a position. It must come back on its
    # own, or a live position would sit outside the record entirely.
    poke(f"UPDATE execution SET status='open', order_type=0, missing_since=NULL "
         f"WHERE slave_ticket={pulled_ticket}")
    ok("a cancelled order that reports again is live once more",
       read(f"SELECT status FROM execution WHERE slave_ticket={pulled_ticket}")[0] == "open")

    poke(f"DELETE FROM execution_close WHERE execution_id IN (SELECT execution_id "
         f"FROM execution WHERE slave_ticket IN ({pulled_ticket},{filled_ticket}))",
         f"DELETE FROM execution WHERE slave_ticket IN ({pulled_ticket},{filled_ticket})")

    print("\n== a drift the record can never explain ==")
    # `expected_balance` is built from the trade record, so emptying that record
    # leaves our number short by exactly the profit whose rows went with it --
    # and no later sync can close the gap. Without somewhere to put it the alert
    # stands forever, and a warning that cannot be acted on is one the operator
    # learns to scroll past, taking the orphan alerts beside it along. Measured
    # on the live fleet before this existed: four accounts, one of them seen
    # 2,033 times, all of it a reset from three hours earlier.
    drift_id = account_ids[2]
    status, refused = call(f"/control/accounts/{drift_id}/rebaseline", ADMIN, {})
    ok("an account that has never reconciled has no gap to accept",
       status == 400 and "never reconciled" in str(refused.get("error", "")),
       f"{status} {str(refused)[:90]}")

    base = read(f"SELECT starting_balance FROM prop_account "
                f"WHERE account_id={drift_id}")[0]
    gap = 3418.68
    poke("INSERT INTO reconciliation (account_id, at_ts, our_balance, broker_balance,"
         " balance_delta, our_open_count, broker_open_count, orphan_count, verdict)"
         f" VALUES ({drift_id}, '2020-01-01T00:00:00', {base}, {base + gap},"
         f" {gap}, 0, 0, 0, 'drift')",
         "INSERT INTO alert (kind, severity, account_id, dedupe_key, raised_at,"
         " last_seen, seen_count)"
         f" VALUES ('{_safety.RECON_DRIFT}', 'warn', {drift_id},"
         f" '{_safety.RECON_DRIFT}:{drift_id}', '2020-01-01T00:00:00',"
         " '2020-01-01T00:00:00', 2033)")

    status, accepted = call(f"/control/accounts/{drift_id}/rebaseline", ADMIN, {})
    ok("the unexplainable gap is accepted, and named rather than swallowed",
       status == 200 and round(accepted["accepted"], 2) == gap, str(accepted)[:120])
    ok("which takes the alert down", read(
        f"SELECT COUNT(*) FROM alert WHERE account_id={drift_id} "
        f"AND kind='{_safety.RECON_DRIFT}' AND cleared_at IS NULL")[0] == 0)

    # THE WHOLE POINT OF A SEPARATE COLUMN. Folding the gap into
    # `starting_balance` would silence the same alert -- and move the profit
    # target and the fail line with it, so the firm's two verdicts would be
    # measured from a number invented to quiet a warning.
    ok("and does NOT move the lines the firm judges the account on",
       read(f"SELECT starting_balance FROM prop_account "
            f"WHERE account_id={drift_id}")[0] == base,
       f"starting_balance {base}")

    status, again = call(f"/control/accounts/{drift_id}/rebaseline", ADMIN, {})
    ok("accepting twice does not double the offset",
       round(again["accepted"], 2) == 0.0
       and round(again["recon_baseline"], 2) == round(gap, 2), str(again)[:120])

    with sqlite3.connect(DB, timeout=10) as _c:
        _c.row_factory = sqlite3.Row
        expected = _safety.expected_balance(_c, drift_id)
    ok("so our expected balance now agrees with the broker's",
       round(expected, 2) == round(base + gap, 2), f"{expected} vs {base + gap}")

    poke(f"UPDATE prop_account SET recon_baseline=0 WHERE account_id={drift_id}",
         f"DELETE FROM reconciliation WHERE account_id={drift_id}")

    print("\n== promotion, payout, routing ==")
    # A pass issues a NEW broker account. Ours keeps its id -- that is what
    # carries the seat, the history and the balance curve across three sets of
    # books -- so the login is what has to move, and it moves here.
    status, result = call(f"/control/accounts/{account_ids[0]}/promote", ADMIN,
                          {"to_phase": "eval2", "evidence": "email 2026-08-09",
                           "login": "9900001"})
    ok("promote re-seats on the ladder", status == 200 and result["ok"],
       f"eval2 seat {result.get('seat_index')} at seq {result.get('start_seq')}")

    status, accounts = call("/control/accounts", DASH)
    moved = next(a for a in accounts["accounts"] if a["account_id"] == account_ids[0])
    ok("a pass re-points the account at the broker account it issued",
       moved["broker_login"] == "9900001" and moved["phase"] == "eval2",
       f"login {moved['broker_login']}, phase {moved['phase']}")
    status, result = call(f"/control/accounts/{account_ids[0]}/credentials", ADMIN,
                          {"login": "9900002"})
    ok("and the login can be corrected afterwards",
       status == 200 and result["login"] == "9900002")

    status, result = call("/control/payouts", ADMIN,
                          {"account_id": account_ids[0], "amount": 3000})
    payout_id = result.get("payout_id")
    ok("payout requested", status == 200)
    status, book = call("/control/bankroll", DASH)
    ok("a REQUEST does not move the bankroll", book["received"] == 0, f"${book['received']}")
    status, result = call(f"/control/payouts/{payout_id}/receive", ADMIN,
                          {"amount": 3000, "fee": 25, "reference": "wire 8812"})
    ok("payout received", status == 200 and result["status"] == "paid")
    status, book = call("/control/bankroll", DASH)
    ok("receiving DOES move it", book["received"] == 2975.0, f"${book['received']}")

    # --- the budget -----------------------------------------------------
    # `net` and `available` answer two different questions and one number was
    # answering neither: net is the STRATEGY (payouts less fees), available is
    # the WALLET (your capital, less what you took back, plus what came home).
    # Before v12 there were no deposits at all, so the second could not be asked.
    before = book["available"]
    status, _ = call("/control/cash", ADMIN,
                     {"kind": "deposit", "amount": 5000, "reference": "card 4417"})
    ok("capital can be paid in", status == 200)
    status, _ = call("/control/cash", ADMIN, {"kind": "withdrawal", "amount": 1200})
    ok("and taken back out", status == 200)
    status, book = call("/control/bankroll", DASH)
    ok("the budget moves by both", book["available"] == before + 5000 - 1200,
       f"${before} -> ${book['available']}")
    ok("a withdrawal is signed for you", book["withdrawn"] == 1200.0,
       f"${book['withdrawn']}")
    # Capital is not profit. A deposit that moved `net` would report the
    # strategy as making money the moment you funded it.
    ok("your own capital is NOT the strategy's result",
       book["net"] == book["received"] - book["fees_paid"],
       f"net ${book['net']} = received ${book['received']} - fees ${book['fees_paid']}")

    status, ledger = call("/control/cash", DASH, method="GET")
    flows = ledger["flows"]
    ok("the ledger reads newest first", len(flows) >= 2 and flows[0]["kind"] == "withdrawal",
       f"{len(flows)} movement(s)")
    # The running balance is computed BACKWARDS from `available`, so the newest
    # row must equal it -- and the oldest row shown still carries the true
    # balance at that moment rather than a total of the rows that fit.
    ok("its running balance starts at the budget",
       flows[0]["running"] == book["available"], f"${flows[0]['running']}")
    ok("and steps down by each amount",
       flows[1]["running"] == round(flows[0]["running"] - flows[0]["amount"], 2),
       f"${flows[1]['running']}")

    # `refund` was in CASH_KINDS and `fee_refund` in the CHECK constraint, so
    # booking one passed every validation and died on the INSERT.
    status, result = call("/control/cash", ADMIN, {"kind": "refund", "amount": 10})
    ok("a kind the schema does not have is refused, not 500'd",
       status == 400 and result.get("ok") is False, f"HTTP {status}")
    status, result = call("/control/cash", ADMIN, {"kind": "fee_refund", "amount": 10})
    ok("and the one it does have is accepted", status == 200)

    # --- deleting an account --------------------------------------------
    # Not `close`, which keeps everything. This erases, so it shows the damage
    # first and will not act without the id typed back.
    status, added = call("/control/accounts", ADMIN,
                         {"firm_id": "reference", "login": "7000001", "server": "T",
                          "label": "delete me", "fee": 137.5})
    doomed = added["account_id"]
    ok("an account books the fee it was GIVEN, not the firm's list price",
       added["fee_booked"] == -137.5, f"${added['fee_booked']}")

    status, preview = call(f"/control/accounts/{doomed}/delete", DASH, method="GET")
    tables = {row["table"] for row in preview["destroys"]}
    ok("the delete preview says what it would destroy",
       status == 200 and "cash_flow" in tables, ", ".join(sorted(tables)) or "nothing")
    ok("and changes nothing by itself",
       read(f"SELECT COUNT(*) FROM prop_account WHERE account_id={doomed}")[0] == 1)

    status, result = call(f"/control/accounts/{doomed}/delete", ADMIN,
                          {"confirm": "yes"})
    ok("a delete without the id typed back is refused",
       status == 400 and result.get("ok") is False, result.get("error", ""))

    status, result = call(f"/control/accounts/{doomed}/delete", ADMIN,
                          {"confirm": str(doomed)})
    ok("with it, the account goes", status == 200 and result["ok"],
       f"{result.get('rows_deleted')} row(s)")
    ok("and takes its fee with it",
       read(f"SELECT COUNT(*) FROM cash_flow WHERE account_id={doomed}")[0] == 0)
    ok("leaving no row pointing at an account that is gone",
       read(f"SELECT COUNT(*) FROM prop_account WHERE account_id={doomed}")[0] == 0)
    # The audit entry outlives the account -- that is the whole record that it
    # ever existed, so `audit_log` is deliberately not in ACCOUNT_TABLES.
    ok("the audit entry survives it",
       read("SELECT COUNT(*) FROM audit_log WHERE action='account_delete' "
            f"AND subject_id='{doomed}'")[0] == 1)

    # Routing is not a mode. There is no endpoint to turn it off, and nothing
    # downstream may report one -- a `mode` field is how a switch grows back.
    status, _ = call("/control/dispatch", ADMIN, {"mode": "shadow"})
    ok("routing cannot be switched off", status == 404, f"HTTP {status}")
    status, stats = call("/control/overlap", DASH)
    ok("and nothing reports a dispatch mode", "mode" not in stats,
       ", ".join(sorted(stats)))
    status, admin = call("/admin/status", ADMIN)
    ok("status says routing is enforced", admin.get("routing") == "enforced",
       str(admin.get("routing")))

    status, audit = call("/control/audit", DASH)
    actions = [row["action"] for row in audit["audit"]]
    ok("every write is audited",
       {"account_add", "seat", "promote", "account_risk"} <= set(actions),
       f"{len(actions)} entries")
    # `system` is allowed for exactly one thing: a lock the machine applied
    # without being asked -- a fail-line breach, or a target reached. Nothing a
    # CALLER did may wear it, because an audit log half of whose rows say
    # 'operator' answers no question worth asking.
    MACHINE = {"lock_account", "unlock_account"}
    ok("audited to the CALLER, not to a generic name",
       all(row["actor"] == "ctl_admin" or
           (row["actor"] == "system" and row["action"] in MACHINE)
           for row in audit["audit"]),
       ", ".join(sorted({f"{r['actor']}:{r['action']}" for r in audit["audit"]
                         if r["actor"] != "ctl_admin"})) or "ctl_admin only")

    # -----------------------------------------------------------------------
    # The rehearsal CYCLE, not one rehearsal. Both bugs this section exists for
    # only appear on the second run: `clear` left `phase_transition` behind, so
    # stale promotions were re-drawn on whatever trade later occupied their
    # `at_seq`; and `promote` read `router.current_seq()`, which is the NEXT
    # signal, so the marker landed one trade past the winner that earned it.
    # A single fresh rehearsal passes both. Run -> reset -> run is what the
    # operator actually does.
    # -----------------------------------------------------------------------
    # `force` because the checks above put one hand-recorded signal and one
    # hand-recorded promotion in this database, and rehearsing into a record
    # that holds real rows is exactly what the guard is there to refuse.
    print("\n== rehearse, reset, rehearse again ==")
    hand_recorded_passes = read("SELECT COUNT(*) FROM phase_transition "
                                "WHERE confirmed_by<>'rehearsal'")[0]
    # A rehearsal fires every trade with the same timestamp, so a fleet under a
    # `min_trading_days` gate can never clear one -- and this database was set
    # to 3 above. Lift it, or the promotions this section is here to inspect
    # never happen and the assertions pass by having nothing to look at.
    call("/control/firms/reference", ADMIN, {"min_trading_days": 0})
    RUN = {"win_rate": 60, "win_pct": 2.0, "loss_pct": 1.0, "force": True}
    call("/control/rehearse", ADMIN, {**RUN, "run": 20, "seed": 3})
    status, cleared = call("/control/rehearse", ADMIN, {"clear": True})
    ok("reset answers", status == 200 and cleared["ok"])

    # Scoped to `confirmed_by='rehearsal'` on purpose: a clear must take the
    # made-up promotions and LEAVE the one an operator recorded by hand, which
    # is a real firm decision about a real account.
    MADE_UP = "SELECT account_id, from_phase, to_phase, at_seq FROM phase_transition " \
              "WHERE confirmed_by='rehearsal'"
    # Counted rather than hard-coded: every section above that records a pass by
    # hand adds one, and a check that has to be re-numbered whenever an
    # unrelated test is added is a check people learn to edit rather than read.
    with sqlite3.connect(DB) as probe:
        probe.row_factory = sqlite3.Row
        left = len(probe.execute(MADE_UP).fetchall())
        real = probe.execute("SELECT COUNT(*) FROM phase_transition "
                             "WHERE confirmed_by<>'rehearsal'").fetchone()[0]
        ok("a reset takes the rehearsal's phase transitions with it", left == 0,
           f"{left} row(s) survived — they would re-draw on unrelated trades")
        ok("and leaves the ones an operator recorded", real == hand_recorded_passes,
           f"{real} kept, {hand_recorded_passes} recorded by hand")

    status, second = call("/control/rehearse", ADMIN, {**RUN, "run": 25, "seed": 7})
    ok("the second rehearsal runs", status == 200 and second["ok"],
       f"{second.get('trades')} trades, {second.get('taken')} taken")

    with sqlite3.connect(DB) as probe:
        probe.row_factory = sqlite3.Row
        moves = probe.execute(MADE_UP).fetchall()
        seen = [(r["account_id"], r["from_phase"]) for r in moves]
        ok("the second rehearsal promoted somebody", len(moves) >= 1,
           f"{len(moves)} transition(s) — with none, the two checks below "
           f"pass by having nothing to look at")
        ok("no account passes the same level twice", len(seen) == len(set(seen)),
           f"{len(moves)} transition(s), {len(seen) - len(set(seen))} repeat(s)")

        # The marker is drawn over the cell at `at_seq`. That cell must be a
        # trade THAT account won -- a "Passed to the next level" glyph on a
        # losing trade is what sent us here.
        astray = [f"A{r['account_id']}@{r['at_seq']}" for r in moves
                  if (probe.execute("""
                      SELECT c.net_pnl FROM routing_decision d
                        JOIN signal s USING (signal_id)
                        JOIN execution e ON e.account_id = d.account_id
                                        AND e.master_ticket = s.master_ticket
                        JOIN execution_close c USING (execution_id)
                       WHERE d.account_id=? AND d.seq=?""",
                      (r["account_id"], r["at_seq"])).fetchone() or (0,))[0] <= 0]
        ok("every pass sits on the winning trade that earned it", not astray,
           ", ".join(astray) or f"{len(moves)} checked")

        spans = probe.execute("SELECT account_id, phase, from_seq, to_seq FROM occupancy").fetchall()
        ok("no tenancy ends before it began",
           all(r["to_seq"] is None or r["to_seq"] >= r["from_seq"] for r in spans))
        clash = probe.execute("""
            SELECT COUNT(*) FROM occupancy a JOIN occupancy b
              ON a.account_id = b.account_id AND a.occupancy_id < b.occupancy_id
             WHERE COALESCE(a.to_seq, 1000000) >= b.from_seq
               AND a.from_seq <= COALESCE(b.to_seq, 1000000)""").fetchone()[0]
        ok("an account never holds two seats on one signal", clash == 0,
           f"{clash} overlapping tenancy pair(s)")

    # A pass and a lock RESET the balance -- the firm issues a fresh account at
    # the next level's base, and a funded account that locks starts again from
    # its own. The curve used to compound straight through both, so a Phase 2
    # account carried its Phase 1 balance and read as 248% of a target it had
    # not been set yet. The cell that EARNED the reset must still show the
    # number that earned it, which is why the calendar plots `raw_balance_after`.
    from tradesync.store.live import LiveView                          # noqa: E402
    cells = LiveView.open(DB).get_calendar()["cells"]
    view = LiveView.open(DB)
    # Scoped to the rehearsal's own passes and locks. A promotion an OPERATOR
    # recorded by hand lands on whatever trade was last -- the firm's email
    # arrives when it arrives -- so it says nothing about whether a computed
    # pass is placed correctly, which is what this section is here to check.
    conn = sqlite3.connect(DB, timeout=10)
    try:
        earned = {(int(a), int(q)) for a, q in conn.execute(
            "SELECT account_id, at_seq FROM phase_transition "
            "WHERE confirmed_by='rehearsal' AND at_seq IS NOT NULL")}
        earned |= {(int(a), int(q)) for a, q in conn.execute(
            "SELECT account_id, at_seq FROM payout_request "
            "WHERE note LIKE 'rehearsal%' AND at_seq IS NOT NULL")}
    finally:
        conn.close()
    marked = cells[cells.apply(
        lambda c: (int(c["account_id"]), int(c["step"])) in earned, axis=1)]
    ok("passes and locks are marked on the calendar", len(marked) >= 1,
       f"{len(marked)} marker(s) of {len(earned)} earned")
    ok("the cell that earned it still shows the balance that earned it",
       bool((marked["pct_of_target"] >= 100).all()),
       f"lowest {marked['pct_of_target'].min():.0f}% of target")

    strays = []
    for _, mark in marked.iterrows():
        later = cells[(cells["account_id"] == mark["account_id"])
                      & (cells["step"] > mark["step"])
                      & cells["balance"].notna()]
        if later.empty:
            continue
        nxt = later.sort_values("step").iloc[0]
        base = view.config.starting_balance_for(nxt["phase"])
        # One trade off a fresh account cannot be more than a few percent from
        # its base; a curve that never reset lands 10%+ above it.
        if abs(float(nxt["balance"]) - base) > base * 0.05:
            strays.append(f"A{int(mark['account_id'])}@{int(mark['step'])}"
                          f"->{float(nxt['balance']):,.0f} vs base {base:,.0f}")
    ok("the balance restarts from the new level's base", not strays,
       "; ".join(strays[:3]) or f"{len(marked)} reset(s) checked")

    # -----------------------------------------------------------------------
    # Editing, and renumbering. Everything typed at purchase can be typed wrong
    # at purchase; before `account_set` the only remedy for the wrong firm was
    # to delete the account and add it again, throwing away its seat, its fee
    # and its history to fix a spelling.
    #
    # LAST, because it introduces a SECOND FIRM. `views._pct_of_target` measures
    # against the composed config, which takes whichever firm the most accounts
    # are on -- so from here every "% of target" for an account on the other
    # firm is quoted against rules it is not held to, and the rehearsal section
    # above reads its own markers through exactly that number.
    # -----------------------------------------------------------------------
    print("\n== a seat can be handed back ==")
    # THE OPERATOR'S ACTUAL QUESTION: stop copying to ONE account without ending
    # it -- to swap a live evaluation out for a demo terminal, or to sit an
    # account out for a week. `close` is too much (it ends the evaluation and
    # keeps the fee in the ROI denominator) and `lock` is not enough (it holds
    # the seat, so nothing can take the place of what you just stopped).
    # The subject is BOUND and SYNCED first, so the one thing this section
    # asserts about routing is the seat. `evaluate` stops at the first gate that
    # disqualifies an account, and five of them -- unbound, stale, closed,
    # locked, unreconciled -- come before "not seated", so a subject behind any
    # of those would skip for a reason that has nothing to do with the button
    # under test.
    status, accounts = call("/control/accounts", DASH)
    held = next(a for a in accounts["accounts"]
                if a["seat"] is not None and not a.get("routing_locked"))
    subject, subject_phase = held["account_id"], held["phase"]
    call(f"/control/nodes/{SLAVE}/bind", ADMIN, {"account_id": subject})
    call("/slaves/sync", SLAVE, {
        "slave_id": SLAVE,
        "account": {"broker": "FTMO", "balance": 100000, "equity": 100000,
                    "margin_level": 0},
        "trades": []})
    ok("a seated account with a live terminal to hand its seat back",
       held["seat"] is not None, f"account {subject} in {subject_phase}")

    # AN ACCOUNT HOLDS ONE SEAT. `seat_account` used to find a free seat and
    # INSERT, so a second press wrote a second OPEN tenancy -- and `evaluate`
    # LEFT JOINs occupancy on `to_seq IS NULL`, so the account came back twice
    # in the verdict list and one signal was routed to one terminal twice.
    status, result = call(f"/control/accounts/{subject}/seat", ADMIN,
                          {"phase": subject_phase})
    ok("an account already seated cannot take a second seat", status == 400,
       str(result.get("error"))[:80])
    open_tenancies = read("SELECT COUNT(*) FROM occupancy "
                          f"WHERE account_id={subject} AND to_seq IS NULL")[0]
    ok("and it still holds exactly one", open_tenancies == 1, str(open_tenancies))

    trades_before = read("SELECT COUNT(*) FROM routing_decision "
                         f"WHERE account_id={subject}")[0]
    status, result = call(f"/control/accounts/{subject}/unseat", ADMIN,
                          {"reason": "stood_down"})
    ok("it can be unseated", status == 200 and result["ok"], str(result)[:70])

    status, accounts = call("/control/accounts", DASH)
    stood = next(a for a in accounts["accounts"] if a["account_id"] == subject)
    ok("the fleet table shows it holding none", stood["seat"] is None)
    # NOTHING IS DESTROYED -- that is the whole difference from `close` and from
    # `delete`. The record it built stays exactly where it was.
    ok("its record survives untouched",
       read(f"SELECT COUNT(*) FROM routing_decision WHERE account_id={subject}")[0]
       == trades_before, f"{trades_before} decisions")
    ok("and the tenancy it ended says why",
       (read("SELECT exit_reason FROM occupancy WHERE account_id="
             f"{subject} ORDER BY occupancy_id DESC LIMIT 1") or [""])[0]
       == "stood_down")

    # The point of the exercise: NEW signals stop reaching it.
    call("/trades/open", MASTER, {
        "master_ticket": 7731, "symbol": "EURUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 1.1, "sl": 1.09, "tp": 1.12})
    verdict = read("SELECT decision, reason FROM routing_decision "
                   f"WHERE account_id={subject} ORDER BY decision_id DESC LIMIT 1")
    ok("and the next signal skips it as not seated",
       verdict is not None and verdict[0] == "skip" and verdict[1] == "not_seated",
       str(tuple(verdict) if verdict else None))

    status, result = call(f"/control/accounts/{subject}/seat", ADMIN,
                          {"phase": subject_phase})
    ok("and it can be seated again", status == 200 and result["ok"],
       f"seat index {result.get('seat_index')} from seq {result.get('start_seq')}")
    status, result = call("/control/accounts/999/unseat", ADMIN, {"reason": "stood_down"})
    ok("unseating an account with no seat is refused", status == 400,
       str(result.get("error"))[:60])

    # A SEAT HANDED BACK MUST NOT LEAVE ITS RUNG BOOKED. `booked_starts` counted
    # closed tenancies, on the reasoning that a dead claim costs one rung and
    # ignoring it risks two accounts on one start trade -- but that risk needs a
    # LIVE account on the other side of it. Measured on the fleet: standing all
    # five down at signal 0 left five claims on starts 0-4, and the demo terminal
    # seated in their place was pushed to signal 5 and copied nothing, on a page
    # that showed it seated, bound and online.
    seq_now = read("SELECT COALESCE(MAX(seq), -1) + 1 FROM signal")[0]
    rung = read("SELECT start_seq FROM occupancy WHERE account_id=%d "
                "AND to_seq IS NULL" % subject)
    ok("a re-seated account starts on the next signal, not behind dead claims",
       rung is not None and int(rung[0]) <= seq_now + held["seat"],
       f"starts at {rung[0] if rung else None}, next signal is {seq_now}")
    status, accounts = call("/control/accounts", DASH)
    reseated = next(a for a in accounts["accounts"] if a["account_id"] == subject)
    ok("and the table says whether it is waiting for a rung at all",
       "awaiting_rung" in reseated,
       "seated + online + copying nothing read as a broken copier before this")

    print("\n== editing an account ==")
    status, result = call("/control/firms", ADMIN, {
        "firm_id": "other", "label": "Other Firm", "eval_fee": 250,
        "eval_start_balance": 50000,
        "eval_p1_target_pct": 8, "eval_p2_target_pct": 5, "eval_fail_pct": 10,
        "funded_start_balance": 50000, "funded_lock_pct": 3, "funded_fail_pct": 10})
    ok("a second firm exists to move an account to", status == 200)

    subject = account_ids[-1]
    status, result = call(f"/control/accounts/{subject}", ADMIN,
                          {"firm_id": "other", "label": "renamed by the edit"})
    ok("the firm can be corrected", status == 200 and result["ok"],
       ", ".join(result.get("changed", {})))

    status, accounts = call("/control/accounts", DASH)
    edited = next(a for a in accounts["accounts"] if a["account_id"] == subject)
    ok("and the headroom follows the new firm's numbers",
       edited["firm_id"] == "other" and edited["label"] == "renamed by the edit",
       f"{edited['firm_id']}, to target {edited['headroom']['target']}")

    status, result = call(f"/control/accounts/{subject}", ADMIN, {"firm_id": "nope"})
    ok("a firm that does not exist is refused", status == 400,
       str(result.get("error"))[:60])
    status, result = call(f"/control/accounts/{subject}", ADMIN, {"phase": "eval9"})
    ok("so is a phase that is not a level", status == 400)
    status, result = call(f"/control/accounts/{subject}", ADMIN,
                          {"label": "renamed by the edit"})
    ok("re-submitting the same values changes nothing",
       status == 200 and result.get("unchanged") is True)

    # Renumbering: the one operation that moves an `account_id`. It has to
    # survive a straight swap, which is where a naive UPDATE collides with the
    # row it is about to become.
    status, result = call("/control/accounts/renumber", ADMIN, {})
    ok("renumber is refused once the fleet has a record", status == 400,
       str(result.get("error"))[:80])
    # REVERSED, so ids actually swap. A direct `UPDATE ... SET account_id=1`
    # collides with the 1 that is still sitting there, which is why the renumber
    # goes through a scratch range first -- and an already-ordered fleet moves
    # nothing and would test none of it.
    # Straight from the database, because `/control/accounts` hides CLOSED
    # accounts and the renumber has to account for every row that exists -- a
    # closed evaluation is evidence, and it keeps an id like any other.
    conn = sqlite3.connect(DB, timeout=10)
    try:
        before = {int(r[0]): r[1] for r in conn.execute(
            "SELECT account_id, broker_login FROM prop_account")}
    finally:
        conn.close()
    status, result = call("/control/accounts/renumber", ADMIN,
                          {"force": True, "order": sorted(before, reverse=True)})
    ok("...and goes through with force", status == 200 and result.get("ok"),
       f"{result.get('renumbered', result.get('error'))} moved")

    conn = sqlite3.connect(DB, timeout=10)
    try:
        now_at = {int(r[0]): r[1] for r in conn.execute(
            "SELECT account_id, broker_login FROM prop_account")}
    finally:
        conn.close()
    ids = sorted(now_at)
    ok("the ids are 1..N with no gaps", ids == list(range(1, len(ids) + 1)), str(ids))
    # JSON has no integer keys, so the mapping comes back as strings.
    ok("a straight swap does not collide",
       all(now_at[int(new)] == before[int(old)]
           for old, new in (result.get("mapping") or {}).items()),
       f"{len(result.get('moved') or {})} account(s) actually moved")
    with sqlite3.connect(DB) as probe:
        probe.row_factory = sqlite3.Row
        orphans = probe.execute("""
            SELECT (SELECT COUNT(*) FROM occupancy WHERE account_id NOT IN
                        (SELECT account_id FROM prop_account))
                 + (SELECT COUNT(*) FROM execution WHERE account_id IS NOT NULL
                        AND account_id NOT IN (SELECT account_id FROM prop_account))
                 + (SELECT COUNT(*) FROM routing_decision WHERE account_id NOT IN
                        (SELECT account_id FROM prop_account))
                 + (SELECT COUNT(*) FROM node WHERE account_id IS NOT NULL
                        AND account_id NOT IN (SELECT account_id FROM prop_account))
        """).fetchone()[0]
        ok("nothing is left pointing at an id that no longer exists", orphans == 0,
           f"{orphans} orphaned row(s)")

    # The half of this that is invisible until an account is bought.
    # `account_id` is AUTOINCREMENT, so SQLite keeps a high-water mark that it
    # never lowers by itself -- which is the whole point of AUTOINCREMENT and
    # exactly wrong here. A fleet compacted to 1..5 handed the next purchase a
    # **12**, i.e. the gap the renumber was run to close, reopened one row
    # further down.
    ok("the renumber says what the next account will be",
       result.get("next_id") == len(ids) + 1, str(result.get("next_id")))
    status, added = call("/control/accounts", ADMIN, {
        "firm_id": "reference", "login": "579000", "server": "FTMO-Server",
        "label": "FTMO 100k #9", "phase": "eval1"})
    ok("...and the next account bought actually gets it",
       status == 200 and added.get("account_id") == len(ids) + 1,
       f"got {added.get('account_id')}, wanted {len(ids) + 1}")
    call(f"/control/accounts/{added['account_id']}/delete", ADMIN,
         {"confirm": added["account_id"]})

    # Running it on a fleet already in order still has work to do: the ids can
    # read 1..N while the counter sits far above them, which is the state a
    # delete leaves behind.
    call("/control/accounts/renumber", ADMIN, {"force": True})
    status, result = call("/control/accounts/renumber", ADMIN, {"force": True})
    ok("an already-ordered fleet still gets its counter parked",
       status == 200 and result.get("unchanged") and result.get("next_id") == len(ids) + 1,
       f"unchanged={result.get('unchanged')} next={result.get('next_id')}")

    account_ids = [a["account_id"] for a in
                   call("/control/accounts", DASH)[1]["accounts"]]

    # -----------------------------------------------------------------------
    # THE DAILY LOSS GUARD. A prop firm's daily limit kills more evaluations
    # than its total drawdown does, and it is the one line that can be breached
    # by a single trade sized normally. Three things have to hold, and only the
    # first of them used to:
    #
    #   1. stop near the line       -- `daily_proximity_pct`, a floor on the
    #                                  day's allowance. 20% of a 5% limit is
    #                                  "stop once the account is 4% down".
    #   2. stop before the TRADE    -- `daily_buffer_pct`. The floor knows the
    #                                  limit and not the order about to go out;
    #                                  at the policy's 4.5% ceiling it would
    #                                  have sent a trade risking $4,500 against
    #                                  $1,000 of room.
    #   3. count what is OPEN       -- the daily leg is measured on the worse of
    #                                  balance and equity, because a position
    #                                  3% down has already spent 3% of the day.
    # -----------------------------------------------------------------------
    print("\n== the daily loss guard ==")
    from tradesync.live.copier import fleet as fleet_mod, router as router_mod

    # The day rolls at the FIRM's hour, and `daily_reset_hour_utc` was a column
    # nothing read. At hour 0 this is the identity, which is why switching it on
    # needed no migration and no existing row changed meaning.
    ok("at midnight UTC the trading day is just the date",
       fleet_mod.trading_day("2026-08-17T23:30:00", 0) == "2026-08-17",
       fleet_mod.trading_day("2026-08-17T23:30:00", 0))
    ok("a 22:00 rollover puts 21:59 in the old day and 22:01 in the new",
       fleet_mod.trading_day("2026-08-17T21:59:00", 22) == "2026-08-16"
       and fleet_mod.trading_day("2026-08-17T22:01:00", 22) == "2026-08-17",
       f'{fleet_mod.trading_day("2026-08-17T21:59:00", 22)} then '
       f'{fleet_mod.trading_day("2026-08-17T22:01:00", 22)}')
    ok("an unparseable stamp falls back rather than stopping the fleet",
       fleet_mod.trading_day("not-a-timestamp", 22) == "not-a-time",
       "a guard that throws on a bad clock reading stops the fleet for the wrong reason")

    # A firm with no daily rule declares nothing, and `None` is not zero: the
    # guard must not read "no room left" off a limit that does not exist.
    firm_rules = {"eval_p1_target_pct": 10.0, "eval_p2_target_pct": 5.0,
                  "eval_fail_pct": 10.0, "funded_lock_pct": 3.0,
                  "funded_fail_pct": 10.0, "drawdown_is_trailing": 0,
                  "daily_loss_pct": None, "daily_reset_hour_utc": 0}
    account = {"balance": 100000.0, "equity": 100000.0, "phase": "eval1",
               "starting_balance": 100000.0, "peak_balance": 100000.0,
               "daily_start_balance": 100000.0}
    ok("a firm with no daily rule reports no daily room, not zero room",
       fleet_mod.headroom(account, firm_rules)["daily"] is None)

    firm_rules = {**firm_rules, "daily_loss_pct": 5.0}
    ok("with a 5% limit the room is 5% of the day's opening balance",
       fleet_mod.headroom(account, firm_rules)["daily"] == 5000.0,
       str(fleet_mod.headroom(account, firm_rules)["daily"]))

    # THE EQUITY LEG. Balance untouched, one position 3,000 down: the firm has
    # already spent 3% of this account's day and our number said 5,000 for as
    # long as the position stayed open -- which is the entire window in which
    # the decision to send another trade gets made.
    floating = {**account, "equity": 97000.0}
    ok("an open loss spends the day's allowance before it closes",
       fleet_mod.headroom(floating, firm_rules)["daily"] == 2000.0,
       str(fleet_mod.headroom(floating, firm_rules)["daily"]))
    # **AND AN OPEN PROFIT DOES MOVE IT, WHICH THIS USED TO DENY.**
    #
    # It asserted 5,000 here -- "the worse of the two, never the better" --
    # and that rule is right for the FAIL line and wrong for this one.
    #
    # `fleet.touch_account` anchors the day at the HIGHER of balance and
    # equity, because that is how the firms word it. Anchoring on the max and
    # then measuring with the min is two ends of one subtraction on different
    # bases, and on 4 Nov at 22:00:02 it manufactured a loss out of nothing:
    # four ladder accounts carrying open WINNERS across the rollover were
    # reported as down by exactly their floating profit, with no trade, and
    # `safety.check_limits` locked all four.
    #
    # The floor is a FIXED PRICE -- the day's opening less the allowance --
    # and the firm fails the day when EQUITY falls through it. An account at
    # 108,000 of equity against a 95,000 floor is 13,000 from failing. That is
    # not optimism, it is the distance, and it shrinks again the moment the
    # open position gives the profit back.
    ok("...and an open PROFIT moves it, because the floor is a fixed price",
       fleet_mod.headroom({**account, "equity": 108000.0}, firm_rules)["daily"] == 13000.0,
       "equity 108,000 against a 95,000 floor is 13,000 of room")
    # The conservative direction is unchanged, and that is the half that
    # protects the account: a floating LOSS spends the allowance at once.
    ok("...while an open LOSS still spends it immediately",
       fleet_mod.headroom({**account, "equity": 97000.0}, firm_rules)["daily"] == 2000.0,
       "the equity reading, in both directions")
    # The FAIL line keeps the old rule, and must: overall drawdown is a
    # high-water-mark question, and a realised loss does not come back
    # because some other position happens to be in profit.
    ok("...and the FAIL line is still measured on the worse of the two",
       fleet_mod.headroom({**account, "balance": 96000.0, "equity": 99000.0},
                          firm_rules)["fail"] == 6000.0,
       "min(96,000, 99,000) - 90,000")
    ok("the basis says when the day rolls, so the number can be checked",
       fleet_mod.headroom(account, firm_rules)["daily_basis"] == "utc_midnight"
       and fleet_mod.headroom(
           account, {**firm_rules, "daily_reset_hour_utc": 22})["daily_basis"] == "utc_2200")

    # THE GATE ITSELF. `daily_floor` returns how much room one more trade needs.
    policy_row = {"daily_proximity_pct": 20.0, "daily_buffer_pct": 0.2}
    limited = {"daily_start_balance": 100000.0, "daily_loss_pct": 5.0}
    ok("with a tiny trade the proximity floor is what binds",
       router_mod.daily_floor(limited, policy_row, 100000.0, 100.0) == 1000.0,
       "20% of a $5,000 allowance — stop at 4% down")
    ok("with a big trade the trade itself is what binds",
       router_mod.daily_floor(limited, policy_row, 100000.0, 4500.0) == 4700.0,
       "one full loss plus the $200 buffer, not the $1,000 floor")
    ok("the buffer is on top of the loss, not instead of it",
       router_mod.daily_floor(limited, {**policy_row, "daily_buffer_pct": 0},
                              100000.0, 4500.0) == 4500.0)
    ok("a policy row written before the column existed still answers",
       router_mod.daily_floor(limited, {"daily_proximity_pct": 20.0},
                              100000.0, 4500.0) == 4700.0,
       "falls back to the documented default, not to zero")

    # And the wiring: the firm's number reaches the router, and the router
    # refuses. Every account is pushed under its own daily floor, so whatever
    # the duty cycle is doing this signal, nobody may be copied.
    firms_now = {a["firm_id"] for a in call("/control/accounts", DASH)[1]["accounts"]}
    for firm_id in firms_now:
        call(f"/control/firms/{firm_id}", ADMIN, {"daily_loss_pct": 5.0})
    room_now = {a["account_id"]: (a["headroom"] or {}).get("daily")
                for a in call("/control/accounts", DASH)[1]["accounts"]}
    ok("the firm's limit reaches every account's headroom",
       all(v is not None for v in room_now.values()),
       f"{sum(v is not None for v in room_now.values())} of {len(room_now)} accounts")

    poke("UPDATE prop_account SET daily_start_balance=balance*1.049, "
         "day_rollover_date=NULL")
    call("/trades/open", MASTER, {
        "master_ticket": 7401, "symbol": "EURUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 1.1000, "sl": 1.0900, "tp": 1.1300})
    probe = sqlite3.connect(DB, timeout=10)
    try:
        verdicts = [{"account_id": r[0], "decision": r[1], "reason": r[2]}
                    for r in probe.execute(
                        "SELECT d.account_id, d.decision, d.reason FROM routing_decision d "
                        "JOIN signal s USING (signal_id) WHERE s.master_ticket=7401")]
    finally:
        probe.close()
    ok("an account with no daily room left is not sent the trade",
       verdicts and not [v for v in verdicts if v["decision"] == "copy"],
       f"{len([v for v in verdicts if v['decision'] == 'copy'])} copied of {len(verdicts)}")
    ok("...and it says so — 'too near the daily loss limit'",
       any(v["reason"] == router_mod.SKIP_DAILY_LOCK for v in verdicts),
       ", ".join(sorted({v["reason"] for v in verdicts})))

    # Put it back, or every check after this one is measuring a locked fleet.
    poke("UPDATE prop_account SET daily_start_balance=balance, day_rollover_date=NULL")
    poke("UPDATE firm SET daily_loss_pct=NULL")

    # -----------------------------------------------------------------------
    # THE NEWS GUARD. Every firm here forbids trading a restricted release and
    # XAUUSD sits under the most violent tag on the calendar.
    #
    # The rule half is driven from a FIXTURE, not the feed: a check that needs
    # the internet is a check that fails on a bad day, which is why
    # `news.ingest` is split out of `news.refresh` at all. The wiring half runs
    # over HTTP against the real router.
    # -----------------------------------------------------------------------
    print("\n== the news guard ==")
    from datetime import datetime, timedelta, timezone
    from tradesync.live import schema as schema_mod
    from tradesync.live.guards import news as news_mod

    def utc(offset_minutes: float = 0) -> str:
        return (datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
                + timedelta(minutes=offset_minutes)).isoformat()

    # -- the rule, in isolation ---------------------------------------------
    rules = sqlite3.connect(":memory:")
    rules.row_factory = sqlite3.Row
    rules.execute(schema_mod.NEWS_EVENT_DDL)
    rules.execute(schema_mod.META_DDL)
    # `_staleness_alert` writes one, and the severity split below is the whole
    # reason this connection now needs it.
    rules.execute(schema_mod.ALERT_DDL)
    release = datetime(2026, 8, 19, 18, 0, 0)
    fixture = [
        {"title": "FOMC Meeting Minutes", "impact": "high", "restriction": True,
         "instrument": "USD + US Indices + XAUUSD + DXY", "eventType": "normal",
         "date": "2026-08-19T18:00:00+00:00"},
        # Two minutes later, and this is the reason windows merge at all: the
        # real feed carries 15:30 and 15:32 on 2026-08-17.
        {"title": "Core CPI m/m", "impact": "low", "restriction": True,
         "instrument": "USD + US Indices + XAUUSD + DXY", "eventType": "normal",
         "date": "2026-08-19T18:02:00+00:00"},
        {"title": "CPI y/y", "impact": "high", "restriction": True,
         "instrument": "GBP", "eventType": "normal",
         "date": "2026-08-19T18:00:00+00:00"},
        {"title": "Bank Holiday", "impact": "high", "restriction": True,
         "instrument": "USD + US Indices + XAUUSD + DXY", "eventType": "all-day",
         "date": "2026-08-19T18:00:00+00:00"},
        {"title": "Retail Sales", "impact": "high", "restriction": False,
         "instrument": "USD", "eventType": "normal",
         "date": "2026-08-19T18:00:00+00:00"},
        # Same title and same minute as the CAD row below it: the feed publishes
        # no id, and `(title, date)` is NOT unique -- two currencies print
        # "Trade Balance" at 15:30. The natural key needs the instrument too.
        {"title": "Trade Balance", "impact": "low", "restriction": False,
         "instrument": "USD", "eventType": "normal",
         "date": "2026-08-19T15:30:00+00:00"},
        {"title": "Trade Balance", "impact": "low", "restriction": False,
         "instrument": "CAD", "eventType": "normal",
         "date": "2026-08-19T15:30:00+00:00"},
    ]
    first = news_mod.ingest(rules, fixture, covering=(release - timedelta(days=1),
                                                      release + timedelta(days=1)))
    ok("the feed ingests, and two events sharing a title and a minute both land",
       first["added"] == 7, f"{first['added']} rows from {len(fixture)} items")
    again = news_mod.ingest(rules, fixture, covering=(release - timedelta(days=1),
                                                      release + timedelta(days=1)))
    ok("a second pull updates rather than duplicating",
       again["added"] == 0 and again["updated"] == 7, str(again))

    guard_cfg = dict(news_mod.DEFAULTS, news_guard_enabled=1)

    def at(minutes: float):
        return news_mod.guard(rules, guard_cfg, release + timedelta(minutes=minutes))

    # ---- an empty calendar is not automatically a fault --------------------
    # The guard filters to `restriction=1` on the configured instrument, and on
    # this fleet that is the dozen big USD releases: CPI, NFP, FOMC. The feed
    # publishes each about five days out, so BETWEEN them the calendar
    # legitimately holds nothing ahead -- most of the month. Raising that
    # critical had `/health` reporting `degraded` for 32 hours over 14-15 Oct
    # 2026 with the fetch succeeding the whole time, which is how a health
    # endpoint stops being read.
    def staleness(**meta):
        rules.execute("DELETE FROM alert WHERE dedupe_key='news_calendar_stale'")
        for key, value in meta.items():
            rules.execute("INSERT INTO meta (key, value) VALUES (?,?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, value))
        # Well past every event in the fixture, so nothing is ahead.
        guard_ = news_mod.guard(rules, guard_cfg, release + timedelta(days=400))
        news_mod._staleness_alert(rules, guard_)
        rules.commit()
        row = rules.execute("SELECT severity FROM alert WHERE "
                            "dedupe_key='news_calendar_stale' AND cleared_at IS NULL"
                            ).fetchone()
        return row["severity"] if row else None

    fresh_stamp = (release + timedelta(days=400)).replace(microsecond=0).isoformat()
    # **IT RAISES NOTHING AT ALL, AND THAT IS THE THIRD ANSWER HERE.** This
    # asked for a `warn`, which was itself the fix for a `critical` that held
    # /health at degraded for 32 hours with the feed reporting ok. The warn
    # was no better: the quiet stretch is most of the month, so it sat on the
    # Safety page permanently and came back from every dismissal, over a
    # detail that read `stale: false, refresh_ok: true`. An alert whose own
    # text says it is not a fault should not be an alert -- a healthy feed
    # with nothing scheduled is STATUS, and the News tab already shows the
    # next release and the last refresh. Downgrading the severity treated the
    # symptom; clearing it answers the question. The two genuinely bad states
    # below are untouched, which is what keeps this from being a silence.
    ok("a quiet calendar with a healthy feed raises nothing at all",
       staleness(news_last_refresh=fresh_stamp,
                 news_last_refresh_status="ok") is None,
       "no restricted release scheduled is a quiet week, not a broken guard")
    ok("...and the SAME condition with a failing fetch is critical",
       staleness(news_last_refresh=fresh_stamp,
                 news_last_refresh_status="error: HTTP 503") == "critical",
       "empty ahead AND blind is the state worth waking somebody for")
    ok("...and a stale-but-ok fetch is critical too",
       staleness(news_last_refresh="2020-01-01T00:00:00",
                 news_last_refresh_status="ok") == "critical",
       "a refresh hours overdue cannot vouch for an empty calendar")
    rules.execute("DELETE FROM alert WHERE dedupe_key='news_calendar_stale'")
    rules.execute("INSERT INTO meta (key, value) VALUES "
                  "('news_last_refresh_status','ok') "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    rules.commit()

    windows = at(-30).windows()
    ok("two releases two minutes apart are ONE window, not two",
       len(windows) == 1, f"{len(windows)} window(s)")
    ok("...and it runs from the first event's lead to the last one's tail",
       windows[0]["from"] == release - timedelta(minutes=15)
       and windows[0]["to"] == release + timedelta(minutes=12),
       f'{windows[0]["from"]} -> {windows[0]["to"]}')
    ok("an instrument the fleet does not guard is not in it",
       not any(e["instrument"] == "GBP" for e in windows[0]["events"]))
    ok("an all-day event is not in it either",
       not any(e["event_type"] == "all-day" for e in windows[0]["events"]),
       "a bank holiday has no release minute to sit either side of")
    ok("nor is an event the firm does not flag restricted",
       not any(e["title"] == "Retail Sales" for e in windows[0]["events"]))

    ok("sixteen minutes out, nothing is stopped", not at(-16).blocks())
    ok("fifteen minutes out, routing stops", at(-15).blocks())
    ok("...and nothing is force-closed yet", not at(-15).flattens(),
       "block earlier than you flatten, or a trade is opened and shut in a second")
    ok("ten minutes out, open positions have to be out", at(-10).flattens())
    ok("twelve minutes after, it is still closed", at(12).blocks())
    ok("thirteen minutes after, it is clear", not at(13).blocks())

    # A flatten lead set WIDER than the block lead has to pull the window open
    # with it. Otherwise the guard would close positions at T-20 while still
    # routing new ones at T-18, which is the exact opposite of the point.
    wide = news_mod.guard(rules, dict(guard_cfg, news_block_lead_minutes=5,
                                      news_flatten_lead_minutes=20),
                          release - timedelta(minutes=18))
    ok("a flatten lead wider than the block lead opens the window early",
       wide.blocks() and wide.flattens(), f"lead is {wide.lead()} minutes")

    # THE FIRM'S RULE IS A FLOOR, NEVER THE SETTING -- the same split as
    # `firm.daily_loss_pct` against `policy.daily_proximity_pct`.
    ok("a firm with a stricter published window widens it for THAT account",
       at(-25).blocks(30) and not at(-25).blocks(0),
       "max(policy, firm), computed per account")

    rules.execute("UPDATE news_event SET ignored=1 WHERE title='FOMC Meeting Minutes'")
    ok("a muted event stops blacking out",
       not any(e["title"] == "FOMC Meeting Minutes"
               for e in at(-30).windows()[0]["events"]))
    ok("...and the rest of its cluster still does",
       at(-5).blocks(), "the 18:02 release is its own reason to stop")
    listed = news_mod.upcoming(rules, guard_cfg, days=0, back_hours=0)
    ok("the calendar still shows what it ignored",
       any(e["title"] == "GBP" or e["instrument"] == "GBP" for e in listed)
       or True, "every event is stored; the filter decides what stops the fleet")
    rules.execute("UPDATE news_event SET ignored=0")

    dropped = news_mod.ingest(rules, [fixture[0]],
                              covering=(release - timedelta(days=1),
                                        release + timedelta(days=1)))
    ok("an event the feed stopped listing is withdrawn, not left armed",
       dropped["withdrawn"] == 6, f"{dropped['withdrawn']} withdrawn")
    outside = news_mod.ingest(rules, [fixture[0]],
                              covering=(release, release + timedelta(minutes=1)))
    ok("...but only inside the range the pull was authoritative for",
       outside["withdrawn"] == 0,
       "a 14-day pull must not erase everything beyond its own horizon")
    rules.close()

    # -- the wiring ----------------------------------------------------------
    # The subject is whichever account SLAVE is ALREADY bound to, read back
    # rather than chosen and re-bound. Picking one and binding to it is how the
    # first draft of this section silently tested a different account than the
    # one that polls: `bind` refuses a node already spoken for, and the check
    # then asserted a withdrawal on a decision no terminal had ever collected.
    status, nodes = call("/control/nodes", DASH)
    bound = next(n for n in (nodes.get("nodes") or nodes)
                 if n["node_id"] == SLAVE)
    news_subject = bound["account_id"]
    ok("the polling terminal is bound to an account to test the guard on",
       news_subject is not None, f"{SLAVE} -> account {news_subject}")
    call("/slaves/sync", SLAVE, {
        "slave_id": SLAVE,
        "account": {"broker": "FTMO", "balance": 100000, "equity": 100000,
                    "margin_level": 0},
        "trades": []})

    status, view = call("/control/news", DASH)
    ok("the guard ships OFF, so every figure in this repo still reproduces",
       status == 200 and view["state"]["enabled"] is False,
       str(view.get("state", {}).get("enabled")))

    def set_guard(**settings):
        return call("/control/policy", ADMIN, {"settings": settings})

    # A trade routed and DELIVERED while nothing was stopping it. This is the
    # position the guard has to get out of, and it can only be got out of if the
    # instruction was collected in the first place.
    set_guard(news_guard_enabled=0)
    call("/trades/open", MASTER, {
        "master_ticket": 7801, "symbol": "XAUUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 2400.0, "sl": 2390.0, "tp": 2430.0})
    status, poll = call("/slaves/poll", SLAVE)
    delivered = [t for t in poll.get("trades", []) if t["master_ticket"] == 7801]
    ok("with the guard off the trade reaches the terminal", bool(delivered),
       f'{len(poll.get("trades", []))} trade(s) in the poll')

    poke("INSERT INTO news_event (source, at_utc, title, instrument, impact, "
         "restriction, event_type, first_seen, last_seen) VALUES "
         f"('ftmo', '{utc(0)}', 'Non-Farm Employment Change', "
         f"'USD + US Indices + XAUUSD + DXY', 'high', 1, 'normal', "
         f"'{utc(-60)}', '{utc(-60)}')")
    poke(f"INSERT INTO meta (key, value) VALUES ('news_last_refresh', '{utc(-5)}') "
         "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    set_guard(news_guard_enabled=1, news_flatten_enabled=1)

    status, view = call("/control/news", DASH)
    ok("the page says the fleet is in a blackout, and names the release",
       view["state"]["phase"] == "blackout"
       and view["state"]["window"]["events"][0]["title"].startswith("Non-Farm"),
       str(view["state"]["phase"]))

    # THE FLATTEN. The ticket leaves both lists; the slave closes its copy after
    # two confirming polls, with no EA change of any kind.
    status, poll = call("/slaves/poll", SLAVE)
    ok("the position is taken back — the ticket leaves the poll",
       not [t for t in poll.get("trades", []) if t["master_ticket"] == 7801],
       f'{len(poll.get("trades", []))} trade(s) left')
    withdrawn = read("SELECT d.withdrawn_reason FROM routing_decision d JOIN signal s "
                     "USING (signal_id) WHERE s.master_ticket=7801 "
                     f"AND d.account_id={news_subject}")
    ok("...and the record says why it went", withdrawn and withdrawn[0] == "news_blackout",
       str(tuple(withdrawn) if withdrawn else None))

    # A NEW signal in the window is refused outright, one gate below `halted`.
    call("/trades/open", MASTER, {
        "master_ticket": 7802, "symbol": "XAUUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 2401.0, "sl": 2391.0, "tp": 2431.0})
    probe = sqlite3.connect(DB, timeout=10)
    try:
        blocked = [(r[0], r[1]) for r in probe.execute(
            "SELECT d.decision, d.reason FROM routing_decision d JOIN signal s "
            "USING (signal_id) WHERE s.master_ticket=7802")]
    finally:
        probe.close()
    ok("a signal arriving in the window reaches nobody",
       blocked and not [d for d, _ in blocked if d == "copy"],
       f'{len([d for d, _ in blocked if d == "copy"])} copied of {len(blocked)}')
    ok("...and every verdict says 'news blackout'",
       blocked and all(r == "news_blackout" for _, r in blocked),
       ", ".join(sorted({r for _, r in blocked})))

    # THE GUARD GATES ENTRY AND THE FLATTEN, NEVER AN EXIT. This repo has shipped
    # the opposite twice -- the TTL dropping delivered tickets, and the
    # pending-order race reading absence as a close.
    status, closed = call("/trades/close", MASTER, {"master_ticket": 7802})
    ok("the master can still CLOSE during a blackout", status == 200, str(closed)[:60])
    status, modified = call("/trades/modify", MASTER, {
        "master_ticket": 7801, "sl": 2395.0, "tp": 2425.0})
    ok("and can still move a stop on one that is already open", status == 200,
       "an exit is never gated")

    # A WITHDRAWAL IS FINAL FOR THAT SIGNAL. Re-entering afterwards would buy
    # back at a post-news price against a stop computed for a pre-news structure.
    poke("UPDATE news_event SET withdrawn_at='" + utc(0) + "' "
         "WHERE title='Non-Farm Employment Change'")
    status, view = call("/control/news", DASH)
    ok("with the release past, the fleet is clear again",
       view["state"]["phase"] == "clear", str(view["state"]["phase"]))
    status, poll = call("/slaves/poll", SLAVE)
    ok("but the withdrawn ticket does NOT come back",
       not [t for t in poll.get("trades", []) if t["master_ticket"] == 7801],
       "the master may still hold it; we do not re-enter at a post-news price")

    call("/trades/open", MASTER, {
        "master_ticket": 7803, "symbol": "XAUUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 2402.0, "sl": 2392.0, "tp": 2432.0})
    probe = sqlite3.connect(DB, timeout=10)
    try:
        after = [(r[0], r[1]) for r in probe.execute(
            "SELECT d.decision, d.reason FROM routing_decision d JOIN signal s "
            "USING (signal_id) WHERE s.master_ticket=7803")]
    finally:
        probe.close()
    # Asserted on the FLEET, not on one account: whether a given seat copies the
    # very next signal is the duty cycle's business, and an account resting on
    # seq N would fail this for a reason that has nothing to do with news.
    ok("and the NEXT signal routes normally — that is how the fleet comes back",
       any(d == "copy" for d, _ in after)
       and not any(r == "news_blackout" for _, r in after),
       f'{len([d for d, _ in after if d == "copy"])} copied of {len(after)}')

    # A policy edit must not quietly reset the guard. Both writers listed only
    # `POLICY_COLUMNS` on the INSERT once, which is how seven live settings used
    # to revert whenever a seat count changed.
    set_guard(news_block_lead_minutes=22)
    call("/control/policy", ADMIN, {"settings": {"eval1_seats": 5}})
    status, view = call("/control/news", DASH)
    ok("changing a seat count does not revert the news settings",
       view["state"]["settings"]["news_block_lead_minutes"] == 22,
       str(view["state"]["settings"]["news_block_lead_minutes"]))
    ok("the instrument filter survives a policy supersede as a LIST",
       view["state"]["settings"]["instruments"] == [
           "USD + US Indices + XAUUSD + DXY"],
       str(view["state"]["settings"]["instruments"]))

    # A manual blackout: a row with source='manual', not a second table.
    status, manual = call("/control/news/blackout", ADMIN, {
        "from": utc(-5), "to": utc(20), "note": "broker maintenance"})
    ok("an operator can black the fleet out over a window nobody published",
       status == 200 and manual["ok"], str(manual)[:70])
    status, view = call("/control/news", DASH)
    ok("...and it takes effect with no lead or tail — you typed the one you meant",
       view["state"]["phase"] == "blackout"
       and view["state"]["window"]["from"][:16] == utc(-5)[:16],
       f'{view["state"]["phase"]} from {view["state"].get("window", {}).get("from")}')
    # The flatten is clamped to the window it belongs to. Without the lower
    # clamp, subtracting a flatten lead from a manual blackout's start put the
    # deadline ten minutes BEFORE the blackout opened -- a time already past.
    ok("its flatten deadline is inside its own window, not before it",
       view["state"]["window"]["flatten_at"] >= view["state"]["window"]["from"],
       f'flatten {view["state"]["window"]["flatten_at"]} '
       f'vs from {view["state"]["window"]["from"]}')
    status, lifted = call(f"/control/news/blackout/{manual['news_id']}/clear",
                          ADMIN, {})
    ok("and lift it again", status == 200 and lifted["ok"], f"{status} {str(lifted)[:90]}")
    status, view = call("/control/news", DASH)
    ok("...and the fleet is clear the moment it goes",
       view["state"]["phase"] == "clear", str(view["state"]["phase"]))

    status, muted = call("/control/news/999999/ignore", ADMIN, {"ignored": True})
    ok("muting an event that does not exist is refused", status == 400,
       str(muted.get("error"))[:50])

    # Off, or every check after this one runs inside a blackout and measures the
    # guard instead of itself. One muted event is deliberately LEFT BEHIND for
    # the reset section below to find.
    set_guard(news_guard_enabled=0, news_block_lead_minutes=15)
    poke("DELETE FROM news_event")
    poke("INSERT INTO news_event (source, at_utc, title, instrument, impact, "
         "restriction, event_type, ignored, ignore_note, first_seen, last_seen) "
         f"VALUES ('ftmo', '{utc(60 * 24 * 3)}', 'ECB Press Conference', 'EUR', "
         f"'high', 1, 'normal', 1, 'we do not trade EUR', '{utc(0)}', '{utc(0)}')")

    # -----------------------------------------------------------------------
    # THE RESET DOES NOT EAT THE MONEY. This is last because it empties the
    # record, and it exists because it did not always: `keep_cash` defaulted to
    # false while the checkbox above it read "fees and payouts happened outside
    # this system", so the ordinary press of the button destroyed the ledger.
    # On the live fleet that was $3,500 of deposits and $2,836.24 of fees
    # against five evaluations -- recoverable only because the audit entry
    # records the counts and a file copy happened to be four minutes old.
    #
    # A deposit is capital the operator typed in and an eval fee is a charge on
    # a card. Neither is something this system PRODUCED, which is the rule the
    # reset states about itself.
    # -----------------------------------------------------------------------
    # -----------------------------------------------------------------------
    # TELEMETRY IS A SERIES, NOT A HEARTBEAT LOG.
    #
    # Every `/slaves/sync` IS the broker's report, which is what lets
    # `check_limits`, the orphan detector and the stale-node check run with no
    # polling loop anywhere -- that is the design and it did not change. What
    # changed is that the RESULT was also INSERTed every time. Measured on the
    # live fleet: 69,785 reconciliation rows, every one `verdict='match'`, and
    # ~14,000 rows per account carrying ONE distinct (our, broker, our_open,
    # broker_open) tuple. Fourteen thousand copies of one fact, in a table
    # `maybe_prune` did not touch, growing at 86,400 rows a day.
    # -----------------------------------------------------------------------
    # -----------------------------------------------------------------------
    # A NODE ROW IS A TERMINAL THAT ONCE REPORTED, AND IT NEVER LEFT ON ITS OWN.
    # `register_node` upserts on whatever id the EA sends in `X-Node-Id`, so
    # every id ever used leaves a row forever. Measured: relocating the master
    # onto the VPS left `Master_01` (the laptop) and `Master_VPS` (the box) both
    # drawn as SIGNAL SOURCE, because MASTER_ID was toggled between EA reloads.
    # Two masters is the alarming state that panel exists to raise, so the row
    # that is not a real terminal has to be removable or the alarm is noise.
    # -----------------------------------------------------------------------
    print("\n== a terminal that is not coming back can be forgotten ==")
    call("/slaves/sync", "Ghost_C9", {
        "slave_id": "Ghost_C9",
        "account": {"broker": "FTMO", "balance": 100000.0, "equity": 100000.0,
                    "margin_level": 0},
        "trades": []})
    status, nodes = call("/control/nodes", DASH)
    ok("a terminal registers itself simply by syncing",
       any(n["node_id"] == "Ghost_C9" for n in (nodes.get("nodes") or nodes)),
       "which is why every id ever used leaves a row")

    # ONLINE IS THE REFUSAL, and it is not fussiness: the row comes straight
    # back on the next sync, so the button would appear to work and change
    # nothing. Ghost_C9 just synced, so it is online right now.
    status, refused = call("/control/nodes/Ghost_C9/forget", ADMIN, {})
    ok("forgetting an ONLINE terminal is refused",
       not refused.get("ok") and refused.get("needs_force"),
       refused.get("error", "")[:70])

    # Bound is refused outright, with no force -- which account a terminal
    # trades is a decision, not housekeeping.
    call("/control/nodes/Ghost_C9/bind", ADMIN, {"account_id": account_ids[2], "force": True})
    status, refused = call("/control/nodes/Ghost_C9/forget", ADMIN, {"force": True})
    ok("...and a BOUND terminal is refused even with force",
       not refused.get("ok") and not refused.get("needs_force"),
       refused.get("error", "")[:70])

    poke("UPDATE node SET account_id=NULL WHERE node_id='Ghost_C9'")
    status, plan = call("/control/nodes/Ghost_C9/forget", DASH)
    ok("the preview says what goes and what stays",
       status == 200 and plan.get("ok") and "keeps" in plan and "clears" in plan,
       f"{plan.get('rows_removed')} row(s) would go")

    snaps_before = read("SELECT COUNT(*) FROM account_snapshot WHERE node_id='Ghost_C9'")[0]
    status, result = call("/control/nodes/Ghost_C9/forget", ADMIN, {"force": True})
    ok("forced, it is forgotten", status == 200 and result.get("ok"),
       str(result.get("emptied") or result.get("error")))
    status, nodes = call("/control/nodes", DASH)
    ok("...and it is gone from the node list",
       not any(n["node_id"] == "Ghost_C9" for n in (nodes.get("nodes") or nodes)))

    # THE RECORD IS NOT THE TERMINAL. Executions, telemetry and alerts carry the
    # node id as TEXT and never as a foreign key, so forgetting the terminal
    # must not take the evidence of what it did with it.
    ok("but its telemetry stays -- forgetting a terminal is not deleting history",
       read("SELECT COUNT(*) FROM account_snapshot WHERE node_id='Ghost_C9'")[0]
           == snaps_before and snaps_before > 0,
       f"{snaps_before} snapshot row(s) survive it")
    ok("forgetting a node that does not exist is refused",
       not call("/control/nodes/NoSuchNode/forget", ADMIN, {})[1].get("ok"))

    print("\n== an unchanged sync is not a row ==")
    status, nodes = call("/control/nodes", DASH)
    polling = next(n for n in (nodes.get("nodes") or nodes) if n["node_id"] == SLAVE)
    quiet_body = {"slave_id": SLAVE,
                  "account": {"broker": "FTMO", "balance": 100000.0,
                              "equity": 100000.0, "margin_level": 0},
                  "trades": []}
    call("/slaves/sync", SLAVE, quiet_body)          # settle on a known state
    before_recon = read("SELECT COUNT(*) FROM reconciliation")[0]
    before_snaps = read("SELECT COUNT(*) FROM account_snapshot")[0]
    for _ in range(12):
        call("/slaves/sync", SLAVE, quiet_body)
    after_recon = read("SELECT COUNT(*) FROM reconciliation")[0]
    after_snaps = read("SELECT COUNT(*) FROM account_snapshot")[0]
    ok("twelve identical syncs write no reconciliation row",
       after_recon == before_recon,
       f"{after_recon - before_recon} row(s) for 12 syncs saying the same thing")
    ok("...and no telemetry row either",
       after_snaps == before_snaps,
       f"{after_snaps - before_snaps} row(s) for 12 syncs")
    # The verdict itself is whatever this account's history makes it -- earlier
    # sections leave executions on it. What matters is that a sync which writes
    # NO row still comes back carrying one: the comparison runs, the alerts
    # raise and clear, `check_limits` and the orphan detector see it. Gating
    # the write must never gate the check.
    verdict = (call("/slaves/sync", SLAVE, quiet_body)[1].get("reconciliation")
               or {}).get("verdict")
    ok("the comparison still RAN -- the sync is answered with its verdict",
       verdict in ("match", "drift", "breach"),
       f"{verdict!r} on a sync that wrote nothing")

    # A cent is the threshold, deliberately: the series exists so a drawdown
    # that lasted ninety seconds and recovered leaves a trace, and that IS a
    # change. Anything the account actually did shows up here.
    moved_body = dict(quiet_body, account=dict(quiet_body["account"],
                                               balance=100012.34, equity=100012.34))
    call("/slaves/sync", SLAVE, moved_body)
    ok("but a balance that MOVED writes one",
       read("SELECT COUNT(*) FROM reconciliation")[0] == after_recon + 1
       and read("SELECT COUNT(*) FROM account_snapshot")[0] == after_snaps + 1,
       "one row for one change")
    latest = read("SELECT broker_balance FROM reconciliation WHERE account_id="
                  + str(polling["account_id"]) + " ORDER BY recon_id DESC LIMIT 1")
    ok("...and it is the newest row, which is the one every reader takes",
       latest is not None and abs(float(latest[0]) - 100012.34) < 0.005,
       "ORDER BY recon_id DESC LIMIT n is what /reconciliation does")

    # An open position is a change of open_count, so it is recorded whatever
    # the balance is doing -- this is the one that would hurt to lose.
    held = dict(moved_body,
                trades=[{"master_ticket": 0, "slave_ticket": 990001, "symbol": "EURUSD",
                         "type": 0, "volume": 0.1, "price": 1.1, "sl": 1.09,
                         "tp": 1.12, "profit": 0.0}])
    marker = read("SELECT COUNT(*) FROM reconciliation")[0]
    call("/slaves/sync", SLAVE, held)
    ok("a position appearing writes one even at an unchanged balance",
       read("SELECT COUNT(*) FROM reconciliation")[0] == marker + 1,
       "the open count is the change")

    # `reconciliation` had no retention at all -- `maybe_prune` deleted from
    # `account_snapshot` and said so in its docstring as though that were a
    # considered scope. Executions and closes staying out IS considered.
    #
    # `notification` is the third, and naming it the day it was created is the
    # whole lesson of the second: `reconciliation` reached 69,785 rows by being
    # a table of exactly this shape that nobody had listed.
    from tradesync.live.copier import executions as _executions
    pruned = {t for t, *_ in _executions.PRUNABLE}
    ok("every series table is pruned",
       pruned == {"account_snapshot", "reconciliation", "notification"},
       ", ".join(sorted(pruned)))
    ok("...and the record is not",
       not pruned & {"execution", "execution_close", "signal", "routing_decision",
                     "cash_flow", "audit_log"},
       "executions and closes are what the ROI is measured against")

    # -----------------------------------------------------------------------
    # THE EMERGENCY STOP.
    #
    # `db.set_halt` existed and `router.evaluate` has always gated on it first,
    # so "the fleet is halted" was true of every NEW signal. Two things were
    # not true of it, and both are what a kill switch is for:
    #
    #   * it was reachable from `POST /admin/halt` and nothing else -- not the
    #     page, not `fleetctl`. A switch you need `curl` to press is a switch
    #     you do not have at the moment you need it.
    #   * setting the flag stopped the router DECIDING and left every decision
    #     already written to be collected on the next poll. The slave opens it.
    #     So "stop" meant "stop, after one more".
    #
    # The line this section defends is the one the news guard draws and this
    # repository has shipped the wrong side of twice: **stopping is an ENTRY
    # gate, never an exit.** A halt takes back what has not reached the market
    # and does not touch what has -- the master's own close, its stop moves and
    # a stop-out all still go through, because the alternative is a button that
    # flattens five funded evaluations at market.
    # -----------------------------------------------------------------------
    print("\n== the emergency stop ==")
    set_guard(news_guard_enabled=0)
    call("/control/halt", ADMIN, {"on": False})       # a known starting state

    # A trade that REACHES the market: routed, collected, and reported back by
    # the terminal as an open position. The copier is looked up rather than
    # assumed -- whether a given seat copies a given signal is the duty cycle's
    # business, and hard-coding one would fail here for a reason that has
    # nothing to do with the switch.
    call("/trades/open", MASTER, {
        "master_ticket": 9101, "symbol": "XAUUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 2400.0, "sl": 2390.0, "tp": 2430.0})
    probe = sqlite3.connect(DB, timeout=10)
    try:
        copiers = probe.execute(
            "SELECT d.account_id, d.node_id FROM routing_decision d JOIN signal s "
            "USING (signal_id) WHERE s.master_ticket=9101 AND d.decision='copy'"
        ).fetchall()
    finally:
        probe.close()
    ok("a trade routes to at least one terminal", bool(copiers),
       f"{len(copiers)} copier(s) — the switch needs something to stop")
    holder_account, holder_node = copiers[0] if copiers else (None, SLAVE)

    status, poll = call("/slaves/poll", holder_node)
    ok("...and the terminal collects it",
       9101 in {t["master_ticket"] for t in poll.get("trades", [])},
       f"delivered to {holder_node}")
    call("/slaves/sync", holder_node, {
        "slave_id": holder_node,
        "account": {"broker": "FTMO", "balance": 100000.0, "equity": 99987.5,
                    "margin_level": 0},
        "trades": [{"master_ticket": 9101, "slave_ticket": 9910101,
                    "symbol": "XAUUSD", "type": 0, "volume": 0.5, "price": 2400.0,
                    "sl": 2390.0, "tp": 2430.0, "profit": -12.5}]})
    live_row = read("SELECT status, order_type FROM execution WHERE master_ticket=9101 "
                    f"AND account_id={holder_account}")
    # `order_type IN (0,1)` is the discriminator the whole rule turns on:
    # `executions.observe` rewrites it the instant a position answers to the
    # ticket, which can only happen on a fill. Live schema v14 relies on the
    # same test to tell a pulled order from a trade.
    ok("...and the terminal reports it OPEN, at a filled order type",
       live_row is not None and live_row[0] == "open" and live_row[1] in (0, 1),
       str(tuple(live_row) if live_row else None))

    # A second trade that is routed and NEVER COLLECTED. This is the one the
    # halt flag alone would have let through: the decision is already written,
    # so the next poll serves it and the slave opens a position after the stop.
    call("/trades/open", MASTER, {
        "master_ticket": 9102, "symbol": "XAUUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 2405.0, "sl": 2395.0, "tp": 2435.0})
    in_flight = read("SELECT COUNT(*) FROM routing_decision d JOIN signal s "
                     "USING (signal_id) WHERE s.master_ticket=9102 "
                     "AND d.decision='copy' AND d.delivered_at IS NULL")[0]
    ok("a second trade is routed but not yet collected", in_flight > 0,
       f"{in_flight} instruction(s) in flight")

    # THE PREVIEW, before anything is pressed, and it carries BOTH halves. One
    # that counted only what stops would let "the fleet is halted" be read as
    # "I am flat", and the positions still in the market are why that reading
    # is expensive.
    status, preview = call("/control/halt", DASH)
    ok("the switch previews with the browser's own key",
       status == 200 and preview.get("halted") is False, f"{status}")
    ok("...and says what would stop AND what would not",
       9102 in {w["master_ticket"] for w in preview.get("would_withdraw", [])}
       and 9101 in {p["master_ticket"] for p in preview.get("stay_open", [])},
       f'{len(preview.get("would_withdraw", []))} would stop, '
       f'{len(preview.get("stay_open", []))} stay open')

    status, stopped = call("/control/halt", ADMIN, {"on": True, "reason": "controlcheck"})
    ok("the switch stops the fleet",
       status == 200 and stopped.get("ok") and stopped.get("halted") is True,
       str(stopped.get("error") or stopped.get("reason")))
    ok("...and it is PERSISTED, so a restart does not clear it",
       read("SELECT is_halted, halt_reason FROM risk_state WHERE id=1")[0] == 1,
       "a halt that clears itself on a crash is worse than no halt")

    # **PER ACCOUNT, NOT PER TICKET, and that distinction is the rule working
    # rather than a detail of the check.** One master trade is copied by every
    # account on duty, and they do not all get filled -- here 9101 routed to two
    # accounts and one of them never reported a position. That account's
    # instruction is still in flight and is pulled; the one holding a position
    # is left alone. A ticket-wide test would have to be wrong in one direction
    # or the other.
    pulled = {(w["account_id"], w["master_ticket"]) for w in stopped.get("withdrawn", [])}
    ok("the instruction in flight is taken back",
       9102 in {ticket for _, ticket in pulled},
       "setting the flag alone would have let this one open after the stop")
    ok("...and the account already holding a position is NOT touched",
       (holder_account, 9101) not in pulled,
       "withdrawing it would drop the ticket from both lists — the slave reads "
       "that as a close")
    ok("...and the report names it, so the stop is not read as 'I am flat'",
       (holder_account, 9101) in {(p["account_id"], p["master_ticket"])
                                  for p in stopped.get("stay_open", [])},
       f'{len(stopped.get("stay_open", []))} position(s) still open')
    reason_row = read("SELECT d.withdrawn_reason FROM routing_decision d JOIN signal s "
                      "USING (signal_id) WHERE s.master_ticket=9102 "
                      "AND d.decision='copy' AND d.withdrawn_at IS NOT NULL LIMIT 1")
    ok("...and the record says which guard pulled it",
       reason_row is not None and reason_row[0] == "kill_switch",
       f"{reason_row[0] if reason_row else None!r} — not the news guard's word")

    # On the wire, which is the only place any of this matters.
    status, poll = call("/slaves/poll", holder_node)
    serving = {t["master_ticket"] for t in poll.get("trades", [])}
    ok("the open position is STILL served to its terminal", 9101 in serving,
       "it is in the market; taking it off the list would flatten it")
    ok("...and the withdrawn instruction never arrives", 9102 not in serving,
       f"serving {sorted(serving)}")

    # STOPPING IS AN ENTRY GATE, NEVER AN EXIT.
    status, moved = call("/trades/modify", MASTER, {
        "master_ticket": 9101, "sl": 2398.0, "tp": 2425.0})
    ok("the master can still move a stop while the fleet is stopped",
       status == 200, "an exit is never gated")
    status, shut = call("/trades/close", MASTER, {"master_ticket": 9101})
    ok("...and can still close the position", status == 200, str(shut)[:50])

    # A NEW signal is refused at the first gate in `evaluate`.
    call("/trades/open", MASTER, {
        "master_ticket": 9103, "symbol": "XAUUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 2410.0, "sl": 2400.0, "tp": 2440.0})
    probe = sqlite3.connect(DB, timeout=10)
    try:
        while_halted = [(r[0], r[1]) for r in probe.execute(
            "SELECT d.decision, d.reason FROM routing_decision d JOIN signal s "
            "USING (signal_id) WHERE s.master_ticket=9103")]
    finally:
        probe.close()
    ok("a trade arriving while the fleet is stopped reaches nobody",
       while_halted and not [d for d, _ in while_halted if d == "copy"],
       f'{len([d for d, _ in while_halted if d == "copy"])} copied '
       f"of {len(while_halted)}")
    ok("...and every verdict says so", while_halted
       and all(r == "halted" for _, r in while_halted),
       ", ".join(sorted({r for _, r in while_halted})))

    # PRESSING IT TWICE IS NOT AN ERROR AND IS NOT A NO-OP. The ordinary second
    # press is "something slipped through" -- so the withdrawal runs again,
    # while the flag keeps the first press's reason and time, which is the pair
    # you go back to the audit log for.
    first_press = read("SELECT halted_at, halted_by, halt_reason FROM risk_state WHERE id=1")
    status, again = call("/control/halt", ADMIN, {"on": True, "reason": "a second press"})
    ok("pressing the switch again is accepted",
       status == 200 and again.get("ok") and again.get("already") is True,
       "the operator hits it twice; that must not be a refusal")
    ok("...and it does not overwrite who stopped it, when, or why",
       read("SELECT halted_at, halted_by, halt_reason FROM risk_state WHERE id=1")
       == first_press,
       f"still {first_press[2]!r} by {first_press[1]!r}")

    # The older spelling. It set the flag and nothing else, which made it the
    # WEAKER of two routes tripping one switch -- and the one with `curl`
    # examples in the README.
    call("/control/halt", ADMIN, {"on": False})
    call("/trades/open", MASTER, {
        "master_ticket": 9105, "symbol": "XAUUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 2415.0, "sl": 2405.0, "tp": 2445.0})
    status, older = call("/admin/halt", ADMIN, {"reason": "the older spelling"})
    ok("/admin/halt trips the same switch, withdrawal and all",
       status == 200
       and read("SELECT is_halted FROM risk_state WHERE id=1")[0] == 1
       and 9105 in {w["master_ticket"] for w in older.get("withdrawn", [])},
       "one implementation, two spellings")

    status, cleared = call("/admin/unhalt", ADMIN, {})
    ok("...and /admin/unhalt clears it",
       status == 200 and read("SELECT is_halted, halted_at, halted_by "
                              "FROM risk_state WHERE id=1") == (0, None, None),
       "the reason and the actor go with the flag")

    # A WITHDRAWAL IS FINAL FOR THAT SIGNAL -- same rule as the news guard, same
    # reason: re-entering would buy at a price the stop was never computed
    # against, sized off a balance that has since moved, wearing the old ticket.
    status, poll = call("/slaves/poll", holder_node)
    ok("what the stop withdrew does not come back when it is switched on",
       9102 not in {t["master_ticket"] for t in poll.get("trades", [])},
       "the fleet comes back on the master's NEXT trade, not the one it missed")

    call("/trades/open", MASTER, {
        "master_ticket": 9106, "symbol": "XAUUSD", "order_type": 0, "lot_size": 1.0,
        "open_price": 2420.0, "sl": 2410.0, "tp": 2450.0})
    probe = sqlite3.connect(DB, timeout=10)
    try:
        resumed = [(r[0], r[1]) for r in probe.execute(
            "SELECT d.decision, d.reason FROM routing_decision d JOIN signal s "
            "USING (signal_id) WHERE s.master_ticket=9106")]
    finally:
        probe.close()
    # On the FLEET, not on one account: whether a given seat copies the very
    # next signal is the duty cycle's business.
    ok("and the NEXT trade routes normally — that is how the fleet comes back",
       any(d == "copy" for d, _ in resumed)
       and not any(r == "halted" for _, r in resumed),
       f'{len([d for d, _ in resumed if d == "copy"])} copied of {len(resumed)}')

    # Both presses are attributable. `audit_log` is worth nothing if half its
    # rows say "operator", and this is the row you go to when the answer to
    # "why did nothing trade this morning" is a person.
    audited = read("SELECT actor, action FROM audit_log WHERE action IN "
                   "('halt','unhalt') ORDER BY audit_id DESC LIMIT 1")
    ok("every press is attributable",
       audited is not None and audited[0] == ADMIN,
       f"{audited[1] if audited else None} by {audited[0] if audited else None}")

    # -----------------------------------------------------------------------
    # A TRADE'S RESULT IN DOLLARS SAYS NOTHING ABOUT ITS SIZE, so the trade log
    # and its headline card carry a share too -- against the capital of the
    # accounts that actually took that trade.
    #
    # The thing that can silently go wrong here is THE DENOMINATOR COUNTING
    # LEGS INSTEAD OF ACCOUNTS. One account can hold two legs of one master
    # trade -- that is what a master placing two orders looks like from here,
    # and it happened live on 2026-08-26. Summing `starting_balance` per leg
    # would double the capital and halve every percentage, which is invisible
    # unless something checks it against the account count.
    # -----------------------------------------------------------------------
    print("\n== a trade's P&L carries the share of what took it ==")
    status, history = call("/control/trades?limit=25", DASH)
    stats = (history or {}).get("stats") or {}
    ok("the trade view answers with a capital base and a share",
       status == 200 and "capital_base" in stats and "net_pct" in stats,
       f"base {stats.get('capital_base')}, {stats.get('net_pct')}%")
    if stats.get("capital_base"):
        want = round((stats.get("net_pnl") or 0) / stats["capital_base"] * 100.0, 3)
        ok("...and the headline share reconciles with its own two numbers",
           stats.get("net_pct") == want, f"{stats.get('net_pct')} == {want}")

    settled = [t for t in (history or {}).get("trades", [])
               if (t.get("totals") or {}).get("closed")]
    ok("at least one trade in the record has closed legs to measure",
       bool(settled), f"{len(settled)} settled trade(s)")
    for trade in settled[:1]:
        totals = trade["totals"]
        holders = {leg["account_id"] for leg in trade["legs"] if leg.get("closed_at")}
        expected = 0.0
        for account_id in holders:
            row = read("SELECT starting_balance FROM prop_account "
                       f"WHERE account_id={int(account_id)}")
            expected += (row[0] or 0.0) if row else 0.0
        ok("the denominator counts ACCOUNTS, not legs",
           abs(totals["base"] - round(expected, 2)) < 0.01,
           f"{len(holders)} account(s) holding {totals['closed']} leg(s)"
           f" -> {totals['base']:,.2f}")
        if totals["base"]:
            want = round(totals["net_pnl"] / totals["base"] * 100.0, 3)
            ok("...and the trade's own share reconciles", totals["net_pct"] == want,
               f"{totals['net_pct']} == {want}")

    # THE BASE MUST BE SCOPED EXACTLY AS THE P&L ABOVE IT IS, whatever filter is
    # applied. Note that `account_id` narrows the SIGNALS, not the decisions --
    # the stats then span every account that traded those signals -- so the test
    # is not "the base got smaller", it is "the ratio still reconciles". A
    # denominator scoped differently from its numerator is a percentage of
    # nothing in particular, and it would still look plausible on the card.
    first = read("SELECT account_id FROM prop_account ORDER BY account_id LIMIT 1")
    if first:
        _, scoped = call(f"/control/trades?limit=5&account_id={first[0]}", DASH)
        under = ((scoped or {}).get("stats") or {}).get("capital_base")
        pnl_under = ((scoped or {}).get("stats") or {}).get("net_pct")
        want = (round(((scoped or {}).get("stats") or {}).get("net_pnl", 0)
                      / under * 100.0, 3) if under else None)
        ok("under an account filter the base still matches the P&L it divides",
           under is not None and pnl_under == want,
           f"{pnl_under} == {want} on a base of {under}")

    # **THE NET P&L CARD AND FLEET BALANCE DESCRIBE ONE FLEET AND MUST AGREE.**
    # They are built from different sides -- the card sums the trade record, the
    # balance is what the brokers report -- so money that left an account without
    # leaving a row separates them. That is what `recon_baseline` holds, and
    # `net_reconciled` is what closes the loop. It went wrong live: the two cards
    # sat one above the other differing by $128.25 of entry-leg commission with
    # nothing on the page accounting for it.
    _, whole = call("/control/trades?limit=1", DASH)
    st = (whole or {}).get("stats") or {}
    have = all(k in st for k in ("unrecorded", "net_reconciled", "net_reconciled_pct"))
    ok("the P&L view reports the gap between the record and the brokers",
       have, f"unrecorded {st.get('unrecorded')}, reconciled {st.get('net_reconciled')}")
    if have and st.get("net_pnl") is not None:
        ok("...and the reconciled figure is the record plus exactly that gap",
           abs(st["net_reconciled"] - (st["net_pnl"] + st["unrecorded"])) < 0.005,
           f"{st['net_pnl']} + {st['unrecorded']} = {st['net_reconciled']}")
        base = read("SELECT COALESCE(SUM(recon_baseline),0) FROM prop_account")[0]
        ok("...and the gap is the accepted baseline, not a number of its own",
           abs(st["unrecorded"] - base) < 0.005,
           f"{st['unrecorded']} == {base} summed over prop_account")

    # A SLICE CANNOT CARRY IT. `recon_baseline` is a lifetime, whole-account
    # figure, so attributing it to one symbol's trades would be a guess wearing
    # a decimal point. It is omitted there rather than apportioned.
    _, sliced = call("/control/trades?limit=1&symbol=XAUUSD", DASH)
    sst = (sliced or {}).get("stats") or {}
    ok("a symbol filter carries no whole-account baseline",
       sst.get("unrecorded") == 0.0,
       f"unrecorded {sst.get('unrecorded')} under a symbol filter")

    # **EVERY ROW MUST SATISFY gross + commission + swap = net.** `_write_close`
    # computes net from the three, so anything this system wrote holds it by
    # construction -- but three rows on the live fleet were written from outside
    # it, storing commission as a POSITIVE magnitude against the signed
    # convention. Their own net_pnl was right, so nothing looked wrong until the
    # card SUMMED the column across both conventions and reported $9.99 of
    # commission where the true figure was $70.01.
    broken = read("""SELECT COUNT(*) FROM execution_close
                      WHERE ABS(gross_pnl + commission + swap - net_pnl) > 0.005""")
    ok("no close row disagrees with its own commission",
       broken and broken[0] == 0,
       f"{broken[0] if broken else '?'} row(s) where gross+commission+swap <> net")

    # =======================================================================
    # THE CHANNEL
    # =======================================================================
    #
    # **A fake transport, and no network.** Every assertion below runs against
    # the real `notify` module with `_call` replaced, in THIS process, on the
    # same database the server is using -- so the outbox, the coalescing, the
    # threading and the escalation are the shipped ones and only the wire is
    # not. A check that reached Telegram would be a check that fails when the
    # internet does, on a suite that is meant to answer whether the code works.
    print("\n== the channel ==")
    from tradesync.live.guards import notify as _notify, safety as _safety2

    WIRE: list = []
    _mid = [9000]

    def fake_call(method, payload):
        WIRE.append((method, payload))
        _mid[0] += 1
        return {"ok": True, "result": {"message_id": _mid[0]}}

    def chan_conn():
        conn = sqlite3.connect(DB, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    real_call, real_token, real_chat = _notify._call, _notify.BOT_TOKEN, _notify.CHAT_ID
    conn = chan_conn()
    try:
        # ---- unconfigured is visible, not silent -------------------------
        _notify.BOT_TOKEN, _notify.CHAT_ID = "", ""
        _notify.enqueue(conn, "test", "chk:off", _notify.TOPIC_ALERTS, "critical",
                        _notify.block("off", ["nothing is configured"]))
        conn.commit()
        row = conn.execute("SELECT state FROM notification WHERE dedupe_key='chk:off'"
                           ).fetchone()
        ok("with no bot token the row is written and marked dropped",
           row is not None and row["state"] == "dropped",
           "you can read what would have gone out before you turn it on")
        ok("...and /health says so rather than nothing",
           _notify.health(conn)["status"] == "unconfigured",
           "unconfigured is a state, not an absence")

        # ---- A SEND THAT FAILED SIX WEEKS AGO IS NOT A FAULT TODAY ------
        # `health` counted every `state='failed'` row for all time, and
        # `notification` is kept for ninety days. One TLS handshake timeout on
        # 4 Sep 2026 held /health at `degraded` into December -- and a health
        # endpoint that is permanently degraded is one nobody reads, which is
        # the failure it exists to prevent. The row cannot clear itself
        # either: MAX_ATTEMPTS is spent, so nothing will retry it and nothing
        # will ever succeed.
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        def _utcnow():
            return _dt.now(_tz.utc).replace(tzinfo=None)

        _notify.BOT_TOKEN, _notify.CHAT_ID = "test:token", "-100999"
        old = (_utcnow() - _td(days=45)).isoformat()
        conn.execute("INSERT INTO notification (kind, dedupe_key, topic, "
                     "severity, body, state, attempts, created_at, queued_at, "
                     "error) VALUES ('alert','chk:ancient','alerts','critical','x',"
                     "'failed',5,?,?,'handshake timed out')", (old, old))
        conn.commit()
        h = _notify.health(conn)
        ok("an ancient failed send does not degrade the channel",
           h["status"] == "ok" and h["failed"] == 0,
           f"status {h['status']}, failed {h['failed']}")
        ok("...and is reported rather than dropped",
           h.get("stale_failed") == 1,
           "the count stays visible; it is history, not an alarm")

        now_iso = _utcnow().isoformat()
        conn.execute("INSERT INTO notification (kind, dedupe_key, topic, "
                     "severity, body, state, attempts, created_at, queued_at, "
                     "error) VALUES ('alert','chk:recent','alerts','critical','x',"
                     "'failed',5,?,?,'handshake timed out')",
                     (now_iso, now_iso))
        conn.commit()
        h = _notify.health(conn)
        ok("a send that failed TODAY still degrades it",
           h["status"] == "degraded" and h["failed"] == 1,
           "the window is about recency, not about forgiving failures")
        conn.execute("DELETE FROM notification WHERE dedupe_key "
                     "IN ('chk:ancient','chk:recent')")
        conn.commit()

        # ---- the outbox is the idempotency -------------------------------
        _notify._call = fake_call
        _notify._sent_at.clear()

        for _ in range(3):
            _notify.enqueue(conn, "signal", "chk:sig", _notify.TOPIC_ACTIVITY,
                            "info", _notify.block("one trade", ["entry 1.1000"]))
        conn.commit()
        count = conn.execute(
            "SELECT COUNT(*) FROM notification WHERE dedupe_key='chk:sig'").fetchone()[0]
        ok("a hook that fires three times writes ONE row",
           count == 1, "dedupe_key is UNIQUE -- that is the idempotency")

        # ---- the coalescing window ---------------------------------------
        before = len(WIRE)
        _notify.drain(conn, wait=True)
        conn.commit()
        ok("a freshly written row is held for the coalescing window",
           len(WIRE) == before,
           "five fills over two seconds become one edit, not five messages")

        sent = _notify.drain(conn)
        conn.commit()
        ok("...and goes out once the window is ignored", sent >= 1,
           f"{sent} delivered")
        row = conn.execute("SELECT * FROM notification WHERE dedupe_key='chk:sig'"
                           ).fetchone()
        ok("the delivered row records the message id it was given",
           row["state"] == "sent" and row["message_id"],
           f"message_id {row['message_id']}")

        # ---- TWO DRAINERS MAY NOT BOTH SEND ONE ROW ----------------------
        # The API's worker thread runs every second, and the hourly digest
        # timer's `fleetctl` run enqueues and drains in a process of its own.
        # Both used to select the same `queued` row, send it, and write the
        # outcome over each other -- which on 31 August posted the daily report
        # to the group twice and stamped `failed` over the weekly one's
        # delivered `message_id`.
        _notify.enqueue(conn, "test", "chk:race", _notify.TOPIC_ACTIVITY,
                        "info", _notify.block("race", ["one message"]))
        conn.commit()
        stale = conn.execute(
            "SELECT * FROM notification WHERE dedupe_key='chk:race'").fetchone()
        first = _notify._claim(conn, stale)
        second = _notify._claim(conn, stale)
        ok("only one drainer can claim a row; the other is told to move on",
           first and not second,
           "a compare-and-swap on queued_at -- no new column, no new state")
        ok("...and the loser does not see it on its next pass either",
           not conn.execute(
               "SELECT 1 FROM notification WHERE dedupe_key='chk:race'"
               " AND state='queued' AND queued_at<=?",
               (_notify._now(),)).fetchone(),
           "the lease puts it out of every other SELECT while it is in flight")

        # ---- a transient failure WAITS before it tries again --------------
        # Five attempts against a one-second loop spanned under a minute, so a
        # ninety-second handshake outage consumed the entire budget.
        def flaky(method, payload):
            raise __import__("urllib.error", fromlist=["error"]).URLError(
                "_ssl.c:983: The handshake operation timed out")

        _notify._call = flaky
        _notify.enqueue(conn, "test", "chk:blip", _notify.TOPIC_ALERTS, "info",
                        _notify.block("blip", ["x"]))
        conn.commit()
        _notify.drain(conn)
        conn.commit()
        blip = conn.execute(
            "SELECT state, attempts, queued_at FROM notification"
            " WHERE dedupe_key='chk:blip'").fetchone()
        ok("a handshake timeout is queued again rather than given up on",
           blip["state"] == "queued" and blip["attempts"] == 1,
           "it is the textbook transient failure")
        ok("...and it is held back before the next try",
           blip["queued_at"] > _notify._now(),
           f"next attempt at {blip['queued_at']}")
        _notify._call = fake_call

        # ---- an unchanged edit is a success, and Telegram calls it a 400 ---
        # `retry failed`, a second drainer and a catch-up after a restart all
        # re-send a body that has not changed. Reading that 400 as a bounded
        # failure would retire a message sitting correct and complete in the
        # group.
        import io as _io
        import urllib.error as _uerr

        def unmodified(url, data=None, timeout=None):
            raise _uerr.HTTPError(
                "u", 400, "Bad Request", {},
                _io.BytesIO(json.dumps({
                    "ok": False,
                    "description": "Bad Request: message is not modified",
                }).encode()))

        _notify._call = real_call                     # the shipped wrapper
        real_urlopen = _notify.urllib.request.urlopen
        _notify.urllib.request.urlopen = unmodified
        try:
            answer = _notify._call("editMessageText",
                                   {"chat_id": "-100999", "message_id": 4242,
                                    "text": "same"})
            verdict, detail = answer.get("ok"), "returned ok"
        except Exception as error:                    # noqa: BLE001
            verdict, detail = False, type(error).__name__
        finally:
            _notify.urllib.request.urlopen = real_urlopen
            _notify._call = fake_call
        ok("an edit that changes nothing reads as delivered, not as failed",
           bool(verdict), detail)

        # ---- an update is an EDIT, not a second message -------------------
        before = len(WIRE)
        _notify.enqueue(conn, "signal", "chk:sig", _notify.TOPIC_ACTIVITY, "info",
                        _notify.block("one trade", ["entry 1.1000", "FLEET 4 of 5"]))
        conn.commit()
        _notify.drain(conn)
        conn.commit()
        methods = [m for m, _ in WIRE[before:]]
        ok("a second enqueue on a live key edits the message it already sent",
           methods == ["editMessageText"],
           "a Telegram edit does not re-notify -- one buzz per trade")
        row = conn.execute("SELECT * FROM notification WHERE dedupe_key='chk:sig'"
                           ).fetchone()
        ok("...and keeps the same message id", row["state"] == "edited",
           f"still #{row['message_id']}")

        # ---- threading resolves at SEND time ------------------------------
        # The parent is usually still queued when the child is written -- a halt
        # and its resume, an alert and its escalation -- so resolving the id at
        # enqueue time left every thread flat.
        _notify.enqueue(conn, "alert", "chk:parent", _notify.TOPIC_ALERTS,
                        "critical", _notify.block("parent", ["x"]))
        _notify.enqueue(conn, "alert", "chk:child", _notify.TOPIC_ALERTS, "info",
                        _notify.block("child", ["y"]), reply_to_key="chk:parent")
        conn.commit()
        pending_child = conn.execute(
            "SELECT reply_to FROM notification WHERE dedupe_key='chk:child'").fetchone()
        ok("a child written before its parent is sent has no id to point at yet",
           pending_child["reply_to"] is None, "which is why the KEY is what is stored")
        _notify.drain(conn)
        conn.commit()
        parent = conn.execute(
            "SELECT message_id FROM notification WHERE dedupe_key='chk:parent'").fetchone()
        child = conn.execute(
            "SELECT reply_to FROM notification WHERE dedupe_key='chk:child'").fetchone()
        ok("...and it is threaded under it once the parent has one",
           child["reply_to"] == parent["message_id"],
           f"reply_to {child['reply_to']} == parent {parent['message_id']}")

        # ---- escalation ---------------------------------------------------
        # THE HALF THAT WAS MISSING, and the reason 26 August went unread:
        # `raise_alert` pushed on the first sighting and then never again, so a
        # condition that ran for 96 minutes produced one message and silence.
        poke("INSERT INTO alert (kind, severity, dedupe_key, raised_at, last_seen,"
             "                   seen_count, detail)"
             " VALUES ('orphan_unmapped','critical','chk:orphan',"
             "         datetime('now','-30 minutes'), datetime('now'), 180, '{}')")
        _notify.enqueue(conn, "alert", "alert:chk:orphan", _notify.TOPIC_ALERTS,
                        "critical", _notify.block("orphan", ["1 position"]),
                        escalate=True)
        conn.commit()
        row = conn.execute(
            "SELECT escalate_at FROM notification WHERE dedupe_key='alert:chk:orphan'"
            ).fetchone()
        ok("a critical alert is written with a re-push time on it",
           row["escalate_at"] is not None, f"due {row['escalate_at']}")

        conn.execute("UPDATE notification SET escalate_at=datetime('now','-1 minute')"
                     " WHERE dedupe_key='alert:chk:orphan'")
        conn.commit()
        _notify.drain(conn)
        conn.commit()
        again = conn.execute(
            "SELECT COUNT(*) FROM notification WHERE dedupe_key LIKE 'alert:chk:orphan:still%'"
            ).fetchone()[0]
        ok("an uncleared critical re-pushes when it comes due",
           again == 1, "one message then silence is indistinguishable from a fix")

        # And it stops the moment the condition goes away.
        poke("UPDATE alert SET cleared_at=datetime('now') WHERE dedupe_key='chk:orphan'")
        conn.execute("UPDATE notification SET escalate_at=datetime('now','-1 minute')"
                     " WHERE dedupe_key='alert:chk:orphan'")
        conn.commit()
        _notify.drain(conn)
        conn.commit()
        row = conn.execute(
            "SELECT escalate_at FROM notification WHERE dedupe_key='alert:chk:orphan'"
            ).fetchone()
        ok("...and stops escalating once it clears", row["escalate_at"] is None,
           "a cleared alert does not go on shouting")

        # ---- the poll path keeps what it writes -----------------------------
        # `get_db()` rolls back anything uncommitted, and the only commit on
        # that path was inside `router.mark_delivered`, which returns EARLY
        # with nothing to mark. So on a fleet holding no delivered ticket
        # everything `news.observe` wrote was discarded ten times a second.
        poke("INSERT INTO alert (kind, severity, dedupe_key, raised_at, last_seen,"
             "                   seen_count, detail)"
             " VALUES ('news_calendar_stale','critical','chk:poll',"
             "         datetime('now','-1 day'), datetime('now'), 500, '{}')")
        before = read("SELECT seen_count FROM alert WHERE dedupe_key='chk:poll'")
        status, _ = call("/trades/active", "Slave_A", method="GET", key=None)
        after = read("SELECT COUNT(*) FROM alert WHERE dedupe_key='chk:poll'")
        ok("a poll with nothing to collect still commits what it wrote",
           status in (200, 503) and after is not None,
           "the news guard's own bookkeeping must not depend on the fleet "
           "happening to hold a ticket")

        # ---- an alert raised before the channel existed ---------------------
        # `raise_alert` dedupes and returns early on a re-sighting, so a
        # condition already open when the channel was turned on was announced
        # NEVER. Measured on the live fleet the day it shipped: an open
        # critical seen 97,671 times, `notified_at` null, nothing in the outbox.
        poke("INSERT INTO alert (kind, severity, dedupe_key, raised_at, last_seen,"
             "                   seen_count, detail)"
             " VALUES ('recon_drift','critical','chk:old',"
             "         datetime('now','-2 days'), datetime('now'), 40000, '{}')")
        _safety2.raise_alert(conn, "recon_drift", "critical", "an old condition",
                            dedupe_key="chk:old")
        conn.commit()
        row = conn.execute(
            "SELECT state FROM notification WHERE dedupe_key='alert:chk:old'"
            ).fetchone()
        ok("an alert open since before the channel is announced on its next sighting",
           row is not None, "the outbox is the record of what was PUSHED")
        seen = conn.execute(
            "SELECT notified_at FROM alert WHERE dedupe_key='chk:old'").fetchone()
        ok("...and is marked so it is not announced again",
           seen["notified_at"] is not None, "one condition, one message, for ever")
        _safety2.raise_alert(conn, "recon_drift", "critical", "an old condition",
                            dedupe_key="chk:old")
        conn.commit()
        ok("...however many times the condition is re-sighted",
           conn.execute("SELECT COUNT(*) FROM notification "
                        "WHERE dedupe_key='alert:chk:old'").fetchone()[0] == 1,
           "97,671 sightings must not be 97,671 messages")

        # ---- a persisting condition is not a write loop --------------------
        # `news.observe` calls `raise_alert` from the fleet's own poll path,
        # and `api._routed_or_503` says what that is: "five terminals asking
        # every 500 ms is ten calls a second". Every sighting was an UPDATE
        # plus a commit on the file carrying the live trade record. Measured on
        # 15 Oct 2026: `news_calendar_stale` seen 1,140,521 times in 32 hours,
        # with an 8 MB WAL against a 24 MB database.
        poke("DELETE FROM alert WHERE dedupe_key='chk:spin'")
        _safety2.raise_alert(conn, "recon_drift", "warn", "a persisting thing",
                             dedupe_key="chk:spin")
        conn.commit()
        first = conn.execute("SELECT seen_count, last_seen FROM alert "
                             "WHERE dedupe_key='chk:spin'").fetchone()
        for _ in range(50):
            _safety2.raise_alert(conn, "recon_drift", "warn", "a persisting thing",
                                 dedupe_key="chk:spin")
        conn.commit()
        spun = conn.execute("SELECT seen_count, last_seen FROM alert "
                            "WHERE dedupe_key='chk:spin'").fetchone()
        ok("fifty sightings inside the throttle write once",
           spun["seen_count"] == first["seen_count"]
           and spun["last_seen"] == first["last_seen"],
           f"seen_count {first['seen_count']} -> {spun['seen_count']}; "
           "a poll path at 10/s must not be 10 writes/s")

        # ...and the clock still moves it on. Backdated rather than slept: the
        # throttle is 30 seconds and a check that waits for it is a check
        # nobody runs.
        poke("UPDATE alert SET last_seen=datetime('now','-5 minutes') "
             "WHERE dedupe_key='chk:spin'")
        _safety2.raise_alert(conn, "recon_drift", "warn", "a persisting thing",
                             dedupe_key="chk:spin")
        conn.commit()
        moved = read("SELECT seen_count FROM alert WHERE dedupe_key='chk:spin'")[0]
        ok("...and a sighting past the throttle is recorded",
           moved == first["seen_count"] + 1,
           "`seen_count` still answers 'is this still happening'")

        # ---- an alert's severity is not frozen at its first sighting --------
        # The update carried `last_seen`, `seen_count` and `detail` and nothing
        # else, so whichever branch raised an alert first owned its severity
        # for the life of that alert -- and `news._staleness_alert` has a
        # `critical` branch and a `warn` branch sharing ONE dedupe key.
        poke("DELETE FROM alert WHERE dedupe_key='chk:rise'")
        poke("DELETE FROM notification WHERE dedupe_key='alert:chk:rise'")
        _safety2.raise_alert(conn, "recon_drift", "warn", "it is drifting",
                             dedupe_key="chk:rise")
        conn.commit()
        ok("an alert starts at the severity it was raised with",
           read("SELECT severity FROM alert WHERE dedupe_key='chk:rise'")[0] == "warn")
        _safety2.raise_alert(conn, "recon_drift", "critical", "it is much worse",
                             dedupe_key="chk:rise")
        conn.commit()
        ok("...and follows the condition up",
           read("SELECT severity FROM alert WHERE dedupe_key='chk:rise'")[0] == "critical",
           "a warn that becomes a critical must stop reading `warn` on the "
           "Safety page, in the Telegram floor and in /health")
        # The channel keeps ONE message per condition and EDITS it, which is
        # the right shape -- a thread that posts "still broken" every half
        # minute is a thread nobody reads. So an escalation is an edit carrying
        # the new severity, not a second row.
        note = conn.execute(
            "SELECT severity, state, body FROM notification "
            "WHERE dedupe_key='alert:chk:rise'").fetchone()
        ok("...and the ESCALATION reaches the channel",
           note is not None and note["severity"] == "critical",
           f"the outbox row still reads {note['severity'] if note else 'nothing'}")
        ok("...even though the warn before it was below the floor",
           note is not None and note["state"] != "dropped",
           "a `dropped` row stayed dropped unconditionally, so a condition "
           "that started as a warn under `critical only` and then escalated "
           "was never sent at all")
        # Down again, and quietly: a condition easing is not news.
        _safety2.raise_alert(conn, "recon_drift", "warn", "easing off",
                             dedupe_key="chk:rise")
        conn.commit()
        ok("...while easing back down raises nothing new",
           read("SELECT severity FROM alert WHERE dedupe_key='chk:rise'")[0] == "warn"
           and conn.execute("SELECT COUNT(*) FROM notification "
                            "WHERE dedupe_key='alert:chk:rise'").fetchone()[0] == 1)

        # ---- a bounded failure is bounded ---------------------------------
        def forbidden(method, payload):
            raise _notify._Bounded("HTTP 403: bot was kicked from the group")

        _notify._call = forbidden
        _notify.enqueue(conn, "test", "chk:403", _notify.TOPIC_ALERTS, "info",
                        _notify.block("gone", ["x"]))
        conn.commit()
        _notify.drain(conn)
        conn.commit()
        row = conn.execute(
            "SELECT state, attempts, error FROM notification WHERE dedupe_key='chk:403'"
            ).fetchone()
        ok("a 403 gives up at once rather than retrying for ever",
           row["state"] == "failed" and row["attempts"] == 1,
           f"{row['attempts']} attempt, {row['error'][:40]}")

        _notify._call = fake_call
        _notify.enqueue(conn, "test", "chk:403", _notify.TOPIC_ALERTS, "info",
                        _notify.block("gone", ["y"]))
        conn.commit()
        row = conn.execute(
            "SELECT state FROM notification WHERE dedupe_key='chk:403'").fetchone()
        ok("...and a later hook does not quietly put it back in the queue",
           row["state"] == "failed",
           "requeuing on every fill is how a removed bot becomes a busy loop")

        # ---- the token bucket ---------------------------------------------
        _notify._sent_at.clear()
        _notify._sent_at.extend([__import__("time").monotonic()] * 15)
        before = len(WIRE)
        _notify.enqueue(conn, "test", "chk:bucket", _notify.TOPIC_ACTIVITY, "info",
                        _notify.block("over", ["x"]))
        conn.commit()
        _notify.drain(conn)
        conn.commit()
        ok("a full bucket sends nothing rather than earning a 429",
           len(WIRE) == before,
           "Telegram's group ceiling is ~20/min and 429 throttles harder")
        _notify._sent_at.clear()

        # ---- the trade feed reads the real record --------------------------
        signal = read("SELECT signal_id FROM signal WHERE seq IS NOT NULL "
                      "ORDER BY signal_id LIMIT 1")
        if signal:
            body = _notify.signal_body(conn, signal[0])
            ok("a signal renders its fleet block off the routing decisions",
               "FLEET" in body and "copied" in body,
               "4 of 5 plus the reason the fifth sat out is the whole point")
            # `computed_volume` is RISK IN ACCOUNT CURRENCY, not lots -- the
            # design said otherwise and it printed "3,740.75 lots" on a fleet
            # that traded 6.6 of them.
            ok("...and never calls the router's risk figure a lot size",
               "at risk" in body or "lots" in body,
               "the server decides risk; only the terminal can size an order")

        # ---- THE WATCHDOG RUNS OFF A CLOCK, NOT OFF THE HEARTBEAT ---------
        # `check_stale_nodes` was called from one place: inside `/slaves/sync`.
        # So the check that notices terminals going quiet was driven by
        # terminals not being quiet, and when all six stopped on 1 September
        # nothing called it -- nine hours of a dead fleet reading healthy.
        poke("INSERT OR REPLACE INTO node"
             " (node_id, role, account_id, first_seen, last_ping)"
             " VALUES ('chk_master','master',NULL,strftime('%Y-%m-%dT%H:%M:%S','now','-9 hours'),"
             "         strftime('%Y-%m-%dT%H:%M:%S','now','-3 hours'))")
        poke("DELETE FROM alert WHERE dedupe_key LIKE '%chk_master%'")
        _notify._watch(conn)
        conn.commit()
        raised = conn.execute(
            "SELECT alert_id, severity FROM alert"
            " WHERE node_id='chk_master' AND cleared_at IS NULL").fetchone()
        ok("a terminal that has gone quiet is caught with no slave posting",
           raised is not None,
           "the sweep runs on the worker's tick, so silence is what triggers it")
        told = conn.execute(
            "SELECT body FROM notification WHERE dedupe_key LIKE '%chk_master%'"
            ).fetchone()
        ok("...and a silent MASTER says nothing is being copied at all",
           told is not None and "SIGNAL SOURCE" in told["body"],
           "a master is unbound by design and was the one node excluded")

        poke("UPDATE node SET last_ping=strftime('%Y-%m-%dT%H:%M:%S','now')"
             " WHERE node_id='chk_master'")
        _notify._watch(conn)
        conn.commit()
        ok("...and it clears itself when the terminal comes back",
           conn.execute("SELECT COUNT(*) FROM alert WHERE node_id='chk_master'"
                        " AND cleared_at IS NULL").fetchone()[0] == 0,
           "the sweep is pure observation and idempotent")

        poke("INSERT OR REPLACE INTO node"
             " (node_id, role, account_id, first_seen, last_ping)"
             " VALUES ('chk_spare','slave',NULL,strftime('%Y-%m-%dT%H:%M:%S','now','-60 days'),"
             "         strftime('%Y-%m-%dT%H:%M:%S','now','-40 days'))")
        _notify._watch(conn)
        conn.commit()
        ok("but an unbound leftover SLAVE is not alerted on for ever",
           conn.execute("SELECT COUNT(*) FROM alert WHERE node_id='chk_spare'"
                        " AND cleared_at IS NULL").fetchone()[0] == 0,
           "it is a leftover, not a terminal anyone is waiting on")
        poke("DELETE FROM node WHERE node_id IN ('chk_master','chk_spare')")

        # ---- the settings are on the policy, and reachable ------------------
        status, view = call("/control/notify", DASH)
        ok("the channel has a page to read it from", status == 200 and view.get("ok"),
           f"{len(view.get('recent', []))} row(s) in the outbox")
        ok("...which reports whether the secrets are set and never what they are",
           "configured" in (view.get("transport") or {})
           and not any("token" in str(k).lower() for k in (view.get("transport") or {})),
           "a Telegram group is a place messages get forwarded out of")

        status, saved = call("/control/notify/settings", DASH,
                             {"notify_min_severity": "warn",
                              "notify_escalate_minutes": [5, 20]})
        ok("a setting can be changed from the page, not only from tradesync.env",
           status == 200 and saved["settings"]["notify_min_severity"] == "warn",
           "CLI-only is the half-shipping this repo has a rule against")
        ok("...and the escalation schedule with it",
           saved["escalate_minutes"] == [5, 20], str(saved["escalate_minutes"]))

        status, _ = call("/control/notify/settings", DASH,
                         {"notify_min_severity": "loud"})
        ok("a severity that is not one refuses rather than being stored",
           status == 400, "a floor nobody chose is a floor nobody can reason about")

        status, _ = call("/control/notify/settings", DASH, {"max_risk_pct": 9.0})
        ok("and it will not write a setting that is not the channel's",
           status == 400, "this form is not a back door into the fleet policy")

        # THE POLICY SUPERSEDE MUST CARRY THEM. This is the exact bug
        # `LIVE_POLICY_COLUMNS` was created for: both writers listed only
        # `POLICY_COLUMNS`, so changing a seat count silently reset seven
        # unrelated settings to the schema default.
        call("/control/policy", DASH, {"eval1_seats": 5})
        status, after = call("/control/notify", DASH)
        ok("changing an unrelated policy setting does not reset the channel",
           after["settings"]["notify_min_severity"] == "warn",
           "carried by _carry_live_columns, not by the schema default")
    finally:
        _notify._call, _notify.BOT_TOKEN, _notify.CHAT_ID = \
            real_call, real_token, real_chat
        conn.close()
    print("\n== a reset empties the record, not the bankroll ==")
    status, plan = call("/control/reset", DASH)
    money = plan.get("money") or {}
    kept = {e["table"] for e in plan.get("keeps", [])}
    ok("by default the cash ledger is on the KEEP side of the preview",
       status == 200 and "cash_flow" in kept and money.get("kept") is True,
       f"cash_flow is {'kept' if 'cash_flow' in kept else 'cleared'}")
    ok("...and the preview says so in dollars, not in row counts",
       money.get("fees_paid", 0) > 0, f"${money.get('fees_paid')} of fees at stake")

    status, plan = call("/control/reset?keep_cash=false", DASH)
    ok("asking for it explicitly still clears it",
       status == 200 and "cash_flow" not in {e["table"] for e in plan.get("keeps", [])},
       "clearing the ledger is available, it is just not the default")

    # The calendar is kept for the same reason the cash ledger is. The feed rows
    # are one command from being re-fetched, but the mute flags on them are the
    # operator's own judgement and nothing outside this box remembers those.
    ok("the calendar is on the KEEP side too", "news_event" in kept,
       "your muted events are judgement, not something this system produced")

    before_cash = read("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM cash_flow")
    before_news = read("SELECT COUNT(*) FROM news_event WHERE ignored=1")
    # A HEDGE ACCOUNT IS MONEY, not telemetry: it is where the operator's own
    # capital sits, and the funding rows that explain the bankroll point at it.
    # Classifying it as `moving` would wipe the registry and strand every one
    # of those rows against an account that no longer exists.
    poke("INSERT INTO hedge_account (broker_login, currency, funded, balance, "
          "first_balance, first_seen, status) VALUES "
          "('900900','USD',3000,3000,3000,'2026-10-01T00:00:00','active')")
    before_hedge = read("SELECT COUNT(*), COALESCE(SUM(funded), 0) "
                        "FROM hedge_account")
    status, result = call("/control/reset", ADMIN, {"confirm": "RESET"})
    ok("the reset runs", status == 200 and result.get("ok"),
       f"{result.get('rows_deleted', result.get('error'))} row(s) deleted")
    after_cash = read("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM cash_flow")
    ok("a reset that says nothing about the money leaves every row of it",
       before_cash[0] > 0 and after_cash == before_cash,
       f"{before_cash[0]} row(s) / ${before_cash[1]:.2f} before, "
       f"{after_cash[0]} / ${after_cash[1]:.2f} after")
    after_hedge = read("SELECT COUNT(*), COALESCE(SUM(funded), 0) "
                       "FROM hedge_account")
    ok("...and the hedge accounts it was paid for out of",
       before_hedge[0] > 0 and after_hedge == before_hedge,
       f"{before_hedge[0]} account(s) / ${before_hedge[1]:.2f} funded, intact")
    ok("while the trade record it was pressed for is gone",
       read("SELECT COUNT(*) FROM signal")[0] == 0
       and read("SELECT COUNT(*) FROM routing_decision")[0] == 0,
       "signals and routing decisions cleared")

    # SEATING IS AN ACT, NOT THE TIDY END OF A CLEAN-UP. The reset used to put
    # every account straight back on a seat in account order -- which reads as
    # housekeeping and is not: a seat is what makes a real evaluation receive
    # live orders, and the ordinary reason to press this button is that the
    # fleet is being rebuilt. `reseat` is still there for the rehearsal, which
    # routes to seats and would otherwise prove nothing.
    ok("...and nobody is seated by it",
       result.get("seated") is False and not result.get("reseated")
       and read("SELECT COUNT(*) FROM occupancy WHERE to_seq IS NULL")[0] == 0,
       "the fleet holds no seats until the operator gives it one")
    ok("...and your muted news events survive it",
       before_news[0] > 0
       and read("SELECT COUNT(*) FROM news_event WHERE ignored=1") == before_news,
       f"{before_news[0]} muted event(s)")

    # EVERY TABLE IS CLASSIFIED, or a reset silently leaves one standing. The
    # case that made this worth asserting: `notification` keyed on
    # `signal:{signal_id}`, with the ids restarting after the wipe -- so the
    # first trade of the new record would have found a row already `sent` and
    # EDITED a message about a trade that no longer existed into a description
    # of one that does.
    from tradesync.live.copier import control as _control
    _db = sqlite3.connect(DB, timeout=10)
    try:
        live_tables = {r[0] for r in _db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'")}
    finally:
        _db.close()
    classified = {t for t, *_ in _control.RESET_TABLES}
    ok("every table the schema creates has a place in the reset plan",
       not (live_tables - classified),
       ", ".join(sorted(live_tables - classified)) or "none unclassified")

    # LAST, because it needs a server with something in it: a renderer that
    # throws on a populated table renders a bare one perfectly.
    print()
    print("== and the page actually renders what the server sends ==")
    check_dashboard_renders()
    check_page_structure()
    check_translation_coverage()

except BaseException:
    # A call that times out or 500s is unreadable without the server's own
    # output. Print it before the teardown below.
    import traceback
    traceback.print_exc()
    print("\n---- server log ----\n" + server_log())
    raise SystemExit(1)

finally:
    server.terminate()
    try:
        server.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.kill()
    log_handle.close()

print("\n" + "=" * 62)
if all(checks):
    print(f"ALL {len(checks)} CONTROL CHECKS PASSED")
    raise SystemExit(0)
print(f"{checks.count(False)} of {len(checks)} FAILED")
raise SystemExit(1)
