"""Durable run ledger for the the reference architecture system.

This is a store at the *boundary*, not the simulation's working set. The engine
computes in memory (pandas over ~10k events beats a round trip through SQL);
a finished run is then persisted here in one transaction.

Why it exists at all, in order of value:

  1. One schema for simulated and live rows. `run.source` is 'sim' or 'live',
     and the same charts render either. That is the point of the whole file --
     when a real fleet starts writing here, nothing downstream changes.
  2. Run history. Without this, every Streamlit rerun destroys the last run.
  3. Reproducibility: config + seed + every event in one portable file.
  4. An audit trail, which stops being optional once real money is involved.

Column definitions are generated from the engine's own dataclasses, so the
tables cannot drift away from the model. Adding a field to `TradeEvent` changes
the DDL automatically -- and bumps the stored schema version, which is what
tells an older file it needs a migration.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from dataclasses import MISSING, asdict, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from tradesync.engine.seating import SeatingChart
from tradesync.engine.simulator import Simulator
from tradesync.models.account import AccountState
from tradesync.models.config import SimulationConfig
from tradesync.models.enums import Source
from tradesync.models.events import CashEvent, EquityEvent, TradeEvent
from tradesync.models.slot import Occupancy

# Schema history:
#   v2  AccountState.stream_offset -> rotation_offset. The old column held a
#       per-account offset into the trade stream, which the model no longer has:
#       every account live on a step now takes that step's trade. v1 values are
#       not comparable to v2 ones, so the migration renames the column and
#       leaves the numbers -- meaningless for old runs but structurally valid.
#   v3  AccountState.purchased_step added. Separating purchase from first trade
#       is what makes the deployment ladder representable. Old runs default to
#       0, which is right for the opening batch and wrong (harmlessly) for
#       replacements, whose rail then reads as a wait from step 0.
#   v4  Seats. AccountState.seat, plus an `occupancy` table recording which
#       account held which seat and when. The rotation calendar draws one row
#       per seat, and a seat's history across levels cannot be recovered from
#       the trade log, so it is persisted rather than re-derived. Runs stored
#       before v4 have no occupancy rows and render with an empty calendar --
#       their trade log, funnel and equity views are unaffected.
#   v5  `occupancy.tier` -> `occupancy.phase` (a pure rename: there are no
#       tiers, only the three levels the rest of the model already names with
#       `Phase`), plus `occupancy.start_step` -- when a tenancy is scheduled to
#       take its first trade, which is one ladder rung after the seat is taken.
#       It has to live on the tenancy because an account is re-dated on every
#       promotion. Runs stored before v5 default it to `from_step`, i.e. no
#       ladder, which is what those runs actually did outside P1.
#   v6  The firm rules the live system found (Phase 6):
#       `AccountState.day_start_balance`, `last_trade_day` and `trading_days`.
#       All three default to a value that means "this rule was never on", which
#       is exactly what was true of every run stored before v6.
SCHEMA_VERSION = 6
# Overridable so tests and throwaway experiments don't write into the repo copy.
#
# **IT LOOKS FOR THE CHECKOUT RATHER THAN COUNTING UP TO IT**, because the two
# layouts this file lives in are not the same depth. In the repository it is
# `src/tradesync/store/`, three levels under the root; on the control host the
# package is deployed FLAT at `/opt/tradesync/tradesync/store/`, two. A literal
# `parents[n]` is therefore wrong in one of them whichever n is chosen -- it
# was `parents[2]`, right until the src/ move, and then it pointed at
# `src/simulator.db`: a new empty ledger beside the code, with every stored run
# still in the real file at the root and nothing saying so.
#
# `pyproject.toml` marks a checkout and is absent from the deployed tree, so
# off a checkout this falls back to the working directory -- which is where a
# throwaway run should land anyway, and the VPS never writes a run ledger.
def _ledger_home(start: Path) -> Path:
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return Path.cwd()


DEFAULT_DB = Path(os.environ.get("TRADESYNC_SIM_DB")
                  or _ledger_home(Path(__file__).resolve().parent) / "simulator.db")

_SQL_TYPE = {bool: "INTEGER", int: "INTEGER", float: "REAL", str: "TEXT"}


def _columns(dataclass_type) -> list[tuple[str, str]]:
    """(name, sql type) for every field, in declaration order."""
    out = []
    for field in fields(dataclass_type):
        kind = field.type if not isinstance(field.type, str) else {
            "bool": bool, "int": int, "float": float, "str": str,
        }.get(field.type, str)
        out.append((field.name, _SQL_TYPE.get(kind, "TEXT")))
    return out


def _table_ddl(name: str, dataclass_type, extra: Iterable[str], constraints: Iterable[str]) -> str:
    body = [f"  {col} {sql}" for col, sql in _columns(dataclass_type)]
    return (f"CREATE TABLE IF NOT EXISTS {name} (\n"
            + ",\n".join(list(extra) + body + list(constraints)) + "\n);")


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS run (
  run_id      TEXT PRIMARY KEY,
  created_at  TEXT NOT NULL,
  source      TEXT NOT NULL CHECK (source IN ('sim','live')),
  label       TEXT,
  seed        INTEGER,
  config_json TEXT NOT NULL,
  steps       INTEGER,
  status      TEXT NOT NULL CHECK (status IN ('running','complete','aborted'))
);""",
    # `ts` is nullable and unused by the simulator, which thinks in ordinal
    # steps. A live feed has real timestamps; adding the column now costs
    # nothing and avoids a migration on the day it matters.
    _table_ddl("account", AccountState,
               extra=["  run_id TEXT NOT NULL", "  external_ref TEXT"],
               constraints=["  PRIMARY KEY (run_id, account_id)",
                            "  FOREIGN KEY (run_id) REFERENCES run(run_id) ON DELETE CASCADE"]),
    _table_ddl("trade_event", TradeEvent,
               extra=["  run_id TEXT NOT NULL", "  seq INTEGER NOT NULL", "  ts TEXT"],
               constraints=["  PRIMARY KEY (run_id, seq)",
                            "  FOREIGN KEY (run_id) REFERENCES run(run_id) ON DELETE CASCADE"]),
    _table_ddl("cash_event", CashEvent,
               extra=["  run_id TEXT NOT NULL", "  seq INTEGER NOT NULL", "  ts TEXT"],
               constraints=["  PRIMARY KEY (run_id, seq)",
                            "  FOREIGN KEY (run_id) REFERENCES run(run_id) ON DELETE CASCADE"]),
    _table_ddl("equity_event", EquityEvent,
               extra=["  run_id TEXT NOT NULL", "  seq INTEGER NOT NULL", "  ts TEXT"],
               constraints=["  PRIMARY KEY (run_id, seq)",
                            "  FOREIGN KEY (run_id) REFERENCES run(run_id) ON DELETE CASCADE"]),
    # One row per tenancy of one seat. `seq` preserves the order the seating
    # chart hands them out, so a reloaded run redraws identically.
    """CREATE TABLE IF NOT EXISTS occupancy (
  run_id      TEXT NOT NULL,
  seq         INTEGER NOT NULL,
  phase       TEXT NOT NULL,
  seat        INTEGER NOT NULL,
  account_id  INTEGER NOT NULL,
  from_step   INTEGER NOT NULL,
  start_step  INTEGER NOT NULL DEFAULT 0,
  to_step     INTEGER,
  exit_reason TEXT,
  PRIMARY KEY (run_id, seq),
  FOREIGN KEY (run_id) REFERENCES run(run_id) ON DELETE CASCADE
);""",
    """CREATE TABLE IF NOT EXISTS run_metric (
  run_id TEXT NOT NULL,
  name   TEXT NOT NULL,
  value  REAL,
  PRIMARY KEY (run_id, name),
  FOREIGN KEY (run_id) REFERENCES run(run_id) ON DELETE CASCADE
);""",
    "CREATE INDEX IF NOT EXISTS ix_trade_run_step ON trade_event(run_id, step);",
    "CREATE INDEX IF NOT EXISTS ix_trade_run_account ON trade_event(run_id, account_id, step);",
    "CREATE INDEX IF NOT EXISTS ix_run_created ON run(created_at DESC);",
]


