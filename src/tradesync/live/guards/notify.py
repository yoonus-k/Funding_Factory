"""The the reference architecture Channel -- an outbox, one worker thread, and one message per trade.

**A channel that fires on every normal event is a channel you mute**, and that
is not a hypothetical: on 26 August `orphan_unmapped` was raised at 00:20:05,
five seconds after the first bad fill, and re-raised 27 times over 96 minutes
before the stop-out. Nobody saw it, because there was nowhere for it to go.
Adding a chatty trade feed to the same destination would recreate that failure
with more steps. So there are **two topics in one supergroup**: `activity` is
designed to be muted, `alerts` is not, and an uncleared `critical` re-pushes on
a schedule until it clears.

Five terminals poll every 500 ms, and **nothing on that path may make an
outbound HTTPS call** -- the same rule `news.py` follows, and for the same
reason. So a hook only ever writes one row to `notification` inside the
transaction it is already in, and a single worker thread owns the wire.

Four properties the request path depends on:

  * **stdlib only.** `urllib.request`, no `requests` -- one fewer dependency on
    a box that manages real money.
  * **Never raises.** Every entry point swallows its own exceptions. A
    notification bug must not be able to fail a trade; the alert row, the
    execution and the audit entry are the record, and this is the announcement.
  * **One worker, not one thread per push.** The version this replaces spawned a
    daemon thread per message, which with three alerts a year is fine and with a
    trade feed delivers **out of order** -- "closed" arriving before "opened".
    One thread draining one queue gives ordering and rate limiting for free.
  * **No-op when unconfigured**, and *visibly* so: rows are still written, with
    `state='dropped'`, so you can read what would have gone out before turning
    it on.

Three secrets, in `tradesync.env`:

    export TRADESYNC_TELEGRAM_BOT_TOKEN=123456:AA...
    export TRADESYNC_TELEGRAM_CHAT_ID=-1001234567890
    export TRADESYNC_TELEGRAM_ALERT_THREAD=7        # message_thread_id of "Alerts"

**No dashboard key ever reaches a message** -- not in a link, not in a deep
link. Every `open in dashboard` is the plain domain plus a fragment, and the
browser authenticates the way it always has. A Telegram group is a place
messages get forwarded out of, and the dashboard key halts the fleet and resets
the database; the whole reason it is separate from the master key is that it has
no business anywhere casual.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from tradesync import operator

BOT_TOKEN = os.environ.get("TRADESYNC_TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TRADESYNC_TELEGRAM_CHAT_ID", "").strip()

# ONE THREAD PER TOPIC, and BOTH are settings. The first cut named only the
# Alerts thread and let Activity fall to the group's general thread -- which is
# right for a group with one topic and wrong the moment someone makes the two
# the design actually describes: every trade message would land in "General"
# with an empty "Activity" topic sitting above it.
#
# Unset is still degraded-but-working rather than broken: that topic's messages
# go to the general thread, which is one stream instead of two.
ALERT_THREAD = os.environ.get("TRADESYNC_TELEGRAM_ALERT_THREAD", "").strip()
ACTIVITY_THREAD = os.environ.get("TRADESYNC_TELEGRAM_ACTIVITY_THREAD", "").strip()

# Plain domain, no credential. Used only to build "open in dashboard".
DASHBOARD_URL = os.environ.get("TRADESYNC_DASHBOARD_URL", "").strip().rstrip("/")

TIMEOUT_SECONDS = int(os.environ.get("TRADESYNC_NOTIFY_TIMEOUT", "10"))


# **EVERY CLOCK TIME IN A MESSAGE IS THE DESK'S, NOT THE SERVER'S.** These are
# read on a phone in Riyadh beside a dashboard that converts, so a line saying
# "window 18:25 -> 18:40 UTC" is the only time on the screen three hours out of
# step with the rest. `db` is imported late here for the same reason `_post`
# does it -- see `start()`.
def _hhmm(ts) -> str:
    from tradesync.live import db as _db
    return _db.local_hhmm(ts)


def _tz() -> str:
    from tradesync.live import db as _db
    return _db.DISPLAY_TZ_LABEL


def _local_hour(hour: int) -> int:
    from tradesync.live import db as _db
    return (int(hour) + _db.RIYADH_UTC_OFFSET) % 24

TOPIC_ACTIVITY = "activity"
TOPIC_ALERTS = "alerts"

# Five attempts and then the row rests as `failed`. A bounded failure is the
# point: retrying a 403 for ever is how a removed bot becomes a busy loop.
MAX_ATTEMPTS = 5

# **A RETRY BUDGET IS A COUNT AND A CLOCK, AND IT ONLY EVER HAD THE COUNT.**
# The worker wakes every second, so five attempts against a 10-second timeout
# spanned under a minute -- the whole budget burned inside a single outage.
# Measured: on 31 August a TLS handshake to api.telegram.org timed out for
# about ninety seconds, and both reports enqueued at 00:02:04 spent all five
# attempts inside it; the daily one squeaked through on its last try at
# 00:03:32 and the weekly rested as `failed`. A handshake timeout is the
# textbook transient failure and was being consumed at the rate of a refused
# connection. The wait is per attempt already made, so the row rides out
# roughly twelve minutes rather than fifty seconds.
BACKOFF_SECONDS = (5, 30, 120, 600)

# **A ROW IN FLIGHT IS NOT A ROW WAITING TO GO.** The lease is what stops a
# second drainer picking up a message the first one is already sending -- see
# `_claim`. It has to outlast the worst legitimate send, which is a 429 that
# asks us to wait a minute on top of the read timeout.
LEASE_SECONDS = 90

# **THE ONLY CLOCK ON THE BOX, AND THE STALE CHECK NEEDED ONE.**
# `safety.check_stale_nodes` was called from exactly one place: inside
# `/slaves/sync`. So the check that notices terminals going quiet was driven by
# terminals not being quiet, and when all six stopped on 1 September nothing
# called it -- the page read `critical_alerts: 0` and the channel said nothing
# for nine hours while the fleet was dead. A guard whose trigger is the thing it
# guards against is not a guard. This worker thread already ticks every second,
# so the sweep costs one indexed query a minute and no new thread.
WATCH_INTERVAL_SECONDS = 60

# The outbox is not a spool. Past this, the oldest `info` rows are dropped --
# a backlog that arrives ten minutes late describes a market that has moved.
# `critical` is never dropped, whatever the depth.
QUEUE_LIMIT = 500

# HOW SEVERE IS SEVERE, once. `safety.raise_alert` needs the same order to
# decide whether a re-sighting has ESCALATED -- and a second copy of three
# numbers is still a second copy, with the same failure mode as every other
# duplicated model in this repository: one of them changes.
SEVERITY_RANK = {"info": 0, "warn": 1, "critical": 2}
_RANK = SEVERITY_RANK                      # the name this module already used


# The settings, and they live on `fleet_policy` rather than in `defaults.yaml`
# for the same reason the news ones do: **the simulator has no Telegram, no
# clock and no channel**, and a config field the engine never reads is the
# inert-parameter debt this repo has already paid off once. `checks/parity.py`
# asserts no `notify_*` field reaches `tradesync/models/config.py`.
#
# `notify_digest_hour_utc` is **-1 for "follow the firm"**, where the design
# sketch said NULL. It cannot be NULL: `control._carry_live_columns` reads "what
# was asked, else what is in force, else the documented default", so a NULL in
# force falls through to the default on every policy supersede and the setting
# could never be *held*. -1 is not an hour, so it cannot be mistaken for one.
DEFAULTS: dict[str, object] = {
    # The whole trade feed, off in one switch. Alerts are NOT gated by it --
    # those go out whatever this says.
    "notify_activity_enabled": 1,
    # Floor for the Alerts topic. This replaces the environment variable, which
    # could not be changed without restarting the API.
    "notify_min_severity": "info",
    # The edit window. Five fills arriving over two seconds become one edit;
    # raising it trades freshness for quiet.
    "notify_coalesce_seconds": 3,
    # Re-push schedule for an uncleared critical, in minutes from the raise.
    # JSON array, like `news_instruments`.
    "notify_escalate_minutes": "[15,60,240]",
    # When the daily report goes. -1 follows `firm.daily_reset_hour_utc`, which
    # is the boundary `fleet.trading_day` uses everywhere else.
    "notify_digest_hour_utc": -1,
    # Token bucket, under Telegram's ~20/min ceiling for one group.
    "notify_rate_per_minute": 15,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _now() -> str:
    return _utcnow().isoformat(timespec="seconds")


def _parse(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


def configured() -> bool:
    return bool(BOT_TOKEN and CHAT_ID)


def settings(policy) -> dict:
    """The six notify settings off a policy row, defaulted individually.

    `sqlite3.Row` raises on a column its SELECT did not carry rather than
    returning None, so a policy row written before v19 has to be asked
    carefully -- the same reason `news.settings`, `router._policy_get` and
    `fleet._column` exist.
    """
    keys = set(policy.keys()) if hasattr(policy, "keys") else set()
    out: dict = {}
    for column, fallback in DEFAULTS.items():
        raw = policy[column] if column in keys else None
        if raw is None:
            raw = fallback
        out[column] = str(raw) if isinstance(fallback, str) else int(raw)
    try:
        parsed = json.loads(out["notify_escalate_minutes"] or "[]")
        out["escalate_minutes"] = sorted(
            int(x) for x in parsed if isinstance(x, (int, float)) and int(x) > 0)
    except (TypeError, ValueError):
        # A malformed schedule must not read as "never escalate" -- that is the
        # failure this whole module exists to fix. Fall back to the shipped one.
        out["escalate_minutes"] = json.loads(str(DEFAULTS["notify_escalate_minutes"]))
    return out


def _policy_settings(conn: sqlite3.Connection) -> dict:
    """Settings for the policy in force, or the shipped defaults if there is none.

    A fleet with no policy still gets its alerts: `router.NoPolicy` stops
    routing, and a channel that went silent at exactly that moment would be
    withholding the one message that explains why nothing is trading.
    """
    try:
        row = conn.execute(
            "SELECT * FROM fleet_policy ORDER BY policy_id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        row = None
    return settings(row if row is not None else {})


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
#
# **Telegram's HTML parse mode does not allow nested tags inside `<pre>`.** The
# aligned column blocks the message catalogue is built from therefore carry no
# inner markup at all -- the emphasis comes from the layout and the emoji, which
# is where it came from on the mockups anyway. The headline sits OUTSIDE the
# block, where `<b>` is legal, so the hierarchy survives.

def esc(text) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


RULE = "─" * 21


def block(headline: str, lines, link: str | None = None) -> str:
    """A headline plus an aligned monospace body plus, optionally, one link."""
    out = [f"<b>{esc(headline)}</b>"]
    body = "\n".join(str(line) for line in lines if line is not None)
    if body:
        out.append(f"<pre>{esc(body)}</pre>")
    if link:
        out.append(f'<a href="{esc(link)}">open in dashboard ↗</a>')
    return "\n".join(out)


def link_to(fragment: str = "") -> str | None:
    """The dashboard, by plain domain and a fragment. Never a credential."""
    if not DASHBOARD_URL:
        return None
    return f"{DASHBOARD_URL}/{fragment}" if fragment else DASHBOARD_URL


CLOSE_WORD = {
    "sl": "stop loss", "tp": "take profit", "stopout": "stop out",
    "master_close": "master close", "manual": "closed by hand",
    "vanished_from_telemetry": "inferred from telemetry",
}


def rr(value) -> str:
    """An R multiple, in the same minus sign as the money beside it."""
    if value is None:
        return "   --"
    return f"{'−' if value < 0 else '+'}{abs(float(value)):.2f}R"


def money(value, digits: int = 2) -> str:
    if value is None:
        return "--"
    return f"{'−' if value < 0 else ''}${abs(float(value)):,.{digits}f}"


# ---------------------------------------------------------------------------
# The outbox
# ---------------------------------------------------------------------------

def _would_send(cfg: dict, topic: str, severity: str) -> bool:
    if not configured():
        return False
    if topic == TOPIC_ACTIVITY and not cfg["notify_activity_enabled"]:
        return False
    if topic == TOPIC_ALERTS:
        floor = _RANK.get(str(cfg["notify_min_severity"]).lower(), 0)
        if _RANK.get(severity, 1) < floor:
            return False
    return True


def enqueue(conn: sqlite3.Connection, kind: str, dedupe_key: str, topic: str,
            severity: str, body: str, *, reply_to_key: str | None = None,
            pin: bool = False, escalate: bool = False) -> int | None:
    """Write one message to the outbox. Returns its id, or None if it was not
    written at all.

    **This is the whole cost on a request path: one INSERT, in the caller's
    transaction.** It never touches the network and it never raises -- an
    exception here would fail the trade the message is about.

    `dedupe_key` is UNIQUE, which is the idempotency: `signal:412` can only ever
    be posted once, however many times the hook fires and however many times the
    process restarts mid-send. A second enqueue on a live key is an **edit** --
    the body is replaced and the row goes back to `queued`, which the worker
    resolves against `message_id` into `editMessageText` rather than a second
    message.
    """
    try:
        cfg = _policy_settings(conn)
        stamp = _now()
        state = "queued" if _would_send(cfg, topic, severity) else "dropped"

        # **WHOSE FLEET THIS IS, AND THIS IS THE ONE PLACE TO DO IT.** Several
        # operators report into one supergroup -- one `chat_id`, a topic pair
        # each -- and before this two boxes produced byte-identical messages,
        # so "FAIL LINE BREACHED" named no fleet. Every message passes through
        # here, so a new hook cannot ship without the stamp.
        #
        # Prefixed to the BODY rather than built into `block()`: that function
        # takes no connection, and three dozen call sites would each have to
        # pass the tag through. Re-applied on an edit because the body is
        # rewritten wholesale, so it cannot double up.
        #
        # Empty is the normal single-operator state and means "say nothing" --
        # a `[unknown]` on every line would be worse than no prefix at all.
        if (whose := operator.operator_id(conn)):
            body = f"<b>[{esc(whose)}]</b> {body}"

        row = conn.execute(
            "SELECT notification_id, state, message_id, severity FROM notification "
            "WHERE dedupe_key=?", (dedupe_key,)).fetchone()
        if row is not None:
            # An edit. A row that has already been given up on stays given up
            # on: re-queueing a `failed` row on every subsequent fill is how a
            # removed bot turns into a retry storm.
            if row["state"] == "failed":
                return row["notification_id"]
            # **A DROP IS NOT PERMANENT ONCE THE SEVERITY RISES.** A `dropped`
            # row stayed dropped unconditionally, which is right for a body
            # that merely changed -- the floor already said no to this topic at
            # this level -- and wrong for the one case the floor exists to let
            # through. `safety.raise_alert` re-announces an alert that has
            # ESCALATED, and with the channel set to `critical only` the warn
            # that preceded it was dropped: the condition then reached critical
            # and nothing was ever sent, because the row the escalation edits
            # was the dropped one. Ask the floor again at the new severity.
            # `state` is the floor's answer AT THIS SEVERITY, which is the
            # only thing that should decide it. The old expression pinned a
            # `dropped` row to `dropped` whatever the new answer was, and every
            # other row to `state` -- so the special case did nothing except in
            # the one situation it got wrong.
            conn.execute(
                "UPDATE notification SET body=?, queued_at=?, state=?, "
                "severity=?, error=NULL WHERE notification_id=?",
                (body, stamp, state, severity, row["notification_id"]))
            return row["notification_id"]

        escalate_at = None
        if escalate and severity == "critical" and cfg["escalate_minutes"]:
            escalate_at = (_utcnow() + timedelta(
                minutes=cfg["escalate_minutes"][0])).isoformat(timespec="seconds")

        conn.execute("""
            INSERT INTO notification
                (kind, dedupe_key, topic, severity, body, reply_to_key, state,
                 created_at, queued_at, escalate_at, pin)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (kind, dedupe_key, topic, severity, body, reply_to_key, state,
              stamp, stamp, escalate_at, 1 if pin else 0))
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    except Exception as error:                       # noqa: BLE001 -- see docstring
        print(f"[notify] enqueue failed for {dedupe_key}: {error}", flush=True)
        return None


