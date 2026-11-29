"""The news guard -- when the fleet must not be in the market.

Every firm here forbids trading a restricted news release, and the one symbol
this fleet actually trades sits under the most violent tag on the calendar:
`USD + US Indices + XAUUSD + DXY`, which is NFP, CPI, the FOMC statement, the
Fed funds rate and the FOMC minutes. Measured over eight weeks of the feed, that
is ten events -- every one of them `high`, every one of them flagged restricted.

**THE GUARD GATES ENTRY AND THE FLATTEN, NEVER AN EXIT.** A master close, a
master SL/TP modification, a stop-out and a closed-deal report all pass during a
blackout untouched. This repository has shipped the opposite twice -- the signal
TTL dropping delivered tickets and closing live positions, and the pending-order
race reading a ticket's absence as a close -- and both times the lesson was that
"do not start" and "do not continue" are different questions. So the withdrawal
here is an explicit, recorded act on a named decision, never a side effect of a
filter that happens to hide a row.

**It is not the kill switch and must never call `db.set_halt`.** `db.py` says in
as many words that a halt which clears itself is worse than no halt, because you
believe you have one. A news window clears itself by design, so it is a separate
gate with its own word and its own line on `/admin/status`.

**It needed no EA change and no recompile, which is why it is built this way.**
The slave already closes a position whose master ticket is absent from
`/trades/active` and `/orders/pending` twice running (`CheckForClosedTrades`,
`CLOSE_CONFIRM_POLLS = 2`), and already deletes a pending order that has left
`/orders/pending` (`CheckForDeletedOrders`). Dropping the routing decision out of
`router.routed_instructions` is therefore the entire flatten mechanism: the
ticket vanishes from that node's lists and the terminal closes at its own market
price, within about a second, with `ReportClosedDeals` giving the exact P&L.

**There is no scheduler in this process, and this does not add one.** Five
terminals poll every 500 ms, so the fleet's own poll IS the blackout clock --
`state()` is arithmetic over one indexed range query and runs on every one of
them. Only the calendar refresh is scheduled, by a systemd timer, because an
outbound HTTPS call inside a path hit ten times a second is how you wedge the
copier. `fetch()` is the only function here that touches the network and nothing
on the request path calls it.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from tradesync.live.guards import notify, safety
from tradesync.live.db import now

# The word the router records and the calendar renders.
NEWS_REASON = "news_blackout"

# Where the calendar comes from. FTMO publish it without authentication, and it
# is the source for BOTH firms on this fleet deliberately: the underlying
# releases are the same events on the same minute whoever lists them, and a
# second feed would be a second vocabulary to reconcile for no new information.
SOURCE_FTMO = "ftmo"
SOURCE_MANUAL = "manual"
FEED_URL = "https://gw2.ftmo.com/public-api/v1/economic-calendar"

# The feed refuses a range of 21 days and answers 14, so this is the widest
# useful pull rather than a preference.
FEED_MAX_DAYS = 14

# How far either side of `at` the gate has to look for an event whose window
# could cover it. Six hours is far past any sane lead or tail and keeps the
# query on the poll path to a handful of rows.
_GATE_BAND_HOURS = 6

# The live-only policy settings, with the value to use when the column is
# missing -- a policy row written before v18 still has to answer for them, the
# same job `control._carry_live_columns` does on the way in.
DEFAULTS: dict[str, object] = {
    "news_guard_enabled": 0,
    "news_flatten_enabled": 1,
    # Block EARLIER than you flatten. With the two equal, a trade entered one
    # second before the boundary is closed one second later, paying spread and
    # commission for nothing.
    "news_block_lead_minutes": 15,
    "news_block_tail_minutes": 10,
    "news_flatten_lead_minutes": 10,
    # No impact floor, and that is measured rather than lazy. The feed applies
    # `restriction` by TIME, not by importance: on 2026-08-17 it flags CAD CPI
    # (high) and "Foreign Securities Purchases" (low) alike, because they share
    # 15:30. An `impact >= high` floor on top would throw away exactly the small
    # events that ride alongside a big one -- which the window merge is here to
    # cover.
    "news_restricted_only": 1,
    "news_instruments": '["USD + US Indices + XAUUSD + DXY"]',
    # **A SECOND RULE, ADDED TO THE FIRST -- NEVER A FLOOR ON IT.** The note
    # above still holds for FTMO's flag and nothing about it changes. What it
    # does not cover is a firm that draws the line somewhere else: FundedNext
    # treats HIGH impact USD, AUD and CAD as restricted for gold whether or
    # not FTMO flagged that minute, and an account held to that rule needs
    # those blacked out too.
    #
    # So an event blacks out if the firm flagged it OR its impact and currency
    # are both selected here. Empty is off, which is exactly the behaviour
    # every existing fleet already has.
    "news_impacts": "[]",
    "news_impact_currencies": "[]",
    "news_calendar_max_age_minutes": 180,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(when: datetime) -> str:
    return when.replace(microsecond=0).isoformat()


def _parse(stamp: str | None) -> datetime | None:
    """A timestamp from the feed or from our own column, as naive UTC.

    The feed answers with an offset (`+00:00` when asked for UTC, `+03:00` when
    asked for Riyadh); our own columns are naive UTC, which is what `db.now()`
    writes and what keeps a TEXT column lexicographically ordered. Both land
    here so a comparison is never between one of each.
    """
    if not stamp:
        return None
    text = str(stamp).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def settings(policy) -> dict:
    """The eight news settings off a policy row, defaulted individually.

    `sqlite3.Row` raises on a column its SELECT did not carry rather than
    returning None, so a policy written before v18 has to be asked carefully --
    the same reason `router._policy_get` and `fleet._column` exist.
    """
    keys = set(policy.keys()) if hasattr(policy, "keys") else set()
    out: dict = {}
    for column, fallback in DEFAULTS.items():
        raw = policy[column] if column in keys else None
        if raw is None:
            raw = fallback
        out[column] = str(raw) if isinstance(fallback, str) else int(raw)
    try:
        parsed = json.loads(out["news_instruments"] or "[]")
        out["instruments"] = [str(x) for x in parsed] if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        # A malformed filter must not read as "no filter", which would black out
        # on every currency on the calendar. Fall back to the shipped list.
        out["instruments"] = json.loads(str(DEFAULTS["news_instruments"]))
    # **THESE TWO FAIL THE OTHER WAY, AND DELIBERATELY.** A broken
    # `news_instruments` falling back to "no filter" would black out on every
    # currency -- safe. These two ADD blackouts, so unreadable JSON falls back
    # to EMPTY: a corrupt setting must not invent a rule the operator never
    # chose and start withdrawing live instructions under it.
    for key, field in (("impacts", "news_impacts"),
                       ("impact_currencies", "news_impact_currencies")):
        try:
            parsed = json.loads(out[field] or "[]")
            out[key] = [str(x).strip().lower() for x in parsed
                        if str(x).strip()] if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            out[key] = []
    return out


# ---------------------------------------------------------------------------
# Reading the calendar
# ---------------------------------------------------------------------------

def _selected(conn: sqlite3.Connection, cfg: dict,
              since: datetime, until: datetime) -> list[sqlite3.Row]:
    """Events between two moments that would black the fleet out.

    Four filters, and each is a rule rather than a preference:

    * `withdrawn_at IS NULL` -- the feed stopped listing it, so it is not
      happening.
    * `ignored = 0` -- the operator said this one does not matter. Their hand,
      and a refresh never overwrites it.
    * `event_type <> 'all-day'` -- a bank holiday or an OPEC meeting has no
      release minute to sit either side of.
    * restricted / instrument -- the firm's own flag, and the tags this fleet
      trades under.

    **A manual blackout bypasses the last one.** Someone typed it in on purpose;
    filtering an operator's own window by the feed's vocabulary would be the
    system overruling the person holding the account.
    """
    rows = conn.execute("""
        SELECT * FROM news_event
         WHERE at_utc >= ? AND at_utc <= ?
           AND withdrawn_at IS NULL AND ignored = 0
           AND event_type <> 'all-day'
         ORDER BY at_utc
    """, (_iso(since), _iso(until))).fetchall()

    keep = []
    for row in rows:
        if row["source"] == SOURCE_MANUAL:
            keep.append(row)
            continue
        if _blacks_out(row, cfg):
            keep.append(row)
    return keep


def _blacks_out(row, cfg: dict) -> bool:
    """Does this feed event stop the fleet? **Either rule is enough.**

    The two are independent and are OR-ed, which is the whole point:

    * **the firm's flag** -- `restriction` on an instrument tag this fleet
      trades. FTMO applies it by TIME, so it already carries the small
      releases sharing a minute with a big one.
    * **impact and currency** -- what the operator chose, for a firm whose
      rule FTMO's flag does not describe. FundedNext restricts HIGH impact
      USD/AUD/CAD for gold regardless of the minute.

    Making the second a FLOOR on the first instead would throw away the quiet
    releases riding alongside a big one, which is the case the window merge
    exists for. Added, it can only ever black out more.
    """
    restricted = (not cfg["news_restricted_only"]) or bool(row["restriction"])
    tagged = (not cfg["instruments"]) or row["instrument"] in cfg["instruments"]
    if restricted and tagged:
        return True
    if not cfg["impacts"]:
        return False
    if str(row["impact"] or "").strip().lower() not in cfg["impacts"]:
        return False
    # No currency chosen means every currency, the same way an empty
    # instrument list means every instrument.
    if not cfg["impact_currencies"]:
        return True
    return _currency_of(row) in cfg["impact_currencies"]


def _currency_of(row) -> str:
    """The currency a row belongs to, lower-cased.

    `news_event.currency` is filled on ingest and backfilled by v46, but a row
    written before it -- or by a caller passing a plain dict -- still has to
    answer, so the tag is split the same way the migration split it.
    """
    try:
        value = row["currency"]
    except (KeyError, IndexError, TypeError):
        value = None
    if not value:
        value = str((row["instrument"] if row["instrument"] else "")).split(" + ")[0]
    return str(value or "").strip().lower()


def merge(events, lead_minutes: int, tail_minutes: int) -> list[dict]:
    """Blackout intervals, with touching or overlapping ones unioned.

    **Events cluster minutes apart and this is not decoration.** On 2026-08-17
    the feed carries a restricted release at 15:30 and another at 15:32; two
    separate ten-minute windows leave a two-minute hole for trading in the middle
    of a news storm. One window is the honest reading of one storm.

    A manual row names its own end in `until_utc` and takes no lead or tail --
    the operator typed the window they meant.
    """
    spans: list[dict] = []
    for row in events:
        at = _parse(row["at_utc"])
        if at is None:
            continue
        until = _parse(row["until_utc"])
        if row["source"] == SOURCE_MANUAL:
            start, end = at, (until or at + timedelta(minutes=tail_minutes))
        else:
            start = at - timedelta(minutes=lead_minutes)
            end = at + timedelta(minutes=tail_minutes)
        spans.append({"from": start, "to": end, "events": [row]})

    spans.sort(key=lambda s: s["from"])
    merged: list[dict] = []
    for span in spans:
        if merged and span["from"] <= merged[-1]["to"]:
            merged[-1]["to"] = max(merged[-1]["to"], span["to"])
            merged[-1]["events"].extend(span["events"])
        else:
            merged.append(span)
    return merged


class Guard:
    """The calendar resolved once, then asked per account.

    **The firm's published rule is a FLOOR, not the setting.**
    `firm.news_blackout_minutes` is the number the firm holds you to; the
    operating window is the policy's job. That is the identical split as
    `firm.daily_loss_pct` against `policy.daily_proximity_pct`, and for the
    identical reason -- writing a preference into the firm row has the system
    reporting a rule the firm does not actually publish. So the effective lead
    and tail are `max(policy, firm)` PER ACCOUNT, which matters here because this
    fleet already carries two firms that may print different numbers.

    Windows are merged per width and memoised, because merging at one width and
    then widening the result is not the same thing: a wider window can join two
    clusters that were separate at the narrower one.
    """

    def __init__(self, cfg: dict, events, at: datetime, next_event=None,
                 last_refresh: str | None = None, stale: bool = False,
                 refresh_ok: bool = True):
        self.cfg = cfg
        self.events = events
        self.at = at
        self.next_event = next_event
        self.last_refresh = last_refresh
        self.stale = stale
        # WHETHER THE LAST FETCH SUCCEEDED, which is a different question from
        # whether it was recent. `stale` is about the clock; this is about the
        # feed. "No event ahead" means something completely different under
        # each: with a healthy fetch it means a quiet week, and with a failing
        # one it means we cannot see.
        self.refresh_ok = refresh_ok
        self.enabled = bool(cfg["news_guard_enabled"])
        self._cache: dict[int, list[dict]] = {}

    # -- windows ----------------------------------------------------------
    def lead(self, firm_minutes: int = 0) -> int:
        """How early the window opens.

        **The flatten lead is part of it, not something that happens outside
        it.** Set the flatten wider than the block and the window has to reach
        back far enough to contain it -- otherwise the guard would be closing
        positions at T-20 while still routing new ones at T-18, which is the
        exact opposite of the point. Ordinarily the block is the wider of the
        two and this is just the block lead.
        """
        return max(int(self.cfg["news_block_lead_minutes"]),
                   int(self.cfg["news_flatten_lead_minutes"]),
                   int(firm_minutes or 0))

    def windows(self, firm_minutes: int = 0) -> list[dict]:
        floor = max(0, int(firm_minutes or 0))
        if floor not in self._cache:
            self._cache[floor] = merge(
                self.events, self.lead(floor),
                max(int(self.cfg["news_block_tail_minutes"]), floor))
        return self._cache[floor]

    def window_at(self, firm_minutes: int = 0) -> dict | None:
        """The blackout covering `at`, or None."""
        if not self.enabled:
            return None
        for span in self.windows(firm_minutes):
            if span["from"] <= self.at <= span["to"]:
                return span
        return None

    def blocks(self, firm_minutes: int = 0) -> bool:
        """Is entry closed right now for an account under this firm's rule?"""
        return self.window_at(firm_minutes) is not None

    def flatten_from(self, span: dict, firm_minutes: int = 0) -> datetime:
        """When a position inside `span` has to be out.

        **Clamped to the window at both ends**, and the lower clamp is not
        theoretical: a manual blackout takes no lead at all -- the operator typed
        the window they meant -- so subtracting a flatten lead from its start put
        the flatten ten minutes BEFORE the blackout it belongs to, and the tab
        printed a deadline that had already passed when the window opened.
        """
        lead = max(int(self.cfg["news_flatten_lead_minutes"]), int(firm_minutes or 0))
        earliest = min(_parse(e["at_utc"]) - timedelta(minutes=lead)
                       for e in span["events"] if _parse(e["at_utc"]))
        return min(max(earliest, span["from"]), span["to"])

    def flattens(self, firm_minutes: int = 0) -> bool:
        """Must an open position be closed right now?"""
        if not self.enabled or not self.cfg["news_flatten_enabled"]:
            return False
        span = self.window_at(firm_minutes)
        if span is None:
            return False
        return self.at >= self.flatten_from(span, firm_minutes)

    # -- reporting --------------------------------------------------------
    def phase(self) -> str:
        if not self.enabled:
            return "off"
        span = self.window_at()
        if span is None:
            return "clear"
        return "blackout" if self.at >= self.flatten_from(span) else "blocking"

    def describe(self) -> dict:
        """The whole state, for `/admin/status`, `/health` and the News tab."""
        span = self.window_at()
        window = None
        if span is not None:
            window = {
                "from": _iso(span["from"]), "to": _iso(span["to"]),
                "flatten_at": _iso(self.flatten_from(span)),
                "seconds_left": int((span["to"] - self.at).total_seconds()),
                "events": [_event_brief(e) for e in span["events"]],
            }
        nxt = None
        if self.next_event is not None:
            at = _parse(self.next_event["at_utc"])
            nxt = _event_brief(self.next_event)
            nxt["in_seconds"] = int((at - self.at).total_seconds())
            nxt["block_at"] = _iso(at - timedelta(minutes=self.lead()))
            nxt["flatten_at"] = _iso(
                at - timedelta(minutes=int(self.cfg["news_flatten_lead_minutes"])))
            nxt["clear_at"] = _iso(
                at + timedelta(minutes=int(self.cfg["news_block_tail_minutes"])))
        return {
            "enabled": self.enabled,
            "flatten_enabled": bool(self.cfg["news_flatten_enabled"]),
            "phase": self.phase(),
            "in_blackout": span is not None,
            "flatten_now": self.flattens(),
            "window": window,
            "next": nxt,
            "stale": self.stale,
            "refresh_ok": self.refresh_ok,
            "last_refresh": self.last_refresh,
            # The parsed filter travels alongside the raw column, because the
            # page and the checks both want the list and neither should be
            # parsing the JSON a second time -- a second parser is a second
            # place for a malformed filter to read as "no filter", which blacks
            # out on every currency on the calendar.
            "settings": {**{k: self.cfg[k] for k in DEFAULTS},
                         "instruments": self.cfg["instruments"],
                         "impacts": self.cfg["impacts"],
                         "impact_currencies": self.cfg["impact_currencies"]},
            "as_of": _iso(self.at),
        }


