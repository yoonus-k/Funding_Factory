"""Two open lineages on the control host: nothing acts on the wrong one."""

import json
import os
import sys
import tempfile
from datetime import datetime, timezone

import pytest

R = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path[:0] = [os.path.join(R, "src"), os.path.join(R, "checks")]
os.environ.setdefault("TRADESYNC_DB",
                      os.path.join(tempfile.mkdtemp(), "multi.db"))

import hedgeparity  # noqa: E402
from tradesync.live.hedge import factory, hedger  # noqa: E402


def beat(c, node, role, **facts):
    factory.heartbeat(c, {"node_id": node, "role": role, "session_alive": True,
                          "lineage_id": "auto", "balance": 50000.0,
                          "equity": 50000.0, "margin_free": 50000.0, **facts},
                      node_id=node)


@pytest.fixture
def two():
    c = hedgeparity.fresh()
    assert factory.set_policy(c, {"max_lineages": 5, "allocator_enforce": True},
                              actor="t")["ok"]
    beat(c, "h", "hedge", broker_login=999)
    for _ in range(2):
        r = factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0},
                                 actor="t")
        assert r["ok"], r
    for i in (1, 2):
        c.execute("UPDATE prop_account SET broker_login=? WHERE account_id=?",
                  (str(i * 100), i))
    beat(c, "p1", "prop", broker_login=100, balance=100000.0, equity=100000.0,
         max_loss_pct=10.0)
    beat(c, "p2", "prop", broker_login=200, balance=100000.0, equity=100000.0,
         max_loss_pct=10.0)
    return c


def fill(c, lid, ticket=7, node="p1"):
    return factory.ingest(c, [{
        "kind": "PROP_ORDER_FILLED", "key": f"PROP_ORDER_FILLED:{ticket}",
        "prop_ticket": ticket, "lineage_id": str(lid), "symbol": "XAUUSD",
        "side": "buy", "order_type": "market", "price": 1.0, "volume": 1.0}],
        node_id=node)


@pytest.mark.parametrize("call", [
    lambda c: factory.advance(c, {"outcome": "blown"}, actor="t"),
    lambda c: factory.graduate(c, {}, actor="t"),
    lambda c: factory.edit_lineage(c, {"label": "x"}, actor="t"),
    lambda c: factory.delete_lineage(c, {}, actor="t")])
def test_an_irreversible_button_must_say_which_account(two, call):
    r = call(two)
    assert not r["ok"] and "say which" in json.dumps(r)
    assert hedger.open_lineages(two) == [1, 2]


def test_blown_blows_the_one_that_was_named(two):
    assert factory.advance(two, {"outcome": "blown", "account_id": 1},
                           actor="t")["ok"]
    assert hedger.open_lineages(two) == [2]


def test_the_same_ticket_on_two_accounts_is_stored_twice(two):
    assert fill(two, 1)["applied"] == 1
    assert fill(two, 2, node="p2")["applied"] == 1
    assert fill(two, 2, node="p2")["skipped"] == 1           # a replay is one
    assert [r[0] for r in two.execute(
        "SELECT account_id FROM hedge_position WHERE prop_ticket=7 "
        "ORDER BY 1")] == [1, 2]
    assert len(factory.outbound(two, since="0", for_role="hedge")["events"]) == 2


def test_closing_one_of_them_closes_that_one(two):
    for i, n in ((1, "p1"), (2, "p2")):
        fill(two, i, node=n)
    two.execute("UPDATE hedge_position SET hedge_ticket=1, state='open'")
    assert not factory.close_hedge(two, {"prop_ticket": 7}, actor="t")["ok"]
    for _ in range(2):                     # and it may be asked again
        assert factory.close_hedge(two, {"prop_ticket": 7, "account_id": 2},
                                   actor="t")["ok"]
    ev = [json.loads(r[0]) for r in two.execute(
        "SELECT payload FROM factory_event WHERE kind='HEDGE_CLOSE_REQUESTED'")]
    assert [e["extra"]["account_id"] for e in ev] == ["2", "2"]


def test_an_unnamed_event_is_not_filed_on_the_newest(two):
    assert factory._resolve_lineage(two, "") is None
    factory.advance(two, {"outcome": "blown", "account_id": 1}, actor="t")
    assert factory._resolve_lineage(two, "") == 2


def test_one_accounts_snapshot_does_not_clear_the_others_naked_alert(two):
    fill(two, 1)
    two.execute("UPDATE hedge_position SET opened_at='2020-01-01T00:00:00'")
    factory._check_naked(two, 1, [7])
    live = ("SELECT COUNT(*) FROM alert WHERE kind='hedge_naked' "
            "AND cleared_at IS NULL")
    assert two.execute(live).fetchone()[0] == 1
    factory._check_naked(two, 2, [])
    assert two.execute(live).fetchone()[0] == 1
    factory._check_naked(two, 1, [])
    assert two.execute(live).fetchone()[0] == 0