def stop_escalating(conn: sqlite3.Connection, dedupe_key: str) -> None:
    """The condition went away. Nothing more is due on this thread."""
    try:
        conn.execute("UPDATE notification SET escalate_at=NULL WHERE dedupe_key=?",
                     (dedupe_key,))
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] stop_escalating failed for {dedupe_key}: {error}", flush=True)


def pending(conn: sqlite3.Connection) -> int:
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM notification WHERE state='queued'").fetchone()[0]
    except sqlite3.Error:
        return 0


#: How recently a send must have failed for the channel to be called broken.
#: `notification` is kept for ninety days, so counting every failed row for
#: all time meant one TLS handshake timeout on 4 Sep 2026 held `/health` at
#: `degraded` into December -- and a health endpoint that is permanently
#: degraded is one nobody reads, which is the failure it exists to prevent.
#: The older rows are history and stay on the Channel tab, where history
#: belongs.
FAILED_WINDOW_HOURS = 24


def health(conn: sqlite3.Connection | None = None) -> dict:
    """What `/health` and the dashboard's health strip report.

    **RECENTLY failed, not ever failed.** A send that gave up six weeks ago
    says nothing about whether the channel works now, and the row it left
    behind cannot clear itself: `MAX_ATTEMPTS` is spent, so nothing will ever
    retry it and nothing will ever succeed. Counting it for all time is the
    same mistake as an alert that outlives its condition -- see
    `safety.raise_alert`, and `factory._check_reconciliation`, which clears on
    a different trigger from the one it raises on for exactly this reason.

    `stale_failed` is the rest of them, reported rather than dropped, so the
    count is visible without being an alarm.
    """
    # **A DROPPED CRITICAL IS COUNTED EVEN WHEN THE CHANNEL IS OFF.**
    #
    # `enqueue` writes `state='dropped'` whenever `_would_send` is false, and
    # `_would_send` returns false if `configured()` is false -- which is what
    # happens when the Telegram environment is not loaded. One critical
    # (`mt5_heal_failing:M`, 25 Oct) is already `dropped` in the table. A
    # restart that loses the environment turns EVERY alert into a silent row,
    # and the old early return here meant the one endpoint that could have
    # said so answered "unconfigured" and stopped counting.
    #
    # So the count is taken first and the status is decided after it, and the
    # count is reported either way -- "visible" was the whole requirement.
    out = {"status": "ok" if configured() else "unconfigured",
           "queued": 0, "failed": 0, "stale_failed": 0,
           "dropped_critical": 0}
    if conn is not None:
        try:
            cutoff = (_utcnow()
                      - timedelta(hours=FAILED_WINDOW_HOURS)).isoformat()
            row = conn.execute("""
                SELECT COALESCE(SUM(state='queued'), 0) AS queued,
                       COALESCE(SUM(state='failed' AND created_at >= ?), 0)
                           AS failed,
                       COALESCE(SUM(state='failed' AND created_at < ?), 0)
                           AS stale,
                       COALESCE(SUM(state='dropped' AND severity='critical'
                                    AND created_at >= ?), 0) AS dropped,
                       COALESCE(SUM(state IN ('sent','edited')), 0) AS ever
                  FROM notification
            """, (cutoff, cutoff, cutoff)).fetchone()
            out["queued"] = int(row["queued"] or 0)
            out["failed"] = int(row["failed"] or 0)
            out["stale_failed"] = int(row["stale"] or 0)
            out["dropped_critical"] = int(row["dropped"] or 0)
            out["delivered_ever"] = int(row["ever"] or 0) > 0
        except sqlite3.Error:
            pass

    # **WHICH `unconfigured` IS THIS?** Two situations produce an identical
    # `configured() is False` and they are not the same fact.
    #
    #   * Nobody has ever set the channel up. A dropped alert is then the
    #     documented behaviour -- the row is kept so you can read what WOULD
    #     have gone out before you turn it on -- and `unconfigured` is the
    #     honest answer. Degrading on it would hold /health red on an install
    #     that has made a deliberate choice, which is exactly the mistake
    #     `FAILED_WINDOW_HOURS` above exists to undo.
    #
    #   * The channel HAS delivered from this database before and the
    #     environment is no longer loaded. That is the real failure: alerts
    #     are still raised, still written, and going nowhere. It is
    #     indistinguishable from the first case without asking whether this
    #     install has ever sent anything -- so that is what is asked.
    #
    # A drop while the channel IS configured is the severity floor doing its
    # job, not a fault, which is why only a critical counts and only here.
    if (out["dropped_critical"] and not configured()
            and out.get("delivered_ever")):
        out["status"] = "degraded"
        out["error"] = (f"{out['dropped_critical']} CRITICAL alert(s) were "
                        f"dropped unsent in the last {FAILED_WINDOW_HOURS}h. "
                        f"This channel has delivered before, so the bot token "
                        f"or chat id is no longer in this process's "
                        f"environment")
        return out
    if not configured():
        return out
    if out["failed"]:
        out["status"] = "degraded"
    if _last_error:
        out["error"] = _last_error
    return out