def _event_brief(row) -> dict:
    return {"news_id": row["news_id"], "at_utc": row["at_utc"],
            "title": row["title"], "instrument": row["instrument"],
            "impact": row["impact"], "restriction": bool(row["restriction"]),
            "source": row["source"]}


def guard(conn: sqlite3.Connection, policy, at: datetime | None = None) -> Guard:
    """Resolve the calendar for this instant. Reads; never writes.

    Two narrow queries: the band either side of `at` that could hold a covering
    window, and the single next event for the countdown. Both hit `ix_news_at`.
    """
    cfg = settings(policy)
    at = at or _utcnow()
    band = timedelta(hours=_GATE_BAND_HOURS)
    events = _selected(conn, cfg, at - band, at + band)

    nxt = None
    for row in _selected(conn, cfg, at, at + timedelta(days=FEED_MAX_DAYS * 2)):
        nxt = row
        break

    last = conn.execute("SELECT value FROM meta WHERE key='news_last_refresh'").fetchone()
    last_refresh = last["value"] if last else None
    age_limit = int(cfg["news_calendar_max_age_minutes"])
    refreshed = _parse(last_refresh)
    stale = bool(cfg["news_guard_enabled"]) and (
        refreshed is None or (at - refreshed) > timedelta(minutes=age_limit))
    status = conn.execute(
        "SELECT value FROM meta WHERE key='news_last_refresh_status'").fetchone()
    refresh_ok = bool(status) and str(status["value"]) == "ok"
    return Guard(cfg, events, at, nxt, last_refresh, stale, refresh_ok)


