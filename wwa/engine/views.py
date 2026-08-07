"""Derived views over a run.

Everything the dashboard, the CLI and the charts read comes from here. It is a
mixin rather than a module of functions so that `store.RunView` -- a run loaded
back out of SQLite -- inherits the identical derivations by subclassing the
simulator. One implementation, two sources; there is nothing to drift.

Put new derivations here, never in the dashboard. That split is what keeps the
two config paths honest.
"""

from __future__ import annotations

from typing import Any, Dict

import numpy as np
import pandas as pd

from wwa.models.account import AccountState
from wwa.models.enums import Action, Phase, Reason, Status
from wwa.models.events import TradeEvent


class DerivedViews:
    """Read-only derivations. Requires the simulator's event lists and config."""

    # ------------------------------------------------------------------
    # Frames
    # ------------------------------------------------------------------
    def all_accounts(self) -> list[AccountState]:
        return self.accounts + self.p2_waiting + self.funded_waiting

    def _trade_frame(self) -> pd.DataFrame:
        """Trade events as a DataFrame, rebuilt only when new events arrive."""
        count = len(self.trade_events)
        if self._trade_frame_len == count and self._trade_frame_cache is not None:
            return self._trade_frame_cache
        if self.trade_events:
            frame = pd.DataFrame([event.__dict__ for event in self.trade_events])
        else:
            frame = pd.DataFrame(columns=[f.name for f in TradeEvent.__dataclass_fields__.values()])
        self._trade_frame_cache = frame
        self._trade_frame_len = count
        return frame

    def get_trades(self) -> pd.DataFrame:
        return self._trade_frame()

    def get_equity_by_account(self) -> pd.DataFrame:
        """Per-account balance path over steps (steps x account_id)."""
        frame = self._trade_frame()
        if frame.empty:
            return pd.DataFrame()
        taken = frame[frame["was_trade_taken"]]
        if taken.empty:
            return pd.DataFrame()
        return taken.pivot_table(index="step", columns="account_id",
                                 values="balance_after", aggfunc="last")

    # ------------------------------------------------------------------
    # Targets
    # ------------------------------------------------------------------
    def _pct_of_target(self, phase: str, balance: float) -> float:
        base, target_pct = self.config.target_for(phase)
        goal = base * (target_pct / 100.0)
        if goal <= 0:
            return 0.0
        return float((balance - base) / goal * 100.0)

    # ------------------------------------------------------------------
    # Lifecycle and funnel
    # ------------------------------------------------------------------
    def get_lifecycle(self) -> pd.DataFrame:
        """One row per state change or notable event, oldest first.

        Includes synthetic 'purchased' rows so every account's life starts
        somewhere, which is what lets the funnel conserve flow.
        """
        rows = [
            {
                "step": account.purchased_step,
                "day": account.purchased_step // max(self.config.trades_per_day, 1),
                "account_id": account.account_id, "status_before": "-",
                "status_after": Phase.EVAL1, "reason": "purchased", "pnl": 0.0,
                "locked_payout": 0.0, "balance_after": account.starting_balance,
                "phase": Phase.EVAL1,
            }
            for account in self.all_accounts()
        ]
        frame = self._trade_frame()
        if not frame.empty:
            changes = frame[frame["reason"].isin(Reason.TRANSITIONS + (Reason.LOCK_RESET,))]
            cols = ["step", "day", "account_id", "status_before", "status_after",
                    "reason", "pnl", "locked_payout", "balance_after", "phase"]
            rows.extend(changes[cols].to_dict("records"))
        result = pd.DataFrame(rows)
        if result.empty:
            return result
        return result.sort_values(["step", "account_id"]).reset_index(drop=True)

    def get_funnel(self) -> Dict[str, Any]:
        """Cumulative account funnel with explicit failure sinks.

        Every account ever purchased lands on exactly one path, so inflow must
        equal outflow at every node. `conserved` reports whether it does -- if
        that ever goes False the funnel chart is lying and should not ship.
        """
        accounts = self.all_accounts()
        frame = self._trade_frame()

        passed_p1: set[int] = set()
        passed_p2: set[int] = set()
        if not frame.empty:
            passed_p1 = set(frame.loc[frame["reason"] == Reason.P1_PASSED, "account_id"])
            passed_p2 = set(frame.loc[frame["reason"] == Reason.P2_PASSED, "account_id"])

        def died_in(phase: str) -> int:
            return sum(1 for a in accounts if a.status == Status.FAILED and a.phase == phase)

        entered = len(accounts)
        blown_p1, blown_p2 = died_in(Phase.EVAL1), died_in(Phase.EVAL2)
        blown_funded = died_in(Phase.FUNDED)
        completed = sum(1 for a in accounts if a.status == Status.COMPLETED)
        active_p1 = sum(1 for a in accounts if a.phase == Phase.EVAL1 and a.status == Status.EVAL1)
        active_p2 = sum(1 for a in accounts if a.phase == Phase.EVAL2
                        and a.status in (Status.EVAL2, Status.WAITING_P2))
        active_funded = sum(1 for a in accounts if a.phase == Phase.FUNDED
                            and a.status in (Status.FUNDED, Status.WAITING_FUNDED))

        paid_accounts = sum(1 for a in accounts if a.total_payout > 0)
        counts = {
            "entered": entered,
            "passed_p1": len(passed_p1), "passed_p2": len(passed_p2),
            "blown_p1": blown_p1, "blown_p2": blown_p2, "blown_funded": blown_funded,
            "completed": completed,
            "active_p1": active_p1, "active_p2": active_p2, "active_funded": active_funded,
            "paid_accounts": paid_accounts,
        }
        # Conservation: what enters a stage must leave it (or still be sitting in it).
        checks = {
            "p1": entered == blown_p1 + len(passed_p1) + active_p1,
            "p2": len(passed_p1) == blown_p2 + len(passed_p2) + active_p2,
            "funded": len(passed_p2) == blown_funded + completed + active_funded,
        }
        counts["conserved"] = all(checks.values())
        counts["conservation_detail"] = checks
        counts["pass_rate_p1"] = (len(passed_p1) / entered) if entered else 0.0
        counts["pass_rate_p2"] = (len(passed_p2) / len(passed_p1)) if passed_p1 else 0.0
        counts["paid_rate"] = (paid_accounts / entered) if entered else 0.0
        return counts

    # ------------------------------------------------------------------
    # Activity blocks
    # ------------------------------------------------------------------
    BLOCK_COLUMNS = ["account_id", "phase", "start", "end", "trades", "wins", "losses",
                     "payout", "ended_blown", "balance_start", "balance_end", "r_sum",
                     "max_dd_pct", "ended", "regime_mix", "r_per_trade"]

    def get_activity_blocks(self, gap_threshold: int | None = None) -> pd.DataFrame:
        """Contiguous runs of ACTIVE trading per account.

        A block breaks on a phase change AND on any gap longer than
        `gap_threshold` steps. Buffer waits and rotation rests therefore appear
        as real gaps, which is what makes the deployment rhythm visible.
        """
        if gap_threshold is None:
            gap_threshold = max(self.config.trades_per_day, 1) * 2
        frame = self._trade_frame()
        empty = pd.DataFrame(columns=self.BLOCK_COLUMNS)
        if frame.empty:
            return empty
        taken = frame[frame["was_trade_taken"]]
        if taken.empty:
            return empty

        rows = []
        for account_id, group in taken.groupby("account_id", sort=True):
            group = group.sort_values("step")
            block: dict | None = None
            prev_step = None
            for record in group.itertuples():
                broke = (
                    block is None
                    or record.phase_at_trade != block["phase"]
                    or (prev_step is not None and record.step - prev_step > gap_threshold)
                )
                if broke:
                    if block is not None:
                        rows.append(self._finish_block(block))
                    block = {"account_id": account_id, "phase": record.phase_at_trade,
                             "start": record.step, "end": record.step, "trades": 0,
                             "wins": 0, "losses": 0, "payout": 0.0, "ended_blown": False,
                             "balance_start": float(record.balance_before),
                             "balance_end": float(record.raw_balance_after),
                             "r_sum": 0.0, "max_dd_pct": 0.0, "ended": "running",
                             "_peak": float(record.balance_before), "_regimes": {}}
                block["end"] = record.step
                block["trades"] += 1
                block["wins"] += int(bool(record.win))
                block["losses"] += int(not record.win)
                block["payout"] += float(record.locked_payout)
                block["ended_blown"] = record.reason == Reason.BLOWN
                # Charts must show the balance actually reached, not the value
                # left behind after a pass or payout reset.
                block["balance_end"] = float(record.raw_balance_after)
                block["r_sum"] += float(record.rr) if record.win else -1.0
                block["_peak"] = max(block["_peak"], float(record.raw_balance_after))
                if block["_peak"] > 0:
                    drop = (block["_peak"] - float(record.raw_balance_after)) / block["_peak"]
                    block["max_dd_pct"] = max(block["max_dd_pct"], drop * 100.0)
                block["_regimes"][record.regime] = block["_regimes"].get(record.regime, 0) + 1
                block["ended"] = Reason.OUTCOME.get(record.reason, "running")
                prev_step = record.step
            if block is not None:
                rows.append(self._finish_block(block))
        blocks = pd.DataFrame(rows)
        if not blocks.empty:
            # Give single-trade blocks a visible width.
            blocks["end"] = blocks[["end", "start"]].max(axis=1)
            blocks.loc[blocks["end"] == blocks["start"], "end"] += 1
        return blocks

    @staticmethod
    def _finish_block(block: dict) -> dict:
        """Collapse the running accumulators into the columns charts read."""
        regimes = block.pop("_regimes")
        block.pop("_peak")
        total = sum(regimes.values()) or 1
        top = sorted(regimes.items(), key=lambda item: -item[1])[:3]
        block["regime_mix"] = " · ".join(f"{name} {count / total:.0%}" for name, count in top)
        block["r_per_trade"] = block["r_sum"] / block["trades"] if block["trades"] else 0.0
        return block

    # ------------------------------------------------------------------
    # The rotation calendar
    # ------------------------------------------------------------------
    # One row per seat, one column per TRADE -- there is no week in this chart
    # or anywhere else in the model. Three bands, one per level, and the three
    # are drawn identically because they behave identically.
    #
    # This replaced a greedy lane-packing scheme in which a row was an artefact
    # of interval packing: rows meant nothing, an account could move rows
    # between renders, and there was no way to express the central distinction
    # between a seat and whoever is sitting in it.

    SEAT_COLUMNS = ["phase", "seat", "account_id", "from_step", "start_step", "to_step",
                    "exit_reason", "open", "row_label"]

    def get_seating(self) -> pd.DataFrame:
        """One row per tenancy: which account held which seat, and for how long.

        Ordered level → seat → time, which is the order the calendar draws.
        """
        last = max(int(self.current_step) - 1, 0)
        rows = []
        for item in self.seating.occupancies():
            start, end = item.span(last)
            if start > last or end < start:
                # Seated past the horizon: the pipeline runs one manage() pass
                # beyond the final step, so the account bought there never
                # trades. Drawing it would put a zero-width row on the calendar.
                continue
            rows.append({
                "phase": item.phase, "seat": int(item.seat),
                "account_id": int(item.account_id),
                "from_step": start, "start_step": int(item.start_step), "to_step": end,
                "exit_reason": item.exit_reason, "open": bool(item.open),
                "row_label": f"S{int(item.seat) + 1} · A{int(item.account_id)}",
            })
        return pd.DataFrame(rows, columns=self.SEAT_COLUMNS)

    CALENDAR_COLUMNS = ["phase", "seat", "account_id", "step", "action", "marker",
                        "rr", "pnl", "balance", "pct_of_target", "regime"]

    def get_calendar(self, window: tuple[int, int] | None = None) -> Dict[str, Any]:
        """Every occupied seat-step, ready to draw.

        A cell exists for each step an account held a seat -- trading or not --
        so a tenancy is a solid run rather than dots with holes between them.
        `action` says what happened that step; `marker` overlays the one-off
        events (lock, bin, promotion) *without* replacing the win/loss colour,
        because a lock only ever happens on a winner and a bin on a loser.

        `window` clips to `[lo, hi]` inclusive. It exists because the cell grain
        is one trade: a cell needs a few pixels, so a run longer than the
        readable width is scrolled rather than squashed.
        """
        seating = self.get_seating()
        frame = self._trade_frame()
        lo, hi = window if window else (0, max(int(self.steps) - 1, 0))

        # (account, step) -> the event, so each cell is one dict lookup rather
        # than a scan of the whole log.
        events: dict[tuple[int, int], Any] = {}
        if not frame.empty:
            for record in frame.itertuples():
                events[(int(record.account_id), int(record.step))] = record

        rows = []
        for tenancy in seating.itertuples():
            end = int(tenancy.to_step)
            # A seat reserved for an occupant that has not started yet is drawn
            # all the way to its scheduled start, even past the current trade.
            # That is a schedule, not a forecast -- the seat is taken and the
            # rung is fixed -- and it is what makes the ladder a visible
            # staircase from trade 0 instead of something you only see once it
            # has already happened.
            if tenancy.open:
                end = max(end, int(tenancy.start_step) - 1)
            for step in range(max(int(tenancy.from_step), lo), min(end, hi) + 1):
                record = events.get((int(tenancy.account_id), step))
                rows.append(self._calendar_cell(tenancy, step, record))

        cells = pd.DataFrame(rows, columns=self.CALENDAR_COLUMNS)
        seats = {phase: self.config.seats_for(phase) for phase in Phase.ORDER}
        # The last trade with anything on it -- including a seat reserved for a
        # rung that has not come up yet, which is a schedule and does count. The
        # chart windows to this rather than to the horizon, so a run that has
        # barely started is drawn at a size you can read.
        drawn_to = max(int(self.current_step) - 1, 0)
        if not seating.empty:
            drawn_to = max(drawn_to, int(seating["to_step"].max()),
                           int(seating["start_step"].max()) - 1)
        return {"cells": cells, "seating": seating, "seats": seats,
                "window": (int(lo), int(hi)), "drawn_to": int(drawn_to),
                "total_steps": int(self.steps), "current_step": int(self.current_step)}

    def _calendar_cell(self, tenancy, step: int, record) -> dict:
        """One seat-trade. `record` is None when the seat was held but silent."""
        action, marker = Action.READY, None
        rr = pnl = 0.0
        balance = float("nan")
        regime = ""

        if record is None:
            # Seated with nothing logged: either waiting for its rung on this
            # level's ladder, or passed and holding the seat until the level
            # above has room -- the guide's "backup ready".
            if step < int(tenancy.start_step):
                action = Action.PENDING
        else:
            regime = record.regime
            balance = float(record.raw_balance_after)
            if record.was_trade_taken:
                action = Action.WIN if record.win else Action.LOSS
                rr, pnl = float(record.rr), float(record.pnl)
            elif record.reason == Reason.REST:
                action = Action.REST
            else:
                action = Action.SKIP
            marker = Reason.MARKER.get(record.reason)

        pct = (self._pct_of_target(tenancy.phase, balance)
               if balance == balance else 0.0)  # NaN-safe
        return {"phase": tenancy.phase, "seat": int(tenancy.seat),
                "account_id": int(tenancy.account_id), "step": int(step),
                "action": action, "marker": marker, "rr": rr, "pnl": pnl,
                "balance": balance, "pct_of_target": pct, "regime": regime}

    def get_duty(self, step: int, phase: str = Phase.FUNDED) -> Dict[str, Any]:
        """Which seats of one level are on duty right now.

        The revolving-door health readout, and it answers for any level because
        every level rotates. At the shipped settings exactly one of five seats
        is resting at any moment; if this ever reports all-on or all-off, that
        level's rotation has collapsed and it is one account wearing several
        hats.
        """
        step = int(step)
        seats = self.config.seats_for(phase)
        on = sorted(self.seating.on_duty_seats(step, phase))
        # Occupancy AT THIS STEP, read from the tenancy history -- not from the
        # seating chart's live state, which by the end of a run has every seat
        # empty and would report the fleet as idle at every step.
        last = max(int(self.current_step) - 1, 0)
        occupied = {
            int(item.seat) for item in self.seating.occupancies()
            if item.phase == phase
            and item.span(last)[0] <= step <= item.span(last)[1]
        }
        return {"phase": phase, "seats": int(seats), "on_duty": on,
                "off_duty": [i for i in range(seats) if i not in set(on)],
                "occupied": sorted(occupied),
                "trading": sorted(set(on) & occupied),
                "resting": sorted(occupied - set(on))}

    # ------------------------------------------------------------------
    # Step cursor
    # ------------------------------------------------------------------
    SLICE_COLUMNS = ["account_id", "phase", "action", "pnl", "balance",
                     "pct_of_target", "rr", "regime"]

    def get_step_slice(self, step: int) -> pd.DataFrame:
        """Who was live at one step, and what they were doing.

        Drives the cursor highlight and its side rail. Everything except
        `pending` is read back out of the trade log -- 'rest' and 'skip' are
        logged explicitly, and 'waiting' is inferred from an account that traded
        both before and after this step but was silent during it (i.e. sitting
        in a buffer). `pending` comes from the accounts themselves, because an
        account waiting for its rung has no trade rows at that step at all.
        """
        frame = self._trade_frame()
        rows = []

        if not frame.empty:
            for record in frame[frame["step"] == step].itertuples():
                if record.was_trade_taken:
                    action = Action.TRADE
                elif record.reason == Reason.REST:
                    action = Action.REST
                else:
                    action = Action.SKIP
                rows.append({
                    "account_id": int(record.account_id), "phase": record.phase_at_trade,
                    "action": action, "pnl": float(record.pnl),
                    "balance": float(record.raw_balance_after),
                    "pct_of_target": self._pct_of_target(record.phase_at_trade,
                                                         float(record.raw_balance_after)),
                    "rr": float(record.rr), "regime": record.regime,
                })

            live = {row["account_id"] for row in rows}
            before = frame[frame["step"] < step]
            after = frame[frame["step"] > step]
            waiting = (set(before["account_id"]) - live) & set(after["account_id"])
            for account_id in sorted(waiting):
                last = before[before["account_id"] == account_id].iloc[-1]
                nxt = after[after["account_id"] == account_id].iloc[0]
                balance = float(last["balance_after"])
                rows.append({
                    "account_id": int(account_id), "phase": nxt["phase_at_trade"],
                    "action": Action.WAITING, "pnl": 0.0, "balance": balance,
                    "pct_of_target": self._pct_of_target(nxt["phase_at_trade"], balance),
                    "rr": 0.0, "regime": nxt["regime"],
                })

        # Waiting for a rung on the ladder. Read off the TENANCY holding this
        # step, not off the account: `start_step` on the account is re-dated on
        # every promotion, so an account laddering into Funded would otherwise
        # report itself as pending back through its whole evaluation life.
        balances = {int(a.account_id): float(a.starting_balance) for a in self.all_accounts()}
        for item in self._tenancies_at(step):
            if step >= int(item.start_step):
                continue
            rows.append({
                "account_id": int(item.account_id), "phase": item.phase,
                "action": Action.PENDING, "pnl": 0.0,
                "balance": balances.get(int(item.account_id), 0.0),
                "pct_of_target": 0.0, "rr": 0.0,
                "regime": f"starts at trade {int(item.start_step)}",
            })

        slice_frame = pd.DataFrame(rows, columns=self.SLICE_COLUMNS)
        if slice_frame.empty:
            return slice_frame
        order = {phase: i for i, phase in enumerate(Phase.ORDER)}
        slice_frame["_order"] = slice_frame["phase"].map(order).fillna(len(order))
        return (slice_frame.sort_values(["_order", "account_id"])
                .drop(columns="_order").reset_index(drop=True))

    # ------------------------------------------------------------------
    # The ladder
    # ------------------------------------------------------------------
    LADDER_COLUMNS = ["phase", "seat", "account_id", "seated_step", "start_step",
                      "first_trade_step", "rung_wait"]

    def get_ladder(self) -> pd.DataFrame:
        """Every entry to every level: seat taken, first trade, and the gap.

        The ladder is the one mechanism that makes two accounts different, since
        co-live accounts take the identical trade -- so it is worth being able to
        read it as numbers rather than only inferring it from a staircase on the
        calendar. One row per tenancy, ordered by level then by entry.
        """
        frame = self._trade_frame()
        taken: Dict[int, list] = {}
        if not frame.empty:
            traded = frame[frame["was_trade_taken"]]
            for account_id, steps in traded.groupby("account_id")["step"]:
                taken[int(account_id)] = sorted(int(s) for s in steps)

        rows = []
        for tenancy in self.get_seating().itertuples():
            account_id = int(tenancy.account_id)
            first = next((s for s in taken.get(account_id, [])
                          if tenancy.from_step <= s <= tenancy.to_step), None)
            rows.append({
                "phase": tenancy.phase, "seat": int(tenancy.seat), "account_id": account_id,
                "seated_step": int(tenancy.from_step),
                "start_step": int(tenancy.start_step),
                "first_trade_step": first,
                "rung_wait": int(tenancy.start_step) - int(tenancy.from_step),
            })
        ladder = pd.DataFrame(rows, columns=self.LADDER_COLUMNS)
        if ladder.empty:
            return ladder
        order = {phase: i for i, phase in enumerate(Phase.ORDER)}
        ladder["_order"] = ladder["phase"].map(order).fillna(len(order))
        return (ladder.sort_values(["_order", "seated_step", "account_id"])
                .drop(columns="_order").reset_index(drop=True))

    def _tenancies_at(self, step: int) -> list:
        """Every seat tenancy that covers `step`, schedule included."""
        last = max(int(self.current_step) - 1, 0)
        out = []
        for item in self.seating.occupancies():
            start, end = item.span(last)
            # An open tenancy runs at least to its scheduled start: the seat is
            # taken while its occupant waits for its rung.
            end = max(end, int(item.start_step) - 1) if item.open else end
            if start <= step <= end:
                out.append(item)
        return out

    # ------------------------------------------------------------------
    # Per-account and correlation
    # ------------------------------------------------------------------
    def get_account_trace(self, account_id: int) -> Dict[str, Any]:
        """Everything about one account: trades, transitions, balance path, window."""
        frame = self._trade_frame()
        account = next((a for a in self.all_accounts() if a.account_id == account_id), None)
        if frame.empty or account is None:
            # Slice from the (correctly-columned) frame rather than returning a
            # bare DataFrame -- callers select columns and would KeyError.
            blank = frame.iloc[0:0]
            return {"account": account, "trades": blank, "taken": blank,
                    "transitions": blank, "payouts": blank, "stream_window": (0, 0)}
        trades = frame[frame["account_id"] == account_id].sort_values("step")
        taken = trades[trades["was_trade_taken"]]
        transitions = trades[trades["reason"].isin(Reason.TRANSITIONS)]
        payouts = trades[trades["locked_payout"] > 0]
        window = ((int(trades["stream_index"].min()), int(trades["stream_index"].max()))
                  if not trades.empty else (0, 0))
        return {"account": account, "trades": trades, "taken": taken,
                "transitions": transitions, "payouts": payouts, "stream_window": window}

    def get_correlation_matrix(self) -> pd.DataFrame:
        """Pairwise correlation of per-step returns between accounts."""
        frame = self._trade_frame()
        if frame.empty:
            return pd.DataFrame()
        taken = frame[frame["was_trade_taken"]]
        if taken.empty:
            return pd.DataFrame()
        returns = taken.assign(
            ret=taken["pnl"] / taken["balance_before"].replace(0.0, np.nan)
        ).pivot_table(index="step", columns="account_id", values="ret", aggfunc="mean")
        usable = returns.loc[:, returns.notna().sum() >= 5]
        if usable.shape[1] < 2:
            return pd.DataFrame()
        return usable.corr(min_periods=5)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------
    def get_diagnostics(self) -> Dict[str, Any]:
        """Measures whether the Revolving Door is actually diversifying.

        Two numbers, doing two different jobs:

        `avg_pairwise_correlation` is the mean Pearson correlation of per-step
        returns across accounts that traded together. Under the current model
        this is expected to be ~1.0 and is NOT a diversification measure -- one
        trader placing one trade gives every co-live account the same result, so
        agreement on shared steps is structural. Treat it as an invariant check:
        if it drops well below 1.0, something has broken "one trader, one trade".

        `avg_lifetime_overlap` is the real measure. For each pair of accounts it
        is the share of the shorter account's trading life spent trading
        alongside the other. 0 means the fleet genuinely revolves; 1 means they
        are the same account N times over. `effective_accounts` derives from it.
        """
        out = {
            "avg_pairwise_correlation": float("nan"),
            "effective_accounts": float("nan"),
            "compared_accounts": 0,
            "avg_concurrent_accounts": 0.0,
            "avg_lifetime_overlap": float("nan"),
            "stagger_trades": self.stagger,
            "realized_r_per_trade": float("nan"),
            "realized_win_rate": float("nan"),
            "trades_taken": 0,
            "trades_skipped": 0,
            "trades_rested": 0,
            "overlapping_steps": 0,
        }
        if not self.trade_events:
            return out

        frame = pd.DataFrame([event.__dict__ for event in self.trade_events])
        taken = frame[frame["was_trade_taken"]]
        if not taken.empty:
            # Every account trading on the same step takes the same trade, so
            # this is the single best predictor of fleet correlation.
            out["avg_concurrent_accounts"] = float(
                taken.groupby("step")["account_id"].nunique().mean())
        out["trades_taken"] = int(len(taken))
        out["trades_skipped"] = int((frame["reason"] == Reason.SKIPPED).sum())
        out["trades_rested"] = int((frame["reason"] == Reason.REST).sum())

        if not taken.empty:
            realized_r = (taken["pnl"] / taken["risk_amount"].replace(0.0, np.nan)).dropna()
            if not realized_r.empty:
                out["realized_r_per_trade"] = float(realized_r.mean())
            out["realized_win_rate"] = float(taken["win"].mean())

        # --- The diversification measure ---------------------------------
        # Computed FIRST and unconditionally. It is the headline number and it
        # needs none of the correlation machinery below -- gating it behind
        # those early returns is how it silently went n/a.
        #
        # Two trades is enough for an intersection ratio to mean something: this
        # is not a correlation and does not need correlation's sample size. At
        # the old threshold of 5, a fleet that blew up together after four
        # trades reported "0% overlap" -- the opposite of what happened.
        active = taken.groupby("account_id")["step"].apply(set)
        ids = [account_id for account_id, steps in active.items() if len(steps) >= 2]
        n = len(ids)
        out["compared_accounts"] = n
        if n >= 2:
            overlaps = []
            for i in range(n):
                for j in range(i + 1, n):
                    a, b = active[ids[i]], active[ids[j]]
                    shorter = min(len(a), len(b))
                    overlaps.append(len(a & b) / shorter if shorter else 0.0)
            avg_overlap = float(np.mean(overlaps)) if overlaps else 0.0
            out["avg_lifetime_overlap"] = avg_overlap
            denominator = 1.0 + (n - 1) * avg_overlap
            effective = n / denominator if denominator > 1e-9 else float(n)
            out["effective_accounts"] = float(min(max(effective, 1.0), float(n)))
        else:
            # Fewer than two comparable accounts: overlap is undefined, not
            # zero. Reporting 0.0 here would read as "perfectly diversified".
            out["avg_lifetime_overlap"] = float("nan")
            out["effective_accounts"] = float(n) if n else float("nan")

        # --- The invariant check ------------------------------------------
        returns = taken.assign(
            ret=taken["pnl"] / taken["balance_before"].replace(0.0, np.nan)
        ).pivot_table(index="step", columns="account_id", values="ret", aggfunc="mean")
        out["overlapping_steps"] = int((returns.notna().sum(axis=1) > 1).sum())

        usable = returns.loc[:, returns.notna().sum() >= 5]
        if usable.shape[1] >= 2:
            corr = usable.corr(min_periods=5)
            mask = np.triu(np.ones(corr.shape, dtype=bool), k=1)
            pairs = corr.to_numpy()[mask]
            pairs = pairs[~np.isnan(pairs)]
            if pairs.size:
                out["avg_pairwise_correlation"] = float(pairs.mean())
        return out

    def get_state(self) -> Dict[str, Any]:
        """Headline numbers and raw event lists for the dashboard."""
        return {
            "current_step": self.current_step,
            "total_steps": self.steps,
            "bankroll": self.bankroll,
            "locked_payout_total": self.locked_payout_total,
            "net_equity": self.bankroll + self.locked_payout_total,
            "accounts": self.all_accounts(),
            "p2_waiting_count": len(self.p2_waiting),
            "funded_waiting_count": len(self.funded_waiting),
            "trade_events": self.trade_events,
            "equity_events": self.equity_events,
            "cash_events": self.cash_events,
            "stagger_trades": self.stagger,
        }