# ---------------------------------------------------------------------------
# The wire
# ---------------------------------------------------------------------------

_last_error: str | None = None


class _Bounded(Exception):
    """A failure that will not fix itself -- stop retrying and say so."""


def _call(method: str, payload: dict) -> dict:
    """One Telegram API call. Raises `_Bounded` on 4xx that will never succeed."""
    global _last_error
    data = urllib.parse.urlencode(
        {k: v for k, v in payload.items() if v is not None}).encode()
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        with urllib.request.urlopen(url, data=data, timeout=TIMEOUT_SECONDS) as response:
            body = json.loads(response.read().decode() or "{}")
        _last_error = None
        return body
    except urllib.error.HTTPError as error:
        raw = error.read().decode(errors="replace")
        try:
            parsed = json.loads(raw or "{}")
        except ValueError:
            parsed = {}
        _last_error = f"HTTP {error.code}: {parsed.get('description', raw)[:200]}"
        if error.code == 429:
            # HONOUR retry_after OR GET THROTTLED HARDER. The bucket is set
            # under the ceiling precisely so this should not happen; when it
            # does, waiting exactly as told is the only thing that clears it.
            wait = int((parsed.get("parameters") or {}).get("retry_after", 5))
            time.sleep(min(wait, 60))
            raise urllib.error.URLError("429") from error
        if error.code == 400 and "not modified" in str(
                parsed.get("description", "")).lower():
            # **A NO-OP EDIT IS A SUCCESS, AND TELEGRAM REPORTS IT AS A 400.**
            # Re-sending a row whose body has not changed -- `retry failed`, a
            # second drainer, a catch-up after a restart -- asks for exactly
            # this, and reading it as a bounded failure would retire a message
            # that is sitting in the group, correct and complete.
            _last_error = None
            return {"ok": True, "result": {"message_id": payload.get("message_id")}}
        if error.code in (400, 401, 403, 404):
            # 403 is the bot removed from the group; 401 a revoked token; 400 a
            # message we cannot render. None of them is transient.
            raise _Bounded(_last_error) from error
        raise urllib.error.URLError(_last_error) from error


def _send(row: sqlite3.Row) -> dict:
    payload = {
        "chat_id": CHAT_ID,
        "text": row["body"],
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }
    thread = ALERT_THREAD if row["topic"] == TOPIC_ALERTS else ACTIVITY_THREAD
    if thread:
        payload["message_thread_id"] = thread
    if row["reply_to"]:
        payload["reply_to_message_id"] = row["reply_to"]
        # A reply whose parent has been deleted must still be delivered -- the
        # thread is a convenience and the message is not.
        payload["allow_sending_without_reply"] = "true"
    return _call("sendMessage", payload)


def _edit(row: sqlite3.Row) -> dict:
    return _call("editMessageText", {
        "chat_id": CHAT_ID,
        "message_id": row["message_id"],
        "text": row["body"],
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    })


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------

_thread: threading.Thread | None = None
_stop = threading.Event()
_lock = threading.Lock()
_sent_at: list[float] = []          # the token bucket's own memory


def _budget(rate: int) -> int:
    """How many more messages may go out in the next minute."""
    horizon = time.monotonic() - 60.0
    while _sent_at and _sent_at[0] < horizon:
        _sent_at.pop(0)
    return max(0, rate - len(_sent_at))


def _spend() -> None:
    _sent_at.append(time.monotonic())