class SchemaVersionError(RuntimeError):
    """The file on disk was written by a different schema than this code."""


class RunView(Simulator):
    """A run read back from the store.

    Subclasses the simulator on purpose: every `get_*` derivation then works on
    a loaded run *exactly* as it does on a live one, with no second
    implementation to drift. What it deliberately cannot do is advance -- there
    is no market stream and no RNG behind it, so `step()` and `run_all()` raise.
    """

    # Duck-typed rather than isinstance-checked: under some entry points the
    # engine module can be loaded twice, and an isinstance guard would then
    # quietly report False for a genuine RunView.
    read_only = True

    def __init__(self, config: SimulationConfig, meta: dict,
                 accounts: list[AccountState], trade_events: list[TradeEvent],
                 cash_events: list[CashEvent], equity_events: list[EquityEvent],
                 occupancies: list[Occupancy] | None = None):
        # Intentionally does not call super().__init__: that would build a
        # market stream and re-seed an RNG for a run that is already finished.
        self.config = config
        self.meta = meta
        self.accounts = accounts
        self.p2_waiting = []
        self.funded_waiting = []
        self.trade_events = trade_events
        self.cash_events = cash_events
        self.equity_events = equity_events

        self.steps = int(meta.get("steps") or 0)
        self.current_step = self.steps
        # `stagger` is a property on the simulator, reading config -- nothing to
        # restore.
        self.stream_length = max(self.steps, 1)
        # No market and no pipeline: this run already happened. Every derivation
        # in DerivedViews works off the stored accounts and events alone.
        self.market = None
        self.pipeline = None
        # The seating chart IS restored: the calendar draws one row per seat and
        # a seat's history across levels cannot be recovered from the trade log,
        # so it is stored and replayed rather than re-derived.
        self.seating = SeatingChart(config)
        self.seating.restore(occupancies or [])
        self.market_stream = []
        self.regimes = []
        self.next_account_id = (max((a.account_id for a in accounts), default=-1)) + 1
        self.bankroll = float(cash_events[-1].bankroll) if cash_events else float(config.initial_fee_bankroll)
        self.locked_payout_total = float(sum(e.locked_payout for e in trade_events))

        self._trade_frame_cache = None
        self._trade_frame_len = -1

    def step(self) -> bool:
        raise NotImplementedError("A stored run is read-only; load it, don't advance it.")

    def run_all(self):
        raise NotImplementedError("A stored run is read-only; load it, don't advance it.")


