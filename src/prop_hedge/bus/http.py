"""HTTP transport to the control host (`tradesync/live`).

Uses `urllib` rather than `requests` on purpose: the edge hosts are Windows boxes
running a terminal, and the fewer things that must be pip-installed and kept
current there, the fewer reasons the hedge stops working.

OUTBOX SEMANTICS
----------------
`publish` writes to the local store FIRST, then tries the wire. That order is the
whole point -- a crash between the two leaves a queued event, not a lost one. A
lost fill is a hedge that never happened, and nothing downstream can detect it.

The control host being unreachable is a NORMAL condition, not an error path. The
role keeps hedging off its cached mandate (plan 4.5) and the ledger catches up
when the link returns.

CONNECTION REUSE
----------------
`urllib.request.urlopen` opens a NEW connection per call, so every request paid a
full TLS handshake. Measured against the live host: ~350 ms round trip of which
~230 ms was handshake, and a market fill crosses this path twice -- once when the
prop role posts and once when the hedge role polls. This module now keeps one
`HTTPSConnection` per process and reuses it, which is the cheapest latency the
system has to give. A dead connection is reopened once and the request retried;
a connection that keeps failing falls back to the normal "control host is
unreachable" path, which was always a supported state.
"""

from __future__ import annotations

import http.client
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from prop_hedge.core.events import Event
from prop_hedge.core.store import Store

log = logging.getLogger(__name__)


def _as_int(v):
    """A cursor as a number, or None when it is not one. Cursors are
    opaque by contract, so every comparison on them has to be optional."""
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None
Handler = Callable[[Event], None]


