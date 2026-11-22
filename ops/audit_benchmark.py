"""Benchmark the code against `docs/audits/edge_case_audit_2026-10-27.md`.

    python ops/audit_benchmark.py            # one repo: both roots default to it

Each claim below restates the BROKEN behaviour one of the audit's fourteen
findings described, and asserts the code no longer does it. Where the finding
was about an ABSENCE -- a safety mechanism written and wired to nothing -- it
asserts the thing is now reachable from the path that matters, which is the
audit's own section 7 test.

**Run this before touching any of the code it names.** It is a regression net
for a class of change the unit tests cannot see: a fix removed, a condition
quietly loosened, a guard left computing the right answer with nothing acting
on it. The tests prove behaviour; this proves the WIRING is still there.

Two rules learned writing it, both from false results it produced:

  * **Parse, do not grep, where a docstring quotes the old code.** Several of
    these fixes keep the broken lines in a docstring on purpose, because the
    quotation is the evidence -- and a substring search then finds the
    documentation and reports the fix missing. See F7.
  * **A claim that cannot fail is not a claim.** Every one of these was
    checked against the code BEFORE the fix as well as after, so an assertion
    that happens to be true of both was rewritten rather than kept.

It caught one real bug the unit tests did not: `margin_quote`'s `order_check`
probe still carried `deviation: 20` and a hardcoded IOC after `place_market`
had been taught to ask the symbol, so the broker was being asked about a
different order from the one the agent would send -- which on a symbol whose
mask forbids IOC would have BLOCKED the gate over a placeable hedge. F10
applied to the send path and not to the path that asks about it: the section 7
fault, committed while closing the audit. See F6/F10 below.

Companion: `docs/audits/edge_case_audit_2026-10-27_resolution.md`, which argues the
two findings answered differently from the way the audit proposed.
"""
import io
import sys
from pathlib import Path

# **ONE REPOSITORY NOW, SO ONE ROOT.** These were two checkouts side by side
# and the second argument pointed at the other one. Both default to the repo
# root; the two names are kept because every claim below says which half it is
# asserting about, and that is worth reading.
# **THE ROOT IS src/, NOT THE REPOSITORY.** Both names below are joined with
# a package name (`PH / "prop_hedge" / ...`), and the packages moved under
# src/ -- so defaulting to "." made every one of the 83 reads miss its file.
# Changing the root fixes all of them; changing twenty path expressions would
# have been twenty chances to miss one.
_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
PH = Path(sys.argv[1]) if len(sys.argv) > 1 else _SRC
CTRL = Path(sys.argv[2]) if len(sys.argv) > 2 else PH

RESULTS: list[tuple[str, str, bool, str]] = []


def read(p: Path) -> str:
    return io.open(p, encoding="utf-8").read()


def claim(fid: str, what: str, ok: bool, evidence: str = "") -> None:
    RESULTS.append((fid, what, bool(ok), evidence))


# --------------------------------------------------------------------------
session = read(PH / "prop_hedge" / "mt5" / "session.py")
hedge = read(PH / "prop_hedge" / "roles" / "hedge.py")
store = read(PH / "prop_hedge" / "core" / "store.py")
sizing = read(PH / "prop_hedge" / "core" / "sizing.py")
mandate = read(PH / "prop_hedge" / "core" / "mandate.py")
config = read(PH / "prop_hedge" / "core" / "config.py")
supervisor = read(PH / "prop_hedge" / "core" / "supervisor.py")
http = read(PH / "prop_hedge" / "bus" / "http.py")
direct = read(PH / "prop_hedge" / "bus" / "direct.py")
main = read(PH / "prop_hedge" / "__main__.py")
fakes = read(PH / "prop_hedge" / "mt5" / "fakes.py")

# live/ is subpackaged now -- hedge/ for the factory and K, guards/ for the
# cross-cutting ones. `api` and `schema` stayed at the top: systemd targets
# `tradesync.live.api:app` and every module reaches for the schema.
factory = read(CTRL / "tradesync" / "live" / "hedge" / "factory.py")
hedger = read(CTRL / "tradesync" / "live" / "hedge" / "hedger.py")
notify = read(CTRL / "tradesync" / "live" / "guards" / "notify.py")
schema = read(CTRL / "tradesync" / "live" / "schema.py")
api = read(CTRL / "tradesync" / "live" / "api.py")

