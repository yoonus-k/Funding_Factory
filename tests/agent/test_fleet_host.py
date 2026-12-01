"""The setup window on the VPS, where the terminals belong to somebody else.

These exercise the fleet-host branches without a Wine prefix to hand, by
flipping the one flag everything else keys off. The point of each test is a
thing that would otherwise only be discovered on the live box.
"""
import queue
import subprocess
import types

import pytest

from prop_hedge.gui import system as S


@pytest.fixture
def fleet(monkeypatch, tmp_path):
    """Pretend this is the VPS: Wine python present, env file in tmp."""
    # The real secrets are in this developer's environment and
    # `stored_secret` falls back to it on purpose, so clear them first or
    # these tests read the live values instead of the file under test.
    for name in S.SECRETS:
        monkeypatch.delenv(name, raising=False)
    prefix = tmp_path / "wine"
    (prefix / "drive_c" / "PyFactory").mkdir(parents=True)
    (prefix / "drive_c" / "PyFactory" / "python.exe").write_text("")
    for n in ("MT5-1", "MT5-4", "MT5-M"):
        (prefix / "drive_c" / n).mkdir()
        (prefix / "drive_c" / n / "terminal64.exe").write_text("")
    (prefix / "drive_c" / "NotATerminal").mkdir()
    monkeypatch.setattr(S, "WINE_PREFIX", prefix)
    monkeypatch.setattr(S, "WINE_PY", prefix / "drive_c" / "PyFactory" / "python.exe")
    monkeypatch.setattr(S, "ENV_FILE", tmp_path / "prop_hedge.env")
    monkeypatch.setattr(S, "ON_FLEET_HOST", True)
    return tmp_path


def test_the_interpreter_is_the_wine_one(fleet):
    cmd = S.py_cmd()
    assert cmd[0] == "wine"
    assert cmd[1].endswith("python.exe")


def test_terminals_are_listed_as_the_wine_side_spells_them(fleet):
    found = S.find_terminals()
    assert found == [r"C:\MT5-1\terminal64.exe",
                     r"C:\MT5-4\terminal64.exe",
                     r"C:\MT5-M\terminal64.exe"], found
    # a unix path would fail at initialize() with nothing useful to say
    assert not any("/" in p for p in found)


def test_a_directory_without_a_terminal_is_not_offered(fleet):
    assert not any("NotATerminal" in p for p in S.find_terminals())


def test_secrets_round_trip_through_the_env_file(fleet):
    assert S.stored_secret("PH_MASTER_KEY") == ""
    S.store_secret("PH_MASTER_KEY", "abc123")
    S.store_secret("PH_HEDGE_PASSWORD", "hunter2")
    assert S.stored_secret("PH_MASTER_KEY") == "abc123"
    assert S.stored_secret("PH_HEDGE_PASSWORD") == "hunter2"
    text = S.ENV_FILE.read_text(encoding="utf-8")
    assert "PH_MASTER_KEY=abc123" in text
    # systemd's EnvironmentFile= has to be able to read it: no quoting, no
    # export, one KEY=value per line.
    for line in text.splitlines():
        assert line.startswith("#") or "=" in line


def test_rewriting_one_secret_keeps_the_others(fleet):
    S.store_secret("PH_MASTER_KEY", "one")
    S.store_secret("PH_PROP_PASSWORD", "two")
    S.store_secret("PH_MASTER_KEY", "three")
    assert S.stored_secret("PH_MASTER_KEY") == "three"
    assert S.stored_secret("PH_PROP_PASSWORD") == "two"


def test_make_agent_picks_systemd_only_when_the_unit_exists(fleet, monkeypatch):
    q = queue.Queue()
    # no unit installed yet -- the window must still be able to bring one up
    monkeypatch.setattr(S.Path, "exists", lambda self: False)
    assert type(S.make_agent("prop", fleet / "prop.yaml", q)).__name__ == "Agent"


def test_make_agent_uses_systemd_when_the_unit_is_installed(fleet, monkeypatch):
    monkeypatch.setattr(S.Path, "exists", lambda self: True)
    # don't let the journal follower actually run
    monkeypatch.setattr(S.SystemdAgent, "_follow", lambda self: None)
    a = S.make_agent("hedge", fleet / "hedge.yaml", queue.Queue())
    assert type(a).__name__ == "SystemdAgent"
    assert a.unit == "prop-hedge-hedge.service"


