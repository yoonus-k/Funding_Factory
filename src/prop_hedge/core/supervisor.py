"""The run loop, and everything about surviving.

An MQL5 EA lives inside the terminal: it reloads on restart and reconnects for
free. Python is an external process over IPC, so all of that is our problem
(plan 4.7). This module is that problem, in one place, so neither role has to
think about it.

What it guarantees:

* **Reconnect with backoff**, and the symbol/contract assertions are re-run on
  every reconnect -- not just at startup. A terminal that came back pointed at a
  different symbol set is a real thing, and sizing off a stale `point_value` would
  be silent and wrong.
* **Re-adopt before resuming.** After any gap the prop role seeds its baseline
  without emitting, so a reconnect cannot look like a burst of new fills. Never
  resume on stale state.
* **PairGuard runs every tick**, including ticks where nothing happened and ticks
  where the bus is down. It is the only thing watching for the pair that no event
  ever mentioned.
* **The hedge keeps working when the control host does not.** A dashboard outage
  must never become an unhedged prop trade, so delivery failures are deferred and
  the loop carries on.
"""

from __future__ import annotations

import logging
import signal
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from prop_hedge.mt5.session import SessionError
from prop_hedge.core.standing import Standing

log = logging.getLogger(__name__)

MAX_BACKOFF = 60.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class Clock:
    """Interval bookkeeping, kept out of the loop body so it stays readable."""

    period: float
    _last: float = field(default=0.0)

    def due(self, now: float) -> bool:
        if now - self._last >= self.period:
            self._last = now
            return True
        return False


