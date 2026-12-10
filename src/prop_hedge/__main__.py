"""Entry point.

    python -m prop_hedge --role prop  --config prop.yaml
    python -m prop_hedge --role hedge --config hedge.yaml

Two processes, always -- the MetaTrader5 package binds a process to exactly one
terminal, so watching one account while trading another cannot be done in one
(plan 4.2). One codebase and a `--role` flag rather than two installs that must
stay version-matched.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time

from prop_hedge.core import config as config_mod
from prop_hedge.core import instance
from prop_hedge.core import mandate as mandate_mod
from prop_hedge.core.mandate import MandateCache
from prop_hedge.core.events import Event, Kind, Side
from .mt5.session import Mt5Session, ReadOnly
from .roles.hedge import Action, HedgeRole, PairGuard
from .roles.prop import PropRole
from prop_hedge.core.standing import Standing
from prop_hedge.core.store import Store
from prop_hedge.core.supervisor import Supervisor

log = logging.getLogger("prop_hedge")


def _value_per_price(spec) -> float:
    """Account money per 1.00 of price per lot: the broker's tick value
    divided by the point. Falls back to the contract size only when the
    terminal gave no tick value (right when the quote is the account's
    currency)."""
    pv = float(getattr(spec, "point_value", 0.0) or 0.0)
    pt = float(getattr(spec, "point", 0.0) or 0.0)
    if pv > 0 and pt > 0:
        return pv / pt
    return float(getattr(spec, "contract_size", 0.0) or 0.0)

def _terminal(cfg, label: str):
    """The terminal this role talks to: the real one, or a simulated one.

    **ONE PLACE, because two would eventually disagree** about which
    config fields a simulated terminal ignores -- and the field it most
    matters about is `login`, which on a real terminal SWITCHES THE
    ACCOUNT and on a fake one is a label.

    `kind: fake` is for rehearsing the wiring: the bus, the lineage
    attribution, one mandate per account, the pair guard, the page. It
    cannot rehearse fills, spread, margin or swap, so nothing it reports
    is a trading result. It is loud about being fake for that reason --
    a rehearsal mistaken for a live run is worse than no rehearsal.
    """
    if (getattr(cfg.terminal, "kind", "mt5") or "mt5").lower() == "fake":
        from prop_hedge.mt5.fakes import FakeSession
        log.warning("TERMINAL IS SIMULATED (terminal.kind: fake) - no broker "
                    "is reached and no order is real. Wiring only.")
        return FakeSession(label=label,
                           login=int(cfg.terminal.login or 9999),
                           balance=float(getattr(cfg, "starting_balance", 0)
                                         or 100000.0))
    return Mt5Session(
        terminal_path=cfg.terminal.terminal_path, login=cfg.terminal.login,
        password=cfg.terminal.password, server=cfg.terminal.server,
        label=label, attach_only=cfg.terminal.attach_only)


def build_bus(cfg, store: Store):
    if cfg.bus == "local":
        from .bus.base import LocalBus
        return LocalBus()

    from .bus.http import HttpBus
    http = HttpBus(base_url=cfg.control_url, node_id=cfg.node_id,
                   dashboard_key=cfg.dashboard_key, store=store,
                   role=cfg.role, verify_tls=cfg.verify_tls)
    if cfg.bus != "direct":
        return http

    # The direct bus keeps http as its ledger mirror: one hop on the hot path,
    # and the control host still receives everything on its own schedule.
    from .bus.direct import DirectBus
    return DirectBus(bind=cfg.direct_bind, peer=cfg.direct_peer, store=store,
                     role=cfg.role, secret=cfg.dashboard_key, mirror=http)


def run_prop(cfg) -> int:
    store = Store(cfg.db_path)
    bus = build_bus(cfg, store)

    # ReadOnly is not decoration: every write path raises in-process before it
    # can reach a broker. The factory never sends an order to a prop account.
    session = ReadOnly(_terminal(cfg, "prop"))

    role = PropRole(session=session, lineage_id=(cfg.pinned_lineage() or ""),
                    symbol=cfg.watch_symbol,
                    starting_balance=cfg.starting_balance,
                    max_loss_pct=cfg.max_loss_pct)

    # THE BREACH LINE HAS TO COME FROM THE SAME PLACE K DOES. This role used to
    # work entirely from `prop.yaml`, so the percentage it declares an account
    # dead at was a local copy of a number the control host owns -- and K is
    # sized from that number: K = sunk / (MLL% - friction), so a loss of exactly
    # MLL% returns the sunk cost and past it the hedge pays out MORE than was
    # sunk, which makes failing the challenge profitable.
    #
    # On 14 Oct the two disagreed. The firm's eval limit is 9%, set deliberately
    # below the broker's own 10% because a 4% trade and a 5% trade use it up and
    # the last 1% is not worth taking. The YAML said 10%. Attempt 14 failed at
    # -9.162% and this role said nothing, because by its own copy of the rules
    # the account was still alive.
    mandates = MandateCache(store, ttl_seconds=cfg.mandate_ttl_seconds,
                            refresh_seconds=cfg.mandate_refresh_seconds)

    # Whether the control host has said which challenge this terminal is.
    # Muted, nothing is reported: an unattributed event would be filed on --
    # and hedged from -- somebody else's challenge.
    link = {"matched": False, "muted": False, "why": "", "at": 0.0}

    def my_login():
        """The account this terminal is REALLY on, not the one typed."""
        try:
            return session.account().login or cfg.terminal.login
        except Exception:
            return cfg.terminal.login

    def adopt_terms() -> None:
        """Take the firm's terms for the stage that is actually running."""
        m = mandates.current
        if m.max_loss_points > 0:
            was = role.max_loss_pct * 100.0
            if role.set_max_loss(float(m.max_loss_points) / 100.0):
                log.info("max loss %.2f%% -> %.2f%% (stage %s, from the control "
                         "host's firm terms)", was, m.max_loss_points,
                         m.stage or "?")
        if m.starting_balance > 0 and m.starting_balance != role.starting_balance:
            log.info("starting balance %.2f -> %.2f (control host)",
                     role.starting_balance, m.starting_balance)
            role.starting_balance = float(m.starting_balance)
        # And the lineage the host says is open, rather than a pinned id that
        # went stale the moment the last attempt settled. Events stamped with a
        # settled attempt are refiled by the server and the substitution logged;
        # this stops producing them.
        if m.lineage_id and m.lineage_id != role.lineage_id:
            log.info("lineage %s -> %s (control host)",
                     role.lineage_id or "none", m.lineage_id)
            role.lineage_id = str(m.lineage_id)

    if mandates.current.version:
        adopt_terms()           # whatever the last run cached, before poll one

    def on_connect() -> None:
        # NO WARNING ABOUT `trade_allowed` HERE ANY MORE. The investor login is
        # belt to the `ReadOnly` wrapper's braces, and the braces are the part
        # that holds: every write path raises in THIS process before anything
        # reaches a broker, whatever the credentials can do. Warning about it
        # on every connect -- and colouring the gate amber for it for ever --
        # spent an operator's attention on a condition that cannot cause a
        # trade, which is attention not spent on the ones that can.
        role.adopt()        # seed the baseline; a reconnect must not look like fills

    def on_tick(now) -> None:
        # Unlinked, ask every few seconds rather than every minute: the host
        # learns this login from the first heartbeat, and a trade placed
        # before the next answer would go unseen.
        if mandates.needs_refresh() or (
                link["muted"] and time.monotonic() - link["at"] > 5.0):
            link["at"] = time.monotonic()
            # The cache is passed so `acquire` can SEE how many lineages are
            # open. A prop role still wants exactly one mandate -- its own --
            # but "follow whatever is active" stops being an answer once
            # there are two, and the refusal has to know that to make it.
            answer = mandate_mod.acquire(bus, cfg, cache=mandates,
                                         login=my_login())
            mandates.mark_attempt()
            if answer.mandate:
                mandates.accept(answer.mandate)
                adopt_terms()
                link.update(matched=True, muted=False, why="")
            elif answer.ended:
                # Its own account, finished: what it still reports is its own.
                role.lineage_id = answer.ended
                link.update(muted=False, why=answer.reason)
            elif answer.stand_down:
                muted = (answer.mute == "always"
                         or (answer.mute == "new" and not link["matched"]))
                if muted and not link["muted"]:
                    log.error("NOT REPORTING THIS ACCOUNT: %s", answer.reason)
                link.update(muted=muted, why=answer.reason)
            if answer.stand_down and mandates.stand_down(answer.reason):
                # THE BREACH LINE STAYS. This role is read-only and its job is
                # to notice the prop account dying; the last line the host gave
                # it is a better guess than a default, and dropping it would
                # make a stood-down agent stop watching for the one thing it
                # watches for. The lineage stamp stays too -- the host refiles
                # an event that names a settled attempt.
                log.warning("the control host has no lineage to hedge (%s). "
                            "Still watching this account at %.2f%%.",
                            answer.reason, role.max_loss_pct * 100.0)
        for ev in role.poll():
            if not link["muted"]:
                bus.publish(ev)

    def facts() -> dict:
        """What only the prop role knows: whether the symbol it is told to
        watch actually exists at this broker. A name the prop firm does not
        list means the watcher sees nothing and reports nothing wrong."""
        out: dict = {"lineage": role.lineage_id,
                     "lineage_problem": link["why"],
                     "muted": link["muted"],
                     "watch_symbol": cfg.watch_symbol or "",
                     # On screen, because a breach line that silently differs
                     # from the firm's is exactly what went unnoticed.
                     "max_loss_pct": round(role.max_loss_pct * 100.0, 4),
                     "max_loss_from": ("control host"
                                       if mandates.current.max_loss_points > 0
                                       else "local config"),
                     "prop_starting_balance": role.starting_balance}
        if cfg.watch_symbol:
            try:
                spec = session.symbol_spec(cfg.watch_symbol)
                out["symbol_ok"] = bool(spec and spec.point > 0)
                out["contract_size"] = spec.contract_size
            except Exception:
                out["symbol_ok"] = False
        else:
            out["symbol_ok"] = True          # watching every symbol
        return out

    # The ReadOnly wrapper passes connect/alive through, so the supervisor can
    # drive it directly and the inner session stays unreachable from here.
    return Supervisor(cfg=cfg, session=session, bus=bus, store=store,
                      on_tick=on_tick, on_connect=on_connect,
                      label="prop", facts=facts).run()


