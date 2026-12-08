"""The version guard, and the two hours it cost on 2026-10-09.

`hedger.mandate()` numbers a mandate from `prev.mandate_version + 1` **for that
account**, so every new lineage restarts at version 1. The agent compared
versions without looking at the lineage, so when lineage 9 settled at v3 and
lineage 10 opened at v1, the agent discarded the new mandate -- every time, for
ever -- and went on sizing from the retired lineage's K.

Two failures came out of that one comparison, in this order:

1. **Over-hedged while the stale mandate was still inside its TTL.** K 195
   instead of 66.67, so a 5-lot prop sell was mirrored with 0.97 lots instead
   of 0.33. Over-hedging is the dangerous direction: a full max-loss then pays
   out *more* than the sunk cost, which makes blowing up profitable and
   destroys the invariant the model rests on. It also put 52% of the hedge
   account on a single stop.

2. **Unhedged once it expired.** Version 1 never exceeds 3, so the deadlock is
   permanent: the role refused every fill from then on and the prop account
   ran naked, silently.

Both states were invisible. Nothing logged, nothing on the dashboard.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from prop_hedge.core import mandate as mandate_mod                 # noqa: E402
from prop_hedge.core.mandate import Mandate, MandateCache          # noqa: E402
from prop_hedge.core.sizing import LotSpec, size_hedge             # noqa: E402
from prop_hedge.core.store import Store                            # noqa: E402


def now_iso(offset_s: float = 0.0) -> str:
    return (datetime.now(timezone.utc)
            + timedelta(seconds=offset_s)).isoformat()


def payload(**over) -> dict:
    base = dict(lineage_id="9", stage="eval2", k_per_percent=195.0,
                lots_per_prop_lot=0.195, starting_balance=100000.0,
                version=3, issued_at=now_iso(),
                ttl_seconds=900.0, execute=True, require_confirm=False,
                max_hedge_lots=6.0, symbol_map={"XAUUSDm": "XAUUSDr"})
    base.update(over)
    return base


#: lineage 10, as the control host actually issued it that morning.
LINEAGE_10 = dict(lineage_id="10", stage="eval1", k_per_percent=66.66666666666667,
                  lots_per_prop_lot=0.06666666666666667, version=1)


@pytest.fixture
def cache(tmp_path):
    return MandateCache(Store(str(tmp_path / "state.db")))


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------

def test_a_new_lineage_is_adopted_even_though_its_version_is_lower(cache):
    """The whole bug, in one assertion."""
    cache.accept(payload())                     # lineage 9, v3
    assert cache.current.version == 3

    cache.accept(payload(**LINEAGE_10))         # lineage 10, v1
    assert cache.current.lineage_id == "10"
    assert cache.current.k_per_percent == pytest.approx(66.667, abs=1e-3)
    assert cache.current.lots_per_prop_lot == pytest.approx(0.0667, abs=1e-4)


def test_an_older_version_of_the_SAME_lineage_is_still_ignored(cache):
    """The guard still has a job: an out-of-order reply on a flaky link must
    not walk K backwards within a lineage."""
    cache.accept(payload(version=3, k_per_percent=195.0))
    # Out of order means served BEFORE the one held, so issued earlier.
    cache.accept(payload(version=2, k_per_percent=150.0, issued_at=now_iso(-30)))
    assert cache.current.version == 3
    assert cache.current.k_per_percent == 195.0


def test_a_reset_host_is_believed_over_an_old_cache(cache):
    """9 Dec: a test database was reset, lineage 3 came back as v1, and the
    agent's state still held lineage 3 v4 from the old database. On versions
    alone the fresh mandate was "out of order" for ever, and the prop agent
    watched a 1% line against the firm's 5%. A lower version issued LATER is
    a new host, not a late reply."""
    cache.accept(payload(lineage_id="3", version=4, max_loss_points=1.0,
                         issued_at=now_iso(-86400)))
    cache.accept(payload(lineage_id="3", version=1, max_loss_points=5.0))
    assert cache.current.version == 1
    assert cache.current.max_loss_points == 5.0
    cache._file(payload(lineage_id="3", version=1, k_per_percent=120.0))
    assert cache.for_lineage("3").k_per_percent == 120.0


def test_the_same_version_of_the_same_lineage_still_refreshes_the_clock(cache):
    """A re-fetch of the current mandate is how the TTL is kept alive."""
    cache.accept(payload(version=3, issued_at=now_iso(-800)))
    assert cache.current.age_seconds > 700
    cache.accept(payload(version=3, issued_at=now_iso()))
    assert cache.current.age_seconds < 5
    assert cache.current.usable


def test_a_revocation_is_never_blocked_by_the_version_guard(cache):
    cache.accept(payload(version=5))
    cache.accept(payload(version=1, revoked=True))
    assert cache.current.revoked


def test_the_switch_is_announced(cache, caplog):
    """Silence is what made this two hours long instead of one minute."""
    cache.accept(payload())
    with caplog.at_level("WARNING"):
        cache.accept(payload(**LINEAGE_10))
    said = caplog.text
    assert "lineage 9 to 10" in said
    assert "195.00 -> 66.67" in said


def test_ignoring_an_out_of_order_mandate_is_announced_too(cache, caplog):
    cache.accept(payload(version=3))
    with caplog.at_level("WARNING"):
        cache.accept(payload(version=2, issued_at=now_iso(-30)))
    assert "ignoring mandate v2" in caplog.text


def test_the_first_mandate_of_all_needs_no_announcement(cache, caplog):
    with caplog.at_level("WARNING"):
        cache.accept(payload())
    assert "moved from lineage" not in caplog.text


# ---------------------------------------------------------------------------
# What the stale K actually did
# ---------------------------------------------------------------------------

GOLD = LotSpec(min_lot=0.01, max_lot=200.0, lot_step=0.01, point_value=0.1,
               contract_size=100.0)


def _lots(lots_per_prop_lot: float, k: float, prop_lots: float = 5.0) -> float:
    return size_hedge(
        k_per_percent=k, stop_distance_points=8092.0,
        spec=GOLD, max_hedge_lots=6.0, prop_lots=prop_lots,
        lots_per_prop_lot=lots_per_prop_lot, prop_contract_size=100.0).lots


def test_the_stale_mandate_reproduces_the_oversized_hedge():
    """5 prop lots became ~0.98 hedge lots. It should have been 0.33.

    0.975 exactly. It read 0.97 while sizing floored every trade and reads
    0.98 now that it rounds to nearest and carries the remainder -- see
    `sizing.size_hedge`. The point of this test is the 3x, not the cent.
    """
    assert _lots(0.195, 195.0) == pytest.approx(0.98)
    assert _lots(0.06666666666666667, 66.66666666666667) == pytest.approx(0.33)


def test_the_fixed_cache_sizes_the_new_lineage_correctly(cache):
    cache.accept(payload())
    cache.accept(payload(**LINEAGE_10))
    m = cache.current
    assert _lots(m.lots_per_prop_lot, m.k_per_percent) == pytest.approx(0.33)


def test_over_hedging_is_the_direction_that_breaks_the_model():
    """Why 2.9x is worse than no hedge at all, stated as a number.

    A full max-loss must return roughly the sunk cost. Return substantially
    more and failing the challenge becomes profitable, which is the one thing
    the design may not do.
    """
    start, mll_pct, sunk = 100_000.0, 9.0, 600.0

    def payout(k: float) -> float:
        return k * mll_pct                 # K dollars per 1%, over the full MLL

    assert payout(66.666667) == pytest.approx(sunk, abs=1.0)
    assert payout(195.0) > sunk * 2.9      # a blow-up would PROFIT ~1,155


# ---------------------------------------------------------------------------
# Expiry still holds
# ---------------------------------------------------------------------------

def test_an_expired_mandate_is_unusable_and_says_why(cache):
    cache.accept(payload(issued_at=now_iso(-7038)))
    assert not cache.current.usable
    assert "7038s old" in cache.current.why_not


def test_a_fresh_mandate_for_a_new_lineage_clears_a_stale_one(cache):
    """The recovery path: the agent was stuck refusing every fill, and one
    accepted mandate must be enough to put it back to work."""
    cache.accept(payload(issued_at=now_iso(-7038)))
    assert not cache.current.usable
    cache.accept(payload(**LINEAGE_10))
    assert cache.current.usable
    assert cache.current.lineage_id == "10"


def test_the_cache_survives_a_restart_on_the_new_lineage(cache, tmp_path):
    """The mandate is persisted, so a restart must not resurrect the old K."""
    cache.accept(payload())
    cache.accept(payload(**LINEAGE_10))
    reopened = MandateCache(Store(str(tmp_path / "state.db")))
    assert reopened.current.lineage_id == "10"
    assert reopened.current.lots_per_prop_lot == pytest.approx(0.0667, abs=1e-4)


def test_the_mandate_carries_the_firms_max_loss_line():
    """Whole points, and absent means "not said" rather than zero.

    The prop role divides by 100 and refuses a non-positive value, so a mandate
    from an older control host leaves the local setting standing instead of
    declaring the account dead on its first trade.
    """
    m = Mandate.from_dict({"lineage_id": "14", "stage": "eval1",
                           "max_loss_points": 9.0})
    assert m.max_loss_points == 9.0
    assert json.loads(m.to_json())["max_loss_points"] == 9.0

    assert Mandate.from_dict({"lineage_id": "14"}).max_loss_points == 0.0
    assert Mandate.from_dict({"max_loss_points": None}).max_loss_points == 0.0

    # And it survives the cache's round trip, which is what a restart reads.
    again = Mandate.from_dict(json.loads(m.to_json()))
    assert again.max_loss_points == 9.0


def test_every_mandate_field_main_reads_actually_exists():
    """`__main__` applies the mandate to a role by reading attributes off it,
    and nothing type-checks that.

    `adopt_terms` read `m.starting_balance`, which the control host has sent
    since the mandate existed but this side never defined -- so the prop role
    raised AttributeError on EVERY tick, emitted nothing, and the hedge saw no
    prop trades at all. The agent reported itself healthy throughout: the
    supervisor logs a failed tick and carries on, which is right for a
    transient and useless for a typo.

    195 tests passed over that, because none of them ran `run_prop`'s wiring.
    This reads it instead.
    """
    import re
    from pathlib import Path

    # Located through the import rather than by walking up from this file:
    # the layout moved under src/ and a hardcoded relative path went stale.
    import prop_hedge.__main__ as _main
    source = Path(_main.__file__).read_text(encoding="utf-8")
    # Every `m.<name>` in the file: `m` is the mandate in both roles' wiring.
    used = set(re.findall(r"\bm\.([a-z_][a-z0-9_]*)\b", source))
    fields = set(Mandate.__dataclass_fields__) | {
        n for n in dir(Mandate) if not n.startswith("_")}
    missing = sorted(used - fields)
    assert not missing, (
        f"__main__.py reads {missing} off the mandate and Mandate has no such "
        f"attribute - the role will raise on the tick that touches it")


class TestAPinnedLineageThatHasSettled:
    """A revoked answer is as dead as no answer, and it used not to count.

    The control host kept serving a settled attempt's ledger row, so an agent
    pinned to `lineage_id: 14` asked for 14, got back a mandate marked
    `revoked` with K 0.00, and took it -- for ever, because `acquire`'s
    fallback is written for a response that comes back EMPTY and this was not
    empty.

    Live on 14 Oct with attempt 15 running: the hedge agent sat on attempt 14's
    dead mandate and a prop trade placed in that window would not have been
    hedged. The host no longer answers for a closed lineage; this is the second
    line, for an agent talking to an older one.
    """

    class Bus:
        """A control host that answers. `last_mandate_answered` is how the
        real transports tell "nothing is open" from "I could not ask", and
        `acquire` stands the hedge down only on the first."""

        def __init__(self, answers, reachable=True):
            self.answers = answers
            self.asked = []
            self.reachable = reachable
            self.last_mandate_answered = False
            self.last_mandate_reason = ""

        def fetch_mandate(self, want):
            self.asked.append(want)
            if not self.reachable:
                self.last_mandate_answered = False
                self.last_mandate_reason = "control host unreachable: boom"
                return None
            self.last_mandate_answered = True
            got = self.answers.get(want)
            self.last_mandate_reason = "" if got else "no active lineage"
            return got

    def cfg(self, pinned):
        class C:
            lineage_id = pinned

            def pinned_lineage(self):
                return None if self.lineage_id in (None, "", "auto") else self.lineage_id
        return C()

    def test_a_revoked_pin_falls_back_to_the_active_lineage(self):
        live = {"lineage_id": "15", "k_per_percent": 68.58, "stage": "eval1",
                "revoked": False}
        bus = self.Bus({"14": {"lineage_id": "14", "k_per_percent": 0.0,
                               "stage": "eval1", "revoked": True},
                        None: live})
        cfg = self.cfg("14")
        got = mandate_mod.acquire(bus, cfg)
        assert got.mandate is live, "a revoked pin must not be accepted"
        assert bus.asked == ["14", None]
        # **THE PIN IS DROPPED, NOT MOVED.** It used to be rewritten to the
        # new lineage's id -- which pins the host again, to a number that goes
        # stale the moment THAT attempt settles, and the whole dance repeats.
        # A pin just shown to be stale is not evidence for a different pin.
        assert cfg.lineage_id == "auto"

    def test_an_empty_pin_still_falls_back(self):
        """The case that already worked, kept so the new branch cannot eat it."""
        live = {"lineage_id": "15", "k_per_percent": 68.58, "revoked": False}
        bus = self.Bus({"14": None, None: live})
        assert mandate_mod.acquire(bus, self.cfg("14")).mandate is live

    def test_a_LIVE_pin_is_honoured_without_a_second_call(self):
        pinned = {"lineage_id": "14", "k_per_percent": 66.0, "revoked": False}
        bus = self.Bus({"14": pinned, None: {"lineage_id": "15"}})
        assert mandate_mod.acquire(bus, self.cfg("14")).mandate is pinned
        assert bus.asked == ["14"], "a usable pin must not be second-guessed"

    def test_auto_asks_once_and_takes_what_is_open(self):
        live = {"lineage_id": "15", "revoked": False}
        bus = self.Bus({None: live})
        assert mandate_mod.acquire(bus, self.cfg("auto")).mandate is live
        assert bus.asked == [None]

    def test_a_revoked_ACTIVE_mandate_is_still_returned(self):
        """Revoking the live lineage is a real state -- the operator locked it
        -- and the agent has to see it, or it keeps hedging something the
        control host has stopped authorising. Only a PINNED revoked answer is
        treated as stale."""
        revoked = {"lineage_id": "15", "revoked": True, "k_per_percent": 0.0}
        bus = self.Bus({None: revoked})
        assert mandate_mod.acquire(bus, self.cfg("auto")).mandate is revoked

    # ---- an answer is not a silence ---------------------------------------
    def test_nothing_open_is_an_ANSWER_and_stands_the_hedge_down(self):
        """The host replied and has nothing. That is a fact, not an outage."""
        bus = self.Bus({})
        got = mandate_mod.acquire(bus, self.cfg("auto"))
        assert got.mandate is None
        assert got.answered is True
        assert got.stand_down is True
        assert got.reason == "no active lineage"

    def test_an_unreachable_host_is_NOT_a_stand_down(self):
        """Standing down on a dropped packet would leave a live prop position
        unhedged for the length of an outage. A silence says nothing, and the
        cached mandate is exactly what the cache is for."""
        bus = self.Bus({None: {"lineage_id": "15"}}, reachable=False)
        got = mandate_mod.acquire(bus, self.cfg("auto"))
        assert got.mandate is None
        assert got.answered is False
        assert got.stand_down is False

    def test_a_dead_pin_on_an_empty_host_is_a_stand_down_too(self):
        """Asked for 14, got nothing; asked for whatever is open, got nothing.
        Both answered, so there is genuinely nothing to hedge."""
        bus = self.Bus({})
        got = mandate_mod.acquire(bus, self.cfg("14"))
        assert bus.asked == ["14", None]
        assert got.stand_down is True