# ==========================================================================
# F1 -- the float could not carry the hedges, and the row was hardcoded to pass
# ==========================================================================
claim("F1", "the preflight capacity row no longer passes unconditionally",
      'check("capacity", "hedge account", True, detail, "", warn=False)'
      not in factory)
claim("F1", "a ceiling is DERIVED from the float's own equity",
      "def capacity_lots(" in hedger
      and "hedge_capacity_excursion" in hedger
      and "hedge_capacity_equity_share" in hedger)
claim("F1", "...and it rides on the mandate",
      '"capacity_lots": float(_capacity["lots"])' in hedger
      and "capacity_lots=float(d.get(\"capacity_lots\") or 0.0)" in mandate)
claim("F1", "...and the AGENT applies it",
      "_over_capacity" in hedge and "self.mandate.capacity_lots" in hedge)
claim("F1", "...against open exposure plus the proposed trade",
      "self._over_capacity(sizing.lots, open_lots)" in hedge)
claim("F1", "the row COMPARES the two numbers, three readings",
      "next_total = round(held_lots + factor, 2)" in factory
      and 'check("float", "float", not over,' in factory)
claim("F1", "a margin-level ALERT exists, not only a row",
      "hedge_margin_level" in factory and "def _check_float(" in factory)
claim("F1", "...and it runs off the snapshot write, not a read path",
      "_check_float(conn, account_id)" in factory)
claim("F1", "equity/margin_free are read by something now",
      'facts.get("equity")' in hedger)

# ==========================================================================
# F2 -- retryable called by nothing; refused not in LIVE_STATES
# ==========================================================================
claim("F2", "`unhedged` is a LIVE state the guard revisits",
      'LIVE_STATES = ("pending", "open", "closing", "unhedged")' in store)
claim("F2", "a transient send failure writes it",
      "transient = res.retryable or res.venue_shut" in hedge
      and 'pair.state = "unhedged" if transient else "refused"' in hedge)
claim("F2", "...and PairGuard has a branch that retries the OPEN",
      "_attempt_open" in hedge and 'pair.state == "unhedged"' in hedge)
claim("F2", "`retryable` is called from production code, not only tests",
      hedge.count("res.retryable") >= 2)

# ==========================================================================
# F3 -- the stand-down was inert on DirectBus
# ==========================================================================
claim("F3", "DirectBus forwards last_mandate_answered",
      "def last_mandate_answered" in direct)
claim("F3", "...and it reads the mirror rather than defaulting False",
      'getattr(self.mirror, "last_mandate_answered", False)' in direct)
tdb = read(_ROOT / "tests" / "agent" / "test_direct_bus.py")
claim("F3", "the stand-down is DRIVEN over DirectBus in a test",
      "stands_the_agent_down_over_the_direct_bus" in tdb
      and "acquire(hedge, cfg).stand_down is True" in tdb)

# ==========================================================================
# F4 -- basis stored 10x too small; alert threshold unreachable
# ==========================================================================
claim("F4", "HEDGE_PLACED passes the agent's own measurement",
      '_recompute_basis(conn, int(ticket),\n                         reported=ev.get("basis_points"))' in factory)
claim("F4", "...so no call that has both prices falls through to the x100 guess",
      factory.count("_recompute_basis(conn, int(ticket))") == 1)
claim("F4", "the threshold is migrated into the right unit",
      "SET basis_alert_points = 300.0" in schema
      and "WHERE basis_alert_points >= 400.0" in schema)

# ==========================================================================
# F5 -- unbracketed hedge, and nothing recorded whether it ever got brackets
# ==========================================================================
claim("F5", "the server writes the MIRROR's brackets from PROP_MODIFIED",
      "hedge_sl=CASE WHEN hedge_ticket IS NOT NULL" in factory
      and "hedge_tp=CASE WHEN hedge_ticket IS NOT NULL" in factory)