def rows(c, **k):
    return {r["key"]: r for r in factory.preflight(c, **k)["rows"]}


def test_the_gate_sees_every_accounts_agent(two):
    got = rows(two)
    assert got["prop_agent:1"]["state"] == got["prop_agent:2"]["state"] == "ok"
    two.execute("UPDATE factory_heartbeat SET last_ping='2020-01-01T00:00:00' "
                "WHERE node_id='p1'")                        # NOT the newest
    got = rows(two)
    assert got["prop_agent:1"]["state"] == "bad"
    assert got["prop_agent:2"]["state"] == "ok"
    assert factory.preflight(two)["gate"]["state"] == "blocked"
    # And an alert about account 2 is not about account 1's agent.
    assert rows(two, account_id=2)["prop_agent"]["state"] == "ok"
    agents = next(g for g in factory.preflight(two)["gate"]["groups"]
                  if g["key"] == "agents")
    assert "prop_agent:1" in {r["key"] for r in agents["rows"]}


def test_an_unlinked_agent_says_so(two):
    beat(two, "p2", "prop", broker_login=200, lineage_problem="why")
    assert rows(two)["prop_agent:2"]["state"] == "bad"


def test_each_accounts_agent_is_held_to_its_own_firms_line(two):
    beat(two, "p1", "prop", broker_login=100, max_loss_pct=4.0)
    got = rows(two)
    assert got["max_loss:1"]["state"] == "bad"
    assert got["max_loss:2"]["state"] == "ok"


def test_one_challenge_keeps_the_plain_rows(two):
    factory.advance(two, {"outcome": "blown", "account_id": 1}, actor="t")
    got = rows(two)
    assert got["prop_agent"]["state"] == "ok" and "prop_agent:2" not in got


def test_a_stage_is_not_drawn_on_the_other_accounts_curve(two):
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    for login, n in ((100, 2), (200, 9)):
        for k in range(n):
            two.execute("INSERT INTO agent_equity (node_id, role, at_ts, "
                        "balance, equity, broker_login) VALUES "
                        "('n','prop',?,?,1,?)", (now, k, str(login)))
    assert factory._stage_login(two, 1, "2020-01-01", None) == "100"
    assert factory._stage_login(two, 2, "2020-01-01", None) == "200"


def test_the_page_names_the_account_on_every_press():
    js = open(os.path.join(R, "src/tradesync/live/web/js/dashboard.js"),
              encoding="utf-8").read()
    for url in ("advance", "graduate", "wire", "confirm", "hedge/close"):
        for part in js.split(f"post('/factory/{url}'")[1:]:
            assert ("account_id" in part[:160] or
                    "account_id: L.account_id" in js.split(
                        f"post('/factory/{url}'")[0][-2500:]), url


# ---------------------------------------------------------------------------
# The login, at the purchase
# ---------------------------------------------------------------------------

def buy(c, **kw):
    return factory.open_lineage(c, {"firm_id": "wb", "carried_in": 0, **kw},
                                actor="t")


def login_of(c, i):
    return tuple(c.execute("SELECT broker_login, broker_server FROM "
                           "prop_account WHERE account_id=?", (i,)).fetchone())


def test_a_challenge_is_bought_with_its_login_and_links_itself(two):
    beat(two, "p3", "prop", broker_login=300, broker_server="S-3")
    r = buy(two, broker_login=" 300 ", label="mine")
    assert r["ok"] and login_of(two, 3) == ("300", "S-3")
    m = factory.match_lineage(two, {"login": "300", "node_id": "p3"})
    assert m["account_id"] == 3 and m["how"] == "login"
    role = {x["node_id"]: x for x in factory.state(two)["roles"]}
    assert role["p3"]["claimed_by"] == 3


def test_the_preview_says_a_login_is_taken_before_the_money_moves(two):
    assert "account 1" in factory.open_preview(
        two, {"firm_id": "wb", "broker_login": "100"})["blocked"]
    assert not buy(two, broker_login="100")["ok"]
    assert not factory.edit_lineage(
        two, {"account_id": 2, "broker_login": "100"}, actor="t")["ok"]
    assert not factory.advance(two, {"account_id": 2, "outcome": "passed",
                                     "login": "100"}, actor="t")["ok"]


