"""The sizing mandate: what the control host authorises for the current lineage.

The hedge role does NOT ask the server how to size each trade. The server issues a
mandate per lineage and the role caches it, so the control host is never on the
critical path between a prop fill and a hedge order.

That is only sound because **K is frozen for the whole stage** -- the property the
simulator enforces and the reason the original runaway-K bug cannot recur. A
mandate changes at stage boundaries, which are days apart, so there is nothing to
round-trip per trade.

    refresh often, expire slowly

`mandate_refresh_seconds` (60) is how eagerly we pull a new one;
`mandate_ttl_seconds` (900) is how long we may act on the one we have. They are
deliberately far apart: a role that refuses to hedge leaves a prop trade naked,
so a brief control-host blip must not stop it working. Fifteen minutes of a stale
K is a small error; fifteen minutes of no hedge is an unhedged trade.

Past the TTL the role stops OPENING pairs but keeps managing the ones it has --
closing a hedge never needs a mandate, and the pairing invariant outranks
everything.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
from typing import Any


log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class Mandate:
    lineage_id: str = ""
    stage: str = ""                     # eval1 | eval2 | funded
    k_per_percent: float = 0.0          # hedge_ratio is ALREADY APPLIED -- see below
    # NO RISK PER TRADE. The control host used to send `risk_pct_points`, a
    # nominal max-loss/N, and this side refused any mandate without one --
    # then used it only in a sizing fallback that assumed every prop trade was
    # that size. The trader risks what the setup is worth, so the number was a
    # fiction and the fallback over-hedged whenever it was wrong. K is per
    # percentage POINT of prop drawdown and `lots_per_prop_lot` carries it, so
    # a trade's cover follows that trade's own size with nothing to assume.
    # The firm's max-loss line for THIS STAGE, in whole points (9.0 for 9%).
    # THE SAME NUMBER K IS SIZED FROM -- K = sunk / (MLL% - friction) -- so the
    # line the prop account is declared dead at and the line the hedge is sized
    # against are one value issued once, not two kept equal by hand. 0 means
    # the control host did not say, and the local setting stands.
    max_loss_points: float = 0.0
    # What the prop account STARTED at, so the breach line above is a figure
    # rather than a percentage of something this role would otherwise have to
    # be told separately and could get wrong. The control host has sent it
    # since the mandate existed -- `lots_per_prop_lot` is derived from it --
    # and this side simply never read it.
    starting_balance: float = 0.0
    max_hedge_lots: float = 0.0
    # **THE LOTS THIS FLOAT CAN ACTUALLY CARRY, AS OPPOSED TO THE LOTS POLICY
    # PERMITS.** `max_hedge_lots` is a number somebody typed into the
    # dashboard; this one is derived by the control host from the hedge
    # account's own equity -- the aggregate hedge size at which an adverse
    # excursion of a configured number of dollars of the instrument consumes a
    # stated share of that equity. See `hedger.capacity_lots`.
    #
    # It exists because nothing was comparing the two halves. 27 Oct: equity
    # $1,362.48, one lot of gold open -- $100 of P&L per $1.00 of gold, so
    # $13.62 of adverse movement to zero, against a session range of $54.54.
    # At the policy ceiling of 6.00 lots it is $2.27 to a liquidation. The
    # hedge loses exactly when the prop account WINS, so the float is drained
    # by a prop winning streak: the scenario nobody is watching for trouble
    # in. And a liquidation closes every hedge at once, which makes every
    # prop position naked simultaneously and takes the sunk-cost recovery with
    # it.
    #
    # 0 means the host did not say -- an older control plane, or a float it
    # has no equity reading for -- and the agent then has nothing to apply.
    capacity_lots: float = 0.0
    # What the agent does when the next hedge would cross it: `warn` (the
    # default) or `refuse`.
    #
    # **THE DEFAULT IS DELIBERATELY NOT `refuse`.** A refusal here converts a
    # thin float into no insurance at all, and an uncovered prop trade is the
    # exposure this whole system exists to remove. Which of the two is worse
    # depends on the size of the float and on how the account is being traded,
    # and that is the operator's judgement, not this process's -- so the
    # number is measured, shipped, drawn on the gate and alerted on, and the
    # switch to a hard refusal is one field on the policy form.
    capacity_action: str = "warn"
    # The same ceiling in the hedge account's money: notional the float
    # carries against a percent move. Preferred over `capacity_lots`, which is
    # in lots and so only means anything for one instrument. 0 = not sent.
    capacity_notional: float = 0.0
    # K x 100 / starting_balance -- hedge lots per prop lot. Computed by the
    # control host where K is frozen, so the agent never divides by a balance it
    # would have to be told separately and could get wrong.
    lots_per_prop_lot: float = 0.0
    hedge_ratio: float = 1.0            # DISPLAY ONLY. Never multiply by this.
    version: int = 0
    issued_at: datetime | None = None
    ttl_seconds: float = 900.0
    symbol_map: dict[str, str] = field(default_factory=dict)
    revoked: bool = False
    # **BLOCKED IS NOT REVOKED.** The control host's allocator sets this
    # when the shared float cannot carry this lineage's reservation right
    # now. Unlike `revoked` it is reversible and K is untouched -- putting
    # K back would be a mid-stage re-strike, which invariant I5 forbids.
    #
    # It is information only: the agent hedges either way, because refusing
    # the mirror would leave the trade uncovered.
    blocked: bool = False
    blocked_reason: str = ""
    # WHY THE HOST SAID THERE IS NOTHING TO HEDGE, if it did. Set by
    # `MandateCache.stand_down` and cleared by the next mandate that arrives.
    #
    # This is not the same as `revoked`, which is a property of a lineage that
    # ENDED. A stand-down is the host answering "nothing is open" -- between a
    # blown attempt and the next purchase, or after a delete -- and until it
    # existed the agent simply coasted on the cached mandate until its 900s
    # TTL ran out. Fifteen minutes is long enough for the operator to reset
    # the demo to 100,000 and start the next challenge, and those first trades
    # were then hedged from the DEAD attempt's K: a fresh eval1 (K ~72)
    # mirrored at a blown eval2's K (~145) is a 2x over-hedge, and an
    # over-hedged failure pays out more than was sunk.
    stood_down: str = ""

    # Agent-side knobs. They ride on the mandate so there is ONE place to change
    # them -- the dashboard. They were carried and then ignored, which meant
    # flipping `execute` in the browser did nothing at all.
    execute: bool = False
    require_confirm: bool = True
    mirror_brackets: bool = True
    basis_alert_points: float = 30.0
    deadman_seconds: float = 1800.0
    on_basis_blowout: str = "alert"
    #: How far BEYOND the prop's brackets the mirror's own sit, in percent of
    #: price. Mirrored at the same prices they fire on opposite sides of the
    #: spread -- a prop long takes profit at the bid, its mirror short stops
    #: out at the ask -- so the hedge is always closed first, by the broker,
    #: before the agent has seen anything. See `sizing.mirrored_brackets`.
    mirror_bracket_buffer_pct: float = 0.01
    #: The push in the hedge symbol's own live spreads; the percent above is
    #: its floor. 0 = percent only (an older host sends nothing, so 0).
    mirror_bracket_spreads: float = 0.0
    #: Whether the mirror is unwound when the prop leg closes. Off by default.
    hedge_closes_with_prop: bool = False
    #: At or below this many PROP lots a trade is a day-count trade: tagged,
    #: never hedged, never alerted.
    token_trade_max_lots: float = 0.02
    #: **K FOLLOWS A TRAILING LINE ON THIS LINEAGE** (v54). The control host
    #: re-strikes K when the firm's line moves (contract 4.2), so after a prop
    #: close the cached K may be the old one -- and after a WIN the old K is
    #: too big, which is over-cover. The role re-fetches this lineage's
    #: mandate before hedging its next entry. See `__main__.handle`.
    dynamic_k: bool = False
    #: The host has seen the line move but has not re-struck yet (the account
    #: was not flat, or its balance report has not landed). Keep re-fetching.
    restrike_due: bool = False

    # ------------------------------------------------------------------ #
    @property
    def age_seconds(self) -> float:
        if self.issued_at is None:
            return float("inf")
        return (_now() - self.issued_at).total_seconds()

    @property
    def expired(self) -> bool:
        return self.age_seconds > self.ttl_seconds

    @property
    def usable(self) -> bool:
        """Whether a NEW pair may be opened on this mandate."""
        return not self.why_not

    @property
    def why_not(self) -> str:
        if self.revoked:
            return "mandate revoked (lineage graduated or locked)"
        # BEFORE the age check, because the whole point is not to wait for it.
        if self.stood_down:
            return self.stood_down
        if self.version == 0 or self.issued_at is None:
            return "no mandate received yet"
        if self.expired:
            return (f"mandate is {self.age_seconds:.0f}s old, "
                    f"ttl {self.ttl_seconds:.0f}s")
        if self.k_per_percent <= 0.0:
            # Not an error: payouts have retired the sunk cost, so there is
            # nothing left to recover and the hedge is correctly off.
            return "K is zero - nothing left to recover"
        return ""

    @property
    def stale_for_display(self) -> bool:
        """Past its refresh interval but still inside TTL -- worth a yellow light
        on the dashboard, not a refusal."""
        return self.age_seconds > 60.0 and not self.expired

    # ------------------------------------------------------------------ #
    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Mandate":
        issued = d.get("issued_at")
        return cls(
            lineage_id=str(d.get("lineage_id", "")),
            stage=str(d.get("stage", "")),
            k_per_percent=float(d.get("k_per_percent", 0.0)),
            max_loss_points=float(d.get("max_loss_points") or 0.0),
            starting_balance=float(d.get("starting_balance") or 0.0),
            max_hedge_lots=float(d.get("max_hedge_lots", 0.0)),
            capacity_lots=float(d.get("capacity_lots") or 0.0),
            capacity_action=str(d.get("capacity_action") or "warn"),
            capacity_notional=float(d.get("capacity_notional") or 0.0),
            lots_per_prop_lot=float(d.get("lots_per_prop_lot", 0.0)),
            hedge_ratio=float(d.get("hedge_ratio", 1.0)),
            version=int(d.get("version", 0)),
            issued_at=(datetime.fromisoformat(issued) if issued else _now()),
            ttl_seconds=float(d.get("ttl_seconds", 900.0)),
            symbol_map=dict(d.get("symbol_map") or {}),
            revoked=bool(d.get("revoked", False)),
            stood_down=str(d.get("stood_down") or ""),
            execute=bool(d.get("execute", False)),
            require_confirm=bool(d.get("require_confirm", True)),
            mirror_brackets=bool(d.get("mirror_brackets", True)),
            basis_alert_points=float(d.get("basis_alert_points", 30.0)),
            deadman_seconds=float(d.get("deadman_seconds", 1800.0)),
            on_basis_blowout=str(d.get("on_basis_blowout", "alert")),
            mirror_bracket_buffer_pct=float(
                d.get("mirror_bracket_buffer_pct", 0.01)),
            mirror_bracket_spreads=float(
                d.get("mirror_bracket_spreads", 0.0) or 0.0),
            hedge_closes_with_prop=bool(d.get("hedge_closes_with_prop", False)),
            token_trade_max_lots=float(d.get("token_trade_max_lots", 0.02)),
            dynamic_k=bool(d.get("dynamic_k", False)),
            restrike_due=bool(d.get("restrike_due", False)),
        )

    def to_json(self) -> str:
        return json.dumps({
            "lineage_id": self.lineage_id, "stage": self.stage,
            "k_per_percent": self.k_per_percent,
            "max_loss_points": self.max_loss_points,
            "starting_balance": self.starting_balance,
            "max_hedge_lots": self.max_hedge_lots,
            "capacity_lots": self.capacity_lots,
            "capacity_action": self.capacity_action,
            "capacity_notional": self.capacity_notional,
            "lots_per_prop_lot": self.lots_per_prop_lot,
            "hedge_ratio": self.hedge_ratio, "version": self.version,
            "issued_at": self.issued_at.isoformat() if self.issued_at else None,
            "ttl_seconds": self.ttl_seconds, "symbol_map": self.symbol_map,
            "revoked": self.revoked, "stood_down": self.stood_down,
            "execute": self.execute,
            "require_confirm": self.require_confirm,
            "mirror_brackets": self.mirror_brackets,
            "basis_alert_points": self.basis_alert_points,
            "deadman_seconds": self.deadman_seconds,
            "on_basis_blowout": self.on_basis_blowout,
            "mirror_bracket_buffer_pct": self.mirror_bracket_buffer_pct,
            "mirror_bracket_spreads": self.mirror_bracket_spreads,
            "hedge_closes_with_prop": self.hedge_closes_with_prop,
            "token_trade_max_lots": self.token_trade_max_lots,
            "dynamic_k": self.dynamic_k,
            "restrike_due": self.restrike_due,
        })


def _is_older(incoming: "Mandate", held: "Mandate") -> bool:
    """Whether `incoming` is a stale reply for a lineage already held newer.

    **A LOWER VERSION IS ONLY OLDER IF IT WAS ALSO ISSUED EARLIER.** The guard
    is for an out-of-order reply on a flaky link, and such a reply was served
    before the one already held. A control host whose database was reset (a
    fresh test run, a rebuilt box) numbers its lineages from 1 again and serves
    v1 for lineage "3" NOW, while the state directory still holds lineage "3"
    v4 from the old database, issued days ago. Versions alone called the fresh
    mandate stale and kept the dead one for ever: measured 9 Dec, a prop agent
    stuck on a 1% max-loss line against the firm's 5%, and a hedge agent would
    have sized from the old K the same way. `issued_at` is stamped by the host
    at serve time, so both sides of this comparison are the host's clock.
    """
    if incoming.revoked or incoming.version >= held.version:
        return False
    if incoming.issued_at is None or held.issued_at is None:
        return True
    return incoming.issued_at <= held.issued_at


class MandateCache:
    """Holds the current mandate and survives a restart via the local store.

    Persisting it matters: a role that restarts during a control-host outage
    would otherwise come back with nothing and refuse to hedge, which is the
    worst possible response to a transient network problem.
    """

    KEY = "mandate"
    #: Every lineage's mandate, keyed by lineage id, persisted beside the
    #: singular one so an older store still loads and a newer one is not
    #: thrown away by a downgrade.
    KEY_SET = "mandates"

    def __init__(self, store, *, ttl_seconds: float = 900.0,
                 refresh_seconds: float = 60.0) -> None:
        self._store = store
        self.ttl_seconds = ttl_seconds
        self.refresh_seconds = refresh_seconds
        # monotonic, not wall clock: a clock step must not strand the agent in
        # a back-off or suppress its warnings for an hour.
        self._last_attempt = -1e9
        self._last_warned = -1e9
        raw = store.get(self.KEY)
        self.current = (Mandate.from_dict(json.loads(raw)) if raw else Mandate())
        self.current.ttl_seconds = ttl_seconds

        # **ONE MANDATE PER LINEAGE, AND `current` IS STILL THE LAST ONE.**
        #
        # The single slot was correct for exactly as long as one prop
        # account was hedged at a time, and it is the agent half of the
        # rule the control host has now lifted. With two lineages open a
        # one-slot cache holds whichever mandate arrived last and sizes
        # EVERY fill from it -- a prop fill on lineage A mirrored at
        # lineage B's K. That is F3 and F6 at once, and it is silent:
        # the hedge is placed, the pair looks normal, and the cover is
        # wrong by the ratio of the two sunk costs.
        #
        # `current` is kept because the GUI, the startup banner and the
        # role's own `mandate` attribute all read it, and because with one
        # lineage open it is the same object. It means "the most recently
        # accepted", never "the one this fill belongs to" -- for that,
        # callers must use `for_lineage`.
        self.by_lineage: dict[str, Mandate] = {}
        rawset = store.get(self.KEY_SET)
        if rawset:
            try:
                for lid, payload in (json.loads(rawset) or {}).items():
                    m = Mandate.from_dict(payload)
                    m.ttl_seconds = ttl_seconds
                    self.by_lineage[str(lid)] = m
            except (ValueError, TypeError, AttributeError):
                self.by_lineage = {}
        if self.current.lineage_id and self.current.version:
            self.by_lineage.setdefault(str(self.current.lineage_id),
                                       self.current)

    def needs_refresh(self) -> bool:
        """Due for a refresh AND not inside a back-off from a failed attempt.

        Without the second half a failing fetch is retried every poll -- 4
        requests a second at a 250ms interval, each one logging. That turns a
        brief control-host outage into a hammering client and a log nobody can
        read. The retry floor is the refresh interval itself: there is no reason
        to ask for a new mandate more often when the link is down than when it
        is up.
        """
        if self.current.age_seconds <= self.refresh_seconds:
            return False
        return (monotonic() - self._last_attempt) >= self.refresh_seconds

    def mark_attempt(self) -> None:
        """Called whether the fetch succeeded or not -- it is the ATTEMPT that
        is being spaced out, and a success refreshes `issued_at` anyway."""
        self._last_attempt = monotonic()

    def should_warn(self, every: float = 60.0) -> bool:
        """Rate-limit the refusal warning. It describes a standing condition,
        not an event, so repeating it per tick only buries everything else."""
        now = monotonic()
        if now - self._last_warned < every:
            return False
        self._last_warned = now
        return True

    def accept(self, payload: dict) -> Mandate:
        """Take a freshly fetched mandate. An older version of the SAME lineage
        is ignored; a different lineage always wins.

        Version-guarded because an out-of-order reply on a flaky link would
        otherwise walk K backwards to a previous stage's value.

        THE VERSION COUNTER IS PER LINEAGE
        ----------------------------------
        `hedger.mandate()` numbers from `prev.mandate_version + 1` for *that
        account*, so every new lineage restarts at 1. Comparing versions across
        lineages therefore compares two unrelated counters, and on 2026-10-09 it
        did this:

            lineage 9 settled at version 3   (K 195.00, 0.1950 lots/prop lot)
            lineage 10 opened at version 1   (K  66.67, 0.0667 lots/prop lot)
            1 < 3  ->  every mandate for the new lineage silently discarded

        The agent kept sizing from the retired lineage's K. A 5-lot prop sell
        was mirrored with 0.97 lots instead of 0.33 -- **2.9x over-hedged**,
        which is the direction that breaks the model: an over-hedged failure
        pays out more than the sunk cost, so blowing up becomes a profit. It
        also put 52% of the hedge account on one stop.

        Then it got worse. The guard is permanent, not transient: version 1 is
        never going to exceed 3, so once the stale mandate aged past its TTL the
        role refused every fill and the prop account ran unhedged indefinitely.
        Nothing was logged in either state.

        So: compare versions only WITHIN a lineage, and say so out loud both
        times.
        """
        incoming = Mandate.from_dict(payload)
        incoming.ttl_seconds = self.ttl_seconds
        # **THE GUARD COMPARES AGAINST THIS LINEAGE'S OWN HELD VERSION**,
        # which since the cache became per-lineage is in `by_lineage` and
        # not necessarily in `current`. Comparing against `current` alone
        # meant a mandate filed by `accept_many` was invisible to it: an
        # out-of-order v1 for a lineage already holding v3 sailed past,
        # because `current` was pointing somewhere else entirely and its
        # version was 0. That is the 2026-10-09 fault with the pieces
        # rearranged -- K walking backwards to a previous stage's value.
        lid = str(incoming.lineage_id or "")
        held = self.by_lineage.get(lid) or self.current
        same_lineage = incoming.lineage_id == held.lineage_id

        if same_lineage and _is_older(incoming, held):
            # Genuinely out of order, which is what the guard is for.
            log.warning("ignoring mandate v%d for lineage %s - already holding "
                        "v%d", incoming.version, incoming.lineage_id,
                        held.version)
            return held

        if not same_lineage and held.version:
            # Never silent. This changes the size of every hedge placed from
            # here on, and it is the operator's own action that caused it.
            log.warning(
                "mandate moved from lineage %s to %s: K %.2f -> %.2f, "
                "%.4f -> %.4f hedge lots per prop lot",
                held.lineage_id or "none", incoming.lineage_id,
                held.k_per_percent, incoming.k_per_percent,
                held.lots_per_prop_lot, incoming.lots_per_prop_lot)

        # A MANDATE ARRIVING IS THE ANSWER to "is anything open", so any
        # stand-down it supersedes is over by definition.
        incoming.stood_down = ""
        self.current = incoming
        self._store.put(self.KEY, incoming.to_json())
        # **AND FILED UNDER ITS OWN LINEAGE**, which is the half that makes
        # a second lineage safe. The version guard above is per lineage
        # already -- see the 2026-10-09 note -- so the right place to keep
        # the result is per lineage too.
        if incoming.lineage_id:
            self.by_lineage[str(incoming.lineage_id)] = incoming
            self._save_set()
        return self.current

    def _save_set(self) -> None:
        try:
            self._store.put(self.KEY_SET, json.dumps(
                {lid: json.loads(m.to_json())
                 for lid, m in self.by_lineage.items()}))
        except (ValueError, TypeError):
            pass          # a cache that cannot be written is not a failure

    def _file(self, payload: dict) -> None:
        """Put one mandate in the per-lineage set WITHOUT moving `current`.

        **THIS IS WHY THE AGENT FLAPPED.** `accept_many` used to call
        `accept`, which sets `current` -- so every refresh walked through
        the whole set and left `current` pointing at whichever lineage
        came last. The singular fetch then put it back, and the log read

            mandate moved from lineage 1 to 2
            mandate moved from lineage 2 to 1
            mandate moved from lineage 1 to 2

        once a minute, for ever, with the preflight red on "agent is
        sizing from lineage 1; the live lineage is 2". Nothing was
        actually wrong with either mandate; the SET was being mistaken
        for a choice.

        Filing is not choosing. `current` moves only on the singular
        path, which is the one that asked "and which am I".
        """
        incoming = Mandate.from_dict(payload)
        incoming.ttl_seconds = self.ttl_seconds
        lid = str(incoming.lineage_id or "")
        if not lid:
            return
        held = self.by_lineage.get(lid)
        # The version guard, per lineage, exactly as `accept` applies it.
        if held is not None and _is_older(incoming, held):
            return
        self.by_lineage[lid] = incoming
        self._save_set()

    def accept_many(self, payloads) -> dict[str, "Mandate"]:
        """Take the whole set the host served, and drop what it no longer
        offers.

        **A LINEAGE THAT DISAPPEARS FROM THE SET IS GONE**, and keeping its
        mandate would be the 14 Oct fault with extra steps: an agent
        coasting on a settled lineage's K. The host is authoritative about
        which lineages exist; this cache is not.

        An EMPTY set is handled by the caller, not here, because "the host
        says nothing is open" and "I could not ask" are different answers
        and only the transport knows which happened.
        """
        seen = set()
        for payload in (payloads or []):
            if not isinstance(payload, dict):
                continue
            lid = str(payload.get("lineage_id") or "")
            if not lid:
                continue
            seen.add(lid)
            self._file(payload)
        dropped = [lid for lid in self.by_lineage if lid not in seen]
        for lid in dropped:
            log.warning("lineage %s is no longer offered; dropping its "
                        "mandate rather than hedging from it", lid)
            self.by_lineage.pop(lid, None)
        if dropped:
            self._save_set()
        return self.by_lineage

    def for_lineage(self, lineage_id) -> "Mandate | None":
        """The mandate a FILL must be sized from, or None.

        **None is an answer and the caller must refuse on it.** Plan 3.2:
        "a fill that cannot be attributed is refused and alerted, never
        guessed. Guessing is how F3 produces a plausible, wrong K."

        Falling back to `current` here would be that guess, so this
        function deliberately cannot do it.
        """
        lid = str(lineage_id or "").strip()
        if not lid:
            return None
        m = self.by_lineage.get(lid)
        if m is None and str(self.current.lineage_id or "") == lid:
            return self.current
        return m

    def live(self) -> dict[str, "Mandate"]:
        """Every mandate that still authorises something.

        `blocked` is not asked: it means the float is short, and a short
        float is a warning, not a reason to leave a trade uncovered."""
        return {lid: m for lid, m in self.by_lineage.items()
                if m.version and not m.revoked and not m.expired}

    def apply_to(self, role, guard, cfg) -> None:
        """Push the server's settings onto a running role.

        **The cautious side always wins.** The server is the one place these are
        edited, so it must be able to tighten the agent -- but a host deliberately
        parked in shadow mode must not be switched live from a browser either:

            execute         = server AND local     either can veto placing orders
            require_confirm = server OR  local     either can demand a click

        Numeric calibration (basis threshold, dead-man, lot ceiling) is the
        server's alone: those are measurements, not safety switches, and having
        two sources is how they drift.

        A REVOKED mandate forces execute off regardless -- the lineage is over.
        """
        m = self.current
        role.execute = bool(m.execute) and bool(cfg.execute) and not m.revoked
        role.require_confirm = bool(m.require_confirm) or bool(cfg.require_confirm)
        role.basis_alert_points = float(m.basis_alert_points)
        role.max_hedge_lots = float(m.max_hedge_lots)
        role.on_basis_blowout = str(m.on_basis_blowout)
        if m.symbol_map:
            # The server's map REPLACES the local one -- it decides what may be
            # traded on the personal account, and merging would let a config file
            # reinstate a symbol the control host had removed.
            #
            # But replacing it silently is how a prop symbol goes unmapped: the
            # connect-time check logs the LOCAL map ("XAUUSDm -> XAUUSDr", all
            # correct), the first fill is then looked up in the SERVER's map,
            # falls through to itself, and the hedge broker answers "unknown
            # symbol XAUUSDm". Two log lines that flatly contradict each other.
            dropped = sorted(set(cfg.symbol_map or {}) - set(m.symbol_map))
            if dropped:
                log.warning(
                    "the control host's symbol map does not mention %s, which "
                    "this host's config maps. Fills on %s will be REFUSED until "
                    "the policy covers them. Server map: %s",
                    ", ".join(dropped), ", ".join(dropped),
                    ", ".join(f"{a}->{b}" for a, b in sorted(m.symbol_map.items())))
            role.symbol_map = dict(m.symbol_map)
        guard.deadman_seconds = float(m.deadman_seconds)
        # The sweep must want the same brackets the opening path asked for.
        guard.bracket_buffer_pct = float(
            getattr(m, "mirror_bracket_buffer_pct", 0.0) or 0.0)

    def revoke(self, why: str = "") -> None:
        self.current.revoked = True
        self._store.put(self.KEY, self.current.to_json())

    def stand_down(self, reason: str) -> bool:
        """The host ANSWERED and has nothing for us. Stop now, do not coast.

        **A MANDATE MUST NOT OUTLIVE THE LINEAGE IT WAS ISSUED FOR.** Until
        this existed, a fetch that came back empty did nothing at all: the
        cached mandate stayed `usable` until its 900-second TTL ran out, and
        fifteen minutes is long enough for the operator to reset the demo to
        100,000 and start the next challenge. Those first trades were hedged
        from the dead attempt's K -- a fresh eval1 (K ~72) mirrored at a blown
        eval2's (~145) is a 2x over-hedge, and an over-hedged failure pays out
        more than was sunk, which turns blowing up into a profit.

        Only for an answer, never for a silence. A control host that cannot be
        reached has said nothing, and the cached mandate is exactly what the
        cache is for -- standing down on a dropped packet would leave a live
        prop position unhedged for the length of an outage. See `acquire`.

        Returns True the first time, so the caller can log it once.
        """
        reason = str(reason or "the control host has no lineage to hedge")
        if self.current.stood_down == reason:
            return False
        self.current.stood_down = reason
        self._store.put(self.KEY, self.current.to_json())
        return True


@dataclass(frozen=True, slots=True)
class Answer:
    """What came back when we asked what to hedge. THREE outcomes, not two.

        mandate is not None   -> work to this
        answered, no mandate  -> the host says nothing is open. STAND DOWN.
        not answered          -> we could not ask. Keep what is cached.

    The middle one used to be indistinguishable from the last, and both did
    nothing: `acquire` returned None either way and the caller simply let the
    cached mandate age. See `MandateCache.stand_down` for what that cost.
    """

    mandate: dict | None = None
    answered: bool = False
    reason: str = ""
    mute: str = ""          # "always" | "new" -- see factory.match_lineage
    ended: str = ""         # this login's own account, if it has finished

    @property
    def stand_down(self) -> bool:
        return self.answered and self.mandate is None


def acquire(bus, cfg, cache=None, login=None) -> Answer:
    """Fetch the mandate this host should be working to.

    A pinned lineage that no longer resolves is the commonest way the hedge
    stops working: a challenge is settled or deleted, the next one is opened,
    and the config still names the old id. The agent then refuses every trade
    while reporting itself healthy. `lineage_id: auto` is the default for
    exactly that reason -- there is nothing to go stale.

    The factory is sequential -- `factory.open_lineage` refuses while one is
    live -- so there is exactly one right answer, and taking it beats refusing.
    The change is logged at WARNING because silently following a different
    ledger is its own kind of surprise.
    """
    fetch = getattr(bus, "fetch_mandate", None)
    if fetch is None:
        return Answer(reason="this bus cannot fetch a mandate")
    want = cfg.pinned_lineage()

    # **ASK FOR THE WHOLE SET FIRST, when the bus and the host can serve
    # one.** A hedge role sizing fills from several lineages needs every
    # mandate, not the one it happens to have asked for -- and asking per
    # lineage would be N round trips on a path that has to be quick.
    #
    # It does NOT replace what follows. The set answers "what exists";
    # the singular below still answers "and which one am I, if I am
    # pinned", which is what a prop role asks and what every older host
    # serves. A host with no `/factory/mandates` returns None here and
    # nothing changes for it.
    fetch_all = getattr(bus, "fetch_mandates", None)
    if cache is not None and fetch_all is not None:
        every = fetch_all()
        if every is not None:
            cache.accept_many(every)
    # **`auto` IS NOT AN ANSWER ONCE THERE ARE TWO** (multi-hedge plan 3.2).
    #
    # It means "follow whatever is open", which is exactly right while the
    # factory runs one challenge at a time and is a coin toss the moment it
    # does not. A prop role on a second machine would attach to whichever
    # lineage the host happened to list first, stamp its fills with that id,
    # and the hedge would be sized from another account's K -- F3, silent,
    # and the pair looks perfectly normal.
    #
    # So an unpinned host REFUSES rather than picking. The fix is one line
    # of config, the refusal names it, and refusing is recoverable where a
    # wrong attribution is not.
    # **AND IT IS A PROP-ROLE RULE ONLY.** The hedge role is the FAN-IN:
    # it holds one mandate per lineage, sizes each fill from the lineage
    # that fill is on, and has no lineage of its own -- so `auto` is not a
    # coin toss for it, it is the correct configuration. Standing it down
    # here refused to hedge ANYTHING the moment a second lineage existed,
    # which is a worse failure than the one this guard prevents: the
    # mis-attribution it stops is one wrongly sized hedge, and this was
    # none at all.
    #
    # The role is on the config, so the rule can simply ask.
    is_prop = str(getattr(cfg, "role", "prop") or "prop").lower() != "hedge"

    # **ASK WHOSE LOGIN THIS IS, BEFORE ANYTHING BELOW HAS TO GUESS.** The
    # host knows every account's login; this process knows its own. Everything
    # after this is the older host's path, where neither knows both.
    ask = getattr(bus, "match_lineage", None)
    if is_prop and login and ask is not None:
        m = ask(login, want, getattr(cfg, "node_id", ""))
        if m is not None:
            if m.get("account_id") is None:
                return Answer(answered=True, reason=str(m.get("reason") or ""),
                              mute=str(m.get("mute") or ""),
                              ended=str(m.get("ended_account") or ""))
            if m.get("reason"):
                log.warning("%s", m["reason"])
            payload = fetch(str(m["account_id"]))
            if payload is not None:
                return Answer(mandate=payload, answered=True)
            return Answer(answered=_answered(bus), reason=_reason(bus))

    if (is_prop and not want and cache is not None
            and len(getattr(cache, "by_lineage", {})) > 1):
        ids = ", ".join(sorted(cache.by_lineage))
        return Answer(
            answered=True,
            reason=(f"{len(cache.by_lineage)} lineages are open ({ids}) and "
                    f"this host is not pinned to one. Set `lineage_id` in the "
                    f"config to the account this terminal trades -- `auto` "
                    f"cannot choose, and choosing wrong sizes the hedge from "
                    f"another account's K."))

    payload = fetch(want)
    # A REVOKED ANSWER IS AS DEAD AS NO ANSWER, and it used not to count. The
    # control host kept serving a settled lineage's ledger row, so a pinned
    # agent asked for 14, got back a mandate marked `revoked` with K 0.00, and
    # took the early return below -- for ever, because that is not an empty
    # response and the fallback is written for an empty one. On 14 Oct that
    # left this role holding attempt 14's dead mandate while 15 was running,
    # and a prop trade placed in that window would not have been hedged.
    #
    # The host no longer answers for a closed lineage. This is the second
    # line: an agent talking to an older one still recovers.
    if payload is not None and want and payload.get("revoked"):
        log.warning("lineage %s came back REVOKED; asking for the active one",
                    want)
        payload = None
    if payload is not None:
        return Answer(mandate=payload, answered=True)
    if not want:
        return Answer(answered=_answered(bus), reason=_reason(bus))

    if (is_prop and cache is not None
            and len(getattr(cache, "by_lineage", {})) > 1):
        # The pin is stale AND there is more than one candidate. Falling
        # back here would pick one, which is the same coin toss as `auto`
        # and lands on a host that was deliberately pinned -- so it is the
        # last place that should guess.
        ids = ", ".join(sorted(cache.by_lineage))
        return Answer(
            answered=True,
            reason=(f"lineage {want} is no longer open and {len(cache.by_lineage)} "
                    f"others are ({ids}). Re-pin this host to the account it "
                    f"trades rather than letting it follow one of them."))

    payload = fetch(None)
    if payload is None:
        return Answer(answered=_answered(bus), reason=_reason(bus))
    log.warning("lineage %s is no longer active; following the active lineage "
                "%s instead (stage %s, K %.2f). The pin is dropped: this host "
                "now follows whatever is open. Write 'lineage_id: auto' in the "
                "config to make that survive a restart.",
                want, payload.get("lineage_id"), payload.get("stage"),
                float(payload.get("k_per_percent") or 0.0))
    # **DROP THE PIN, DO NOT MOVE IT.** This used to write the NEW lineage's id
    # into the config, which pins the host again -- to a number that goes stale
    # the moment that attempt settles, and then the whole dance repeats. Every
    # cycle has a window in which the agent asks for a dead id first and only
    # falls back afterwards, and the operator never gets out of it.
    #
    # A pin that has just been demonstrated stale is not evidence for a
    # different pin. It is evidence that this host should not be pinned.
    cfg.lineage_id = "auto"
    return Answer(mandate=payload, answered=True)


def _answered(bus) -> bool:
    """Did the control host REPLY, or could we not reach it?

    The bus knows; it is the only thing that does. A transport that has not
    been taught the difference is treated as silent, which is the cautious
    reading: a silence keeps the cached mandate rather than standing the
    hedge down on a dropped packet.
    """
    return bool(getattr(bus, "last_mandate_answered", False))


def _reason(bus) -> str:
    return str(getattr(bus, "last_mandate_reason", "") or "")