claim("F5", "a live pair with nothing to mirror is alerted on",
      "def _check_unbracketed(" in factory
      and "hedge_unbracketed" in factory)
claim("F5", "...asking prop_sl IS NULL, not our own blank column",
      "AND prop_sl IS NULL" in factory
      and "AND hedge_tp IS NULL" not in factory)
claim("F5", "...as a WARN, kept distinct from hedge_naked",
      '"hedge_unbracketed", "warn"' in factory)
claim("F5", "the agent says it once per pair when the prop has no stop",
      "unbracketed = []" in hedge and "NO STOP" in hedge)
claim("F5", "...and it is emitted, not computed and dropped",
      "actions += unbracketed + capacity_warning" in hedge)

# ==========================================================================
# F6 -- deviation: 20 is two cents of gold
# ==========================================================================
claim("F6", "no hardcoded deviation survives on an order",
      '"deviation": 20,' not in session)
claim("F6", "slippage is expressed in money",
      "self.slippage_price: float = 0.40" in session)
claim("F6", "...and converted to the symbol's own points",
      "def _deviation(" in session
      and "float(self.slippage_price) / point" in session)
claim("F6", "both the open and the close spend it",
      session.count('"deviation": self._deviation(') == 2)

# ==========================================================================
# F7 -- a failed partial close still decremented the lot count
# ==========================================================================
# **PARSED, NOT GREPPED.** `_reduce_hedge`'s docstring QUOTES the two lines it
# replaced -- deliberately, because that quotation is the evidence -- so a
# substring search finds the documentation and calls the fix missing. The
# finding is about what EXECUTES: the partial-close branch must not touch the
# broker without reading the answer.
def _fn(src, name):
    import ast
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    return None


def _calls(node):
    import ast
    return {ast.unparse(n.func) for n in ast.walk(node)
            if isinstance(n, ast.Call)}


import ast as _ast
_closed = _fn(hedge, "_on_prop_closed")
claim("F7", "the partial branch no longer closes without reading the answer",
      _closed is not None
      and "self.session.close" not in _calls(_closed)
      and "self._reduce_hedge" in _calls(_closed))
_reduce = _fn(hedge, "_reduce_hedge")
claim("F7", "...and the one place that does close reads res.ok",
      _reduce is not None and "res.ok" in _ast.unparse(_reduce))
claim("F7", "the broker's answer is checked",
      "def _reduce_hedge(" in hedge and "if not res.ok:" in hedge)
claim("F7", "...and a refusal is remembered as an unfinished job",
      "reduce_lots" in store and "pair.reduce_lots = round(" in hedge)
claim("F7", "...which PairGuard retries on the standard ladder",
      "_attempt_reduce" in hedge and "_reduce_at" in hedge)
claim("F7", "the lot step is the broker's, rounded down",
      "def _to_step(" in hedge and "floor(float(lots) / step)" in hedge)
claim("F7", "volume is reconciled against the broker",
      'held_volume = float(getattr(leg, "volume", 0.0) or 0.0)' in hedge)
claim("F7", "...and reported rather than silently corrected",
      "Not " in hedge and "corrected automatically" in hedge)

# ==========================================================================
# F8 -- no aggregate exposure cap
# ==========================================================================
claim("F8", "size_hedge takes what is already open",
      "already_open_lots: float = 0.0" in sizing)
claim("F8", "...and the ceiling is measured against the room left",
      "room = ceiling - max(0.0, float(already_open_lots))" in sizing
      and "if stepped > room:" in sizing)
claim("F8", "the agent totals the live book",
      "def open_hedge_lots(" in hedge
      and "already_open_lots=open_lots" in hedge)
claim("F8", "the refusal names both figures",
      "already open" in sizing and "lots of room left" in sizing)

# ==========================================================================
# F9 -- a parity exit raised a spurious naked critical
# ==========================================================================
claim("F9", "branch 2 has a grace period",
      "naked_grace_seconds: float = 60.0" in hedge
      and "_naked_since" in hedge)
claim("F9", "...and the pair is HELD live rather than closed while it runs",
      "if waited < self.naked_grace_seconds:\n                    continue" in hedge)
claim("F9", "...matching the host's own grace",
      "NAKED_GRACE_SECONDS" in factory)