class HttpBus:
    @staticmethod
    def _tag_for(base_url: str) -> str:
        """A short, stable name for one control host.

        Host and port only: the scheme and the path are not identity (the
        same box over http and https is the same ledger), and a full URL
        in a key is unreadable the one time somebody opens this database
        to find out what went wrong.
        """
        from urllib.parse import urlsplit
        p = urlsplit(base_url if "//" in base_url else "//" + base_url)
        return (p.netloc or base_url).lower() or "unknown"

    def _host_tag(self) -> str:
        return self._tag_for(self.base_url)

    def __init__(self, *, base_url: str, node_id: str, dashboard_key: str,
                 store: Store, role: str, timeout: float = 5.0,
                 verify_tls: bool = True) -> None:
        self.base_url = base_url.rstrip("/")
        self.node_id = node_id
        self.key = dashboard_key
        self.store = store
        self.role = role
        self.timeout = timeout
        # **THE CURSOR BELONGS TO A CONTROL HOST, NOT TO A ROLE**, and
        # keying it by role alone cost an evening.
        #
        # One state directory is shared by every host this agent is ever
        # pointed at. Point it at a rehearsal server after it has been
        # talking to production and it carries production's cursor across:
        # the hedge asked the test host for events `since=265579`, the test
        # host's newest event was 2743, and it was served NOTHING. Not an
        # error, not a refusal, not a log line -- an empty list, for ever.
        # A prop order sat unhedged on the page while the agent reported
        # itself online, linked, holding both mandates and perfectly
        # healthy, which it was. It simply had nothing to answer.
        #
        # The host is in the key now, so each one has its own cursor:
        # switching to a rehearsal host starts at 0 and reads everything,
        # switching back resumes exactly where production left off. Nothing
        # is discarded and the move is reversible, which is what makes this
        # better than clearing the cursor on a change.
        #
        # The old key is read once as a fallback, so an agent that upgrades
        # in place does not re-read its whole production history.
        self._cursor_key = f"bus_cursor:{role}@{self._host_tag()}"
        self._cursor = store.get(self._cursor_key, "0")

        # **AN UNATTRIBUTABLE CURSOR IS NOT INHERITED**, and the first
        # version of this fix inherited one and reproduced the bug.
        #
        # The old key was `bus_cursor:{role}` with no host in it, so there
        # is no record of which ledger earned it. That version guessed
        # "the first host to ask owns it" -- and the first host to ask was
        # the rehearsal server, which duly adopted production's 265579 and
        # was served nothing, exactly as before.
        #
        # The two errors are not symmetrical, which is what decides it:
        #
        #   re-read events  -> `note_inbound` dedupes them. Costs one pass.
        #   skip events     -> silent, permanent, and a prop order sits
        #                      unhedged while every surface reads healthy.
        #
        # So an unkeyed cursor is dropped and this host starts at 0. The
        # legacy value is left in the store untouched, as the record of
        # what happened, and nothing reads it.
        # Why the last mandate fetch came back empty, in the server's own words.
        # Without it every cause looks the same from the log: a lineage that was
        # deleted, one that never opened, and a cable pulled out of the wall.
        self.last_mandate_reason = ""
        # ...and whether the host REPLIED at all. See `fetch_mandate`.
        self.last_mandate_answered = False

        # One connection, reused. `_lock` because the supervisor's tick and the
        # drain can both reach the wire, and two threads sharing one HTTP
        # connection interleave their responses into nonsense.
        parsed = urllib.parse.urlparse(self.base_url)
        self._host = parsed.hostname or ""
        self._port = parsed.port
        self._https = parsed.scheme != "http"
        self._prefix = parsed.path.rstrip("/")
        self._conn: http.client.HTTPConnection | None = None
        self._lock = threading.Lock()

        if not verify_tls:
            # Only for a self-signed control host on a private network. The
            # dashboard key crosses the wire on every request, so plain HTTP or
            # unverified TLS over the open internet is close to decorative --
            # same warning as tradesync/live's own README.
            import ssl
            self._ctx = ssl._create_unverified_context()
            log.warning("TLS verification DISABLED - acceptable on a private "
                        "network only")
        else:
            self._ctx = None

    # ------------------------------------------------------------------ #
    def publish(self, ev: Event) -> bool:
        if ev.ephemeral:
            # Best effort, and never queued: see Event.ephemeral. A snapshot
            # lost to a blip is replaced by the next one; a snapshot REPLAYED
            # after a blip is a lie about the present.
            try:
                self._post("/factory/events", {"events": [ev.to_dict()]})
                return True
            except Exception as exc:
                log.debug("snapshot not delivered (next one supersedes it): %s", exc)
                return False
        fresh = self.store.enqueue(ev)
        if not fresh:
            return True              # already known; replay, nothing to do

        # **IN ORDER, OR NOT AT ALL.** This sent the new event immediately
        # even while older ones sat unsent, and left `drain` to catch up
        # afterwards -- so an outage reordered the stream structurally, not by
        # accident. The control host has already met it once: a HEDGE_PLACED
        # arriving nine minutes after the HEDGE_CLOSED for the same ticket,
        # which resurrected a settled pair. Every handler on that side now
        # has to be written in the knowledge that any event may arrive after
        # one that logically follows it, and most of them were not.
        #
        # `unsent` is ordered by `created_at`, so draining is a send in order
        # that includes this event. A queue that is already empty -- the
        # overwhelming majority of calls -- is one row posted, exactly as
        # before. A queue that is not stops at the first failure, so a link
        # that is down does not get hammered with the backlog.
        if self._queue_ahead(ev):
            self.drain()
            return not self._still_queued(ev)
        return self._flush_one(ev)

    def _queue_ahead(self, ev: Event) -> bool:
        """Is an event queued BEFORE this one still waiting to go?"""
        try:
            head = self.store.unsent(limit=1)
        except Exception as exc:
            log.debug("cannot read the outbox: %s", exc)
            return False
        return bool(head) and self.store.row_key(head[0]) != self.store.row_key(ev)

    def _still_queued(self, ev: Event) -> bool:
        """Did THIS event get out? The caller asked about its own event, not
        about whether the backlog cleared."""
        try:
            return any(self.store.row_key(q) == self.store.row_key(ev) for q in self.store.unsent(limit=1000))
        except Exception:
            return True

    def drain(self) -> int:
        sent = 0
        for ev in self.store.unsent():
            if ev.ephemeral:
                # Belt and braces. Nothing queues these any more, but rows left
                # by an older build must not be replayed as if they described
                # the account now -- mark them done and move on.
                self.store.mark_event_sent(ev)
                continue
            if self._flush_one(ev):
                sent += 1
            else:
                break                # link is down; stop hammering it
        return sent

    def poll(self, handler: Handler) -> int:
        """Pull events this role has not seen. Used by the hedge role when the
        prop role publishes through the control host."""
        try:
            body = self._get(f"/factory/events?since={self._cursor}"
                             f"&for_role={self.role}")
        except Exception as exc:
            log.debug("poll failed (control host unreachable): %s", exc)
            return 0

        # **YOU CANNOT BE AHEAD OF THE HOST, so if we are, this cursor
        # was earned somewhere else.** Clearing the stored key does not
        # fix it -- the running process holds the number in memory and
        # writes it back on the next poll, which is exactly what happened
        # when it was cleared by hand. The agent has to notice.
        #
        # The symptom is silent and total: ask for events after 265579 on
        # a host whose newest is 3168 and the answer is an empty list, for
        # ever, while the agent reports online, linked and healthy. One
        # comparison against the host's own `latest` ends it -- NOT its
        # `cursor`, which echoes `since` straight back when there are no
        # rows and so always equals ours. Re-reading
        # a ledger from 0 is safe because `note_inbound` dedupes.
        here, there = _as_int(self._cursor), _as_int(body.get("latest"))
        if here is not None and there is not None and here > there:
            log.warning(
                "event cursor %s is past %s's newest event %s - it was "
                "earned against a different control host. Restarting this "
                "host's cursor at 0; already-seen events are deduped.",
                here, self.base_url, there)
            self._cursor = "0"
            self.store.put(self._cursor_key, self._cursor)
            return 0                      # next tick reads from the start

        n = 0
        for raw in body.get("events", []):
            try:
                ev = Event.from_dict(raw)
            except Exception as exc:
                log.error("undecodable event skipped: %s", exc)
                continue
            # Dedupe here too: the server may resend across a cursor reset.
            # note_inbound, NOT enqueue -- this event arrived, it is not ours to
            # deliver, and putting it in the send queue made the agent echo the
            # control host back at itself.
            if self.store.note_inbound(ev):
                handler(ev)
                n += 1
        if (cur := body.get("cursor")) is not None:
            self._cursor = str(cur)
            self.store.put(self._cursor_key, self._cursor)
        return n

    def fetch_mandates(self) -> list[dict[str, Any]] | None:
        """Every open lineage's mandate, or None if the host could not be
        asked.

        **None and [] ARE DIFFERENT ANSWERS** and the caller acts on them
        differently: `[]` is the host saying nothing is open, which stands
        the hedge down; `None` is a dropped packet, which keeps whatever
        is cached, because standing down on an outage leaves a live prop
        position naked for the length of it. Same distinction
        `fetch_mandate` has always made, and the reason it is the
        transport that makes it.

        A host that predates the endpoint answers 404, which is a failed
        GET and therefore `None` -- so the caller falls back to the
        singular and an old control plane keeps working.
        """
        try:
            body = self._get("/factory/mandates")
        except Exception as exc:
            log.debug("mandate set fetch failed: %s", exc)
            self.last_mandate_answered = False
            self.last_mandate_reason = f"control host unreachable: {exc}"
            return None
        out = body.get("mandates")
        if out is None:
            self.last_mandate_answered = False
            self.last_mandate_reason = "host does not serve a mandate set"
            return None
        self.last_mandate_answered = True
        self.last_mandate_reason = str(body.get("reason") or "")
        return [m for m in out if isinstance(m, dict)]

    def fetch_mandate(self, lineage_id: str | None = None) -> dict[str, Any] | None:
        path = ("/factory/mandate" if not lineage_id
                else f"/factory/mandate/{lineage_id}")
        try:
            body = self._get(path)
        except Exception as exc:
            log.debug("mandate fetch failed: %s", exc)
            # A SILENCE IS NOT AN ANSWER. The agent stands its hedge down when
            # the host says there is no lineage, and keeps the cached mandate
            # when it simply could not ask -- standing down on a dropped
            # packet would leave a live prop position unhedged for the length
            # of an outage. Only the transport knows which of the two it is.
            self.last_mandate_answered = False
            self.last_mandate_reason = f"control host unreachable: {exc}"
            return None
        # The endpoint answers {"mandate": {...}} or {"mandate": null, "reason":
        # ...}. Both are truthy, so returning the envelope meant `Mandate
        # .from_dict` read an empty dict and built a version-0 mandate that could
        # never authorise anything -- and "no active lineage" was indistinguish-
        # able from a live one. Unwrap here: the transport owns the wire shape.
        m = body.get("mandate")
        if not m:
            reason = str(body.get("reason") or "none offered")
            if lineage_id:
                # The commonest real cause, and the one the bare phrase hides: a
                # lineage that was settled or deleted while this agent kept
                # asking for it by id.
                reason = f"{reason} (asked for lineage {lineage_id})"
            self.last_mandate_answered = True
            self.last_mandate_reason = reason
            log.debug("no mandate: %s", reason)
            return None
        self.last_mandate_answered = True
        self.last_mandate_reason = ""
        return m

    def match_lineage(self, login, lineage_id=None, node_id="") -> dict | None:
        """Which open challenge `login` is. None = could not ask, or the host
        predates the endpoint; the caller falls back to the older rules."""
        try:
            r = self._post("/factory/match", {
                "login": str(login or ""), "lineage_id": lineage_id or "",
                "node_id": node_id})
        except Exception as exc:
            log.debug("lineage match failed: %s", exc)
            return None
        return r if isinstance(r, dict) and "account_id" in r else None

    def heartbeat(self, payload: dict[str, Any]) -> bool:
        try:
            self._post("/factory/heartbeat", payload)
            return True
        except Exception as exc:
            log.debug("heartbeat failed: %s", exc)
            return False

    def close(self) -> None:
        self._drop()

    # ------------------------------------------------------------------ #
    def _flush_one(self, ev: Event) -> bool:
        try:
            self._post("/factory/events", {"events": [ev.to_dict()]})
        except Exception as exc:
            self.store.mark_failed(self.store.row_key(ev), str(exc))
            log.debug("publish queued, not delivered: %s", exc)
            return False
        self.store.mark_event_sent(ev)
        return True

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _conn_for(self) -> http.client.HTTPConnection:
        if self._conn is not None:
            return self._conn
        if self._https:
            self._conn = http.client.HTTPSConnection(
                self._host, self._port, timeout=self.timeout, context=self._ctx)
        else:
            self._conn = http.client.HTTPConnection(
                self._host, self._port, timeout=self.timeout)
        return self._conn

    def _request(self, method: str, path: str,
                 payload: dict | None = None) -> dict[str, Any]:
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {
            "Content-Type": "application/json",
            # `auth.py` reads X-API-Key -- for BOTH secrets; which one is
            # required is decided per endpoint, not per header name. The agent
            # wire sits behind MASTER, so this carries the master key. Spelling
            # it X-Dashboard-Key made every single request 401, and because each
            # caller logs at debug and degrades politely, the only visible
            # symptom was the hedge role reporting the host "unreachable".
            "X-API-Key": self.key,
            "X-Node-Id": self.node_id,
        }
        url = f"{self._prefix}{path}"

        with self._lock:
            # One retry, and only one. A pooled connection the server has since
            # closed fails on the NEXT request rather than at close time, so a
            # single reopen is expected traffic, not an error. Anything beyond
            # that is a real outage and belongs on the unreachable path.
            for attempt in (1, 2):
                try:
                    conn = self._conn_for()
                    conn.request(method, url, body=data, headers=headers)
                    resp = conn.getresponse()
                    body = resp.read()
                    if resp.status >= 400:
                        self._drop()
                        raise urllib.error.HTTPError(
                            url, resp.status, resp.reason, resp.headers, None)
                    return json.loads(body) if body else {}
                except (http.client.HTTPException, OSError):
                    self._drop()
                    if attempt == 2:
                        raise
        raise AssertionError("unreachable")

    def _get(self, path: str) -> dict[str, Any]:
        return self._request("GET", path)

    def _post(self, path: str, payload: dict) -> dict[str, Any]:
        return self._request("POST", path, payload)