class Supervisor:
    def __init__(self, *, cfg, session, bus, store, on_tick, on_connect=None,
                 label: str = "role", facts=None) -> None:
        self.cfg = cfg
        self.session = session
        self.bus = bus
        self.store = store
        self.on_tick = on_tick          # callable(now) -> None, the role's work
        self.on_connect = on_connect    # callable() -> None, re-assert invariants
        # callable() -> dict, merged into the heartbeat. The supervisor knows
        # process and terminal health; only the role knows whether its symbol
        # resolves or its mandate is fresh, and the dashboard needs both to
        # answer "will the next trade be hedged".
        self.facts = facts
        self.label = label

        self._stop = False
        self._connected = False
        self._backoff = 1.0
        self._hb = Clock(cfg.heartbeat_seconds)
        self._drain = Clock(cfg.drain_seconds)
        # **`Store.prune_sent` WAS DEFINED AND CALLED FROM NOWHERE.** The
        # outbox grew for the life of the install, and every heartbeat runs
        # `unsent(limit=1000)` against it. Not dangerous, but it is a table
        # that only ever gets bigger on the host holding the live hedges, and
        # the fix is one clock. Daily, because thirty days of delivered events
        # is history nobody reads and the index on `sent_at IS NULL` is what
        # makes the query cheap either way.
        self._prune = Clock(86400.0)
        # A FAILURE THAT REPEATS EVERY POLL IS ONE FAILURE. Both handlers below
        # sit inside the loop, so a tick that raises every time wrote twenty
        # tracebacks a second -- the same traceback, for as long as the cause
        # lasted. A minute is short enough that a dead agent cannot look quiet
        # and long enough that the log stays readable.
        self._quiet = Standing(remind_seconds=60.0)

    # ------------------------------------------------------------------ #
    def install_signals(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: self.stop())
            except (ValueError, OSError):
                pass        # not the main thread, or Windows service context

    def stop(self) -> None:
        log.info("%s: stop requested", self.label)
        self._stop = True

    # ------------------------------------------------------------------ #
    def run(self) -> int:
        self.install_signals()
        period = self.cfg.poll_interval_ms / 1000.0
        log.info("%s: starting, poll=%.0fms execute=%s confirm=%s",
                 self.label, self.cfg.poll_interval_ms, self.cfg.execute,
                 self.cfg.require_confirm)

        while not self._stop:
            started = time.monotonic()

            if not self._ensure_connected():
                time.sleep(min(self._backoff, MAX_BACKOFF))
                continue

            try:
                self.on_tick(_now())
                # It worked. If any of this comes back it is news again --
                # by prefix, because the keys below carry the exception text
                # and the point is to forget whichever one we were holding.
                self._quiet.forget(("tick", self.label))
                self._quiet.forget(("session", self.label))
            except SessionError as exc:
                # The terminal went away mid-tick. Drop the connection flag so
                # the next pass re-adopts rather than continuing on stale state.
                if (more := self._quiet.due(
                        ("session", self.label, str(exc)))) is not None:
                    log.warning("%s: session error, will reconnect: %s%s",
                                self.label, exc, more)
                self._connected = False
            except Exception as exc:
                # Never let one bad tick kill the process: a crashed hedge role
                # leaves live positions with nothing watching them.
                #
                # And never let a tick that fails EVERY time print the same
                # traceback at the poll rate. The first one is the evidence;
                # the ten-thousandth is what makes the first impossible to
                # find. The key carries the exception, so a DIFFERENT failure
                # is never swallowed by the one before it.
                if (more := self._quiet.due(
                        ("tick", self.label, type(exc).__name__,
                         str(exc)))) is not None:
                    log.exception("%s: tick failed%s", self.label, more)

            now = time.monotonic()
            if self._drain.due(now):
                try:
                    self.bus.drain()
                except Exception as exc:
                    log.debug("%s: drain deferred: %s", self.label, exc)
            if self._hb.due(now):
                self._heartbeat()
            if self._prune.due(now):
                try:
                    gone = self.store.prune_sent()
                    if gone:
                        log.info("%s: pruned %d delivered events from the "
                                 "outbox", self.label, gone)
                except Exception as exc:
                    log.debug("%s: prune deferred: %s", self.label, exc)

            # Sleep the REMAINDER, so a slow tick does not stretch the interval
            # and quietly widen detection latency.
            time.sleep(max(0.0, period - (time.monotonic() - started)))

        self._shutdown()
        return 0

    # ------------------------------------------------------------------ #
    def _ensure_connected(self) -> bool:
        if self._connected and self.session.alive():
            return True

        if self._connected:
            log.warning("%s: terminal link lost", self.label)
            self._connected = False

        try:
            connect = getattr(self.session, "connect", None)
            if connect:
                connect()
            if not self.session.alive():
                raise SessionError("terminal not alive after connect")
            if self.on_connect:
                # Re-assert symbol specs, trade_allowed, and re-adopt the
                # baseline. Everything that must be true to resume safely.
                self.on_connect()
        except Exception as exc:
            log.warning("%s: connect failed (retry in %.0fs): %s",
                        self.label, min(self._backoff, MAX_BACKOFF), exc)
            self._backoff = min(self._backoff * 2, MAX_BACKOFF)
            return False

        log.info("%s: connected", self.label)
        self._connected = True
        self._backoff = 1.0
        return True

    def _heartbeat(self) -> None:
        payload = {
            "node_id": self.cfg.node_id, "role": self.cfg.role,
            "at": _now().isoformat(), "lineage_id": self.cfg.lineage_id,
            # Process health and TERMINAL health are different failures and the
            # dashboard shows both: a role heartbeating through a dead link looks
            # perfectly healthy while hedging nothing.
            "session_alive": bool(self._connected and self.session.alive()),
            "execute": self.cfg.execute,
            "poll_interval_ms": self.cfg.poll_interval_ms,
            "outbox_unsent": len(self.store.unsent(limit=1000)),
            "require_confirm": self.cfg.require_confirm,
            "bus_mode": self.cfg.bus,
        }

        # The terminal, as it is right now. `trade_allowed` means opposite
        # things on the two sides and both matter: the prop login must NOT be
        # able to trade, and the hedge one must.
        try:
            if self._connected:
                acct = self.session.account()
                payload.update(
                    broker_login=acct.login,
                    broker_server=getattr(acct, "server", ""),
                    balance=acct.balance,
                    equity=acct.equity, margin_free=acct.margin_free,
                    currency=acct.currency, trade_allowed=acct.trade_allowed)
        except Exception as exc:
            log.debug("%s: no account in heartbeat: %s", self.label, exc)

        if self.facts is not None:
            try:
                payload.update(self.facts())
            except Exception as exc:
                # A heartbeat that raises is a dashboard that goes dark, which
                # is the opposite of what it is for.
                log.debug("%s: role facts unavailable: %s", self.label, exc)

        hb = getattr(self.bus, "heartbeat", None)
        if hb:
            hb(payload)

    def _shutdown(self) -> None:
        # Flush what we can, but do NOT close positions on the way out. A
        # deliberate restart is not a reason to drop cover, and the mirrored
        # brackets mean the hedges are safe without us (plan 6.5).
        try:
            self.bus.drain()
        except Exception:
            pass
        try:
            self.bus.close()
        except Exception:
            pass
        live = len(self.store.live_pairs()) if hasattr(self.store, "live_pairs") else 0
        if live:
            log.warning("%s: exiting with %d live pair(s). They keep their "
                        "mirrored SL/TP and will exit where the prop trade does.",
                        self.label, live)
        self.store.close()
        log.info("%s: stopped", self.label)