claim("F9", "a prop leg that goes in the meantime settles quietly",
      'if not naked:' in hedge)

# ==========================================================================
# F10 -- type_filling hardcoded to IOC
# ==========================================================================
claim("F10", "no order carries a hardcoded IOC",
      '"type_filling": self._mt5.ORDER_FILLING_IOC,' not in session)
claim("F10", "the symbol's fill mask is read",
      "filling_mode: int = 0" in session
      and 'filling_mode=int(getattr(s, "filling_mode", 0) or 0)' in session)
claim("F10", "...and chosen between",
      "def _filling(" in session and "mask & 2" in session and "mask & 1" in session)
claim("F10", "a resting order keeps RETURN",
      "if pending:\n            return m.ORDER_FILLING_RETURN" in session)

# ==========================================================================
# F11 -- validate() let the direct bus run with no control host
# ==========================================================================
claim("F11", "the http-only test is gone",
      'if self.bus in ("http",) and not self.control_url:' not in config)
claim("F11", "every bus but local needs a control host",
      'if self.bus != "local" and not self.control_url:' in config)
claim("F11", "...and the key",
      'if self.bus != "local" and not self.dashboard_key:' in config)

# ==========================================================================
# F12 -- a critical notification could be dropped silently
# ==========================================================================
claim("F12", "dropped criticals are counted",
      "dropped_critical" in notify
      and "state='dropped' AND severity='critical'" in notify)
claim("F12", "...even when the channel is unconfigured",
      'out = {"status": "ok" if configured() else "unconfigured",' in notify)
claim("F12", "...and it degrades when the channel HAS worked before",
      'out["dropped_critical"] and not configured()' in notify
      and 'out.get("delivered_ever")' in notify)
claim("F12", "...and reaches the public endpoint",
      "notify_dropped_critical" in api)

# ==========================================================================
# F13 -- the outbox is never pruned
# ==========================================================================
claim("F13", "prune_sent is called from somewhere",
      "self.store.prune_sent()" in supervisor)
claim("F13", "...on a clock, not every tick",
      "self._prune = Clock(86400.0)" in supervisor)

# ==========================================================================
# F14 -- events can reach the server out of order after an outage
# ==========================================================================
claim("F14", "publish no longer posts past an unsent backlog",
      "fresh = self.store.enqueue(ev)\n        if not fresh:\n            return True              # already known; replay, nothing to do\n        return self._flush_one(ev)" not in http)
claim("F14", "...it drains in order first",
      "if self._queue_ahead(ev):\n            self.drain()" in http)
claim("F14", "...and answers about ITS OWN event",
      "def _still_queued(" in http)
claim("F14", "the queue order is total",
      "ORDER BY created_at, rowid" in store)

# ==========================================================================
# F15 -- clock skew between the two hosts
# ==========================================================================
claim("F15", "skew is measured on the heartbeat",
      'body["clock_skew_ms"]' in factory)
claim("F15", "...and compared BETWEEN the two agents",
      "CLOCK_SKEW_WARN_MS" in factory
      and 'skews = {r: ((_hb(conn, r) or {}).get("facts") or {}).get("clock_skew_ms")' in factory)
claim("F15", "...reported, not corrected",
      "corrected" in factory or "adjusting" in factory)

# ==========================================================================
# F16 -- NOT in the audit. The two brokers do not quote to the same precision.
#
# Found while closing F4: the live prop account is an Exness STANDARD account
# and the hedge is Exness RAW -- both 3-decimal, so every price already fits
# and nothing has ever bitten. That pairing is a rehearsal. The real prop side
# is a firm (FundedNext, FTMO, Funding Pips) quoting gold to TWO OR THREE
# decimals depending on the firm and the server.
#
# `mirrored_brackets` is a straight swap, so a prop stop is sent to the hedge
# broker exactly as the prop broker spelled it. One digit too many and MT5
# answers 10015 INVALID_PRICE or 10016 INVALID_STOPS -- neither in _RETRYABLE
# nor _VENUE_SHUT, so the pair goes `refused`, leaves the live set, and the
# prop position runs uncovered for the rest of its life. F2's failure mode,
# reachable by signing up with a different prop firm.
# ==========================================================================
claim("F16", "a price crossing brokers is rounded to the destination",
      "def _px(" in session)
