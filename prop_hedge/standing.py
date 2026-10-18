"""Saying a standing condition once.

A log line is for something that HAPPENED. A loop that runs twenty times a
second turns a condition that is merely TRUE -- a shut market, a terminal that
will not answer, a tick that raises every time -- into twenty events a second,
and the result is not more information. It is less.

18 Oct 2026: a hedge the broker would not close because the market was shut.
`PairGuard` retried it on every poll and reported the refusal on every poll, so
the log became an unbroken wall of one identical ERROR line. It buried every
other line, it buried the reason the prop side had gone quiet in the first
place, and the window that was displaying it stopped responding.

The rule here: say it the first time, stay quiet while nothing changes, and say
it again every few minutes with a count of what was swallowed in between. The
condition stays visible without being the only thing visible -- a hedge stuck
for three hours still says so, hourly -- and the moment the wording changes,
because something really did change, it goes straight through.

What this is NOT for: anything that has to reach the control host. Throttling
is a property of how the log reads, never of what gets delivered.
"""

from __future__ import annotations

from time import monotonic


def _how_long(seconds: float) -> str:
    """A duration a person reads at a glance. Not a float of seconds."""
    s = int(max(0.0, seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {(s % 3600) // 60:02d}m"
    return f"{s // 86400}d {(s % 86400) // 3600}h"


class Standing:
    """Collapses repeats of the same message. Single-threaded, like its callers.

    Keyed by the caller on whatever makes two occurrences "the same thing". A
    key that includes the text is usually right: a line whose wording changed
    is describing a condition that changed, and that is news.
    """

    def __init__(self, *, remind_seconds: float = 300.0,
                 max_remind_seconds: float = 3600.0, keep: int = 512,
                 clock=monotonic) -> None:
        self.remind_seconds = remind_seconds
        # AND IT BACKS OFF. A five-minute reminder is right for the first
        # half hour and wrong for a weekend: a shut market on a Sunday
        # produced 288 identical lines before Monday, and an operator reading
        # that reasonably concluded the program was in a crash loop. Each
        # reminder doubles the interval to this ceiling, so the same weekend
        # is about ten lines -- enough to know it is still true, few enough
        # that the log still reads like a log.
        self.max_remind_seconds = max(remind_seconds, max_remind_seconds)
        self.keep = keep
        # `monotonic`, not the wall clock: a clock step must not strand a
        # condition in silence for an hour, nor unmute everything at once.
        self._clock = clock
        # key -> [said at, swallowed since, first seen at, next interval]
        self._seen: dict[tuple, list] = {}

    def due(self, key: tuple) -> str | None:
        """None to stay quiet. Otherwise the suffix to print after the line.

        The suffix carries HOW LONG, which is the one thing that changes
        while a condition holds -- and it goes here rather than into the
        caller's own text on purpose. A duration inside the message makes
        every repeat a different string, and a different string is news: the
        throttle keyed on it would print every single time.
        """
        now = self._clock()
        seen = self._seen.get(key)
        if seen is None:
            if len(self._seen) > self.keep:
                self._forget(now)
            self._seen[key] = [now, 0, now, self.remind_seconds]
            return ""
        if now - seen[0] < seen[3]:
            seen[1] += 1
            return None
        swallowed, held = seen[1], now - seen[2]
        seen[0], seen[1] = now, 0
        seen[3] = min(seen[3] * 2.0, self.max_remind_seconds)
        return (f"  [still true {_how_long(held)} on; "
                f"{swallowed} identical line(s) not shown, "
                f"next in {_how_long(seen[3])}]")

    def clear(self, key: tuple) -> None:
        """The condition ended. If it comes back, it is news again."""
        self._seen.pop(key, None)

    def forget(self, prefix: tuple) -> None:
        """The same, for every key under `prefix`.

        For the caller who knows the condition is over but not which variant
        of it was being held -- a tick that failed, where the key carries the
        exception text so that a different failure is never swallowed by the
        one before it, and a successful tick has no exception to name.
        """
        if not self._seen:          # the ordinary case, called every poll
            return
        n = len(prefix)
        for dead in [k for k in self._seen if k[:n] == prefix]:
            del self._seen[dead]

    def _forget(self, now: float) -> None:
        """Drop conditions nobody has seen in a while.

        The dictionary is bounded by the number of DISTINCT conditions, not by
        how often they occur, so this only ever has work to do when something
        is generating genuinely varied messages -- which is the case where
        quietly growing for ever would matter.
        """
        stale = now - self.remind_seconds * 2
        for dead in [k for k, v in self._seen.items() if v[0] < stale]:
            del self._seen[dead]