# ---------------------------------------------------------------------------
# The hedge broker's own window
# ---------------------------------------------------------------------------

#: Impact grades that move the hedge broker's margin requirement. `holiday` is
#: excluded for the same reason `all-day` is: there is no release minute to sit
#: either side of.
HEDGE_IMPACTS = ("high", "medium")

#: Exness publishes 15 minutes before and 5 minutes after for the 1:200 cap on
#: new XAU/XAG positions. These defaults are deliberately WIDER than that.
#:
#: The published tail is 5 minutes on their commodities page and 90 seconds
#: according to two third-party write-ups, and the Friday/Monday rule appears
#: only in a secondary source -- so the rulebook is not something to be precise
#: about from here. The cost of being wrong is asymmetric and not close: five
#: unnecessary minutes of a blocked light cost nothing, because the trader is
#: not stopped and the prop account is not touched, while one unguarded minute
#: inside a real window is a hedge the broker refuses on margin -- which is a
#: prop position running uncovered.
HEDGE_NEWS_LEAD_DEFAULT = 20
HEDGE_NEWS_TAIL_DEFAULT = 10


def hedge_settings(policy) -> dict:
    """The hedge window's own three settings, off the same policy row."""
    keys = set(policy.keys()) if hasattr(policy, "keys") else set()

    def get(column, fallback):
        raw = policy[column] if column in keys else None
        return fallback if raw is None else raw

    def listed(column, fallback):
        """A JSON list column, with a malformed value falling back rather than
        reading as 'no filter' -- which would black out on everything."""
        raw = get(column, None)
        try:
            parsed = json.loads(raw or "[]")
        except (TypeError, ValueError):
            parsed = []
        out = [str(x) for x in parsed] if isinstance(parsed, list) else []
        return out or list(fallback)

    return {
        "lead": int(get("hedge_news_lead_minutes", HEDGE_NEWS_LEAD_DEFAULT)),
        "tail": int(get("hedge_news_tail_minutes", HEDGE_NEWS_TAIL_DEFAULT)),
        "enabled": bool(int(get("hedge_news_guard_enabled", 1))),
        # **BOTH OF THESE USED TO BE HARD-CODED**, which is how an ECB speech
        # tagged EUR, medium, restriction 0 shut this window on 18 Nov 2026:
        # every high and medium row on every instrument counted, so the day
        # held eight windows and one of them was about gold. An empty
        # instrument list means no instrument filter, which is the old
        # behaviour and still available on purpose.
        "impacts": listed("hedge_news_impacts", HEDGE_IMPACTS),
        "instruments": listed("hedge_news_instruments", ()),
    }


