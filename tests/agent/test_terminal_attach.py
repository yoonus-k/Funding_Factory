"""Attaching to a terminal must never re-log it, and never adopt the wrong account.

Both of these are about a host where the terminals are SHARED. On the VPS six
MT5 terminals run in one Wine prefix for a copy-trading fleet; an agent that
hands `login` to `mt5.initialize` logs one of them out from under that fleet,
unattended, at boot. And an agent that attaches without checking lands on
whatever account happens to be there -- which, with `execute` on, can be a prop
account.
"""
import sys
import types

import pytest

from prop_hedge.core import config
from prop_hedge.mt5 import session as S


class _Acct:
    def __init__(self, login):
        self.login, self.balance, self.equity = login, 1000.0, 1000.0
        self.margin_free, self.currency, self.trade_allowed = 900.0, "USD", True
        self.leverage, self.margin = 500, 0.0


def _fake_mt5(login_present):
    """A stand-in for the vendor package that records how it was called."""
    m = types.ModuleType("MetaTrader5")
    m.calls = []
    m.shutdowns = []

    def initialize(**kw):
        m.calls.append(kw)
        return True

    m.initialize = initialize
    m.last_error = lambda: (0, "none")
    m.account_info = lambda: _Acct(login_present)
    m.terminal_info = lambda: object()
    m.shutdown = lambda: m.shutdowns.append(1)
    return m


@pytest.fixture(autouse=True)
def _unbind(monkeypatch):
    """`connect()` sets a module global; a leaked one fails the next test.

    It also answers "is that terminal running?" with "cannot tell", which is
    what a host without `/proc` says. Otherwise these tests would pass on a
    PC and fail on the fleet host, where `/proc` is readable from the Wine
    python and `C:\MT5-5` is emphatically not running. The tests that are
    ABOUT that question say so themselves.
    """
    S._PROCESS_BOUND = None
    monkeypatch.setattr(S, "_running_terminal_cmdlines", lambda: None)
    yield
    S._PROCESS_BOUND = None


def _connect(mt5mod, **kw):
    sys.modules["MetaTrader5"] = mt5mod
    try:
        s = S.Mt5Session(terminal_path=r"C:\MT5-5\terminal64.exe", **kw)
        s.connect()
        return s
    finally:
        sys.modules.pop("MetaTrader5", None)


def test_attach_only_hands_no_credentials_to_initialize():
    """The whole point: `initialize` must see the path and nothing else."""
    m = _fake_mt5(474724154)
    _connect(m, login=474724154, password="s3cret", server="Exness-Real",
             attach_only=True, label="hedge")
    assert m.calls == [{"path": r"C:\MT5-5\terminal64.exe"}], m.calls
    assert "login" not in m.calls[0]
    assert "password" not in m.calls[0]


def test_without_attach_only_it_still_logs_in():
    """The PC keeps its behaviour -- this must not change the default host."""
    m = _fake_mt5(474724154)
    _connect(m, login=474724154, password="s3cret", server="Exness-Real",
             label="hedge")
    assert m.calls[0]["login"] == 474724154
    assert m.calls[0]["password"] == "s3cret"
    assert m.calls[0]["server"] == "Exness-Real"


def test_the_wrong_account_refuses_to_open():
    """Attached to FTMO #2 while configured for the Exness hedge account."""
    m = _fake_mt5(531425114)            # the terminal is really FTMO #2
    with pytest.raises(S.SessionError) as e:
        _connect(m, login=474724154, attach_only=True, label="hedge")
    assert "531425114" in str(e.value)
    assert "474724154" in str(e.value)
    assert m.shutdowns, "a refused session must not leave the terminal bound"
    assert S._PROCESS_BOUND is None, "a refused session must release the bind"


def test_a_matching_account_opens():
    m = _fake_mt5(474724154)
    s = _connect(m, login=474724154, attach_only=True, label="hedge")
    assert s.account().login == 474724154
    assert S._PROCESS_BOUND == "hedge"


def test_no_login_configured_means_no_assertion():
    """Unchanged for a config that never named an account."""
    m = _fake_mt5(999)
    _connect(m, attach_only=True, label="prop")
    assert m.calls == [{"path": r"C:\MT5-5\terminal64.exe"}]


def test_attach_only_without_a_login_is_an_invalid_config():
    """The login is the only thing that makes an attach checkable."""
    cfg = config.Config(role="hedge", node_id="n")
    cfg.control_url = "http://127.0.0.1:8080"
    cfg.terminal.terminal_path = r"C:\MT5-5\terminal64.exe"
    cfg.terminal.attach_only = True
    bad = cfg.validate()
    assert any("attach_only" in b for b in bad), bad
    cfg.terminal.login = 474724154
    assert not any("attach_only" in b for b in cfg.validate())


def test_attach_only_parses_from_yaml_shaped_input():
    cfg = config.Config()
    config._apply(cfg, {"terminal": {"attach_only": "true", "login": "123"}})
    assert cfg.terminal.attach_only is True
    assert cfg.terminal.login == 123


# --------------------------------------------------------------- --check