class RunStore:
    """SQLite-backed run ledger. One file, WAL mode, no server."""

    def __init__(self, path: str | Path = DEFAULT_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    # -- connection -----------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    # Ordered, idempotent upgrades keyed by the version they produce.
    MIGRATIONS = {
        2: ["ALTER TABLE account RENAME COLUMN stream_offset TO rotation_offset;"],
        3: ["ALTER TABLE account ADD COLUMN purchased_step INTEGER NOT NULL DEFAULT 0;"],
        # -1 = "never seated", which is the honest value for a run recorded
        # before seats existed. It is not 0: seat 0 is a real seat.
        4: ["ALTER TABLE account ADD COLUMN seat INTEGER NOT NULL DEFAULT -1;",
            """CREATE TABLE IF NOT EXISTS occupancy (
  run_id      TEXT NOT NULL,
  seq         INTEGER NOT NULL,
  tier        TEXT NOT NULL,
  seat        INTEGER NOT NULL,
  account_id  INTEGER NOT NULL,
  from_step   INTEGER NOT NULL,
  to_step     INTEGER,
  exit_reason TEXT,
  PRIMARY KEY (run_id, seq),
  FOREIGN KEY (run_id) REFERENCES run(run_id) ON DELETE CASCADE
);"""],
        # The rename is pure -- the values were already Phase constants, only
        # the column called them tiers. `start_step` defaults to 0 and is then
        # backfilled to `from_step`: a pre-v5 run laddered nothing after P1, so
        # "scheduled to start the moment it was seated" is what actually
        # happened, and leaving it at 0 would draw every old tenancy as a
        # reserved block back to trade 0.
        6: ["ALTER TABLE account ADD COLUMN day_start_balance REAL NOT NULL DEFAULT 0;",
            # -1 = "has never traded a day", which is what a pre-v6 run means:
            # no daily rule existed, so no day was ever opened.
            "ALTER TABLE account ADD COLUMN last_trade_day INTEGER NOT NULL DEFAULT -1;",
            "ALTER TABLE account ADD COLUMN trading_days INTEGER NOT NULL DEFAULT 0;"],
        5: ["ALTER TABLE occupancy RENAME COLUMN tier TO phase;",
            "ALTER TABLE occupancy ADD COLUMN start_step INTEGER NOT NULL DEFAULT 0;",
            "UPDATE occupancy SET start_step = from_step;"],
    }

    def _migrate(self):
        with self._connect() as conn:
            version = conn.execute("PRAGMA user_version;").fetchone()[0]
            if version == 0:
                for statement in SCHEMA:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION};")
                return
            while version < SCHEMA_VERSION:
                target = version + 1
                if target not in self.MIGRATIONS:
                    raise SchemaVersionError(
                        f"{self.path} is schema v{version} and no migration to v{target} exists."
                    )
                for statement in self.MIGRATIONS[target]:
                    try:
                        conn.execute(statement)
                    except sqlite3.OperationalError as error:
                        # `ALTER TABLE ... ADD COLUMN` is the one migration verb
                        # SQLite gives no IF NOT EXISTS spelling for, and the
                        # column DDL here is generated from the dataclass -- so a
                        # file created by this build and then stamped to an older
                        # version already has it. Swallowing this is also what
                        # makes a migration interrupted between statements
                        # re-runnable instead of wedging the file on restart.
                        if "duplicate column name" not in str(error):
                            raise
                version = target
                conn.execute(f"PRAGMA user_version={version};")
            if version != SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"{self.path} is schema v{version}, this code writes v{SCHEMA_VERSION}. "
                    "Add a migration rather than writing mixed-shape rows into it."
                )

    # -- write ----------------------------------------------------------
    def save_run(self, sim: Simulator, label: str | None = None,
                 source: str = Source.SIM, metrics: dict[str, float] | None = None) -> str:
        """Persist a whole run in one transaction. Returns the new run_id."""
        run_id = str(uuid.uuid4())
        config_json = json.dumps(asdict(sim.config), default=str)
        status = "complete" if sim.current_step >= sim.steps else "running"

        def rows(records, dataclass_type, with_seq=True):
            names = [name for name, _ in _columns(dataclass_type)]
            for index, record in enumerate(records):
                values = [getattr(record, name) for name in names]
                yield ([run_id, index, None] if with_seq else [run_id, None]) + values

        with self._connect() as conn:
            conn.execute(
                "INSERT INTO run (run_id, created_at, source, label, seed, config_json, steps, status) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (run_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), source,
                 label, int(sim.config.seed), config_json, int(sim.steps), status),
            )
            for table, records, dataclass_type, with_seq in [
                ("account", sim.all_accounts(), AccountState, False),
                ("trade_event", sim.trade_events, TradeEvent, True),
                ("cash_event", sim.cash_events, CashEvent, True),
                ("equity_event", sim.equity_events, EquityEvent, True),
            ]:
                names = [name for name, _ in _columns(dataclass_type)]
                lead = ["run_id", "seq", "ts"] if with_seq else ["run_id", "external_ref"]
                placeholders = ",".join("?" * (len(lead) + len(names)))
                conn.executemany(
                    f"INSERT INTO {table} ({','.join(lead + names)}) VALUES ({placeholders})",
                    rows(records, dataclass_type, with_seq),
                )
            conn.executemany(
                "INSERT INTO occupancy (run_id, seq, phase, seat, account_id, from_step, "
                "start_step, to_step, exit_reason) VALUES (?,?,?,?,?,?,?,?,?)",
                [(run_id, seq, item.phase, int(item.seat), int(item.account_id),
                  int(item.from_step), int(item.start_step),
                  None if item.to_step is None else int(item.to_step), item.exit_reason)
                 for seq, item in enumerate(sim.seating.occupancies())],
            )
            if metrics:
                conn.executemany(
                    "INSERT OR REPLACE INTO run_metric (run_id, name, value) VALUES (?,?,?)",
                    [(run_id, str(name), float(value)) for name, value in metrics.items()
                     if value is not None and pd.notna(value)],
                )
        return run_id

    # -- read -----------------------------------------------------------
    def list_runs(self, source: str | None = None, limit: int = 50) -> pd.DataFrame:
        query = ("SELECT r.run_id, r.created_at, r.source, r.label, r.seed, r.steps, r.status, "
                 "(SELECT COUNT(*) FROM trade_event t WHERE t.run_id = r.run_id) AS events, "
                 "(SELECT COUNT(*) FROM account a WHERE a.run_id = r.run_id) AS accounts "
                 "FROM run r")
        params: list[Any] = []
        if source:
            query += " WHERE r.source = ?"
            params.append(source)
        query += " ORDER BY r.created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            return pd.read_sql_query(query, conn, params=params)

    def load_run(self, run_id: str) -> RunView:
        with self._connect() as conn:
            meta = conn.execute("SELECT * FROM run WHERE run_id = ?", (run_id,)).fetchone()
            if meta is None:
                raise KeyError(f"no run {run_id!r} in {self.path}")
            meta = dict(meta)

            def read(table, dataclass_type, order):
                names = [name for name, _ in _columns(dataclass_type)]
                cursor = conn.execute(
                    f"SELECT {','.join(names)} FROM {table} WHERE run_id = ? ORDER BY {order}", (run_id,))
                casts = {field.name: field for field in fields(dataclass_type)}
                out = []
                for row in cursor:
                    values = dict(zip(names, row))
                    for name, field in casts.items():
                        if field.type in ("bool", bool):
                            values[name] = bool(values[name])
                    out.append(dataclass_type(**values))
                return out

            accounts = read("account", AccountState, "account_id")
            trades = read("trade_event", TradeEvent, "seq")
            cash = read("cash_event", CashEvent, "seq")
            equity = read("equity_event", EquityEvent, "seq")
            occupancies = [
                Occupancy(account_id=int(row["account_id"]), phase=row["phase"],
                          seat=int(row["seat"]), from_step=int(row["from_step"]),
                          start_step=int(row["start_step"]),
                          to_step=None if row["to_step"] is None else int(row["to_step"]),
                          exit_reason=row["exit_reason"])
                for row in conn.execute(
                    "SELECT * FROM occupancy WHERE run_id = ? ORDER BY seq", (run_id,))
            ]

        config, unknown = self._config_from_json(meta["config_json"])
        meta["unknown_config_fields"] = unknown
        return RunView(config, meta, accounts, trades, cash, equity, occupancies)

    @staticmethod
    def _config_from_json(config_json: str) -> tuple[SimulationConfig, list[str]]:
        """Rebuild a config, tolerating a run stored by a different build.

        Returns the fields that had to be dropped or invented. Silently
        ignoring stored config is how two runs stop being comparable without
        anyone noticing, so the caller gets the list and surfaces it.

        Fields the model has since gained are filled from the current defaults
        rather than raising: an older run should still open, and refusing to
        load it teaches nobody anything.
        """
        data = json.loads(config_json)
        spec = {field.name: field for field in fields(SimulationConfig)}
        unknown = sorted(set(data) - set(spec))
        data = {key: value for key, value in data.items() if key in spec}

        required = [name for name, field in spec.items()
                    if field.default is MISSING and field.default_factory is MISSING]
        missing = [name for name in required if name not in data]
        if missing:
            fallback = asdict(SimulationConfig.from_preset())
            for name in missing:
                data[name] = fallback[name]
            unknown = sorted(unknown + [f"{name} (defaulted)" for name in missing])

        data["output_dir"] = Path(data.get("output_dir", "."))
        return SimulationConfig(**data), unknown

    def delete_run(self, run_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM run WHERE run_id = ?", (run_id,))