def hedge_window(conn: sqlite3.Connection, policy,
                 at: datetime | None = None) -> dict:
    """Is the hedge broker restricting leverage right now, and when next?

    **ONE CALENDAR, TWO QUESTIONS, TWO FILTERS.** `guard()` above answers the
    PROP FIRM's rule -- may this account trade through the release -- and it
    filters on `restriction`, the flag the feed sets for FundedNext's own
    restricted list. Exness does not care what FundedNext restricts. It caps
    new XAU/XAG positions at 1:200 around any high-impact release, and on this
    calendar there are **54 high-impact events with restriction = 0** that the
    fleet guard cannot see and every one of which would stop a hedge being
    placed.

    So this asks a different question of the same rows: anything high or medium
    impact, ignoring the firm's flag and the firm's instrument list, because
    the broker's margin engine is not reading either of them.

    Returns a plain dict rather than a `Guard` because there is nothing to ask
    per account -- there is one hedge broker and one float.
    """
    cfg = hedge_settings(policy)
    at = at or _utcnow()
    if not cfg["enabled"]:
        return {"enabled": False, "blocked": False, "window": None,
                "next": None, "minutes_to_next": None, "stale": False}

    # The two filters, built from the configured lists. `?` placeholders are
    # generated rather than fixed at two, because the operator decides how many
    # impact levels and how many instruments count.
    impacts = cfg["impacts"] or list(HEDGE_IMPACTS)
    imp_sql = " AND impact IN (%s)" % ",".join("?" * len(impacts))
    inst = cfg["instruments"]
    inst_sql = (" AND instrument IN (%s)" % ",".join("?" * len(inst))) if inst else ""

    band = timedelta(hours=_GATE_BAND_HOURS)
    rows = conn.execute(f"""
        SELECT * FROM news_event
         WHERE at_utc >= ? AND at_utc <= ?
           AND withdrawn_at IS NULL AND ignored = 0
           AND event_type <> 'all-day'
           {imp_sql}{inst_sql}
         ORDER BY at_utc
    """, (_iso(at - band), _iso(at + band), *impacts, *inst)).fetchall()

    window = None
    for span in merge(rows, cfg["lead"], cfg["tail"]):
        if span["from"] <= at <= span["to"]:
            window = span
            break

    nxt = conn.execute(f"""
        SELECT * FROM news_event
         WHERE at_utc > ? AND withdrawn_at IS NULL AND ignored = 0
           AND event_type <> 'all-day'{imp_sql}{inst_sql}
         ORDER BY at_utc LIMIT 1
    """, (_iso(at), *impacts, *inst)).fetchone()

    minutes = None
    if nxt is not None:
        when = _parse(nxt["at_utc"])
        if when is not None:
            # To the moment the WINDOW opens, not to the release. The release
            # is not the thing that stops a hedge; the window is, and it starts
            # `lead` minutes earlier.
            minutes = max(0.0, (when - at).total_seconds() / 60.0 - cfg["lead"])

    # A CALENDAR WE CANNOT SEE IS NOT A CLEAR CALENDAR. The same distinction
    # `Guard` draws, and it matters more here: a stale feed reads as "no event
    # ahead", which is exactly the shape of a quiet week.
    last = conn.execute(
        "SELECT value FROM meta WHERE key='news_last_refresh'").fetchone()
    refreshed = _parse(last["value"] if last else None)
    status = conn.execute(
        "SELECT value FROM meta WHERE key='news_last_refresh_status'").fetchone()
    stale = (refreshed is None
             or (at - refreshed) > timedelta(hours=6)
             or not (status and str(status["value"]) == "ok"))

    return {
        "enabled": True,
        "blocked": window is not None,
        "window": ({"from": _iso(window["from"]), "to": _iso(window["to"]),
                    "events": [_event_brief(e) for e in window["events"]]}
                   if window else None),
        "next": _event_brief(nxt) if nxt is not None else None,
        "minutes_to_next": None if minutes is None else round(minutes, 1),
        "lead": cfg["lead"], "tail": cfg["tail"],
        "impacts": impacts, "instruments": inst,
        "stale": stale, "last_refresh": last["value"] if last else None,
    }