def _deliver(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Put one row on the wire and record what happened to it.

    Returns whether it actually went out. **`_tick` used to count the rows it
    PICKED UP**, so the hourly digest run printed `2 message(s) delivered` on
    the night one of the two had just timed out -- a false success report, on
    the one line an operator reads to find out whether the report went.
    """
    stamp = _now()
    attempts = int(row["attempts"]) + 1
    if row["reply_to"] is None and row["reply_to_key"]:
        parent = conn.execute(
            "SELECT message_id FROM notification WHERE dedupe_key=?",
            (row["reply_to_key"],)).fetchone()
        if parent is not None and parent["message_id"]:
            conn.execute("UPDATE notification SET reply_to=? WHERE notification_id=?",
                         (parent["message_id"], row["notification_id"]))
            row = conn.execute("SELECT * FROM notification WHERE notification_id=?",
                               (row["notification_id"],)).fetchone()
    try:
        editing = row["message_id"] is not None
        result = _edit(row) if editing else _send(row)
        _spend()
        message_id = ((result.get("result") or {}).get("message_id")
                      if isinstance(result, dict) else None)
        conn.execute("""
            UPDATE notification
               SET state=?, attempts=?, message_id=COALESCE(?, message_id),
                   sent_at=COALESCE(sent_at, ?), edited_at=?, error=NULL
             WHERE notification_id=?
        """, ("edited" if editing else "sent", attempts, message_id, stamp,
              stamp if editing else None, row["notification_id"]))
        delivered = True
        if row["pin"] and not editing and message_id:
            try:
                _call("pinChatMessage", {"chat_id": CHAT_ID,
                                         "message_id": message_id,
                                         "disable_notification": "true"})
            except Exception:                        # noqa: BLE001
                pass    # a pin is a nicety; the message is the message
        return delivered
    except _Bounded as error:
        conn.execute(
            "UPDATE notification SET state='failed', attempts=?, error=? "
            "WHERE notification_id=?", (attempts, str(error)[:400],
                                        row["notification_id"]))
        print(f"[notify] giving up on {row['dedupe_key']}: {error}", flush=True)
        return False
    except Exception as error:                       # noqa: BLE001
        state = "failed" if attempts >= MAX_ATTEMPTS else "queued"
        # BACK OFF, DO NOT SPIN. `queued_at` is the "not before" time in both
        # of its jobs -- the coalescing window and this -- so the wait needs no
        # column of its own. Without it the five attempts were spent as fast as
        # the network could refuse them, which on a transient fault means
        # spending them all inside the fault.
        wait = BACKOFF_SECONDS[min(attempts, len(BACKOFF_SECONDS)) - 1]
        conn.execute(
            "UPDATE notification SET state=?, attempts=?, error=?, queued_at=? "
            "WHERE notification_id=?",
            (state, attempts, str(error)[:400],
             (_utcnow() + timedelta(seconds=wait)).isoformat(timespec="seconds"),
             row["notification_id"]))
        if state == "failed":
            print(f"[notify] {row['dedupe_key']} failed after {attempts} "
                  f"attempts: {error}", flush=True)
        return False


def _escalate(conn: sqlite3.Connection, cfg: dict) -> None:
    """Re-push an uncleared critical, as a reply on its own thread.

    **This is the half that was missing, and it is the reason 26 August went
    unread.** `raise_alert` pushes on the first sighting and then never again,
    so a condition that persists for 96 minutes produces one message and then
    silence -- which is indistinguishable from a condition that fixed itself.
    """
    due = conn.execute(
        "SELECT * FROM notification WHERE escalate_at IS NOT NULL "
        "AND escalate_at <= ? AND kind='alert'", (_now(),)).fetchall()
    for row in due:
        dedupe = str(row["dedupe_key"])[len("alert:"):]
        alert = conn.execute(
            "SELECT raised_at, seen_count, cleared_at FROM alert "
            "WHERE dedupe_key=? ORDER BY alert_id DESC LIMIT 1", (dedupe,)).fetchone()
        if alert is None or alert["cleared_at"]:
            conn.execute("UPDATE notification SET escalate_at=NULL "
                         "WHERE notification_id=?", (row["notification_id"],))
            continue

        raised = _parse(alert["raised_at"]) or _utcnow()
        minutes = int((_utcnow() - raised).total_seconds() // 60)
        nxt = next((m for m in cfg["escalate_minutes"] if m > minutes), None)
        conn.execute(
            "UPDATE notification SET escalate_at=? WHERE notification_id=?",
            ((raised + timedelta(minutes=nxt)).isoformat(timespec="seconds")
             if nxt else None, row["notification_id"]))

        enqueue(conn, "alert", f"{row['dedupe_key']}:still:{age}", TOPIC_ALERTS,
                "critical",
                block(f"🚨 STILL OPEN {age(minutes * 60)}", [
                    f"{dedupe} · seen {alert['seen_count']:,}×",
                    "nothing has changed",
                ]), reply_to_key=str(row["dedupe_key"]))


def age(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"


def _trim(conn: sqlite3.Connection) -> None:
    """Keep the outbox from becoming a spool.

    Oldest first, `info` only -- a `critical` is never dropped for depth. A
    backlog that arrives ten minutes late describes a market that has moved.
    """
    depth = pending(conn)
    if depth <= QUEUE_LIMIT:
        return
    conn.execute("""
        UPDATE notification SET state='dropped',
               error='queue over limit -- see the dashboard'
         WHERE notification_id IN (
               SELECT notification_id FROM notification
                WHERE state='queued' AND severity='info'
                ORDER BY notification_id LIMIT ?)
    """, (depth - QUEUE_LIMIT,))
    print(f"[notify] dropped {depth - QUEUE_LIMIT} info message(s): "
          f"queue over {QUEUE_LIMIT}", flush=True)


def _claim(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Take ownership of one row, or report that someone else has it.

    **THE OUTBOX HAD NO OWNERSHIP AND TWO PROCESSES DRAIN IT.** The API's
    worker thread runs every second for the life of the process, and
    `fleetctl notify digest` -- which `tradesync-digest.timer` fires every hour
    -- enqueues *and* drains in a process of its own. Both selected the same
    `queued` rows, both sent them, and whichever finished last wrote its
    outcome over the other's.

    Measured on 31 August: the timer's own run reported `2 message(s)
    delivered` at 00:02:14 and exited, while the worker was already ten seconds
    into sending the same two. The worker's copy of the daily report went out
    again at 00:03:32 as a **second message in the group**, and its copy of the
    weekly one timed out and stamped `failed` over a row that held a
    `message_id` and a `sent_at` -- a delivered message reported as a failure,
    which is what put DEGRADED on the page.

    The claim is a compare-and-swap on `queued_at`, so it needs no new column
    and no new state: the value we read is the value we require, and moving it
    into the future takes the row out of every other drainer's SELECT. A
    process that dies mid-send loses the lease rather than the message.
    """
    lease = (_utcnow() + timedelta(seconds=LEASE_SECONDS)).isoformat(
        timespec="seconds")
    taken = conn.execute(
        "UPDATE notification SET queued_at=? "
        " WHERE notification_id=? AND state='queued' AND queued_at=?",
        (lease, row["notification_id"], row["queued_at"])).rowcount
    conn.commit()
    return bool(taken)


def _tick(conn: sqlite3.Connection, wait: bool = True) -> int:
    """One pass of the worker. Returns how many messages went out."""
    cfg = _policy_settings(conn)
    _trim(conn)
    _escalate(conn, cfg)
    conn.commit()

    # THE COALESCING WINDOW. A row is held until its body has been still for
    # `notify_coalesce_seconds`, which is what turns five fills arriving over
    # two seconds into one edit. `queued_at` moves every time the body is
    # rewritten, so the clock is on the CURRENT text and not on the row.
    cutoff = (_utcnow() - timedelta(
        seconds=int(cfg["notify_coalesce_seconds"]) if wait else 0)
    ).isoformat(timespec="seconds")
    budget = _budget(int(cfg["notify_rate_per_minute"]))
    if budget <= 0:
        return 0

    rows = conn.execute("""
        SELECT * FROM notification
         WHERE state='queued' AND queued_at <= ?
         ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END,
                  notification_id
    """, (cutoff,)).fetchall()
    if not rows:
        return 0

    head, tail = rows[:budget], rows[budget:]
    delivered = 0
    for row in head:
        if not _claim(conn, row):
            continue
        delivered += 1 if _deliver(conn, row) else 0
        # COMMIT PER MESSAGE, not per pass. The row's `message_id` is written
        # after the message is on the wire, so a crash between the send and a
        # batched commit would leave the outbox believing it had never sent --
        # and the next pass would post it AGAIN as a new message, which is the
        # one thing `dedupe_key` cannot protect against once the send has
        # already happened.
        conn.commit()

    # OVERFLOW COLLAPSES, IT DOES NOT QUEUE. Anything non-critical that did not
    # fit becomes one line saying how much was left out, because a message that
    # arrives after the bucket refills is describing something that has already
    # happened twice.
    spill = [r for r in tail if r["severity"] != "critical"]
    if len(spill) > 3:
        for row in spill:
            conn.execute(
                "UPDATE notification SET state='dropped', "
                "error='collapsed -- rate limit' WHERE notification_id=?",
                (row["notification_id"],))
        enqueue(conn, "spill", f"spill:{_now()}", TOPIC_ACTIVITY, "info",
                block(f"… and {len(spill)} more",
                      ["held back by the rate limit"], link_to()))
    conn.commit()
    return delivered


def _watch(conn: sqlite3.Connection) -> None:
    """The checks nothing else will run once the fleet has gone quiet.

    Deliberately only the ones that are pure observation. `systemic_halt_check`
    is NOT here: it can trip the fleet halt, and a halt that fires off a timer
    at three in the morning because the terminals are legitimately off is a
    decision this loop is not entitled to make.
    """
    from tradesync.live.copier import router                     # cycle: see the note above
    from tradesync.live.guards import safety
    try:
        policy = router.current_policy(conn)
    except Exception:                                # noqa: BLE001 -- NoPolicy
        return                                       # nothing to measure against
    safety.check_stale_nodes(conn, int(policy["node_stale_seconds"]))
    safety.check_dead_seats(conn)
    conn.commit()


def _loop() -> None:
    from tradesync.live import db as _db                          # imported late: see start()
    last_watch = 0.0
    while not _stop.is_set():
        try:
            with _db.get_db() as conn:
                if configured():
                    _tick(conn)
                if time.monotonic() - last_watch >= WATCH_INTERVAL_SECONDS:
                    last_watch = time.monotonic()
                    _watch(conn)
        except Exception as error:                   # noqa: BLE001
            print(f"[notify] worker: {error}", flush=True)
        _stop.wait(1.0)


def start() -> bool:
    """Start the worker, once. Safe to call from anywhere, including twice.

    **It starts even with no bot token, and it used to refuse to.** The thread
    has two jobs now -- draining the outbox and `_watch` -- and the second one
    is the fleet's only heartbeat check. Gating the whole loop on Telegram being
    configured would have made the watchdog a feature of the notifier rather
    than of the box, so a fleet with no channel would also have no clock.
    """
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return True
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="tradesync-worker", daemon=True)
        _thread.start()
        print("[notify] worker started"
              + ("" if configured() else " -- channel unconfigured, watchdog only"),
              flush=True)
        return True


def stop(timeout: float = 3.0) -> None:
    """For the checks and for a clean shutdown."""
    global _thread
    with _lock:
        _stop.set()
        thread, _thread = _thread, None
    if thread is not None:
        thread.join(timeout=timeout)


def drain(conn: sqlite3.Connection, passes: int = 1, wait: bool = False) -> int:
    """Run the worker's pass inline, ignoring the coalescing window by default.

    For `fleetctl` and for the checks, which must not depend on a background
    thread having been scheduled -- and for which "drain" means now. Pass
    `wait=True` for the worker's own timing.
    """
    total = 0
    for _ in range(passes):
        total += _tick(conn, wait=wait)
    return total


# ---------------------------------------------------------------------------
# The older spelling
# ---------------------------------------------------------------------------

ICON = {"info": "ℹ️", "warn": "⚠️", "critical": "🚨"}


def alert(kind: str, severity: str, summary: str, detail: dict | None = None,
          account: str | None = None) -> bool:
    """The pre-outbox entry point, kept so nothing that called it has to change.

    It is now a *formatter*: `safety.raise_alert` owns the enqueue, because that
    is the only place with a connection and a transaction to write the row in.
    Returns False always -- there is no longer such a thing as "dispatched
    immediately", and a caller that believed the return value was recording
    something the outbox now records properly.
    """
    return False