def test_a_pc_never_becomes_a_fleet_host_by_finding_a_unit_file(monkeypatch):
    """A stray unit file on a box with no Wine prefix means nothing."""
    monkeypatch.setattr(S, "ON_FLEET_HOST", False)
    monkeypatch.setattr(S.Path, "exists", lambda self: True)
    a = S.make_agent("prop", S.AGENTS / "prop.yaml", queue.Queue())
    assert type(a).__name__ == "Agent"


# ---------------------------------------------------------------------- units

def _fake_systemctl(monkeypatch, values, record=None):
    def run(cmd, **kw):
        if record is not None:
            record.append(cmd)
        if cmd[:2] == ["systemctl", "show"]:
            # One call now asks for every property at once, so the stand-in
            # answers the way systemd does without --value: KEY=value lines.
            asked = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-p"]
            body = "".join(f"{p}={values.get(p, '')}\n" for p in asked)
            return types.SimpleNamespace(stdout=body, stderr="", returncode=0)
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)
    monkeypatch.setattr(subprocess, "run", run)


def _agent(monkeypatch):
    monkeypatch.setattr(S.SystemdAgent, "_follow", lambda self: None)
    a = S.SystemdAgent("hedge", S.AGENTS / "hedge.yaml", queue.Queue())
    a.TTL_SECONDS = 0          # these tests change the answer mid-test
    return a


def test_running_reads_the_unit_not_a_child_process(monkeypatch):
    a = _agent(monkeypatch)
    _fake_systemctl(monkeypatch, {"ActiveState": "active"})
    assert a.running is True
    _fake_systemctl(monkeypatch, {"ActiveState": "failed"})
    assert a.running is False


def test_last_exit_says_exited_so_the_window_colours_it_red(monkeypatch):
    a = _agent(monkeypatch)
    _fake_systemctl(monkeypatch, {"ActiveState": "failed", "Result": "exit-code",
                                  "ExecMainStatus": "2"})
    # app.py tests `last_exit.startswith("exited")` to choose the bad colour
    assert a.last_exit.startswith("exited")
    assert "2" in a.last_exit


def test_a_deliberate_stop_is_not_reported_as_a_crash(monkeypatch):
    a = _agent(monkeypatch)
    record = []
    _fake_systemctl(monkeypatch, {"ActiveState": "inactive",
                                  "Result": "success"}, record)
    a.stop()
    assert ["systemctl", "stop", "prop-hedge-hedge.service"] in record
    assert a.last_exit == "stopped"


def test_uptime_comes_off_the_unit(monkeypatch, tmp_path):
    a = _agent(monkeypatch)
    _fake_systemctl(monkeypatch, {"ActiveState": "active",
                                  "ActiveEnterTimestampMonotonic": "60000000"})
    import builtins
    real_open = builtins.open

    def fake_open(path, *args, **kw):
        if str(path) == "/proc/uptime":
            import io
            return io.StringIO("3660.00 7000.00")
        return real_open(path, *args, **kw)

    monkeypatch.setattr(builtins, "open", fake_open)
    assert a.uptime == "1h 0m"          # 3660s uptime, entered at 60s


def test_the_probe_script_can_be_told_not_to_log_the_terminal_in():
    """The flag the fleet host depends on, asserted on the script text."""
    assert 'attach = len(sys.argv) > 6 and sys.argv[6] == "attach"' in S.PROBE
    assert 'if login and login != "0" and not attach:' in S.PROBE


# ---------------------------------------------------------------------------
# SAVING FROM THE WINDOW MUST NOT REWRITE THE FLEET HOST INTO A PC
# ---------------------------------------------------------------------------
# 11 Nov 2026, 18:57. A save on the VPS rewrote both configs into their PC
# shape -- `node_id: prop-pc-1`, `state_dir: C:/prop_hedge`, and in place of
# `attach_only: true` a `password_env` and a `server`. The agent then handed
# credentials to `mt5.initialize`, which does not authenticate a caller, it
# re-logs the TERMINAL; and the server it was handed, "FundedNext-Server2",
# is not the name that terminal knows ("FundedNext-Server 2"). Every agent
# start logged a live prop account out of its broker.