def test_check_validates_without_starting_anything(tmp_path, monkeypatch, capsys):
    """The flag `factory doctor` leans on. If it ever starts a prop agent it
    begins filing events against whatever lineage is live, so this asserts the
    run functions are never reached."""
    from prop_hedge import __main__ as m

    monkeypatch.setenv("PH_MASTER_KEY", "k")
    for fn in ("run_prop", "run_hedge"):
        monkeypatch.setattr(m, fn, lambda *a, **k: pytest.fail("--check started an agent"))

    cfg = tmp_path / "prop.yaml"
    cfg.write_text(
        "role: prop\nnode_id: n\ncontrol_url: http://127.0.0.1:8080\n"
        "dashboard_key_env: PH_MASTER_KEY\nwatch_symbol: XAUUSD\n"
        "terminal:\n"
        r"  terminal_path: C:\MT5-4\terminal64.exe" "\n"
        "  login: 511372903\n  attach_only: true\n", encoding="utf-8")

    assert m.main(["--config", str(cfg), "--check"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("OK prop")
    assert "attach" in out and "511372903" in out


def test_check_reports_a_bad_config_instead_of_starting(tmp_path, monkeypatch):
    from prop_hedge import __main__ as m

    monkeypatch.setenv("PH_MASTER_KEY", "k")
    for fn in ("run_prop", "run_hedge"):
        monkeypatch.setattr(m, fn, lambda *a, **k: pytest.fail("--check started an agent"))

    cfg = tmp_path / "hedge.yaml"
    cfg.write_text(                      # attach_only with no login: invalid
        "role: hedge\nnode_id: n\ncontrol_url: http://127.0.0.1:8080\n"
        "dashboard_key_env: PH_MASTER_KEY\n"
        "terminal:\n"
        r"  terminal_path: C:\MT5-5\terminal64.exe" "\n"
        "  attach_only: true\n", encoding="utf-8")

    assert m.main(["--config", str(cfg), "--check"]) == 2


# ---------------------------------------------------------------------------
# AND IT MUST NOT START ONE EITHER
# ---------------------------------------------------------------------------
# `initialize(path=...)` launches the terminal when it cannot reach it, bare --
# no `/config:startup.ini`, so no credentials, so a login dialog. That is how
# MT5-1 spent twenty minutes on 11 Nov 2026 asking for a password that was
# sitting in a file nobody had handed it.

_MT5_5 = r"C:\MT5-5\terminal64.exe"


def _cmdlines(*lines):
    """argv lists, the way /proc hands them over."""
    return lambda: [line.split() for line in lines]


def test_attach_only_refuses_when_its_terminal_is_not_running(monkeypatch):
    """Another terminal running is not this terminal running."""
    monkeypatch.setattr(S, "_running_terminal_cmdlines",
                        _cmdlines(r"C:\MT5-1\terminal64.exe /portable"))
    m = _fake_mt5(474724154)
    with pytest.raises(S.SessionError, match="never starts one"):
        _connect(m, login=474724154, attach_only=True, label="hedge")
    # The point of refusing early: the vendor call is what does the damage.
    assert m.calls == []


def test_attach_only_connects_when_its_terminal_is_running(monkeypatch):
    monkeypatch.setattr(S, "_running_terminal_cmdlines", _cmdlines(
        r"start.exe /exec C:\MT5-5\terminal64.exe /portable",
        r"C:\MT5-5\terminal64.exe /portable /config:C:\MT5-5\startup.ini"))
    m = _fake_mt5(474724154)
    _connect(m, login=474724154, attach_only=True, label="hedge")
    assert m.calls == [{"path": _MT5_5}], m.calls


def test_a_host_that_cannot_tell_is_left_exactly_as_it_was(monkeypatch):
    """A native Windows PC has no /proc. Nothing is enforced there."""
    monkeypatch.setattr(S, "_running_terminal_cmdlines", lambda: None)
    m = _fake_mt5(474724154)
    _connect(m, login=474724154, attach_only=True, label="hedge")
    assert m.calls == [{"path": _MT5_5}]


def test_a_credentialled_session_is_not_guarded(monkeypatch):
    """Without `attach_only` the config HAS the password, so a terminal the
    package starts logs itself in. That path is deliberately unchanged."""
    monkeypatch.setattr(S, "_running_terminal_cmdlines", _cmdlines())
    m = _fake_mt5(474724154)
    _connect(m, login=474724154, password="s3cret", server="Exness-Real",
             attach_only=False, label="hedge")
    assert m.calls and m.calls[0]["password"] == "s3cret"


def test_a_mention_is_not_a_terminal(monkeypatch):
    """The path inside somebody else's argument does not mean it is running.

    Measured: asking about a PARKED MT5-4 from a `python -c` whose own source
    named it came back True, because the test was a substring test and the
    asking process was in the list.
    """
    monkeypatch.setattr(S, "_running_terminal_cmdlines", lambda: [
        ["python", "-c", r"print(r'C:\MT5-5\terminal64.exe')"],
        ["grep", "-r", r"C:\MT5-5\terminal64.exe", "/etc"],
    ])
    assert S._terminal_is_running(_MT5_5) is False


def test_the_real_reader_answers_without_raising(monkeypatch):
    """On any host: argv lists, or None for "cannot tell". Never an exception.

    Unpatched on purpose -- this is the one test that calls the real thing.
    """
    monkeypatch.undo()
    out = S._running_terminal_cmdlines()
    assert out is None or all(isinstance(argv, list) for argv in out)
    assert S._terminal_is_running(_MT5_5) in (True, False, None)