def render_alert(kind: str, severity: str, summary: str,
                 detail: dict | None = None, account: str | None = None) -> str:
    lines = []
    if account:
        lines.append(str(account))
    lines.append(RULE)
    lines.extend(str(summary).splitlines())
    if detail:
        body = json.dumps(detail, default=str)
        if len(body) <= 600:
            lines.append("")
            lines.append(body)
    return block(f"{ICON.get(severity, '')} {severity.upper()}  {kind}",
                 lines, link_to("#alerts"))


# ---------------------------------------------------------------------------
# The message catalogue
# ---------------------------------------------------------------------------
#
# Every format is a headline plus the three or four numbers that decide whether
# you need to look, and then a link. **The unit of the feed is the SIGNAL, not
# the execution**: one master trade fans out to five decisions, up to five fills
# and five closes -- sixteen events -- and this is what turns sixteen into two.
#
# `router`, `fleet` and `news` are imported inside the functions that need them.
# `safety` imports this module and `router`/`fleet`/`news` import `safety`, so a
# module-level import here would close the cycle.

PHASE_SHORT = {"eval1": "P1", "eval2": "P2", "funded": "FUND"}

# MT5 order types. Even is a buy; 2..7 are the resting kinds.
TYPE_WORD = {0: "", 1: "", 2: "LIMIT", 3: "LIMIT", 4: "STOP", 5: "STOP",
             6: "STOP LIMIT", 7: "STOP LIMIT"}

# How long a signal message must wait between edits that change NOTHING BUT THE
# FLOATING P&L. Telemetry arrives every five seconds from every terminal, so
# without this one open position would spend the whole rate budget redrawing its
# own last line. A change to the fleet block -- a fill, a leg closing -- ignores
# the floor and goes at once, because that is the part worth watching.
EDIT_FLOOR_SECONDS = 60

# How recently a terminal must have reported to count as up in the daily
# report. Deliberately looser than `fleet_policy.node_stale_seconds` (30s),
# which is a ROUTING gate: a terminal that missed one poll is not news, and a
# report that cried wolf on a 40-second gap would be a report you skim.
NODE_FRESH_SECONDS = 300

_FLOATING = "floating "


def acct(account_id) -> str:
    """`a1`. The id, because there is no short label column and inventing one
    would put the fleet's naming in two places."""
    return f"a{int(account_id)}"


def _structure(body: str) -> str:
    """The body with its floating line removed -- what a *material* change is
    measured on."""
    return "\n".join(line for line in body.splitlines()
                     if not line.startswith(_FLOATING))


def signal_body(conn: sqlite3.Connection, signal_id: int) -> str:
    """One master signal and what the fleet did with it."""
    from tradesync.live.copier import router                             # cycle: see the note above

    row = conn.execute("SELECT * FROM signal WHERE signal_id=?",
                       (signal_id,)).fetchone()
    if row is None:
        return ""

    kind = int(row["order_type"] or 0)
    side = "BUY" if kind % 2 == 0 else "SELL"
    # ⏳ IS "NOT YET A TRADE", NOT "WAS PLACED AS AN ORDER". `signal.kind` stays
    # `pending` for the life of the row, so keying the icon off it drew a filled
    # limit as still resting -- next to the seq it could only have got by
    # filling. `seq IS NULL` is the actual question.
    resting = row["seq"] is None
    icon = "⏳" if resting else ("\U0001f7e2" if side == "BUY" else "\U0001f534")
    word = TYPE_WORD.get(kind, "")
    tail = "pending" if resting else f"seq {row['seq']}"
    headline = " ".join(x for x in (icon, side, word, row["symbol"], "·", tail) if x)

    # A stop limit opens at its LIMIT price, and that is the half that decides
    # real money -- risk is sized from where the position opens to the stop.
    entry = float(row["stoplimit"] or 0) or float(row["price"] or 0)
    sl, tp = float(row["sl"] or 0), float(row["tp"] or 0)
    # No thousands separator on a PRICE. 4,596.28 is a quantity of money;
    # 4596.28 is a level, and every other surface in this system prints it that
    # way -- the calendar tooltip, the trade log and the terminal itself.
    d = 2 if entry >= 100 else 5
    lines = [RULE,
             f"entry {entry:.{d}f}   sl {sl:.{d}f}",
             (f"tp    {tp:.{d}f}" if tp else "tp    --")
             + f"   {abs(entry - sl) if sl else 0:.{d}f} pts"]

    # **`computed_volume` IS RISK IN ACCOUNT CURRENCY, NOT LOTS**, whatever its
    # name suggests: turning it into lots needs the symbol's contract specs and
    # only the terminal has those, so the server decides the risk and the slave
    # sizes the order. Printing it as lots put "3,740.75 lots" on a fleet that
    # traded 6.6 of them. So the line shows what is actually known at the time:
    # the risk the router sent, until a fill reports the size it became.
    decisions = conn.execute("""
        SELECT d.*, a.phase,
               (SELECT SUM(e.volume) FROM execution e
                 WHERE e.account_id = d.account_id
                   AND e.master_ticket = ?
                   AND e.status <> 'cancelled') AS lots
          FROM routing_decision d JOIN prop_account a USING (account_id)
         WHERE d.signal_id = ?
         ORDER BY d.decision DESC, d.account_id
    """, (row["master_ticket"], signal_id)).fetchall()

    live = [x for x in decisions
            if x["decision"] == "copy" and not x["withdrawn_at"]]
    filled = [x for x in live if x["lots"]]
    size = (f"{sum(float(x['lots']) for x in filled):,.2f} lots" if filled
            else f"{money(sum(float(x['computed_volume'] or 0) for x in live), 0)} at risk")
    lines.append("")
    lines.append(f"FLEET  {len(live)} of {len(decisions)} copied  {size}"
                 if decisions else "FLEET  no policy -- nothing routed")

    for x in decisions:
        name = acct(x["account_id"])
        phase = PHASE_SHORT.get(str(x["phase"]), str(x["phase"] or "")[:4].upper())
        if x["decision"] != "copy":
            # THE REASON WORDING IS THE ROUTER'S OWN, so the channel and the
            # calendar tooltip say the same words about the same decision.
            lines.append(f"⚪ {name:<3} {'':<5} {router.reason_label(x['reason'])}")
        elif x["withdrawn_at"]:
            # A withdrawn instruction never reached the market -- the news guard
            # or the kill switch took it back -- so it is not a copy, whatever
            # the decision column still says.
            lines.append(f"⚪ {name:<3} {'':<5} withdrawn "
                         f"({str(x['withdrawn_reason'] or '').replace('_', ' ')})")
        else:
            # `✂` is a trimmed take profit: the account is near its target and
            # the trade is being cut to the line, because everything past it is
            # deleted by the reset on promotion.
            trim = f"  ✂ tp {float(x['tp_override']):.{d}f}" if x["tp_override"] else ""
            amount = (f"{float(x['lots']):>6.2f} lots" if x["lots"]
                      else f"{money(x['computed_volume'], 0):>11}")
            lines.append(f"✅ {name:<3} {phase:<5} {amount}"
                         f"  {float(x['computed_risk_pct'] or 0):>4.2f}%{trim}")

    floating = conn.execute("""
        SELECT COALESCE(SUM(last_profit), 0) AS pnl, COUNT(*) AS n
          FROM execution WHERE master_ticket = ? AND status = 'open'
    """, (row["master_ticket"],)).fetchone()
    if floating and int(floating["n"] or 0):
        lines.append("")
        lines.append(f"{_FLOATING}{money(round(float(floating['pnl'] or 0)), 0)}"
                     f"   {int(floating['n'])} open")

    return block(headline, lines, link_to(f"#trade-{row['master_ticket']}"))


def push_signal(conn: sqlite3.Connection, signal_id: int) -> None:
    """Post a signal, or edit the one already posted.

    **A Telegram edit does not re-notify**, which is exactly what is wanted: one
    buzz when the trade opens, and then the message quietly becomes the live
    record of it. Two pushes per trade -- this one and the close -- is the whole
    cost of the feed.
    """
    try:
        body = signal_body(conn, signal_id)
        if not body:
            return
        key = f"signal:{signal_id}"
        row = conn.execute(
            "SELECT body, edited_at, sent_at FROM notification WHERE dedupe_key=?",
            (key,)).fetchone()
        if row is not None:
            if row["body"] == body:
                return                               # nothing has changed
            if _structure(row["body"]) == _structure(body):
                last = _parse(row["edited_at"] or row["sent_at"])
                if last and (_utcnow() - last).total_seconds() < EDIT_FLOOR_SECONDS:
                    return                           # floating drift only
        enqueue(conn, "signal", key, TOPIC_ACTIVITY, "info", body)
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] push_signal({signal_id}) failed: {error}", flush=True)


def push_open_signals(conn: sqlite3.Connection) -> None:
    """Re-render every signal that still has something live on it.

    Called once per telemetry post, after `observe` and `sweep_closes`. The
    query is bounded by what is OPEN rather than by what exists, so on a quiet
    fleet it returns nothing and costs one indexed scan; the edit itself is
    throttled in `push_signal`.
    """
    try:
        rows = conn.execute("""
            SELECT DISTINCT s.signal_id
              FROM signal s JOIN execution e ON e.master_ticket = s.master_ticket
             WHERE e.status = 'open'
        """).fetchall()
        for row in rows:
            push_signal(conn, row["signal_id"])
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] push_open_signals failed: {error}", flush=True)