def run_hedge(cfg) -> int:
    store = Store(cfg.db_path)
    bus = build_bus(cfg, store)
    mandates = MandateCache(store, ttl_seconds=cfg.mandate_ttl_seconds,
                            refresh_seconds=cfg.mandate_refresh_seconds)

    session = _terminal(cfg, "hedge")

    role = HedgeRole(session=session, store=store, mandate=mandates.current,
                     symbol_map=cfg.symbol_map,
                     require_confirm=cfg.require_confirm, execute=cfg.execute,
                     basis_alert_points=cfg.basis_alert_points,
                     max_hedge_lots=cfg.max_hedge_lots,
                     on_basis_blowout=cfg.on_basis_blowout,
                     expect_login=cfg.terminal.login)
    guard = PairGuard(role=role, deadman_seconds=cfg.deadman_seconds)

    # Apply the CACHED mandate before the first poll, so a role restarting during
    # a control-host outage comes back with the settings it last had rather than
    # whatever its YAML happens to say.
    if mandates.current.version:
        mandates.apply_to(role, guard, cfg)

    # The fleet-wide view, kept for a snapshot that names no lineage (an
    # older prop agent), plus one view PER lineage -- see `PairGuard.sweep`
    # for why a single shared set is dangerous the moment two prop roles
    # report into it.
    state = {"prop_tickets": None, "prop_pendings": None, "prop_seen": None,
             "by_lineage": {}, "seen_by_lineage": {}, "open_by_lineage": {},
             # Lineages whose K may have been re-struck since we cached it.
             "stale_k": set()}

    asked: dict = {}

    def learn(lineage: str):
        """Fetch the set now, at most every 5s per unknown lineage."""
        if time.monotonic() - asked.get(lineage, -1e9) < 5.0:
            return None
        asked[lineage] = time.monotonic()
        fetch = getattr(bus, "fetch_mandates", None)
        every = fetch() if fetch else None
        if every is None:
            return None
        mandates.accept_many(every)
        return mandates.for_lineage(lineage)

    def on_connect() -> None:
        if not session.account().trade_allowed:
            # Refuse rather than run and silently not hedge. Usually the
            # terminal's Algo Trading switch.
            raise RuntimeError(
                "hedge terminal reports trade_allowed=False - enable Algo "
                "Trading, or this role would run while hedging nothing")
        for prop_sym, hedge_sym in (cfg.symbol_map or {}).items():
            spec = session.symbol_spec(hedge_sym)
            if spec.point_value <= 0:
                raise RuntimeError(
                    f"{hedge_sym}: point_value resolved to {spec.point_value}; "
                    f"every lot size would be wrong")
            log.info("symbol %s -> %s: point=%s point_value=%.4f step=%s",
                     prop_sym, hedge_sym, spec.point, spec.point_value,
                     spec.lot_step)

    def on_tick(now) -> None:
        if mandates.needs_refresh():
            # **THE SET, because this role serves every lineage.** The prop
            # role above asks for its own and gets one; the fan-in happens
            # here, and a hedge role holding ONE mandate while two lineages
            # trade sizes every fill from whichever arrived last.
            answer = mandate_mod.acquire(bus, cfg, cache=mandates)
            mandates.mark_attempt()
            if answer.mandate:
                role.mandate = mandates.accept(answer.mandate)
                # The server is the ONE place these are edited. Carrying them on
                # the mandate and then not applying them is how the dashboard's
                # execute toggle came to do nothing at all.
                mandates.apply_to(role, guard, cfg)
            elif answer.stand_down:
                # **STOP NOW, DO NOT COAST.** The host answered and has
                # nothing open. Without this the cached mandate stayed usable
                # until its 900-second TTL ran out, and fifteen minutes is
                # long enough for the operator to reset the demo and start the
                # next challenge -- whose first trades were then hedged from
                # the dead attempt's K. See `MandateCache.stand_down`.
                #
                # Existing pairs are still managed: PairGuard closes a hedge
                # whose prop leg has gone whatever the mandate says, and
                # abandoning a live pair would be far worse than refusing a
                # new one.
                if mandates.stand_down(answer.reason):
                    log.warning("standing down: %s. Existing pairs are still "
                                "managed; new fills will be REFUSED until a "
                                "lineage is open.", answer.reason)
                # The role holds the same object the cache does, so the
                # flag is already visible to it -- said out loud anyway,
                # because "it happens to be the same object" is not a
                # property anybody should have to know.
                role.mandate = mandates.current
            elif mandates.current.expired and mandates.should_warn():
                # Say WHY. "Unreachable" was asserted here regardless of cause,
                # so a reachable host with no open lineage -- or a mandate the
                # agent fetched and rejected -- read as a network fault and sent
                # the operator looking in the wrong place entirely.
                log.warning("no usable mandate (%s) - managing existing pairs, "
                            "refusing new ones",
                            getattr(bus, "last_mandate_reason", "")
                            or mandates.current.why_not
                            or "fetch returned nothing")

        def handle(ev) -> None:
            if ev.kind.name == "PROP_SNAPSHOT":
                state["prop_tickets"] = set(ev.open_tickets)
                state["prop_pendings"] = set(ev.pending_tickets)
                state["prop_seen"] = ev.at
                # **AND FILED UNDER THE ACCOUNT THAT SENT IT.** The three
                # lines above are a single shared view, which is correct
                # for one prop role and catastrophic for two: B's snapshot
                # would make every one of A's pairs look abandoned, and an
                # abandoned pair gets its hedge CLOSED.
                lid = str(getattr(ev, "lineage_id", "") or "")
                if lid:
                    state["by_lineage"][lid] = (set(ev.open_tickets)
                                                | set(ev.pending_tickets))
                    state["seen_by_lineage"][lid] = ev.at
                    state["open_by_lineage"][lid] = set(ev.open_tickets)
                # NOT a `return`: the role needs the live set too, so a deferred
                # Phase 1 send can refuse to open into a prop leg that closed
                # while the operator was deciding.

            # **THE EVENT DECIDES WHICH MANDATE SIZES IT** (multi-hedge plan
            # 3.2). The role reads `self.mandate` in a dozen places and must
            # read the one belonging to the lineage this fill is ON -- not
            # the one that happened to arrive last. Swapping it here rather
            # than threading a parameter through 2,000 lines of money logic
            # keeps the role's own code exactly as it was, and the swap is
            # restored in a `finally` so a raised exception cannot leave the
            # role pointing at somebody else's K.
            #
            # **An event this host has no mandate for is NOT handled.** Plan
            # 3.2: "a fill that cannot be attributed is refused and alerted,
            # never guessed. Guessing is how F3 produces a plausible, wrong
            # K." `role.handle` would otherwise fall through to the cached
            # mandate, which is that guess.
            #
            # One lineage open means `for_lineage` returns the same object
            # `role.mandate` already holds, so nothing changes for a
            # single-lineage box -- and an event carrying no lineage at all
            # (an older prop agent, a snapshot) keeps the current mandate,
            # which is what it has always done.
            want = str(getattr(ev, "lineage_id", "") or "")
            held = str(getattr(role.mandate, "lineage_id", "") or "")
            swapped = False
            # **A TRAILING LINE MOVES K AFTER A CLOSE** (contract 4.2.1). The
            # host re-strikes when the account is flat at a new peak, and the
            # old K is too BIG after a win -- over-cover, the one direction
            # this must never drift in. So a close on a dynamic-K lineage
            # marks its cached mandate stale, and the next entry on it is
            # sized from a mandate fetched NOW. If the fetch fails the cached
            # one is used and said so: a refused mirror is a naked trade.
            if want and ev.kind in (Kind.PROP_CLOSED, Kind.PROP_SETTLED):
                cached = mandates.for_lineage(want)
                if cached is not None and cached.dynamic_k:
                    state["stale_k"].add(want)
            if (want and want in state["stale_k"]
                    and ev.kind in (Kind.PROP_ORDER_PLACED,
                                    Kind.PROP_ORDER_FILLED)):
                fetch = getattr(bus, "fetch_mandates", None)
                every = None
                try:
                    every = fetch() if fetch else None
                except Exception as exc:          # noqa: BLE001
                    log.warning("re-fetching lineage %s's K failed: %s",
                                want, exc)
                if every is not None:
                    mandates.accept_many(every)
                    fresh = mandates.for_lineage(want)
                    if fresh is not None and not fresh.restrike_due:
                        state["stale_k"].discard(want)
                    if fresh is not None and want == held:
                        role.mandate = fresh
                else:
                    log.warning("lineage %s: K may have moved since the last "
                                "close and the host did not answer - hedging "
                                "from the cached mandate", want)
            # Two open and the fill names neither: there is no K to size it by.
            if (not want and ev.kind in (Kind.PROP_ORDER_PLACED,
                                         Kind.PROP_ORDER_FILLED)
                    and len(mandates.by_lineage) > 1):
                why = (f"{len(mandates.by_lineage)} challenges are open and "
                       f"this fill names none of them")
                _report(bus, Action(
                    "refused", ev.prop_ticket, detail=why, severity="critical",
                    event=Event(kind=Kind.HEDGE_REFUSED, source_role="hedge",
                                prop_ticket=ev.prop_ticket, symbol=ev.symbol,
                                volume=ev.volume, reason=why)))
                return
            if want and want != held:
                m = mandates.for_lineage(want)
                opens = ev.kind in (Kind.PROP_ORDER_PLACED,
                                    Kind.PROP_ORDER_FILLED)
                if m is None and opens:
                    # A challenge bought in the last minute: ask now rather
                    # than refuse its first trade and lock the account.
                    m = learn(want)
                if m is None and not opens:
                    # **A CLOSE NEEDS NO MANDATE.** The pair carries its own
                    # size, and dropping this left the hedge of an ended
                    # lineage open after its prop trade had gone.
                    m = role.mandate
                if m is None:
                    # **A SILENT REFUSAL IS THE ONE THING THIS MUST NOT
                    # BE, and for one release it was exactly that.** The
                    # rule is already written next to the server's own
                    # handler: whatever refused the mirror is still true
                    # for the next trade, so announcing it and doing
                    # nothing means the second naked position arrives by
                    # the same path as the first. This path logged a
                    # rate-limited line and returned -- no alert, no
                    # lock, nothing on the page.
                    #
                    # Measured: a limit order on prop account 2 at
                    # 23:55:33 left a `hedge_position` row in `pending`
                    # with no K, no lots and no hedge ticket, while
                    # account 1's refusal an hour earlier (AutoTrading
                    # off) was critical-alerted and held the account
                    # back. Same fault, two different outcomes, and the
                    # quiet one was the new multi-lineage path.
                    #
                    # So it refuses the way every other refusal does.
                    # `_report` reaches the control host, which locks the
                    # account and raises `hedge_refused`.
                    if mandates.should_warn():
                        log.warning(
                            "no mandate for lineage %s - REFUSING its "
                            "events rather than sizing them from lineage "
                            "%s's K. Open lineages: %s",
                            want, held or "none",
                            ", ".join(sorted(mandates.by_lineage)) or "none")
                    ticket = getattr(ev, "prop_ticket", None)
                    # Entries only: a late close from an ended lineage has
                    # nothing left to refuse, and refusing locks the account.
                    if ticket:
                        why = (f"no mandate for lineage {want} - there is no "
                               f"K to size from, and another lineage's K "
                               f"would be a plausible, wrong hedge")
                        _report(bus, Action(
                            "refused", ticket, detail=why,
                            severity="critical",
                            event=Event(
                                kind=Kind.HEDGE_REFUSED, source_role="hedge",
                                prop_ticket=ticket, lineage_id=want,
                                symbol=ev.symbol, volume=ev.volume,
                                reason=why)))
                    return
                role.mandate, prev = m, role.mandate
                swapped = True
            try:
                for act in role.handle(ev):
                    _report(bus, act)
            finally:
                if swapped:
                    role.mandate = prev

        bus.poll(handle)

        # Every tick, not only on events: the guard exists for the pair that no
        # event ever mentioned.
        for act in guard.sweep(prop_open_tickets=state["prop_tickets"],
                               prop_pending_tickets=state["prop_pendings"],
                               prop_seen_at=state["prop_seen"],
                               live_by_lineage=(state["by_lineage"] or None),
                               seen_by_lineage=state["seen_by_lineage"],
                               open_by_lineage=state["open_by_lineage"]):
            _report(bus, act)

    def facts() -> dict:
        """Everything the readiness panel needs that only this role can see:
        does every mapped symbol resolve at the hedge broker, is the mandate
        fresh, and how big a hedge can this account actually carry."""
        m = mandates.current
        # **WHICH PROP TICKETS ARE NOT ACTUALLY COVERED YET.** The host reads
        # a non-null hedge ticket as cover while its own `_check_naked`
        # docstring says cover means "a position at the hedge broker". Only
        # this process can see the difference, so it travels.
        _resting = guard.mirrors_resting()
        out: dict = {
            "mirrors_resting": _resting,
            "mandate_version": m.version,
            # WHICH lineage this K belongs to, not which one the config asks
            # for. They disagreed for two hours on 2026-10-09 and nothing on
            # any screen could have told you: see Mandates.accept.
            "mandate_lineage_id": m.lineage_id,
            "mandate_age_s": round(m.age_seconds, 1) if m.version else None,
            # So the control host can age this reading by the heartbeat's own
            # age instead of assuming the default TTL.
            "mandate_ttl_s": m.ttl_seconds,
            "mandate_usable": m.usable,
            "mandate_why_not": m.why_not,
            "k_per_percent": m.k_per_percent,
            "lots_per_prop_lot": m.lots_per_prop_lot,
            # **EVERY LINEAGE THIS ROLE CAN SIZE, not just the one
            # `current` happens to be.** The hedge role is the fan-in and
            # legitimately holds a mandate per lineage; reporting only
            # `mandate_lineage_id` made the control host compare one of
            # them against "the newest" and call a healthy agent wrong.
            "mandate_lineages": {
                lid: round(float(m.k_per_percent or 0.0), 4)
                for lid, m in (mandates.live() or {}).items()},
            "symbol_map": dict(role.symbol_map or {}),
            "max_hedge_lots": role.max_hedge_lots,
        }

        # **WHAT EACH OPEN MIRROR IS WORTH RIGHT NOW, PER LINEAGE.**
        #
        # The control host prices an open hedge from the float's own
        # equity-minus-balance, and attributes it to a lineage only when
        # exactly ONE lineage has an open position -- because with two it
        # cannot tell whose gain is whose, and guessing would be the card
        # lying. Correct, and it means that under multi-hedge, which is
        # the whole point of this build, NEITHER lineage is credited:
        # RECOVERED read 0.00 with the hedge sitting on most of a 1%
        # fall, and NET IF IT FAILS read the full fee.
        #
        # Only this role can resolve it. It holds the mapping from each
        # hedge ticket to its lineage and can ask the terminal what that
        # position is worth, so the split is measured rather than
        # apportioned. A position whose profit the terminal will not give
        # us is left out entirely rather than counted as zero -- a missing
        # reading and a flat one are different answers.
        floats: dict[str, float] = {}
        try:
            by_ticket = {int(p.ticket): float(p.profit or 0.0)
                         for p in (session.positions() or [])
                         if getattr(p, "ticket", None) is not None}
            for pair in (role.store.live_pairs() or []):
                tk = getattr(pair, "hedge_ticket", None)
                lid = str(getattr(pair, "lineage_id", "") or "")
                if not lid or tk is None or int(tk) not in by_ticket:
                    continue
                floats[lid] = round(floats.get(lid, 0.0)
                                    + by_ticket[int(tk)], 2)
        except Exception as exc:          # a fact must never fail a heartbeat
            log.debug("could not price the open mirrors: %s", exc)
            floats = {}
        out["pair_float_by_lineage"] = floats
        unresolved = []
        for _prop_sym, hedge_sym in (role.symbol_map or {}).items():
            try:
                spec = session.symbol_spec(hedge_sym)
                if not spec or spec.point_value <= 0:
                    unresolved.append(hedge_sym)
            except Exception:
                unresolved.append(hedge_sym)
        out["symbols_unresolved"] = unresolved
        out["symbol_ok"] = not unresolved
        out.update(_capacity_facts(session, role, m))
        return out

    return Supervisor(cfg=cfg, session=session, bus=bus, store=store,
                      on_tick=on_tick, on_connect=on_connect,
                      label="hedge", facts=facts).run()