def test_a_finished_accounts_login_can_be_used_again(two):
    """A demo is reset and traded again; its next events are the new one's."""
    two.execute("UPDATE prop_account SET broker_server='S'")
    factory.advance(two, {"outcome": "blown", "account_id": 1}, actor="t")
    r = buy(two, broker_login="100", broker_server="S")
    assert r["ok"], r
    assert factory._account_for_node(two, "p1") == 3
    assert factory.match_lineage(two, {"login": "100"})["account_id"] == 3


def test_a_finished_accounts_terminal_does_not_take_the_next_purchase(two):
    factory.advance(two, {"outcome": "blown", "account_id": 1}, actor="t")
    assert buy(two)["ok"]
    beat(two, "p1", "prop", broker_login=100)
    assert login_of(two, 3)[0].startswith("pending")
    # Until somebody says it is.
    assert factory.match_lineage(two, {"login": "100", "lineage_id": "3"}
                                 )["account_id"] == 3


def test_the_server_name_comes_from_the_terminal(two):
    beat(two, "p1", "prop", broker_login=100, broker_server="Exact-Name 2")
    assert login_of(two, 1) == ("100", "Exact-Name 2")
    two.execute("UPDATE prop_account SET broker_server='exact-name2'")
    beat(two, "p1", "prop", broker_login=100, broker_server="Exact-Name 2")
    assert login_of(two, 1)[1] == "Exact-Name 2"       # a typo is corrected
    beat(two, "p1", "prop", broker_login=100, broker_server="Other")
    assert login_of(two, 1)[1] == "Exact-Name 2"       # a difference is not


def test_two_accounts_on_one_ticket_keep_their_own_alerts(two):
    for i, n in ((1, "p1"), (2, "p2")):
        fill(two, i, node=n)
    two.execute("UPDATE hedge_position SET opened_at='2020-01-01T00:00:00'")
    factory._check_naked(two, 1, [7])
    factory._check_naked(two, 2, [7])
    live = ("SELECT account_id FROM alert WHERE kind='hedge_naked' "
            "AND cleared_at IS NULL ORDER BY 1")
    assert [r[0] for r in two.execute(live)] == [1, 2]
    factory._check_naked(two, 1, [])
    assert [r[0] for r in two.execute(live)] == [2]
    factory._check_naked(two, 2, [7])
    assert [r[0] for r in two.execute(live)] == [2]


# ---------------------------------------------------------------------------
# Several accounts on the VPS
# ---------------------------------------------------------------------------

YAML = """# kept
role: prop
node_id: prop-vps
bus: direct
lineage_id: 4
direct_bind: 127.0.0.1:8772
direct_peer: http://127.0.0.1:8771
terminal:
  terminal_path: C:\\MT5-1\\terminal64.exe
  login: 100
  attach_only: true
"""


@pytest.fixture
def box(tmp_path, monkeypatch):
    from tradesync.live.copier import wiring
    monkeypatch.setattr(wiring, "AGENTS", tmp_path)
    (tmp_path / "prop.yaml").write_text(YAML, encoding="utf-8")
    return wiring


def test_a_second_account_gets_its_own_agent(two, box):
    n = box.slot_for(two, 2, "200", "C:\\MT5-3\\terminal64.exe")
    assert n == 2
    box.make_slot(n)
    box._point_config(box.prop_config(n), "C:\\MT5-3\\terminal64.exe", "200")
    text = box.prop_config(2).read_text(encoding="utf-8")
    for line in ("node_id: prop-vps-2", "direct_bind: 127.0.0.1:8773",
                 "lineage_id: auto", "attach_only: true", "login: 200",
                 "direct_peer: http://127.0.0.1:8771", "# kept"):
        assert line in text, line
    assert box.prop_config(1).read_text(encoding="utf-8") == YAML
    assert box.prop_unit(2) == "prop-hedge-prop@2.service"
    # And wiring it again is the same agent, not a third.
    assert box.slot_for(two, 2, "200", "C:\\MT5-3\\terminal64.exe") == 2


def test_another_accounts_terminal_is_refused(two, box):
    with pytest.raises(box.WiringRefused, match="account 1"):
        box.slot_for(two, 2, "200", "C:\\MT5-1\\terminal64.exe")


def test_a_finished_accounts_agent_is_reused(two, box):
    factory.advance(two, {"outcome": "blown", "account_id": 1}, actor="t")
    assert box.slot_for(two, 2, "200", "C:\\MT5-3\\terminal64.exe") == 1


def test_only_the_pairs_it_would_drop_hold_it_up(two, box):
    fill(two, 1)
    assert box._open_pairs(two, 2, "200") == 0
    assert box._open_pairs(two, 1, "") == 1
    assert box._open_pairs(two, 2, "100") == 1      # taking account 1's terminal