def calendar_options(conn: sqlite3.Connection) -> dict:
    """Every impact level and instrument tag the calendar actually carries.

    So the settings can be CHECKBOXES rather than a text field somebody has to
    spell "USD + US Indices + XAUUSD + DXY" into. Counts included because
    "EUR, 272 rows, 4 of them restricted" is what tells an operator whether
    adding it would matter.
    """
    rows = conn.execute("""
        SELECT instrument, impact, currency, COUNT(*) n,
               SUM(restriction) restricted
          FROM news_event
         WHERE withdrawn_at IS NULL AND event_type <> 'all-day'
         GROUP BY instrument, impact, currency
    """).fetchall()
    instruments: dict[str, dict] = {}
    impacts: dict[str, int] = {}
    currencies: dict[str, dict] = {}
    for r in rows:
        n, restricted = int(r["n"] or 0), int(r["restricted"] or 0)
        name = str(r["instrument"] or "")
        slot = instruments.setdefault(name, {"instrument": name, "events": 0,
                                             "restricted": 0})
        slot["events"] += n
        slot["restricted"] += restricted
        impacts[str(r["impact"] or "")] = impacts.get(
            str(r["impact"] or ""), 0) + n
        # **COUNTED PER IMPACT, because that is the question being asked.**
        # "USD, 412 events" does not tell you whether selecting high-impact
        # USD would stop anything; "USD, 31 high" does.
        cur = str(r["currency"] or "").strip().upper()
        if cur:
            c = currencies.setdefault(cur, {"currency": cur, "events": 0,
                                            "restricted": 0, "high": 0})
            c["events"] += n
            c["restricted"] += restricted
            if str(r["impact"] or "").strip().lower() == "high":
                c["high"] += n
    return {
        "instruments": sorted(instruments.values(),
                              key=lambda x: -x["events"]),
        "impacts": [{"impact": k, "events": v} for k, v in
                    sorted(impacts.items(), key=lambda x: -x[1])],
        "currencies": sorted(currencies.values(), key=lambda x: -x["events"]),
    }