def _capacity_facts(session, role, mandate) -> dict:
    """**CAN THIS FLOAT CARRY THE NEXT HEDGE, AT THE BROKER'S PRICE TODAY?**

    Everything here is asked of the terminal rather than computed, because the
    arithmetic answer is wrong for a quarter of the trading week. Exness caps
    new XAU/XAG positions at 1:200 from fifteen minutes before a high-impact
    release until five minutes after, and at 1:1000 for the half hour before
    the daily break -- and it does it by raising the MARGIN REQUIREMENT, so the
    account goes on reporting its nominal leverage throughout. A dashboard that
    divides notional by `leverage` would show a healthy float all the way
    through the window in which no hedge can be placed.

    `margin_per_prop_lot` is the useful shape: what it costs to cover ONE prop
    lot, right now. `prop_lots_affordable` divides the usable free margin by it
    and is the number worth putting on a screen -- *this float can cover 2.8
    prop lots at the moment* means something to a person in a way that
    "margin_free 1,159.64" does not.
    """
    out: dict = {}
    try:
        acct = session.account()
    except Exception as exc:
        log.debug("no account for the capacity facts: %s", exc)
        return out
    out["leverage"] = acct.leverage
    out["margin"] = acct.margin
    out["margin_level"] = acct.margin_level
    out["margin_safety_share"] = role.margin_safety_share

    # **WHAT THE BROKER HAS ALREADY TAKEN FOR POSITIONS THAT ARE STILL OPEN.**
    # Commission is charged at the open; the books record a pair's cost when it
    # closes. Between those moments the balance is below the ledger by exactly
    # this, and the control host's reconciliation read that as drift -- see
    # `Mt5Session.charged_cost`. Reported so it can be accounted for rather
    # than absorbed by a tolerance that a one-lot hedge walks straight through.
    charged = 0.0
    try:
        for pair in role.store.live_pairs():
            if pair.hedge_ticket is not None:
                charged += float(session.charged_cost(pair.hedge_ticket) or 0.0)
    except Exception as exc:
        log.debug("cannot total the cost charged on open pairs: %s", exc)
    else:
        out["open_cost_charged"] = round(charged, 2)

    # **WHAT THE BROKER ACTUALLY CHARGED, WHICH IS THE ONLY MEASUREMENT HERE.**
    #
    # Everything else in this function is the TERMINAL's arithmetic.
    # `order_calc_margin` reads the symbol spec and the account leverage and
    # does the division itself -- it cannot see a rule the server applies when
    # an order arrives, which is how Exness's news cap works. Measured 28 Oct
    # 2026: `margin_initial` 0.0 and a flat 1:2000 quote at every size, one
    # minute before an FOMC release.
    #
    # An OPEN position is different. The margin standing against it is what the
    # server decided to take, so notional / `account.margin` is the broker's
    # own answer rather than ours. On that same day the hedge for prop 5.0 lots
    # went on at 18:27:39 UTC -- inside the window -- 0.35 lots, 141,268
    # notional, 70.63 margin: 1:2000. The cap did not apply, and no amount of
    # reading the rulebook would have told us that.
    #
    # Only meaningful while something is open, and only because this float
    # holds nothing but hedges: `account.margin` is the whole account's, so a
    # second instrument would make the ratio a blend. It is reported as
    # evidence, not as a setting.
    try:
        notional = 0.0
        value_per_dollar = 0.0
        for p in session.positions():
            spec = session.symbol_spec(p.symbol)
            # **IN THE ACCOUNT'S MONEY, FOR ANY SYMBOL.** `contract_size` is
            # in the QUOTE currency: right for gold and US indices, 150x off
            # on GBPJPY. The broker's tick value is already in account money.
            vpp = _value_per_price(spec)
            notional += p.volume * vpp * p.price_open
            # Account money of P&L per 1.00 of the instrument's price. For
            # gold, 100 oz a lot, so one lot is $100.
            value_per_dollar += p.volume * vpp
        if notional > 0:
            out["open_notional"] = round(notional, 2)
        if value_per_dollar > 0:
            out["open_value_per_dollar"] = round(value_per_dollar, 2)
            # **HOW FAR THE INSTRUMENT CAN MOVE AGAINST THIS FLOAT BEFORE
            # THERE IS NOTHING LEFT.** Equity divided by the P&L per dollar of
            # gold. Measured 27 Oct: equity 1,362.48 against one open lot ->
            # $13.62, while that session's own prop entries spanned $54.54.
            #
            # It is the whole of F1 in one figure, and it is deliberately the
            # crude version -- equity to zero, not equity to the broker's
            # stop-out level, which is a margin calculation that depends on
            # what is open at the time. Crude and honest beats precise and
            # conditional for a number whose job is to make somebody look.
            out["dollars_to_zero"] = round(
                float(acct.equity or 0.0) / value_per_dollar, 2)
    except Exception as exc:
        log.debug("cannot total the notional of the open hedges: %s", exc)

    # **THE AGGREGATE, WHICH IS WHAT THE CEILING IS NOW ON.** `max_hedge_lots`
    # was applied per trade and nothing summed the book -- see
    # `sizing.size_hedge`. Reported so the gate can draw the room left rather
    # than the limit.
    out["open_hedge_lots"] = role.open_hedge_lots()
    out["capacity_lots"] = float(mandate.capacity_lots or 0.0)
    out["capacity_action"] = str(mandate.capacity_action or "warn")
    out["policy_max_hedge_lots"] = round(
        min(role.max_hedge_lots, mandate.max_hedge_lots), 2)

    # Priced on the symbol a trade would actually be hedged with. One map, one
    # instrument today; the first entry is the right one to probe and the
    # alternative is probing none.
    hedge_sym = next(iter((role.symbol_map or {}).values()), None)
    per_lot = float(mandate.lots_per_prop_lot or 0.0)
    if not hedge_sym or per_lot <= 0:
        return out
    out["hedge_symbol"] = hedge_sym
    try:
        spec = session.symbol_spec(hedge_sym)
        out["symbol_tradable"] = bool(spec and spec.point_value > 0)
        # **THE UNIT EVERY POINT FIGURE ON THIS WIRE IS MEASURED IN.** `basis_points`,
        # `spread_points` and the two basis thresholds are all counted in the
        # HEDGE broker's points, and the control host had no way to know what
        # one was -- so `_recompute_basis` multiplied by a hardcoded 100 and
        # was out by 10x on a three-decimal symbol for the life of the ledger.
        # Reported so the host never has to guess it again.
        out["hedge_point"] = spec.point
        out["hedge_digits"] = spec.digits
        out["hedge_contract_size"] = spec.contract_size
        out["hedge_filling_mode"] = spec.filling_mode
    except Exception:
        out["symbol_tradable"] = False
    # **MONEY PER 1.00 OF PRICE PER LOT, FOR EVERY SYMBOL THIS HEDGES**, keyed
    # by the PROP name, in the hedge account's money. The control host prices
    # an open hedge's reservation with it; before this it multiplied by a
    # contract size, which is in the quote currency (yen on GBPJPY).
    vpp_map = {}
    for prop_name, hedge_name in (role.symbol_map or {}).items():
        try:
            v = _value_per_price(session.symbol_spec(hedge_name))
        except Exception:
            continue
        if v > 0:
            vpp_map[str(prop_name)] = round(v, 6)
            vpp_map[str(hedge_name)] = round(v, 6)
    if vpp_map:
        out["value_per_price"] = vpp_map

    # WHAT IT COSTS TO CROSS THE BOOK RIGHT NOW, and when the quote last
    # moved. A hedge entered into a 400-point spread is 400 points of basis
    # before the market has done anything, and a quote that stopped updating
    # is a shut or broken feed -- on which a market order is a guess.
    try:
        bid, ask = session.tick(hedge_sym)
        if spec and spec.point > 0 and bid and ask:
            out["spread_points"] = round((ask - bid) / spec.point, 1)
    except Exception as exc:
        log.debug("no tick for %s: %s", hedge_sym, exc)
        out["spread_points"] = None

    # **THE SERVER'S ANSWER, AND ITS VERDICT.** `margin_quote` runs
    # `order_check` -- the same call the terminal makes to decide whether to
    # grey out the Buy button -- so this reports not only what the next hedge
    # would cost but whether the broker would take it at all. Those are
    # different questions: an order can be priced perfectly and still be
    # refused, and a refusal discovered at send time is a prop position left
    # uncovered while we find out.
    #
    # `source` travels with it because the two ways of answering are not
    # equally trustworthy. "local" means `order_check` could not be made and
    # this is `order_calc_margin`, which on this broker reduces to
    # notional / account_leverage and cannot show a restriction at all.
    quote = None
    try:
        # The side does not matter for margin on a symmetric instrument, and
        # SELL is what a long prop trade is mirrored with -- the common case.
        # `margin_quote` does its own probing at legal volumes and scales the
        # answer back to this ratio -- see the measurements in its docstring.
        quote = session.margin_quote(hedge_sym, Side.SELL, per_lot)
    except Exception as exc:
        log.debug("cannot price the margin for %s: %s", hedge_sym, exc)
    need = None if quote is None else quote.margin
    if quote is not None:
        out["margin_source"] = quote.source
        if quote.accepted is not None:
            out["margin_accepted"] = bool(quote.accepted)
            out["margin_retcode"] = quote.retcode
            out["margin_comment"] = quote.comment
    if need is None or need <= 0:
        # NOT zero, and not omitted silently: "we could not ask" and "it is
        # free" are opposite readings and the gate must be able to tell them
        # apart. See `_margin_short` -- an unanswerable question never blocks a
        # hedge, but it is worth showing as unknown rather than as fine.
        out["margin_priced"] = False
        return out
    out["margin_priced"] = True
    out["margin_per_prop_lot"] = round(need, 2)
    usable = float(acct.margin_free or 0.0) * role.margin_safety_share
    out["prop_lots_affordable"] = round(usable / need, 2) if need else 0.0
    # What the broker is charging relative to the account's nominal tier. 1.0
    # is unrestricted; ~10 is a news window. Derived rather than asked because
    # no API reports it, but it is the single most legible number here -- and
    # with `order_check` behind `need` it is now the SERVER's division, not
    # the terminal's, so a restriction can actually reach it.
    try:
        notional = per_lot * _value_per_price(spec) * session.tick(hedge_sym)[0]
        implied = notional / need if need else 0.0
        # Three significant figures. A leverage is a broker's round number --
        # 2000, 1000, 200 -- and printing 1:2001 next to a tier of 1:2000
        # invites exactly the question "why do these disagree", whose answer
        # is "because 14.28 was rounded to the cent".
        out["effective_leverage"] = int(float(f"{implied:.3g}")) if implied else 0
        out["leverage_restricted"] = bool(
            acct.leverage and implied < acct.leverage * 0.9)
    except Exception:
        pass
    return out


