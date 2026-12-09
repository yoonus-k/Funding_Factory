"""The mirror/run-on split is in the broker's money, on any symbol (v56).

9 Dec 2026: a GBPJPY hedge lost 735.95. The split used gold's contract size
and no currency conversion, booked the mirror at -119.04 and the other -616.91
as "run-on" -- so the stage believed its hedge had barely paid.
"""

import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
os.environ.setdefault("TRADESYNC_DB",
                      os.path.join(tempfile.mkdtemp(), "runon.db"))

import pytest  # noqa: E402

from tradesync.live import schema  # noqa: E402
from tradesync.live.hedge import factory  # noqa: E402

GBPJPY = {"hedge_entry": 210.496, "mirror_exit": 210.248, "lots": 4.8,
          "hedge_side": "buy"}


def test_the_agents_figure_wins():
    row = {**GBPJPY, "mirror_pnl": -735.10}
    mirror, runon = factory._split_runon(row, -735.95, {})
    assert mirror == pytest.approx(-735.10)
    assert runon == pytest.approx(-0.85)


def test_without_it_the_close_price_scales_the_real_money():
    # Closed at 210.249: the broker's 735.95 covers 0.247 of price, so the
    # 0.248 to the mirror exit is 738.93 -- not 119.04.
    row = {**GBPJPY, "mirror_pnl": None}
    mirror, runon = factory._split_runon(row, -735.95, {"close_price": 210.249})
    assert mirror == pytest.approx(-735.95 * 0.248 / 0.247)
    assert mirror + runon == pytest.approx(-735.95)


def test_with_neither_the_whole_result_is_the_mirror():
    row = {**GBPJPY, "mirror_pnl": None}
    assert factory._split_runon(row, -735.95, {}) == (-735.95, 0.0)


def test_no_mirror_exit_means_nothing_ran_on():
    row = {**GBPJPY, "mirror_exit": None, "mirror_pnl": None}
    assert factory._split_runon(row, 12.0, {}) == (12.0, 0.0)


def test_the_column_exists_and_the_portfolio_answers_on_an_empty_book():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    schema.create_base_tables(c)
    schema.migrate(c)
    cols = {r["name"] for r in c.execute("PRAGMA table_info(hedge_position)")}
    assert "mirror_pnl" in cols
    pol = {r["name"] for r in c.execute("PRAGMA table_info(factory_policy)")}
    assert "mirror_bracket_spreads" in pol
    pf = factory.portfolio(c)
    assert pf["rows"] == [] and pf["totals"]["accounts"] == 0