def close_body(conn: sqlite3.Connection, signal_id: int) -> str | None:
    """The trade's result, or None while a leg is still open.

    **Posted when the LAST leg closes, not the first.** A partial close is not a
    close -- `_write_close` already knows this -- and neither is one account out
    of four. `cancelled` executions are absent: v14 means "placed, never
    filled", so a pulled order contributes no leg and no P&L, exactly as it does
    everywhere else in the repo.
    """
    from tradesync.live.copier import fleet                              # cycle: see the note above

    signal = conn.execute("SELECT * FROM signal WHERE signal_id=?",
                          (signal_id,)).fetchone()
    if signal is None:
        return None

    legs = conn.execute("""
        SELECT e.account_id, e.status, c.net_pnl, c.r_multiple, c.close_price,
               c.closed_at, c.close_reason, c.close_source, e.opened_at
          FROM execution e LEFT JOIN execution_close c USING (execution_id)
         WHERE e.master_ticket = ? AND e.status <> 'cancelled'
         ORDER BY e.account_id, e.execution_id
    """, (signal["master_ticket"],)).fetchall()
    if not legs or any(leg["net_pnl"] is None for leg in legs):
        return None

    net = sum(float(leg["net_pnl"] or 0) for leg in legs)
    rs = [float(leg["r_multiple"]) for leg in legs if leg["r_multiple"] is not None]
    reason = next((leg["close_reason"] for leg in legs if leg["close_reason"]), "closed")
    digits = 2 if float(signal["price"] or 0) >= 100 else 5

    lines = [RULE,
             (f"{money(net)}    {rr(sum(rs) / len(rs))}   {len(legs)} legs"
              if rs else f"{money(net)}   {len(legs)} legs"),
             ""]
    for leg in legs:
        # An INFERRED close carries no commission and no swap and the number is
        # approximate. The channel marks it rather than laundering it.
        mark = "≈" if leg["close_source"] == "inferred" else " "
        r = rr(leg["r_multiple"])
        lines.append(f"{acct(leg['account_id']):<3} {mark}"
                     f"{money(leg['net_pnl']):>11}  {r}")

    opened = _parse(legs[0]["opened_at"])
    closed = _parse(legs[0]["closed_at"])
    held = age((closed - opened).total_seconds()) if opened and closed else "--"
    exits = [float(leg["close_price"]) for leg in legs if leg["close_price"]]
    lines.append("")
    lines.append(f"{float(signal['price'] or 0):.{digits}f} → "
                 f"{(sum(exits) / len(exits)) if exits else 0:.{digits}f}"
                 f"   held {held}")

    # `day` is the running total since `fleet.trading_day()` rolled -- the
    # firm's own reset hour, never midnight UTC.
    hour = int(conn.execute(
        "SELECT MIN(COALESCE(daily_reset_hour_utc, 0)) FROM firm").fetchone()[0] or 0)
    today = fleet.trading_day(legs[0]["closed_at"] or _now(), hour)
    day_net = conn.execute("""
        SELECT COALESCE(SUM(c.net_pnl), 0)
          FROM execution_close c JOIN execution e USING (execution_id)
         WHERE e.status <> 'cancelled' AND c.closed_at >= ?
    """, (f"{today}T{hour:02d}:00:00",)).fetchone()[0]
    balances = conn.execute(
        "SELECT COALESCE(SUM(balance), 0) FROM prop_account "
        "WHERE closed_at IS NULL").fetchone()[0]
    lines.append(f"day {money(round(float(day_net or 0)), 0)}  ·  "
                 f"fleet {money(round(float(balances or 0)), 0)}")

    icon = "\U0001f7e2" if net > 0 else "\U0001f534"
    word = CLOSE_WORD.get(str(reason), str(reason).replace("_", " "))
    return block(f"{icon} CLOSED  {word}",
                 lines, link_to(f"#trade-{signal['master_ticket']}"))


def push_close(conn: sqlite3.Connection, master_ticket: int) -> None:
    """Announce a finished trade, threaded under the message that opened it."""
    try:
        signal = conn.execute(
            "SELECT signal_id FROM signal WHERE master_ticket=? "
            "ORDER BY signal_id DESC LIMIT 1", (master_ticket,)).fetchone()
        if signal is None:
            return
        body = close_body(conn, signal["signal_id"])
        if body is None:
            return                                   # a leg is still open
        enqueue(conn, "close", f"close:{signal['signal_id']}", TOPIC_ACTIVITY,
                "info", body, reply_to_key=f"signal:{signal['signal_id']}")
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] push_close({master_ticket}) failed: {error}", flush=True)


# ---------------------------------------------------------------------------
# Account lifecycle
# ---------------------------------------------------------------------------
#
# The things that change what the fleet *is*, as opposed to what it is doing.
# Each is one message with no edits, because each is a completed act.
#
# **The hook is `safety.audit`, not fourteen call sites in `control.py`.** Every
# one of these operations already writes an audit row carrying the actor, the
# subject and the before/after -- which is exactly the message -- so hanging the
# announcement off the one chokepoint means a fifteenth operation cannot quietly
# ship without one. The catalogue is still explicit: an action absent from
# `AUDIT_EVENTS` is not announced, because auto-announcing every internal write
# is how the channel becomes the thing it exists to avoid.

AUDIT_EVENTS: dict[str, tuple] = {
    # action:            (icon, headline, severity, topic)
    "promote":           ("⬆️", "PROMOTED", "info", TOPIC_ACTIVITY),
    "seat":              ("🪑", "SEATED", "info", TOPIC_ACTIVITY),
    "unseat":            ("⏏", "UNSEATED", "warn", TOPIC_ACTIVITY),
    # A LOCK DRAWS RED AND A TARGET LOCK DRAWS GREEN -- the same split
    # `safety.TARGET_LOCK_REASON` already forces on the fleet table. One red
    # word for two opposite meanings is how you learn to ignore the one that
    # matters, and here the two even go to different topics.
    "lock_account":      ("🔒", "LOCKED", "warn", TOPIC_ALERTS),
    "unlock_account":    ("🔓", "ROUTING RESUMED", "info", TOPIC_ACTIVITY),
    "account_add":       ("➕", "ACCOUNT ADDED", "info", TOPIC_ACTIVITY),
    "account_set":       ("✎", "ACCOUNT EDITED", "info", TOPIC_ACTIVITY),
    "account_risk":      ("🎚", "RISK CHANGED", "info", TOPIC_ACTIVITY),
    "account_credentials": ("🔑", "CREDENTIALS UPDATED", "info", TOPIC_ACTIVITY),
    "account_rebaseline": ("⚖", "REBASELINED", "info", TOPIC_ACTIVITY),
    "account_close":     ("🏁", "ACCOUNT CLOSED", "warn", TOPIC_ACTIVITY),
    # Rare, and they REWRITE THE RECORD. A channel that misses them is a
    # channel you cannot reconstruct a day from.
    "account_delete":    ("🗑", "ACCOUNT DELETED", "warn", TOPIC_ALERTS),
    "accounts_renumber": ("🔢", "ACCOUNTS RENUMBERED", "warn", TOPIC_ALERTS),
    "system_reset":      ("💥", "SYSTEM RESET", "critical", TOPIC_ALERTS),
    "reseat_all":        ("🪑", "FLEET RESEATED", "warn", TOPIC_ACTIVITY),
    "node_bind":         ("🔗", "TERMINAL BOUND", "info", TOPIC_ACTIVITY),
    "node_forget":       ("🔌", "TERMINAL FORGOTTEN", "warn", TOPIC_ALERTS),
    "payout_request":    ("💵", "PAYOUT REQUESTED", "info", TOPIC_ACTIVITY),
    "payout_receive":    ("💰", "PAYOUT RECEIVED", "info", TOPIC_ACTIVITY),
    "payout_deny":       ("✋", "PAYOUT DENIED", "warn", TOPIC_ACTIVITY),
    "policy_set":        ("⚙", "POLICY CHANGED", "info", TOPIC_ACTIVITY),
    "policy_import":     ("⚙", "POLICY IMPORTED", "info", TOPIC_ACTIVITY),
    # The guard taking positions out before a release. Alerts, not Activity:
    # the fleet is behaving correctly and you still need to know, because the
    # consequence is that trades stop happening -- and a quiet channel and a
    # broken copier look identical from the outside.
    "news_flatten":      ("📅", "FLATTENED FOR NEWS", "warn", TOPIC_ALERTS),
}

# `halt` and `unhalt` are audited like everything else and are deliberately NOT
# here: the switch has its own format carrying both of its lists, and it is
# posted by `control.halt` where those lists exist. Announcing it twice would be
# the thing-drawn-twice mistake this repo spends its comments undoing.