#: AN ACTION THAT REPEATS IS A CONDITION, NOT NEWS. `PairGuard` runs on every
#: poll -- twenty times a second at the hedge agent's 50ms interval -- and
#: several of the things it finds describe a STATE rather than an event: a
#: position on the broker with no pair record, a terminal it cannot read, a
#: close the venue will not take. Each re-announced itself on every sweep, and
#: on 18 Oct one of them buried the whole log. Keyed on the exact text, so a
#: line whose wording changes goes straight through: it is describing
#: something that changed. See `prop_hedge.core.standing`.
_SAID = Standing(remind_seconds=300.0)


def _report(bus, act) -> None:
    level = {"critical": logging.ERROR, "warning": logging.WARNING}.get(
        act.severity, logging.INFO)
    key = (act.kind, act.prop_ticket, act.hedge_ticket, act.detail)
    if (suffix := _SAID.due(key)) is not None:
        log.log(level, "%s prop=%s hedge=%s %s%s", act.kind.upper(),
                act.prop_ticket, act.hedge_ticket, act.detail, suffix)
    # THE PUBLISH IS NEVER THROTTLED. How the log reads is not allowed to
    # decide what the control host is told.
    if act.event is not None:
        bus.publish(act.event)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="prop_hedge",
                                 description="Funding Factory hedge agent")
    ap.add_argument("--role", choices=["prop", "hedge"])
    ap.add_argument("--config")
    ap.add_argument("--node-id", dest="node_id")
    ap.add_argument("--lineage-id", dest="lineage_id")
    ap.add_argument("--poll-interval-ms", dest="poll_interval_ms", type=int)
    ap.add_argument("--execute", action="store_true", default=None,
                    help="actually place orders (default: shadow mode)")
    ap.add_argument("--no-confirm", dest="require_confirm", action="store_false",
                    default=None, help="do not wait for operator confirmation")
    ap.add_argument("--log-level", dest="log_level")
    # **VALIDATE AND EXIT, TOUCHING NOTHING.** A prop agent cannot be started
    # just to see whether it would start: it binds to a terminal and begins
    # filing events against whatever lineage is live. So the only safe way to
    # ask "is this config sound" is a mode that answers without running, and
    # that is what the fleet host's `factory doctor` and its desktop entries
    # call.
    ap.add_argument("--check", action="store_true",
                    help="validate the config and exit; starts nothing")
    args = ap.parse_args(argv)

    check_only = bool(args.check)
    cfg = config_mod.load(args.config, **{
        k: v for k, v in vars(args).items()
        if k not in ("config", "check") and v is not None})

    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s %(message)s")

    if (problems := cfg.validate()):
        for p in problems:
            log.error("config: %s", p)
        return 2

    if check_only:
        print(f"OK {cfg.role} {cfg.node_id} -> {cfg.terminal.terminal_path} "
              f"login={cfg.terminal.login or '-'} "
              f"{'attach' if cfg.terminal.attach_only else 'login'} "
              f"execute={cfg.execute} control={cfg.control_url}")
        return 0

    if cfg.execute and cfg.role == "hedge":
        # No ratio here on purpose: the agent does not have one yet. Sizing
        # authority arrives on the first mandate, and printing the local field
        # announced 0.50 while the server was sizing at 1.00.
        log.warning("EXECUTE IS ON: this role will place real orders "
                    "(confirm=%s). Sizing comes from the control host's "
                    "mandate, not from this file.", cfg.require_confirm)

    # Two processes under one name report one account twice and take turns on
    # one terminal. See `core.instance`.
    if (holder := instance.claim(cfg.db_path)) is not None:
        log.error("%s is ALREADY RUNNING on this machine (process %s). Not "
                  "starting a second one; stop that one first.",
                  cfg.node_id, holder if holder > 0 else "unknown")
        return 3
    return run_prop(cfg) if cfg.role == "prop" else run_hedge(cfg)


if __name__ == "__main__":
    sys.exit(main())
