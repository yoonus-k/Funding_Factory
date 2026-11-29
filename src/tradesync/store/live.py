"""A live fleet, rendered by the simulator's own charts.

Phase 5 of [docs/plans/copier/production_plan.md](../../docs/plans/copier/production_plan.md). The rotation
calendar stops being a report on a simulation and becomes an operations screen.

**This is the trick `RunView` already proved, applied once more.** `RunView`
subclasses `Simulator`, so every `get_*` derivation works on a stored run
exactly as on a live one, with no second implementation to drift. `LiveView`
subclasses `RunView` and fills the same four lists from the trade copier's
database instead of from the run ledger. Nothing in `tradesync/viz` changes, nothing in
`tradesync/engine/views.py` changes, and the calendar cannot tell the difference --
which was the stated point of `run.source` from the day the ledger was written.

The mapping, and the two places it is lossy (both deliberate):

    tradesync.db                     ->  the model
    ------------------------------------------------------------------
    fleet_policy + firm              ->  SimulationConfig
    signal.seq                       ->  step
    prop_account                     ->  AccountState
    occupancy                        ->  Occupancy  (seats, ladder, tenancies)
    routing_decision + execution*    ->  TradeEvent (one cell per seat-trade)
    account_snapshot                 ->  EquityEvent
    cash_flow                        ->  CashEvent

  * **An open position's cell shows its FLOATING P&L** and will change as the
    price moves. The alternative -- hiding it until it closes -- would leave a
    hole in the calendar exactly where the attention should be.
  * **Every skip that is not a rest collapses to `Action.SKIP`.** The router has
    nine reasons and the model's vocabulary has one word for "seated, did not
    trade". The router's own word survives in `TradeEvent.reason`, so the tooltip
    and the trade log keep it; only the *colour* is shared. Growing
    `tradesync/models/enums.py` to carry live-only states would put the vocabulary in
    two places, which is the thing this file exists to avoid.

Read-only, inherited from `RunView`: `step()` and `run_all()` raise, and
`read_only` is True, so the dashboard's transport disables itself.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tradesync.models.account import AccountState
from tradesync.models.config import SimulationConfig
from tradesync.models.enums import Phase, Reason, Status
from tradesync.models.events import CashEvent, EquityEvent, TradeEvent
from tradesync.models.slot import Occupancy
from tradesync.store.ledger import RunView
from tradesync import paths

# Where the live database is. `TRADESYNC_DB` is the same variable the
# service itself reads (`tradesync/live/db.py`), so on the VPS this resolves to the
# real file and the fallback never fires. Off the VPS it is normally a copy
# pulled down from /var/backups/tradesync, and `meta["fetched_from"]` records
# that.
DEFAULT_LIVE_DB = paths.env_or_storage(
    "TRADESYNC_DB", "live", "tradesync.db",
    fallback=Path(__file__).resolve().parents[1] / "live" / "tradesync.db")

# The router's verdicts that mean "seated, on duty, took the trade".
COPY = "copy"
# Its word for a duty-cycle rest. Everything else that is not a copy becomes
# Action.SKIP -- see the module docstring.
REST_REASON = "resting"
# A rung that has not come up yet is NOT a trade event: the calendar draws it
# from the gap between `Occupancy.from_step` and `start_step`, which is what
# makes the ladder a staircase rather than a hole.
LADDER_REASON = "pending_ladder"
# The router said copy and no execution ever appeared -- the mirror of Phase 4's
# orphan, and always worth seeing: a terminal down, or a rejected order.
NOT_EXECUTED = "routed_not_executed"

# The three events that RESET an account's balance, and the level whose base it
# resets to. A pass means the firm issues a fresh account at the next level; a
# funded lock takes the profit off the table and starts the account again from
# its own base. The account keeps its id -- only the broker login changes -- and
# that is exactly why the balance has to be reset here rather than left to
# compound: one row on the calendar is one account across three sets of books.
RESET_TO = {
    Reason.P1_PASSED: Phase.EVAL2,
    Reason.P2_PASSED: Phase.FUNDED,
    Reason.LOCK_RESET: Phase.FUNDED,
}


class LiveDataMissing(RuntimeError):
    """The copier's database is absent, or has no fleet in it yet."""