_FLEET_PROP = """# written by hand
role: prop
node_id: prop-vps-fn-p2
control_url: http://127.0.0.1:8080
state_dir: C:\\ProgramData\\prop_hedge
log_level: INFO
terminal:
  terminal_path: C:\\MT5-1\\terminal64.exe
  login: 14390230
  attach_only: true
"""

_FLEET_HEDGE = """role: hedge
node_id: hedge-vps-exness
state_dir: C:\\ProgramData\\prop_hedge
terminal:
  terminal_path: C:\\MT5-2\\terminal64.exe
  login: 252899743
  attach_only: true
"""

_VALUES = {"p_path": r"C:\MT5-1\terminal64.exe", "p_login": "14390230",
           "p_server": "FundedNext-Server2",
           "h_path": r"C:\MT5-2\terminal64.exe", "h_login": "252899743",
           "h_server": "Exness-MT5Real33",
           "control": "http://127.0.0.1:8080"}


def _save_over(tmp_path, monkeypatch, prop_text, hedge_text):
    monkeypatch.setattr(S, "AGENTS", tmp_path)
    (tmp_path / "prop.yaml").write_text(prop_text, encoding="utf-8")
    (tmp_path / "hedge.yaml").write_text(hedge_text, encoding="utf-8")
    S.write_configs(_VALUES, execute=True, confirm=False, local=True)
    return ((tmp_path / "prop.yaml").read_text(encoding="utf-8"),
            (tmp_path / "hedge.yaml").read_text(encoding="utf-8"))


def test_a_save_keeps_attach_only_and_writes_no_credentials(tmp_path, monkeypatch):
    prop, hedge = _save_over(tmp_path, monkeypatch, _FLEET_PROP, _FLEET_HEDGE)
    for role, text in (("prop", prop), ("hedge", hedge)):
        assert "attach_only: true" in text, role
        assert "password_env" not in text, f"{role} got a password back"
        assert "server:" not in text, f"{role} got a server back"


def test_a_save_keeps_the_node_id_this_host_already_had(tmp_path, monkeypatch):
    """The window has no node_id field, so it has no business inventing one."""
    prop, hedge = _save_over(tmp_path, monkeypatch, _FLEET_PROP, _FLEET_HEDGE)
    assert "node_id: prop-vps-fn-p2" in prop
    assert "node_id: hedge-vps-exness" in hedge
    assert "prop-pc-1" not in prop and "hedge-pc-1" not in hedge


def test_a_save_keeps_the_state_dir(tmp_path, monkeypatch):
    """It holds the agent's outbox. Moving it loses whatever had not been sent."""
    prop, _ = _save_over(tmp_path, monkeypatch, _FLEET_PROP, _FLEET_HEDGE)
    assert r"state_dir: C:\ProgramData\prop_hedge" in prop


def test_a_first_run_still_writes_the_pc_shape(tmp_path, monkeypatch):
    """Nothing on disk to carry: credentials, because a PC agent logs in."""
    monkeypatch.setattr(S, "AGENTS", tmp_path)
    S.write_configs(_VALUES, execute=False, confirm=True, local=True)
    prop = (tmp_path / "prop.yaml").read_text(encoding="utf-8")
    from prop_hedge.gui.system import prop_node_id
    assert f"node_id: {prop_node_id(1)}" in prop
    assert "node_id: prop-" in prop
    assert "password_env: PH_PROP_PASSWORD" in prop
    assert "server: FundedNext-Server2" in prop
    assert "attach_only" not in prop


def test_the_saved_config_still_loads(tmp_path, monkeypatch):
    """The real test of a config writer: config.py has to accept it."""
    from prop_hedge.core import config
    prop, _ = _save_over(tmp_path, monkeypatch, _FLEET_PROP, _FLEET_HEDGE)
    cfg = config.load(tmp_path / "prop.yaml")
    assert cfg.terminal.attach_only is True
    assert int(cfg.terminal.login) == 14390230
    assert cfg.node_id == "prop-vps-fn-p2"