def upcoming(conn: sqlite3.Connection, policy, days: int = FEED_MAX_DAYS,
             back_hours: int = 12) -> list[dict]:
    """Everything on the calendar in the window the tab draws, matched or not.

    **Every event is stored and the filter decides what blacks out**, so this can
    show what was IGNORED as well as what will stop the fleet -- which is the
    half you go looking for when a release moved the market and nothing halted.
    """
    cfg = settings(policy)
    at = _utcnow()
    rows = conn.execute("""
        SELECT * FROM news_event
         WHERE at_utc >= ? AND at_utc <= ? AND withdrawn_at IS NULL
         ORDER BY at_utc
    """, (_iso(at - timedelta(hours=back_hours)),
          _iso(at + timedelta(days=days)))).fetchall()

    blacked = {r["news_id"] for r in _selected(
        conn, cfg, at - timedelta(hours=back_hours), at + timedelta(days=days))}
    out = []
    for row in rows:
        item = dict(row)
        item["blacks_out"] = row["news_id"] in blacked
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# The flatten
# ---------------------------------------------------------------------------

def flatten(conn: sqlite3.Connection, guard_: Guard, actor: str = "news") -> list[dict]:
    """Withdraw every delivered instruction that has to be out before a release.

    **A withdrawal is final for that signal.** The ticket never returns to that
    node -- not when the window clears, and not while the master still holds the
    position. Re-entering afterwards would buy back at a post-news price against
    a stop computed for a pre-news structure, sized fresh off a balance that has
    since moved: a different trade wearing the master's old ticket. The master's
    NEXT signal routes normally, which is where the fleet comes back.

    **A pending order is withdrawn too, and that is the case that actually breaks
    the firm's rule** -- an order resting across the release fills INSIDE the
    restricted window. It costs nothing to record: the slave deletes its own
    order, and `execution.status = 'cancelled'` (live schema v14) already means
    exactly "placed, never filled", so it draws no cell, enters no P&L and raises
    no duplicate-entry banner.

    Returns what it withdrew. Idempotent -- `withdrawn_at IS NULL` is in the
    WHERE clause -- which is what lets it run on every poll.
    """
    if not guard_.enabled or not guard_.cfg["news_flatten_enabled"]:
        return []
    rows = conn.execute("""
        SELECT d.decision_id, d.account_id, d.node_id, s.master_ticket, s.symbol,
               a.label, f.news_blackout_minutes
          FROM routing_decision d
          JOIN signal s USING (signal_id)
          JOIN prop_account a ON a.account_id = d.account_id
          JOIN firm f USING (firm_id)
         WHERE d.decision = 'copy' AND d.withdrawn_at IS NULL
           AND d.delivered_at IS NOT NULL AND s.status = 'open'
    """).fetchall()
    if not rows:
        return []

    stamp = now()
    done: list[dict] = []
    for row in rows:
        firm_minutes = int(row["news_blackout_minutes"] or 0)
        if not guard_.flattens(firm_minutes):
            continue
        conn.execute(
            "UPDATE routing_decision SET withdrawn_at=?, withdrawn_reason=? "
            "WHERE decision_id=? AND withdrawn_at IS NULL",
            (stamp, NEWS_REASON, row["decision_id"]))
        done.append({"account_id": row["account_id"], "label": row["label"],
                     "node_id": row["node_id"], "master_ticket": row["master_ticket"],
                     "symbol": row["symbol"]})

    if done:
        span = guard_.window_at()
        titles = ", ".join(e["title"] for e in (span or {}).get("events", [])) or "news"
        conn.commit()
        safety.audit(conn, actor, "news_flatten", "fleet",
                     after={"event": titles, "withdrawn": done})
        print(f"[news] withdrawing {len(done)} instruction(s) before {titles}",
              flush=True)
    return done


def check_stranded(conn: sqlite3.Connection, guard_: Guard) -> int:
    """Alert on a position that had to be flattened and could not be.

    A withdrawal only closes anything if a terminal is there to notice it. If the
    node is not reporting, the position stays open through the release and
    nothing else on this box would say so -- the routing decision reads
    withdrawn, which looks like success.
    """
    if not guard_.enabled or not guard_.cfg["news_flatten_enabled"]:
        return 0
    stale_seconds = 180
    rows = conn.execute("""
        SELECT d.account_id, a.label, e.slave_ticket, e.symbol, n.node_id, n.last_ping
          FROM routing_decision d
          JOIN signal s USING (signal_id)
          JOIN prop_account a ON a.account_id = d.account_id
          JOIN execution e ON e.account_id = d.account_id
                          AND e.master_ticket = s.master_ticket
                          AND e.status = 'open'
          LEFT JOIN node n ON n.account_id = d.account_id AND n.role = 'slave'
         WHERE d.withdrawn_reason = ? AND d.withdrawn_at IS NOT NULL
           AND d.withdrawn_at < ?
    """, (NEWS_REASON,
          _iso(guard_.at - timedelta(seconds=stale_seconds)))).fetchall()

    raised = 0
    for row in rows:
        safety.raise_alert(
            conn, "news_flatten_stranded", "critical",
            f"{row['label']} still holds {row['symbol']} after a news withdrawal "
            f"-- the terminal has not closed it",
            dedupe_key=f"news_stranded:{row['account_id']}:{row['slave_ticket']}",
            account_id=row["account_id"], node_id=row["node_id"],
            detail={"slave_ticket": row["slave_ticket"],
                    "last_ping": row["last_ping"]})
        raised += 1
    return raised