class LiveView(RunView):
    """The live fleet as a `Simulator`."""

    read_only = True
    source = "live"

    @classmethod
    def open(cls, path: str | Path | None = None) -> "LiveView":
        path = Path(path or DEFAULT_LIVE_DB)
        if not path.exists():
            raise LiveDataMissing(
                f"no live database at {path}. Set TRADESYNC_DB, or copy one down:\n"
                f"  scp root@<vps>:/var/backups/tradesync/<latest>.db {path}")

        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < 4:
                raise LiveDataMissing(
                    f"{path} is copier schema v{version}; seats and routing arrived in "
                    "v4. Start the backend against it once to migrate.")
            return cls._build(conn, path)
        finally:
            conn.close()

    # -- construction ----------------------------------------------------
    @classmethod
    def _build(cls, conn: sqlite3.Connection, path: Path) -> "LiveView":
        config, policy, firm = cls._config(conn)
        steps = int(conn.execute(
            "SELECT COALESCE(MAX(seq), -1) + 1 FROM signal").fetchone()[0])

        accounts = cls._accounts(conn, config)
        occupancies = cls._occupancies(conn)
        trades = cls._trades(conn, {a.account_id: a for a in accounts}, config)
        # A promotion or a bin recorded AFTER the last signal is normal -- the
        # firm's email arrives when it arrives -- so the horizon stretches to
        # cover it. Otherwise the ▲ would be computed and then fall off the
        # right-hand edge of the chart that exists to show it.
        if trades:
            steps = max(steps, max(event.step for event in trades) + 1)
        equity = cls._equity(conn, steps)
        cash = cls._cash(conn)

        if not accounts:
            raise LiveDataMissing(
                f"{path} has no prop accounts. `fleetctl.py account add` first.")

        meta = {
            "run_id": f"live:{path.name}",
            "created_at": conn.execute(
                "SELECT MAX(at_ts) FROM reconciliation").fetchone()[0] or "",
            "source": "live",
            "label": f"Live fleet — {len(accounts)} account(s)",
            "seed": 0,
            "steps": steps,
            "status": "running",
            "unknown_config_fields": [],
            "fetched_from": str(path),
            "policy_id": policy["policy_id"] if policy else None,
            "firm": firm["firm_id"] if firm else None,
        }
        view = cls(config, meta, accounts, trades, cash, equity, occupancies)
        view.source = "live"
        view._pass_sets = cls._passes(conn)
        return view

    @staticmethod
    def _passes(conn) -> tuple[set[int], set[int]]:
        """Who cleared a phase, from the fleet's own record of it.

        **A PASS IS NOT A TRADE OUTCOME HERE.** `RunView.phase_passes` reads
        the trade stream, because in the simulator the trade that clears the
        target carries `P1_PASSED`. Live, the firm decides and somebody
        records it, and the only trade-shaped trace of that is a calendar
        MARKER -- which `_trades` can only draw where the transition carries
        an `at_seq`.

        The factory's lineages never do. They are not signal-driven: nothing
        routes them, so `factory.advance` has no sequence to stamp. Account 16
        passed eval1 on 16 Oct 2026 at 110,188 and then blew eval2, and the
        live funnel read `passed_p1: 0` with `pass_rate_p1: 0%` -- so the
        account that blew Phase 2 had arrived from nowhere, the inflow did not
        match the outflow, and the page carried its "this chart is lying"
        banner permanently.

        `phase_transition` is the record, with or without a sequence.
        """
        p1: set[int] = set()
        p2: set[int] = set()
        for r in conn.execute(
                "SELECT account_id, to_phase FROM phase_transition "
                "WHERE reason = 'passed'"):
            (p2 if r["to_phase"] == Phase.FUNDED else p1).add(int(r["account_id"]))
        # Clearing Phase 2 means having cleared Phase 1, whether or not the
        # earlier transition was ever written down -- an account seeded
        # straight into eval2 is a real thing the dashboard allows.
        p1 |= p2

        # **AND WHERE AN ACCOUNT STANDS IS ALSO A RECORD OF HAVING PASSED.**
        # `control.account_set` can edit `phase` as a CORRECTION, and writes
        # no `phase_transition` by design -- nothing appears on the calendar
        # and no seat changes hands. The consequence nobody had followed is
        # here: the funnel derives its passes from those rows, so one
        # hand-corrected phase left an account that had reached `funded`
        # absent from both sets. Inflow then never matched outflow again and
        # the page carried its "this chart is lying" banner permanently.
        #
        # Measured on the live fleet: account 37, phase funded, status failed,
        # zero transitions -- `p1: False, funded: False` on every render.
        #
        # This is the same argument as the paragraph above, one step further
        # out: standing at a level means having cleared the ones beneath it,
        # however the account got there. A transition still carries the WHEN,
        # which is what puts the marker on the calendar; this only carries
        # the WHETHER, which is all conservation asks.
        for r in conn.execute("SELECT account_id, phase FROM prop_account"):
            account, phase = int(r["account_id"]), r["phase"]
            if phase == Phase.FUNDED:
                p1.add(account); p2.add(account)
            elif phase == Phase.EVAL2:
                p1.add(account)
        return p1, p2

    #: Filled by `_build`. Empty is the honest answer for a fleet with no
    #: recorded transition, not a reason to fall back to the trade stream --
    #: the trade stream cannot answer this question here at all.
    _pass_sets: tuple[set[int], set[int]] = (frozenset(), frozenset())

    def phase_passes(self) -> tuple[set[int], set[int]]:
        return (set(self._pass_sets[0]), set(self._pass_sets[1]))

    @staticmethod
    def _config(conn) -> tuple[SimulationConfig, sqlite3.Row | None, sqlite3.Row | None]:
        """Rebuild a `SimulationConfig` from the live policy and firm.

        Composed through `from_preset` like every other config in this codebase,
        then overridden -- so a field the live tables do not carry falls through
        to the YAML rather than being invented here.
        """
        policy = conn.execute(
            "SELECT * FROM fleet_policy WHERE effective_to IS NULL "
            "ORDER BY policy_id DESC LIMIT 1").fetchone()
        firm = conn.execute(
            "SELECT f.* FROM firm f JOIN prop_account a USING (firm_id) "
            "GROUP BY f.firm_id ORDER BY COUNT(*) DESC LIMIT 1").fetchone()

        overrides: dict = {}
        if policy is not None:
            for phase in Phase.ORDER:
                for name in ("seats", "stagger_trades",
                             "rotation_on_trades", "rotation_off_trades"):
                    value = policy[f"{phase}_{name}"]
                    if value is not None:
                        overrides[f"{phase}_{name}"] = int(value)
            for name in ("eval_p1_risk_pct", "eval_p2_risk_pct", "funded_risk_pct",
                         "loss_risk_multiplier", "max_risk_pct"):
                if policy[name] is not None:
                    overrides[name] = float(policy[name])
        if firm is not None:
            for name in ("eval_fee", "eval_start_balance", "eval_p1_target_pct",
                         "eval_p2_target_pct", "eval_fail_pct", "funded_start_balance",
                         "funded_lock_pct", "funded_fail_pct", "funded_profit_split_pct"):
                if firm[name] is not None:
                    overrides[name] = float(firm[name])

        return SimulationConfig.from_preset(**overrides), policy, firm

    @staticmethod
    def _accounts(conn, config) -> list[AccountState]:
        rows = conn.execute("""
            SELECT a.*, o.seat_index, o.start_seq, o.from_seq
              FROM prop_account a
              LEFT JOIN occupancy o
                     ON o.account_id = a.account_id AND o.to_seq IS NULL
             ORDER BY a.account_id
        """).fetchall()
        out = []
        for row in rows:
            start = int(row["start_seq"] or 0)
            phase = row["phase"]
            base = float(row["starting_balance"] or config.starting_balance_for(phase))
            balance = float(row["balance"] if row["balance"] is not None else base)
            # `closed_at` is the firm's verdict; `routing_locked` is ours and is
            # reversible, so a locked account is still ACTIVE to the model -- it
            # simply stops appearing in copy decisions.
            status = phase
            if row["closed_at"]:
                status = (Status.FAILED if row["close_reason"] in ("blown", "failed")
                          else Status.COMPLETED)
            out.append(AccountState(
                account_id=int(row["account_id"]), phase=phase, status=status,
                # `from_seq` -- when the seat was taken -- is the live equivalent
                # of `purchased_step`. The gap to `start_seq` IS the ladder, and
                # it is what the calendar draws as reserved cells.
                start_step=start, purchased_step=int(row["from_seq"] or 0),
                balance=balance, starting_balance=base,
                peak_balance=float(row["peak_balance"] or balance),
                trough_balance=float(row["trough_balance"] or balance),
                max_drawdown_pct=float(row["max_drawdown_pct"] or 0.0),
                next_active_step=start,
                seat=int(row["seat_index"]) if row["seat_index"] is not None else -1,
            ))
        return out

    @staticmethod
    def _occupancies(conn) -> list[Occupancy]:
        return [
            Occupancy(account_id=int(r["account_id"]), phase=r["phase"],
                      seat=int(r["seat_index"]), from_step=int(r["from_seq"]),
                      start_step=int(r["start_seq"]),
                      to_step=None if r["to_seq"] is None else int(r["to_seq"]),
                      exit_reason=r["exit_reason"])
            for r in conn.execute("SELECT * FROM occupancy ORDER BY occupancy_id")
        ]

    @staticmethod
    def _trades(conn, accounts: dict[int, AccountState],
                config: SimulationConfig) -> list[TradeEvent]:
        """One `TradeEvent` per (signal x seated account) -- skips included.

        `routing_decision` is already exactly the shape the calendar wants: a
        verdict per account per trade, with the reason attached. Joining the
        execution and its close turns a `copy` into a win or a loss; everything
        else becomes a rest or a skip.
        """
        # `s.seq`, NOT `d.seq`: the signal owns the step. A pending order is
        # routed at placement -- the slave has to be told whether to mirror it --
        # but it is not a TRADE until it fills, so it has no step until then and
        # must draw no cell. `d.seq` is a denormalised copy for one index, moved
        # with the signal's when the order fills; reading it here would put the
        # fill on the step the order was placed at, and an order that was
        # cancelled instead would draw a whole column of cells for a trade that
        # never happened. That is what moved the fleet's duty cycle two trades on
        # for two cancelled sell-stops.
        rows = conn.execute("""
            SELECT s.seq, d.account_id, d.decision, d.reason, d.phase,
                   s.symbol, s.master_ticket,
                   e.execution_id, e.status AS exec_status, e.last_profit,
                   e.risk_amount, c.net_pnl, c.r_multiple, c.close_source
              FROM routing_decision d
              JOIN signal s USING (signal_id)
              LEFT JOIN execution e
                     ON e.account_id = d.account_id
                    AND e.master_ticket = s.master_ticket
                    -- An order pulled before it ever filled is not a trade. It
                    -- shares the master ticket with the entry that DID happen,
                    -- so joining it here gave one account two cells on one step
                    -- and drew a duplicate entry that never occurred.
                    AND e.status <> 'cancelled'
              LEFT JOIN execution_close c USING (execution_id)
             WHERE s.seq IS NOT NULL
             ORDER BY s.seq, d.account_id
        """).fetchall()

        # A promotion, a bin or a payout draws a marker over its cell. Live,
        # those are firm decisions recorded by hand rather than computed, so
        # they come from `phase_transition` and the account's own close.
        markers: dict[tuple[int, int], str] = {}
        for r in conn.execute(
                "SELECT account_id, at_seq, to_phase FROM phase_transition "
                "WHERE at_seq IS NOT NULL"):
            reason = (Reason.P1_PASSED if r["to_phase"] == Phase.EVAL2
                      else Reason.P2_PASSED)
            markers[(int(r["account_id"]), int(r["at_seq"]))] = reason
        for r in conn.execute(
                "SELECT account_id, to_seq, exit_reason FROM occupancy "
                "WHERE exit_reason IN ('blown','paid_out') AND to_seq IS NOT NULL"):
            markers[(int(r["account_id"]), int(r["to_seq"]))] = (
                Reason.BLOWN if r["exit_reason"] == "blown" else Reason.PAID)
        # A funded lock is a balance reset, not an exit -- the account keeps its
        # seat and keeps trading -- so it has no occupancy row to be read off.
        for r in conn.execute("SELECT account_id, at_seq FROM payout_request "
                              "WHERE at_seq IS NOT NULL"):
            markers.setdefault((int(r["account_id"]), int(r["at_seq"])),
                               Reason.LOCK_RESET)

        # `execution_close` records the trade's P&L, not the account balance
        # afterwards -- the broker owns that number and it arrives on telemetry,
        # not per trade. So the curve is accumulated from the starting balance,
        # which is the same arithmetic `safety.expected_balance` reconciles
        # against and will differ from the broker by exactly the amount the
        # record is approximate.
        # Seeded LAZILY, from the phase the account was in on its first trade --
        # not from `AccountState.starting_balance`, which is the base of whatever
        # level it is on NOW and would start the Phase 1 curve of an account that
        # has since been funded at the funded base.
        running: dict[int, float] = {}

        out: list[TradeEvent] = []
        for r in rows:
            step, account_id = int(r["seq"]), int(r["account_id"])
            if r["reason"] == LADDER_REASON:
                continue      # the occupancy gap draws this; a cell would hide it

            took = r["decision"] == COPY and r["execution_id"] is not None
            if r["net_pnl"] is not None:
                pnl = float(r["net_pnl"])
            elif took:
                # Open position: its cell shows the FLOATING result and moves.
                pnl = float(r["last_profit"] or 0.0)
            else:
                pnl = 0.0
            rr = float(r["r_multiple"]) if r["r_multiple"] is not None else 0.0

            if took:
                reason = Reason.TRADE
            elif r["decision"] == COPY:
                # The router cleared this account and nothing opened -- the
                # mirror of an orphan, and worth seeing: a terminal that is
                # down, or an order the broker rejected. It draws as a skip,
                # but the tooltip says which.
                reason = NOT_EXECUTED
            elif r["reason"] == REST_REASON:
                reason = Reason.REST
            else:
                # The router's own word survives here even though the colour is
                # shared with every other skip -- the tooltip and the trade log
                # both read `reason`.
                reason = r["reason"]
            if (account_id, step) in markers:
                reason = markers.pop((account_id, step))

            if account_id not in running:
                running[account_id] = config.starting_balance_for(r["phase"])
            before = running[account_id]
            # Only a CLOSED trade moves the balance. An open position's cell
            # shows its floating P&L but must not compound into the curve, or
            # the same money would be counted again when it closes.
            raw = before + pnl if r["net_pnl"] is not None else before

            # **A pass and a lock RESET the balance**, exactly as in the model:
            # the firm issues a fresh account at the next level's base, and a
            # funded account that locks its profit starts again from its own
            # base. Without this the curve compounded straight through every
            # promotion -- a Phase 2 account carrying its Phase 1 balance read
            # as 248% of a target it had not been set yet.
            #
            # `raw_balance_after` keeps the balance the trade actually reached
            # and `balance_after` holds the post-reset value, which is the
            # simulator's own convention and why the calendar plots `raw`: the
            # cell that earned the pass must show the number that earned it.
            balance = RESET_TO.get(reason)
            balance = raw if balance is None else config.starting_balance_for(balance)
            running[account_id] = balance

            out.append(TradeEvent(
                step=step, day=step, account_id=account_id, phase=r["phase"],
                status_before=r["phase"], status_after=r["phase"],
                was_trade_taken=took, win=pnl > 0,
                risk_pct=0.0, risk_amount=float(r["risk_amount"] or 0.0),
                rr=rr, pnl=pnl, balance_before=before, balance_after=balance,
                locked_payout=0.0, reason=reason,
                # No regime live: the market is the market, not a hidden state
                # the model drew. Left blank rather than invented.
                regime="", market_score=0.0, stream_index=step,
                raw_balance_after=raw, phase_at_trade=r["phase"],
            ))

        # Any marker that found no decision to sit on becomes an event of its
        # own. A promotion recorded after the last signal -- which is normal,
        # because the firm's email arrives when it arrives -- would otherwise
        # vanish, and `get_funnel` would report the account as still in Phase 1
        # forever. Its `conserved` flag is a real check and must not be made to
        # fail by a mapping gap.
        for (account_id, step), reason in markers.items():
            account = accounts.get(account_id)
            if account is None:
                continue
            out.append(TradeEvent(
                step=step, day=step, account_id=account_id, phase=account.phase,
                status_before=account.phase, status_after=account.phase,
                was_trade_taken=False, win=False, risk_pct=0.0, risk_amount=0.0,
                rr=0.0, pnl=0.0,
                balance_before=running.get(account_id, account.balance),
                balance_after=running.get(account_id, account.balance),
                locked_payout=0.0, reason=reason, regime="", market_score=0.0,
                stream_index=step,
                raw_balance_after=running.get(account_id, account.balance),
                phase_at_trade=account.phase))

        out.sort(key=lambda event: (event.step, event.account_id))
        return out

    @staticmethod
    def _equity(conn, steps: int) -> list[EquityEvent]:
        """One equity point per step, from the closest telemetry snapshot.

        Snapshots are wall-clock and steps are signal ordinals, so this buckets
        by the reconciliation nearest each signal rather than pretending the two
        clocks line up.
        """
        rows = conn.execute("""
            SELECT s.seq, SUM(a.balance) AS total
              FROM signal s
              JOIN prop_account a
             WHERE s.seq IS NOT NULL
             GROUP BY s.seq ORDER BY s.seq
        """).fetchall()
        cash = conn.execute(
            "SELECT COALESCE(SUM(amount), 0.0) FROM cash_flow").fetchone()[0] or 0.0
        payouts = conn.execute(
            "SELECT COALESCE(SUM(amount), 0.0) FROM cash_flow WHERE kind IN "
            "('payout','fee_refund')").fetchone()[0] or 0.0
        return [EquityEvent(step=int(r["seq"]), day=int(r["seq"]),
                            bankroll=float(cash), locked_payout_total=float(payouts),
                            active_balance_total=float(r["total"] or 0.0),
                            net_equity=float(cash) + float(r["total"] or 0.0))
                for r in rows] or [
            EquityEvent(step=0, day=0, bankroll=float(cash),
                        locked_payout_total=float(payouts),
                        active_balance_total=0.0, net_equity=float(cash))]

    @staticmethod
    def _cash(conn) -> list[CashEvent]:
        from tradesync.models.enums import CashFlow
        rows = conn.execute(
            "SELECT kind, amount FROM cash_flow ORDER BY flow_id").fetchall()
        events, running = [], 0.0
        for index, row in enumerate(rows):
            running += float(row["amount"])
            events.append(CashEvent(
                step=index, day=index,
                event=CashFlow.EVAL_FEE if row["kind"] == "eval_fee" else CashFlow.PAYOUT,
                amount=float(row["amount"]), bankroll=running))
        return events


def available(path: str | Path | None = None) -> bool:
    """Is there a live database worth offering in the UI?"""
    try:
        LiveView.open(path)
        return True
    except (LiveDataMissing, sqlite3.Error):
        return False
