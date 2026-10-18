"""A condition says itself once, and a loop cannot turn it into a flood.

The bug these describe: on 18 Oct 2026 a hedge the broker would not close --
the market was shut -- was retried and re-reported on every poll. At the hedge
agent's 50ms interval that is twenty identical ERROR lines a second, for
hours. It buried everything else in the log and froze the window displaying
it, and the agents had to be killed.
"""

from __future__ import annotations

import logging

import pytest

from prop_hedge.mt5.session import SessionError
from prop_hedge.standing import Standing
from prop_hedge.supervisor import Supervisor


class Tick:
    """A clock a test can move, so nothing here sleeps."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class TestStanding:
    def test_the_first_time_is_always_said(self):
        s = Standing(clock=Tick())
        assert s.due(("a",)) == ""

    def test_and_then_it_stays_quiet(self):
        clock = Tick()
        s = Standing(remind_seconds=60.0, clock=clock)
        s.due(("a",))
        for _ in range(20 * 59):            # a minute of polling at 50ms
            clock.t += 0.05
            assert s.due(("a",)) is None

    def test_but_it_does_not_go_silent_for_ever(self):
        """A hedge stuck for three hours has to keep saying so."""
        clock = Tick()
        s = Standing(remind_seconds=60.0, clock=clock)
        s.due(("a",))
        swallowed, reminders = 0, []
        for i in range(20 * 60 * 3):        # three minutes at a 50ms poll
            # Set, not increment: 3,600 additions of 0.05 land short of 180
            # and the last reminder falls outside the window by a rounding
            # error, which says nothing about the code under test.
            clock.t = 1000.0 + (i + 1) / 20.0
            if (said := s.due(("a",))) is None:
                swallowed += 1
            else:
                reminders.append(said)
        # Three minutes, a reminder a minute -- out of 3,600 occurrences.
        assert len(reminders) == 3
        assert swallowed == 3_600 - 3
        assert "identical line(s) not shown" in reminders[-1]
        assert sum(int(r.split("; ")[1].split()[0]) for r in reminders) == swallowed

    def test_a_line_whose_wording_changed_is_news(self):
        """Because something it is describing changed."""
        s = Standing(clock=Tick())
        assert s.due(("close", 1, "Market closed")) == ""
        assert s.due(("close", 1, "Market closed")) is None
        assert s.due(("close", 1, "No money")) == ""

    def test_a_condition_that_ended_is_news_when_it_returns(self):
        s = Standing(clock=Tick())
        s.due(("a",))
        assert s.due(("a",)) is None
        s.clear(("a",))
        assert s.due(("a",)) == ""

    def test_forget_drops_every_variant_under_a_prefix(self):
        """The caller knows the condition is over, not which wording it held."""
        s = Standing(clock=Tick())
        s.due(("tick", "hedge", "ValueError", "a"))
        s.due(("tick", "hedge", "KeyError", "b"))
        s.due(("tick", "prop", "ValueError", "a"))
        s.forget(("tick", "hedge"))
        assert s.due(("tick", "hedge", "ValueError", "a")) == ""
        assert s.due(("tick", "prop", "ValueError", "a")) is None

    def test_it_does_not_grow_without_bound_on_varied_messages(self):
        clock = Tick()
        s = Standing(remind_seconds=1.0, keep=50, clock=clock)
        for i in range(5000):
            clock.t += 1.0
            s.due(("x", i))
        assert len(s._seen) <= 60


# ---------------------------------------------------------------------- #
# The supervisor's own loop
# ---------------------------------------------------------------------- #

class Cfg:
    poll_interval_ms = 50
    heartbeat_seconds = 1e9            # never, for these tests
    drain_seconds = 1e9
    node_id = "n"
    role = "hedge"
    lineage_id = ""
    execute = False
    require_confirm = False
    bus = "local"


class DeadSession:
    def alive(self) -> bool:
        return True

    def connect(self) -> None:
        pass


class NullBus:
    def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    def publish(self, ev) -> None:
        pass


class NullStore:
    def unsent(self, limit=0):
        return []

    def live_pairs(self):
        return []

    def close(self) -> None:
        pass


def _run_until(sup: Supervisor, passes: int) -> None:
    """Drive the loop body `passes` times, then stop it."""
    n = [0]
    real = sup.on_tick

    def counted(now):
        n[0] += 1
        if n[0] >= passes:
            sup.stop()
        real(now)

    sup.on_tick = counted
    sup.run()


@pytest.fixture
def quiet_cfg():
    return Cfg()


def test_a_tick_that_always_fails_does_not_print_the_same_traceback_each_poll(
        quiet_cfg, caplog, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)

    def boom(_now):
        raise ValueError("the same thing, every time")

    sup = Supervisor(cfg=quiet_cfg, session=DeadSession(), bus=NullBus(),
                     store=NullStore(), on_tick=boom, label="hedge")
    with caplog.at_level(logging.WARNING, logger="prop_hedge.supervisor"):
        _run_until(sup, 400)                # twenty seconds of polling

    failed = [r for r in caplog.records if "tick failed" in r.getMessage()]
    assert len(failed) == 1                 # not four hundred
    assert failed[0].exc_info is not None   # and the evidence is still there


def test_a_different_failure_is_never_swallowed_by_the_one_before_it(
        quiet_cfg, caplog, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    n = [0]

    def boom(_now):
        n[0] += 1
        raise ValueError("first" if n[0] < 10 else "second")

    sup = Supervisor(cfg=quiet_cfg, session=DeadSession(), bus=NullBus(),
                     store=NullStore(), on_tick=boom, label="hedge")
    with caplog.at_level(logging.WARNING, logger="prop_hedge.supervisor"):
        _run_until(sup, 100)

    assert len([r for r in caplog.records if "tick failed" in r.getMessage()]) == 2


def test_a_tick_that_recovers_and_fails_again_says_so_again(
        quiet_cfg, caplog, monkeypatch):
    """Throttling must not turn an intermittent fault into a single line."""
    monkeypatch.setattr("time.sleep", lambda _s: None)
    n = [0]

    def flaky(_now):
        n[0] += 1
        if n[0] % 10:
            raise ValueError("flaky")

    sup = Supervisor(cfg=quiet_cfg, session=DeadSession(), bus=NullBus(),
                     store=NullStore(), on_tick=flaky, label="hedge")
    with caplog.at_level(logging.WARNING, logger="prop_hedge.supervisor"):
        _run_until(sup, 100)

    # Ten recoveries, so ten fresh reports -- not one, and not ninety.
    said = [r for r in caplog.records if "tick failed" in r.getMessage()]
    assert 8 <= len(said) <= 10


def test_a_session_error_every_poll_is_also_one_line(
        quiet_cfg, caplog, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)

    def gone(_now):
        raise SessionError("terminal went away")

    sup = Supervisor(cfg=quiet_cfg, session=DeadSession(), bus=NullBus(),
                     store=NullStore(), on_tick=gone, label="hedge")
    with caplog.at_level(logging.WARNING, logger="prop_hedge.supervisor"):
        _run_until(sup, 400)

    assert len([r for r in caplog.records
                if "session error" in r.getMessage()]) == 1