def observe(conn: sqlite3.Connection, policy, at: datetime | None = None) -> Guard:
    """Resolve, act, and keep the alerts honest. The one call the poll path makes.

    Cheap on the ordinary tick: one indexed range query that returns nothing, and
    no write at all.
    """
    guard_ = guard(conn, policy, at)
    if guard_.enabled:
        flatten(conn, guard_)
        check_stranded(conn, guard_)
        _staleness_alert(conn, guard_)
        # One message per WINDOW, deduped on its start, so the poll path can
        # reach this ten times a second and it posts once.
        notify.push_news(conn, guard_)
    return guard_


def _staleness_alert(conn: sqlite3.Connection, guard_: Guard) -> None:
    """**A stale calendar warns; it does not stop the fleet.**

    Stored events do not decay -- Friday's payrolls are still Friday's payrolls.
    What staleness risks is an event ADDED or MOVED upstream since the last pull.
    Failing closed on that would let one flaky outbound request stop a working
    fleet, which is a worse trade than the one it prevents.

    "Nothing ahead" is only alarming while nothing is happening. Inside a window
    the guard is demonstrably working on the event it is standing in, and
    shouting that the calendar is empty at exactly that moment would put a
    critical alert on the page precisely when it is doing its job.

    **AND "NOTHING AHEAD" IS NOT A FAULT BY ITSELF.** This used to be flatly
    critical, and it was wrong often enough to be worthless: the guard filters
    to `restriction=1` on the configured instrument, and on this fleet that is
    the dozen big USD releases -- CPI, NFP, FOMC. The feed publishes each about
    five days out. BETWEEN them the calendar legitimately holds nothing ahead,
    which is most of the month, and the alert said "nothing will black out" as
    though the system were broken. It sat critical for 32 hours over 14-15 Oct
    2026 with `news_last_refresh_status` reading `ok` the whole time, and
    `/health` reported `degraded` throughout -- which is how a health endpoint
    stops being read.

    The two states are distinguishable and the Guard now carries both:

      * empty ahead AND the feed is failing or overdue -> **critical**. The
        guard is enabled and genuinely blind.
      * empty ahead with a healthy, recent fetch -> **warn**, worded as what it
        is: a quiet stretch, with the next release due to appear shortly.

    `safety.raise_alert` writes a severity change through immediately, so one
    dedupe key moves between the two by itself as the feed recovers or fails.
    """
    key = "news_calendar_stale"
    blind = guard_.stale or not guard_.refresh_ok
    if guard_.next_event is None and guard_.window_at() is None:
        if blind:
            safety.raise_alert(
                conn, key, "critical",
                "the news guard is on, the calendar holds no future event AND "
                f"the last refresh {'failed' if not guard_.refresh_ok else 'is overdue'} "
                f"({guard_.last_refresh or 'never'}) -- nothing will black out "
                "and we cannot see why. Run `fleetctl.py news refresh`.",
                dedupe_key=key,
                detail={"stale": guard_.stale, "refresh_ok": guard_.refresh_ok,
                        "last_refresh": guard_.last_refresh})
        else:
            # **AN ALERT WHOSE OWN TEXT SAYS IT IS NOT A FAULT SHOULD NOT BE AN
            # ALERT.** This raised a warn reading "this is a quiet stretch
            # rather than a fault" -- and then, because the quiet stretch is
            # most of the month, sat on the Safety page permanently and came
            # straight back from every dismissal. The detail said it plainly:
            # `stale: false, refresh_ok: true`.
            #
            # That is the same mistake the critical version made, which this
            # branch was written to fix: it held `/health` at degraded for 32
            # hours with the feed reporting `ok` throughout. Downgrading the
            # severity treated the symptom. A healthy feed with nothing
            # scheduled is STATUS -- the News tab shows the next release and
            # the last refresh -- and status does not belong in the alert
            # table.
            safety.clear_alert(conn, key)
    elif guard_.stale:
        safety.raise_alert(
            conn, key, "warn",
            f"the news calendar was last refreshed {guard_.last_refresh or 'never'} "
            "-- an event added or moved since then is not known here",
            dedupe_key=key,
            detail={"stale": True, "refresh_ok": guard_.refresh_ok,
                    "last_refresh": guard_.last_refresh})
    else:
        safety.clear_alert(conn, key)


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

