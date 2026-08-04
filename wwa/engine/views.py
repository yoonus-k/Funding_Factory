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
    # The deployment ladder
    # ------------------------------------------------------------------
    RAIL_COLUMNS = ["account_id", "phase", "purchased_step", "scheduled_start",
                    "start", "end", "wait", "started", "lane"]

    def get_pending(self) -> pd.DataFrame:
        """Accounts bought but not yet started -- the deployment ladder itself.

        The opening batch pays all its fees at step 0 and then starts one
        account every `stagger` steps. Without this, the first 25 steps of a run
        show a single account and the ladder is invisible until it has already
        happened. Each row is the shelf time between purchase and first trade.
        """
        rows = []
        for account in sorted(self.all_accounts(), key=lambda a: a.account_id):
            if account.start_step <= account.purchased_step:
                continue
            rows.append({
                "account_id": int(account.account_id),
                "phase": Phase.EVAL1,
                "purchased_step": int(account.purchased_step),
                "scheduled_start": int(account.start_step),
                "start": int(account.purchased_step),
                "end": int(account.start_step) - 1,
                "wait": int(account.wait_steps),
                "started": bool(account.trade_count > 0),
                "lane": 0,
            })
        return pd.DataFrame(rows, columns=self.RAIL_COLUMNS)

    # ------------------------------------------------------------------
    # Tier grid
    # ------------------------------------------------------------------
    @staticmethod
    def _pack_lanes(spans: list[tuple[int, int]], pad: int) -> list[int]:
        """Greedy first-fit lane assignment for non-overlapping intervals.

        Fed spans sorted by start, first-fit is what turns a staggered
        deployment into a cascade: each later account finds every earlier lane
        still busy and drops to a new one. A band's height is therefore how
        parallel that stage actually is.
        """
        lane_end: list[int] = []
        lanes: list[int] = []
        for start, end in spans:
            lane = next((i for i, last in enumerate(lane_end) if start > last + pad), None)
            if lane is None:
                lane = len(lane_end)
                lane_end.append(start - 1)
            lane_end[lane] = end
            lanes.append(lane)
        return lanes

    def _pack_band(self, part: pd.DataFrame, rails: pd.DataFrame,
                   pad: int) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Assign lanes within one band, keeping an account's rail beside its box.

        A rail is the wait between buying an account and starting it. It shares
        a lane with that account's first box, so the eye follows one horizontal
        line from purchase through to trading. Accounts still waiting have a
        rail and no box yet; they get a lane of their own.
        """
        part = part.sort_values(["start", "account_id"]).copy()
        rail_start = dict(zip(rails["account_id"], rails["start"])) if not rails.empty else {}

        units: list[dict] = []
        first_seen: set[int] = set()
        for position, box in enumerate(part.itertuples()):
            start = int(box.start)
            if box.account_id in rail_start and box.account_id not in first_seen:
                start = min(start, int(rail_start[box.account_id]))
                first_seen.add(int(box.account_id))
            units.append({"kind": "box", "position": position,
                          "account_id": int(box.account_id),
                          "start": start, "end": int(box.end)})
        if not rails.empty:
            for rail in rails.itertuples():
                if int(rail.account_id) not in first_seen:
                    units.append({"kind": "rail", "position": -1,
                                  "account_id": int(rail.account_id),
                                  "start": int(rail.start), "end": int(rail.end)})

        units.sort(key=lambda unit: (unit["start"], unit["account_id"]))
        assigned = self._pack_lanes([(unit["start"], unit["end"]) for unit in units], pad)

        box_lane = [0] * len(part)
        account_lane: dict[int, int] = {}
        for unit, lane in zip(units, assigned):
            account_lane.setdefault(unit["account_id"], lane)
            if unit["kind"] == "box":
                box_lane[unit["position"]] = lane
        part["lane"] = box_lane
        if not rails.empty:
            rails = rails.copy()
            rails["lane"] = [account_lane.get(int(a), 0) for a in rails["account_id"]]
        return part, rails

    def get_tier_grid(self, gap_threshold: int | None = None, pad: int = 2,
                      max_lanes_per_band: int = 12) -> Dict[str, Any]:
        """Everything the tier grid draws.

        `boxes` are stints of active trading, `cells` are the individual
        account-steps inside them, and `rails` are the scheduled waits before an
        account's first trade. An account that progresses appears as a new box
        in the band below, so you watch it fall down the page.

        `total_steps` is the configured horizon, not the steps run so far: the
        x-axis spans the whole planned run from the first step, so stepping
        through fills a fixed canvas instead of stretching two cells across it.
        """
        blocks = self.get_activity_blocks(gap_threshold=gap_threshold)
        rails = self.get_pending()
        lanes = {tier: 0 for tier in Phase.ORDER}
        overflow = {tier: 0 for tier in Phase.ORDER}

        parts, rail_parts = [], []
        for tier in Phase.ORDER:
            part = (blocks[blocks["phase"] == tier] if not blocks.empty
                    else pd.DataFrame(columns=self.BLOCK_COLUMNS))
            tier_rails = rails[rails["phase"] == tier] if not rails.empty else rails
            if part.empty and tier_rails.empty:
                continue

            part, tier_rails = self._pack_band(part, tier_rails, pad)
            used = list(part["lane"]) + list(tier_rails["lane"] if not tier_rails.empty else [])
            lanes[tier] = int(max(used)) + 1 if used else 0
            overflow[tier] = int((part["lane"] >= max_lanes_per_band).sum())
            if not tier_rails.empty:
                overflow[tier] += int((tier_rails["lane"] >= max_lanes_per_band).sum())
                rail_parts.append(tier_rails[tier_rails["lane"] < max_lanes_per_band])
            if not part.empty:
                parts.append(part[part["lane"] < max_lanes_per_band])
            lanes[tier] = min(lanes[tier], max_lanes_per_band)

        boxes = (pd.concat(parts, ignore_index=True) if parts
                 else pd.DataFrame(columns=self.BLOCK_COLUMNS + ["lane"]))
        drawn_rails = (pd.concat(rail_parts, ignore_index=True) if rail_parts
                       else pd.DataFrame(columns=self.RAIL_COLUMNS))

        # Stable identity for each box, so cells can name the box they belong to
        # instead of the chart re-deriving it from overlapping step ranges.
        boxes["box_id"] = range(len(boxes))
        boxes["pct_of_target"] = [
            self._pct_of_target(phase, balance)
            for phase, balance in zip(boxes["phase"], boxes["balance_end"])
        ]
        if boxes.empty:
            boxes["win_rate"] = pd.Series(dtype=float)
        else:
            boxes["win_rate"] = boxes["wins"] / boxes["trades"].where(boxes["trades"] > 0, 1)

        return {"boxes": boxes, "cells": self._grid_cells(boxes), "rails": drawn_rails,
                "lanes": lanes, "overflow": overflow,
                "max_lanes_per_band": max_lanes_per_band,
                "total_steps": int(self.steps), "current_step": int(self.current_step)}

    CELL_COLUMNS = ["box_id", "account_id", "phase", "lane", "step", "action", "rr",
                    "pnl", "balance", "pct_of_target", "regime"]

    def _grid_cells(self, boxes: pd.DataFrame) -> pd.DataFrame:
        """One row per account-step inside a box -- the atoms of the grid.

        Every step an account spent in a box becomes a cell, including the rests
        and skips *between* its trades, so a box is a solid run of cells rather
        than a bar with dots floating in it. Events outside any box are the gaps
        and are deliberately left out.
        """
        frame = self._trade_frame()
        empty = pd.DataFrame(columns=self.CELL_COLUMNS)
        if frame.empty or boxes.empty:
            return empty

        spans: dict[int, list[tuple]] = {}
        for box in boxes.itertuples():
            spans.setdefault(box.account_id, []).append(
                (box.start, box.end, box.phase, box.lane, box.box_id))

        rows = []
        for record in frame.itertuples():
            for start, end, phase, lane, box_id in spans.get(record.account_id, ()):
                if start <= record.step <= end and record.phase_at_trade == phase:
                    if record.was_trade_taken:
                        action = Action.WIN if record.win else Action.LOSS
                    elif record.reason == Reason.REST:
                        action = Action.REST
                    else:
                        action = Action.SKIP
                    balance = float(record.raw_balance_after)
                    rows.append({
                        "box_id": int(box_id), "account_id": int(record.account_id),
                        "phase": phase, "lane": int(lane), "step": int(record.step),
                        "action": action, "rr": float(record.rr),
                        "pnl": float(record.pnl), "balance": balance,
                        "pct_of_target": self._pct_of_target(phase, balance),
                        "regime": record.regime,
                    })
                    break
        return pd.DataFrame(rows, columns=self.CELL_COLUMNS)

    # ------------------------------------------------------------------
    # Step cursor
    # ------------------------------------------------------------------
    SLICE_COLUMNS = ["account_id", "tier", "action", "pnl", "balance",
                     "pct_of_target", "rr", "regime"]

    def get_step_slice(self, step: int) -> pd.DataFrame:
        """Who was live at one step, and what they were doing.

        Drives the cursor highlight and its side rail. Everything except
        `pending` is read back out of the trade log -- 'rest' and 'skip' are
        logged explicitly, and 'waiting' is inferred from an account that traded
        both before and after this step but was silent during it (i.e. sitting
        in a buffer). `pending` comes from the accounts themselves, because a
        bought-but-not-started account has no trade rows at all yet.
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
                    "account_id": int(record.account_id), "tier": record.phase_at_trade,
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
                    "account_id": int(account_id), "tier": nxt["phase_at_trade"],
                    "action": Action.WAITING, "pnl": 0.0, "balance": balance,
                    "pct_of_target": self._pct_of_target(nxt["phase_at_trade"], balance),
                    "rr": 0.0, "regime": nxt["regime"],
                })

        for account in self.all_accounts():
            if account.purchased_step <= step < account.start_step:
                rows.append({
                    "account_id": int(account.account_id), "tier": Phase.EVAL1,
                    "action": Action.PENDING, "pnl": 0.0,
                    "balance": float(account.starting_balance),
                    "pct_of_target": 0.0, "rr": 0.0,
                    "regime": f"starts at step {account.start_step}",
                })

        slice_frame = pd.DataFrame(rows, columns=self.SLICE_COLUMNS)
        if slice_frame.empty:
            return slice_frame
        order = {tier: i for i, tier in enumerate(Phase.ORDER)}
        slice_frame["_order"] = slice_frame["tier"].map(order).fillna(len(order))
        return (slice_frame.sort_values(["_order", "account_id"])
                .drop(columns="_order").reset_index(drop=True))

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