# **THE TICK, NOT ONLY THE DIGITS.** Rounding to `digits` moves a price by at
# most point/2, and the guard's tolerance is 1.0 x point -- so a digit
# mismatch is always within HALF the tolerance and can never make the guard
# re-send. A `trade_tick_size` coarser than two points moves it by up to
# tick/2, which DOES exceed that tolerance, and is the only version of this
# that can rebuild the 18 October hammering. An earlier claim here asserted
# the digits spelling and passed while the tick was still ignored.
claim("F16", "...and to the TICK, which is the case the tolerance cannot absorb",
      "tick_size" in session
      and "round(round(float(price) / tick) * tick, digits)" in session)
claim("F16", "...with the fake obeying the same rule, or it proves nothing",
      "tick_size" in fakes and "def _px(" in fakes)
claim("F16", "no outgoing bracket is sent raw",
      'req["sl"] = float(sl)' not in session
      and 'req["tp"] = float(tp)' not in session)
claim("F16", "...nor a mirrored pending's resting price",
      '"price": float(price),' not in session)
claim("F16", "...nor a modification's",
      '"sl": float(sl or 0.0)' not in session)
claim("F16", "absence stays absence rather than becoming 0.0",
      "if price is None:" + chr(10) + "            return None" in session)
claim("F16", "the guard compares what it ASKED for, not the prop's spelling",
      'px = getattr(self.role.session, "_px", None)' in hedge)
claim("F16", "the host is told the unit instead of guessing it",
      '"hedge_point"' in main and '"hedge_digits"' in main)
# **SCOPED TO THE FUNCTION, NOT THE FILE.** `* 100.0` appears nine times in
# `factory.py` and eight of them turn a ratio into a percentage, which is
# nothing to do with this. The ninth is the docstring quoting the line that was
# removed. A file-wide search is the grep theatre this script's own header
# warns about: it was written, it failed, and this is the correction.
_rb = _fn(factory, "_recompute_basis")
claim("F16", "...and the x100 guess is gone from _recompute_basis",
      _rb is not None and "100.0" not in _ast.unparse(_rb))
claim("F16", "...replaced by a NULL and a named cause",
      "basis_unmeasured" in factory)
claim("F16", "the Phase 0 gate no longer shares the alarm's threshold",
      'threshold = float(pol["basis_ready_points"])' in factory
      and "basis_ready_points" in hedger)

# ==========================================================================
# Section 4 of the audit: what it said was SOUND must still be sound
# ==========================================================================
claim("§4", "Event.key dedupe is untouched",
      "INSERT OR IGNORE INTO outbox" in store)
claim("§4", "ReadOnly still raises on every write path",
      "class ReadOnly" in session and "ReadOnlyViolation" in session)
claim("§4", "the venue-shut third answer survives",
      "def venue_shut(" in session and "_VENUE_SHUT" in session)
claim("§4", "size_hedge still REFUSES rather than clamps",
      "rather than under-hedging silently" in sizing
      and "hedge too small to place" in sizing)
claim("§4", "the dead-man is still withdrawn when the prop side returns",
      "DEADMAN_NOTE" in hedge and "dead-man withdrawn" in hedge)
claim("§4", "the relogin guard is untouched",
      "_wrong_account" in hedge)

# ==========================================================================
print()
groups: dict[str, list[tuple[str, bool, str]]] = {}
for fid, what, ok, ev in RESULTS:
    groups.setdefault(fid, []).append((what, ok, ev))

bad = 0
for fid, items in groups.items():
    fails = [i for i in items if not i[1]]
    mark = "PASS" if not fails else "FAIL"
    print(f"{mark}  {fid}  ({len(items) - len(fails)}/{len(items)})")
    for what, ok, ev in items:
        if not ok:
            print(f"        -> NOT CONFIRMED: {what}")
            bad += 1

print()
print(f"{len(RESULTS)} assertions, {bad} not confirmed")
sys.exit(1 if bad else 0)
