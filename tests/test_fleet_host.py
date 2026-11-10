"""The setup window on the VPS, where the terminals belong to somebody else.

These exercise the fleet-host branches without a Wine prefix to hand, by
flipping the one flag everything else keys off. The point of each test is a
thing that would otherwise only be discovered on the live box.
"""
import queue
import subprocess
import sys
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