def _account_line(conn: sqlite3.Connection, account_id) -> str:
    row = conn.execute(
        "SELECT label, phase FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()
    if row is None:
        return acct(account_id)
    return f"{acct(account_id)} · {row['label'] or ''}".strip(" ·")


def _pairs(before: dict | None, after: dict | None) -> list[str]:
    """What changed, one field per line, widest key first for alignment.

    A generic diff rather than a bespoke sentence per action: the audit row is
    already the record of what moved, and a hand-written line per operation is
    a second place for the same fact to go stale.
    """
    out: list[str] = []
    keys = list(dict.fromkeys(list((after or {}).keys()) + list((before or {}).keys())))
    width = max((len(k) for k in keys), default=0)
    for key in keys:
        was, now_ = (before or {}).get(key), (after or {}).get(key)
        if isinstance(now_, (list, dict)) or isinstance(was, (list, dict)):
            if isinstance(now_, list):
                out.append(f"{key:<{width}}  {len(now_)} item(s)")
            continue
        if was is None or was == now_:
            if now_ is not None:
                out.append(f"{key:<{width}}  {now_}")
        else:
            out.append(f"{key:<{width}}  {was} → {now_}")
    return out


def push_audit(conn: sqlite3.Connection, actor: str, action: str,
               subject_type: str | None, subject_id, before: dict | None,
               after: dict | None) -> None:
    """Announce one audited operation, if it is one the channel carries."""
    try:
        entry = AUDIT_EVENTS.get(action)
        if entry is None:
            return
        icon, verb, severity, topic = entry

        head = f"{icon} {verb}"
        lines = []
        if subject_type == "account" and subject_id is not None:
            head = f"{head}   {_account_line(conn, subject_id)}"
        lines.append(RULE)
        lines.extend(_pairs(before, after))
        lines.append("")
        lines.append(f"by {actor}")

        # The audit row's own id, so one operation is one message even if the
        # identical change is made twice -- `account_risk` back and forth
        # between two values would otherwise be one key and one silent edit.
        audit_id = conn.execute(
            "SELECT COALESCE(MAX(audit_id), 0) FROM audit_log").fetchone()[0]
        enqueue(conn, "acct", f"acct:{action}:{subject_id}:{audit_id}", topic,
                severity, block(head, lines, link_to("#fleet")))
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] push_audit({action}) failed: {error}", flush=True)


def push_news(conn, guard_) -> None:
    """Announce a blackout window, once, when it opens.

    **It fires at the BLOCK lead, not the flatten lead** -- which is the five
    minutes in which you can still decide something. `dedupe_key` is the
    window, so the poll path can call this ten times a second and it posts once.

    A window that withdrew nothing is still announced: *"0 withdrawn"* is the
    line that tells you the guard ran at all, and a guard you cannot see run is
    one you stop believing in.
    """
    try:
        if not getattr(guard_, "enabled", False):
            return
        span = guard_.window_at()
        if span is None:
            return
        events = span.get("events") or []
        titles = ", ".join(dict.fromkeys(str(e["title"]) for e in events))
        deadline = guard_.flatten_from(span)
        lines = [RULE]
        for event in events[:5]:
            lines.append(f"{_hhmm(event['at_utc'])} {str(event['instrument'])[:22]}")
            lines.append(f"      {str(event['title'])[:34]}  {event['impact']}")
        lines.append("")
        lines.append(f"window   {_hhmm(span['from'])} → {_hhmm(span['to'])} "
                     f"{_tz()}")
        lines.append(f"flatten  {_hhmm(deadline)}")
        lines.append("blocking new entries now")
        enqueue(conn, "news", f"news:{span['from']:%Y-%m-%dT%H:%M}", TOPIC_ALERTS,
                "warn", block(f"📅 NEWS BLACKOUT  {titles[:30]}", lines,
                              link_to("#news")))
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] push_news failed: {error}", flush=True)


def push_cash(conn: sqlite3.Connection, kind: str, signed: float,
              account_id, firm_id, note: str | None, actor: str) -> None:
    """Money in or out, with the budget it leaves behind.

    **`available`, not `net`.** `fleet.bankroll` returns two figures answering
    two questions -- the strategy's result and the money left to spend -- and
    the one that belongs under a cash movement is the second.
    """
    from tradesync.live.copier import fleet                              # cycle: see the note above
    try:
        icon = "💸" if signed < 0 else "💰"
        lines = [RULE, f"{kind.replace('_', ' ')}  {money(abs(signed))}"]
        if account_id:
            lines.append(_account_line(conn, account_id))
        elif firm_id:
            lines.append(str(firm_id))
        if note:
            lines.append(str(note))
        purse = fleet.bankroll(conn)
        lines.append("")
        lines.append(f"available  {money(purse.get('available'))}")
        lines.append(f"fees paid  {money(purse.get('fees_paid'))}")
        lines.append("")
        lines.append(f"by {actor}")
        cash_id = conn.execute(
            "SELECT COALESCE(MAX(flow_id), 0) FROM cash_flow").fetchone()[0]
        enqueue(conn, "acct", f"cash:{cash_id}", TOPIC_ACTIVITY, "info",
                block(f"{icon} {'MONEY OUT' if signed < 0 else 'MONEY IN'}",
                      lines, link_to("#money")))
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] push_cash failed: {error}", flush=True)


# ---------------------------------------------------------------------------
# The kill switch
# ---------------------------------------------------------------------------

def push_halt(conn: sqlite3.Connection, state: dict, withdrawn: list,
              stay_open: list, actor: str, already: bool) -> None:
    """The one message that gets pinned.

    **BOTH LISTS, ALWAYS, AND THE SECOND ONE IS THE POINT.** The dashboard's
    halt report carries them for the same reason: *"the system is halted" must
    never be read as "I am flat"*. A channel that printed only the withdrawal
    count would teach exactly that misreading, on the press where it matters
    most.
    """
    try:
        lines = [RULE,
                 f"by {actor} at {str(state.get('at') or _now())[:19]}",
                 f"reason {state.get('reason') or 'manual'}", ""]
        if already:
            lines.append("(already halted -- the withdrawal ran again)")
            lines.append("")

        lines.append(f"WITHDRAWN  {len(withdrawn)} instruction(s) that had")
        lines.append("not reached the market")
        for row in withdrawn[:8]:
            where = "order still resting" if row.get("delivered") else "not collected"
            lines.append(f"  · {acct(row['account_id'])}  #{row['master_ticket']}  {where}")
        if len(withdrawn) > 8:
            lines.append(f"  · … and {len(withdrawn) - 8} more")

        lines.append("")
        if not stay_open:
            lines.append("LEFT OPEN  nothing -- the fleet is flat")
        else:
            lines.append(f"LEFT OPEN  {len(stay_open)} position(s)")
            lines.append("A halt is not a flatten. These are still")
            lines.append("live, still follow the master, and still")
            lines.append("close with it.")
        for row in stay_open[:8]:
            lines.append(f"  · {acct(row['account_id'])}  {float(row.get('volume') or 0):.2f} lots"
                         f"  {money(row.get('profit') or row.get('last_profit'))}")
        if len(stay_open) > 8:
            lines.append(f"  · … and {len(stay_open) - 8} more")

        enqueue(conn, "halt", f"halt:{state.get('at') or _now()}",
                TOPIC_ALERTS, "critical",
                block("⏻ FLEET HALTED", lines, link_to("#fleet")),
                pin=True, escalate=True)
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] push_halt failed: {error}", flush=True)


def push_unhalt(conn: sqlite3.Connection, cleared: dict, actor: str) -> None:
    """Resumed -- and it does not give back what the halt withdrew."""
    try:
        since = _parse(cleared.get("at"))
        held = age((_utcnow() - since).total_seconds()) if since else "--"
        key = f"halt:{cleared.get('at')}"
        row = conn.execute("SELECT message_id FROM notification WHERE dedupe_key=?",
                           (key,)).fetchone()
        if row is not None and row["message_id"]:
            # Unpin the halt: whoever opens the group next should see the fleet's
            # CURRENT state at the top, and a pinned halt on a running fleet is
            # the most misleading thing that bar can say.
            try:
                _call("unpinChatMessage", {"chat_id": CHAT_ID,
                                           "message_id": row["message_id"]})
            except Exception:                        # noqa: BLE001
                pass
        enqueue(conn, "halt", f"resume:{cleared.get('at')}", TOPIC_ALERTS,
                "info",
                block("⏻ FLEET RESUMED", [
                    f"by {actor} · halted for {held}",
                    "",
                    "Nothing withdrawn is given back -- the",
                    "fleet returns on the master's next signal.",
                ]), reply_to_key=key)
    except Exception as error:                       # noqa: BLE001
        print(f"[notify] push_unhalt failed: {error}", flush=True)


# ---------------------------------------------------------------------------
# The daily report
# ---------------------------------------------------------------------------
#
# One message, once a day, at **the firm's own reset hour** -- the same boundary
# `fleet.trading_day()` uses everywhere else, so the day in the report is the
# day the firm is judging you on. Pulled by a systemd timer exactly like
# `tradesync-news.timer`, never from inside a request.
#
# Five blocks, in the order you would ask the questions: what happened, where
# does that leave the accounts, can I afford another one, is anything broken,
# what is coming. **Every figure is an existing engine call** -- nothing here
# needs a new derivation, which is the test of whether the report is describing
# the system or inventing a second version of it.


def digest_hour(conn: sqlite3.Connection) -> int:
    """When the day rolls. The policy's answer, else the firm's."""
    cfg = _policy_settings(conn)
    hour = int(cfg["notify_digest_hour_utc"])
    if hour >= 0:
        return hour % 24
    row = conn.execute(
        "SELECT MIN(COALESCE(daily_reset_hour_utc, 0)) FROM firm").fetchone()
    return int((row[0] if row and row[0] is not None else 0)) % 24


