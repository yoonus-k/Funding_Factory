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

from .events import Event, Kind
from .mt5.session import SessionError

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
                 label: str = "role") -> None:
        self.cfg = cfg
        self.session = session
        self.bus = bus
        self.store = store
        self.on_tick = on_tick          # callable(now) -> None, the role's work
        self.on_connect = on_connect    # callable() -> None, re-assert invariants
        self.label = label

        self._stop = False
        self._connected = False
        self._backoff = 1.0
        self._hb = Clock(cfg.heartbeat_seconds)
        self._drain = Clock(cfg.drain_seconds)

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
            except SessionError as exc:
                # The terminal went away mid-tick. Drop the connection flag so
                # the next pass re-adopts rather than continuing on stale state.
                log.warning("%s: session error, will reconnect: %s", self.label, exc)
                self._connected = False
            except Exception:
                # Never let one bad tick kill the process: a crashed hedge role
                # leaves live positions with nothing watching them.
                log.exception("%s: tick failed", self.label)

            now = time.monotonic()
            if self._drain.due(now):
                try:
                    self.bus.drain()
                except Exception as exc:
                    log.debug("%s: drain deferred: %s", self.label, exc)
            if self._hb.due(now):
                self._heartbeat()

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
        }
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