def fetch(days: int = FEED_MAX_DAYS, timeout: int = 20,
          url: str = FEED_URL) -> list[dict]:
    """The feed, as a list of raw items. **The only network call in this module.**

    Nothing on a request path calls it -- see the module docstring. `timezone=UTC`
    is honoured by the feed and returns `+00:00` offsets, which is one fewer
    conversion to get wrong than asking for a local zone and converting here.
    """
    start = _utcnow() - timedelta(hours=12)
    end = start + timedelta(days=min(days, FEED_MAX_DAYS))
    query = urllib.parse.urlencode({
        "dateFrom": start.replace(microsecond=0).isoformat() + "+00:00",
        "dateTo": end.replace(microsecond=0).isoformat() + "+00:00",
        "timezone": "UTC"})
    request = urllib.request.Request(
        f"{url}?{query}", headers={"Accept": "application/json",
                                   "User-Agent": "tradesync/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    items = payload.get("items")
    if not isinstance(items, list):
        # **A partial payload is never written.** The feed answering something
        # unexpected must leave the last good calendar in place, because a
        # half-ingested calendar is a guard with holes in it and it would look
        # exactly like a quiet week.
        raise ValueError(f"calendar payload has no item list: {sorted(payload)}")
    return items


def ingest(conn: sqlite3.Connection, items: list[dict],
           source: str = SOURCE_FTMO,
           covering: tuple[datetime, datetime] | None = None) -> dict:
    """Upsert a batch of feed items. **No network here, which is the point.**

    Split out of `refresh` so the parser is driven by a fixture in
    `checks/controlcheck.py`: a check that needs the internet is a check that
    fails on a bad day, and this is the half worth checking.

    Rows mutate upstream -- `actual` fills in after the release, `forecast` gets
    revised -- so this is an upsert on the natural key rather than an insert.
    `ignored` and `ignore_note` are the operator's and are never touched.

    `covering` is the range the batch is authoritative for. An event we hold
    inside that range which the feed no longer lists is marked withdrawn;
    anything outside it is left alone, or a 14-day pull would erase every event
    beyond its own horizon.
    """
    stamp = now()
    seen: set[tuple] = set()
    added = updated = 0

    for item in items:
        at = _parse(item.get("date"))
        title = str(item.get("title") or "").strip()
        # FTMO tags an instrument basket; FundedNext names the currency and
        # calls it `country`. Either is the thing the natural key needs, so a
        # feed that carries only the second is ingestable rather than silently
        # dropped -- every row of it failed this line before.
        instrument = str(item.get("instrument") or item.get("country")
                         or "").strip()
        if at is None or not title or not instrument:
            continue
        key = (source, _iso(at), title, instrument)
        seen.add(key)
        row = conn.execute(
            "SELECT news_id FROM news_event WHERE source=? AND at_utc=? "
            "AND title=? AND instrument=?", key).fetchone()
        # **THE CURRENCY IS A SPLIT OF THE TAG, NOT A NEW FACT.** The feed
        # writes a bare currency ("CAD") or a basket whose first token is the
        # currency that moves it ("USD + US Indices + XAUUSD + DXY"). A feed
        # that names it outright -- FundedNext calls it `country` -- is taken
        # as given instead.
        currency = str(item.get("currency") or item.get("country")
                       or instrument.split(" + ")[0] or "").strip()
        values = (
            str(item.get("impact") or "low"),
            1 if item.get("restriction") else 0,
            str(item.get("eventType") or "normal"),
            item.get("forecast"), item.get("previous"), item.get("actual"),
            item.get("articleLink"), currency,
        )
        if row is None:
            conn.execute("""
                INSERT INTO news_event (source, at_utc, title, instrument, impact,
                    restriction, event_type, forecast, previous, actual,
                    article_url, currency, first_seen, last_seen)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (*key, *values, stamp, stamp))
            added += 1
        else:
            conn.execute("""
                UPDATE news_event SET impact=?, restriction=?, event_type=?,
                       forecast=?, previous=?, actual=?, article_url=?,
                       currency=?, last_seen=?, withdrawn_at=NULL
                 WHERE news_id=?
            """, (*values, stamp, row["news_id"]))
            updated += 1

    withdrawn = 0
    if covering is not None and items:
        low, high = covering
        candidates = conn.execute("""
            SELECT news_id, at_utc, title, instrument FROM news_event
             WHERE source=? AND at_utc >= ? AND at_utc <= ? AND withdrawn_at IS NULL
        """, (source, _iso(low), _iso(high))).fetchall()
        for row in candidates:
            if (source, row["at_utc"], row["title"], row["instrument"]) in seen:
                continue
            conn.execute("UPDATE news_event SET withdrawn_at=? WHERE news_id=?",
                         (stamp, row["news_id"]))
            withdrawn += 1

    conn.commit()
    return {"added": added, "updated": updated, "withdrawn": withdrawn,
            "seen": len(seen)}


def refresh(conn: sqlite3.Connection, days: int = FEED_MAX_DAYS,
            actor: str = "news") -> dict:
    """Pull the calendar and record when, and whether, it worked.

    A failure leaves the previous calendar exactly where it was and says so in
    `news_last_refresh_status`; the staleness alert is what eventually notices.
    """
    start = _utcnow() - timedelta(hours=12)
    end = start + timedelta(days=min(days, FEED_MAX_DAYS))
    try:
        items = fetch(days)
    except (urllib.error.URLError, ValueError, TimeoutError, OSError) as error:
        _set_meta(conn, "news_last_refresh_status", f"failed: {error}")
        conn.commit()
        print(f"[news] refresh FAILED: {error}", flush=True)
        return {"ok": False, "error": str(error)}

    result = ingest(conn, items, SOURCE_FTMO, covering=(start, end))
    _set_meta(conn, "news_last_refresh", now())
    _set_meta(conn, "news_last_refresh_status", "ok")
    conn.commit()
    print(f"[news] refreshed: {result}", flush=True)
    return {"ok": True, **result}


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