def digest_body(conn: sqlite3.Connection, day: str | None = None,
                weekly: bool = False) -> str:
    """The report for one trading day (or the week ending on it)."""
    from tradesync.live.copier import fleet, router               # cycle: see the note above
    from tradesync.live.guards import news

    hour = digest_hour(conn)
    day = day or fleet.trading_day(_now(), hour)
    span = 7 if weekly else 1
    since = (datetime.fromisoformat(f"{day}T{hour:02d}:00:00")
             - timedelta(days=span - 1)).isoformat(timespec="seconds")
    until = (datetime.fromisoformat(since) + timedelta(days=span)).isoformat(
        timespec="seconds")

    lines: list[str] = []

    # ---- TRADING --------------------------------------------------------
    row = conn.execute("""
        SELECT COUNT(*) AS legs,
               COALESCE(SUM(c.net_pnl), 0) AS net,
               COALESCE(AVG(c.r_multiple), 0) AS avg_r,
               COALESCE(SUM(c.net_pnl > 0), 0) AS won
          FROM execution_close c JOIN execution e USING (execution_id)
         WHERE e.status <> 'cancelled' AND c.closed_at >= ? AND c.closed_at < ?
    """, (since, until)).fetchone()
    legs, won = int(row["legs"] or 0), int(row["won"] or 0)
    signals = conn.execute(
        "SELECT COUNT(*) FROM signal WHERE received_at >= ? AND received_at < ?",
        (since, until)).fetchone()[0]
    live = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(last_profit), 0) AS pnl "
        "FROM execution WHERE status='open'").fetchone()

    lines.append("TRADING")
    lines.append(f"  {signals} signals · {legs} legs closed")
    lines.append(f"  net {money(row['net'])}   {rr(row['avg_r'])} avg")
    lines.append(f"  won {won}  lost {legs - won}"
                 + (f"  {won / legs * 100:.0f}%" if legs else ""))
    if int(live["n"] or 0):
        # **Open legs are stated separately and never folded into `net`.** Only
        # closed trades compound; counting floating P&L in a day's result is how
        # the same money gets counted twice.
        lines.append(f"  {int(live['n'])} leg(s) still open · "
                     f"{money(live['pnl'])} floating")

    # ---- FLEET ----------------------------------------------------------
    lines.append("")
    lines.append("FLEET")
    lines.append(f"  {'acct':<5}{'phase':<6}{'balance':>10}{'to fail':>10}")
    total, seated = 0.0, 0
    for account in conn.execute(
            fleet.ACCOUNT_WITH_LINE + " WHERE a.closed_at IS NULL ORDER BY a.account_id"):
        firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                            (account["firm_id"],)).fetchone()
        room = fleet.headroom(account, firm) if firm is not None else {}
        total += float(account["balance"] or 0)
        seated += 1 if account["balance"] is not None else 0
        share = room.get("fail_pct")
        # An account under its proximity floor draws a marker -- "to fail" is
        # the number that matters, which is why it goes last on the row where a
        # scanning eye lands.
        flag = "!" if share is not None and share < 2 else " "
        lines.append(
            f" {flag}{acct(account['account_id']):<5}"
            f"{PHASE_SHORT.get(account['phase'], account['phase']):<6}"
            f"{float(account['balance'] or 0):>10,.0f}"
            f"{(f'{share:.1f}%' if share is not None else '--'):>10}")
    lines.append(f"  total {money(total, 0)} · {seated} reporting")

    # ---- BANKROLL -------------------------------------------------------
    purse = fleet.bankroll(conn)
    lines.append("")
    lines.append("BANKROLL")
    lines.append(f"  available {money(purse['available'])}")
    lines.append(f"  fees paid {money(purse['fees_paid'])} "
                 f"({purse['fee_count']} evals)")
    lines.append(f"  payouts   {money(purse['received'])}"
                 + (f"   ROI {purse['roi_pct']:+.0f}%"
                    if purse.get("roi_pct") is not None else ""))

    # ---- HEALTH ---------------------------------------------------------
    # **Always printed, including when it is all green.** A section that only
    # appears when something is wrong cannot distinguish "nothing wrong" from
    # "the check did not run".
    lines.append("")
    lines.append("HEALTH")
    # **BOUND slaves only.** An unbound node is routed nothing, so its silence
    # is not a fleet problem -- counting it turned a healthy five into "0 of 6"
    # on a fleet with one leftover terminal in the table. Same split
    # `fleet.fleet_view` already draws between the fleet and `unbound_nodes`.
    nodes = conn.execute(
        "SELECT node_id, role, account_id, last_ping FROM node").fetchall()
    fresh = {n["node_id"] for n in nodes
             if _parse(n["last_ping"])
             and (_utcnow() - _parse(n["last_ping"])).total_seconds() < NODE_FRESH_SECONDS}
    slaves = [n for n in nodes
              if n["role"] != "master" and n["account_id"] is not None]
    up = len([n for n in slaves if n["node_id"] in fresh])
    master_up = any(n["node_id"] in fresh for n in nodes if n["role"] == "master")
    lines.append(f"  {'✅' if up == len(slaves) else '⚠'} "
                 f"{up} of {len(slaves)} terminals online")
    lines.append(f"  {'✅' if master_up else '🚨'} "
                 f"master {'online' if master_up else 'SILENT'}")
    alerts = conn.execute(
        "SELECT kind, severity, COUNT(*) AS n FROM alert WHERE cleared_at IS NULL "
        "GROUP BY kind, severity ORDER BY severity").fetchall()
    if not alerts:
        lines.append("  ✅ 0 open alerts")
    for a in alerts:
        mark = {"critical": "🚨", "warn": "⚠"}.get(a["severity"], "·")
        lines.append(f"  {mark} {a['kind']} ×{a['n']}")
    if conn.execute("SELECT is_halted FROM risk_state WHERE id=1").fetchone()[0]:
        lines.append("  ⏻ THE FLEET IS HALTED")

    # ---- TOMORROW -------------------------------------------------------
    lines.append("")
    lines.append("TOMORROW")
    try:
        policy = router.current_policy(conn)
        cfg = news.settings(policy)
        events = [e for e in news.upcoming(conn, policy, days=2, back_hours=0)
                  if e.get("blacks_out")]
        merged = news.merge(events, cfg["news_block_lead_minutes"],
                            cfg["news_block_tail_minutes"]) if events else []
        if not merged:
            lines.append("  nothing on the calendar blacks out")
        for window in merged[:6]:
            head = (window.get("events") or [{}])[0]
            when = _hhmm(head["at_utc"]) if head else ""
            titles = ", ".join(
                dict.fromkeys(str(e["title"])[:26] for e in window["events"]))
            lines.append(f"  🔴 {when} {titles[:44]}")
            lines.append(f"     blackout {_hhmm(window['from'])} → "
                         f"{_hhmm(window['to'])}")
    except router.NoPolicy:
        lines.append("  no fleet policy -- the guard is not running")
    except Exception as error:                       # noqa: BLE001
        lines.append(f"  calendar unavailable ({error})")

    return block(f"📊 {'WEEKLY' if weekly else 'DAILY'} REPORT  {day}",
                 [f"{day} · {_local_hour(hour):02d}:00 → "
                  f"{_local_hour(hour):02d}:00 {_tz()}"
                  + (f" · {span} days" if weekly else ""), "═" * 21] + lines,
                 link_to("#money"))


def digest_due(conn: sqlite3.Connection) -> str | None:
    """The trading day whose report is owed right now, or None.

    **The report is owed for the day that just ENDED, not the one starting**,
    and the timer fires hourly so that the reset hour can live in the policy
    rather than in a systemd unit that needs a redeploy to change. At the reset
    hour `fleet.trading_day(now)` has already rolled to the new day, so the
    stamp is taken a few minutes back.
    """
    from tradesync.live.copier import fleet                              # cycle: see the note above
    at = _utcnow()
    if at.hour != digest_hour(conn):
        return None
    return fleet.trading_day(
        (at - timedelta(minutes=10)).isoformat(timespec="seconds"),
        digest_hour(conn))


def push_digest(conn: sqlite3.Connection, day: str | None = None,
                weekly: bool = False, if_due: bool = False) -> str | None:
    """Write the report to the outbox.

    **Idempotent on the trading day, by `dedupe_key`**, so an hourly timer, a
    catch-up run after the box was off, and an operator pressing the button all
    produce one report for one day.
    """
    from tradesync.live.copier import fleet                              # cycle: see the note above
    if if_due:
        day = digest_due(conn)
        if day is None:
            return None
    day = day or fleet.trading_day(_now(), digest_hour(conn))
    kind = "week" if weekly else "digest"
    enqueue(conn, "digest", f"{kind}:{day}", TOPIC_ACTIVITY, "info",
            digest_body(conn, day, weekly))
    # THE WEEK RIDES THE SAME TIMER. Sunday's report is the day's plus the
    # week's, from the same code over a wider range -- a second unit file would
    # be a second thing to notice had stopped.
    if if_due and not weekly and datetime.fromisoformat(day).weekday() == 6:
        enqueue(conn, "digest", f"week:{day}", TOPIC_ACTIVITY, "info",
                digest_body(conn, day, weekly=True))
    return day
