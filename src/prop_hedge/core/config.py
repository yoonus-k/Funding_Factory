"""Configuration: defaults <- YAML <- environment <- CLI.

No behavioural constant is a literal anywhere else in the package. The knobs and
their defaults are the plan's section 9 table, and the ones that matter are
commented with *why* that number -- a default nobody can justify is a default
nobody dares change.

Secrets come from the environment only. A terminal password in a YAML file ends
up in a git history eventually.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


@dataclass(slots=True)
class TerminalConfig:
    #: **`mt5` OR `fake`, AND `fake` NEVER REACHES A BROKER.**
    #:
    #: A simulated terminal, in this process, with the same interface the
    #: real one has -- `prop_hedge/mt5/fakes.py`, which has backed the test
    #: suite since the roles were written and was reachable from nothing
    #: else. Making it reachable from a config file is the difference
    #: between "you can rehearse the multi-machine wiring" and "you can
    #: rehearse it once you have four live broker accounts".
    #:
    #: What it proves is the half that actually breaks: the bus, the
    #: lineage attribution, the mandate per account, the pair guard, the
    #: dashboard. What it cannot prove is fills, spreads, margin and
    #: swap -- so it is a wiring rehearsal and never a trading one, and
    #: `execute` is forced off below whatever the config or the server
    #: says.
    kind: str = "mt5"
    terminal_path: str = ""
    login: int | None = None
    password_env: str = ""        # NAME of the env var, never the password
    server: str = ""
    #: **NEVER LOG THE TERMINAL IN. ATTACH TO WHOEVER IS ALREADY THERE.**
    #:
    #: `mt5.initialize(login=...)` does not merely authenticate this process --
    #: it SWITCHES THE TERMINAL'S ACCOUNT. That is harmless on a box whose
    #: terminals exist only for this agent, and is not harmless anywhere else:
    #: the VPS runs a copy-trading fleet of six terminals in the same Wine
    #: prefix, so an agent starting up with a login configured would log one of
    #: them out from under the fleet -- at boot, unattended, with nobody
    #: watching.
    #:
    #: With this set, `connect()` passes only the path, and `login` stops being
    #: an instruction and becomes an ASSERTION: the account the terminal is
    #: already holding must be that one, or the session refuses to open.
    attach_only: bool = False

    @property
    def password(self) -> str | None:
        return os.environ.get(self.password_env) if self.password_env else None


@dataclass(slots=True)
class Config:
    role: str = "prop"                      # prop | hedge
    node_id: str = ""
    # Blank, or "auto", means FOLLOW THE ACTIVE LINEAGE.
    #
    # **THAT IS NO LONGER ALWAYS AN ANSWER.** It was, while the factory ran
    # exactly one challenge at a time -- `open_lineage` refused a second --
    # and "the active lineage" could not be ambiguous. That refusal is now
    # the `max_lineages` setting, so the day it is raised there can be two,
    # and "whatever is open" becomes a coin toss whose wrong side sizes the
    # hedge from another account's K.
    #
    # So `mandate.acquire` REFUSES on `auto` once more than one lineage is
    # open: it stands the role down and names the fix rather than picking.
    # Pin every role that shares a host with another, which is every role in
    # a multi-account deployment.
    #
    # It stays the default because with one lineage it is still the right
    # answer and the safer one -- see the paragraph below for what a stale
    # pin costs. The rule turns on exactly when it starts to matter.
    #
    # (Historical: this comment used to say "the control host already binds
    # every incoming event to it, ignoring what the agent stamped". That is
    # also no longer true -- `_resolve_lineage` refuses an unattributable
    # claim once two lineages are open rather than filing it under the
    # active one, which is invariant F3.)
    #
    # The original reasoning, still correct for one lineage:
    # and the control host already binds every incoming event to it
    # (`factory._apply_event` calls `_active_id`, ignoring what the agent
    # stamped). A number here pins this host to one lineage for ever, and when
    # that lineage is settled or deleted the hedge silently refuses every trade
    # while looking perfectly healthy. That failure cost three separate
    # evenings; pinning is now opt-in.
    #
    # The default is the WORD, not the empty string. Both mean "follow the
    # active lineage", but a file that says `lineage_id: auto` says so to the
    # person reading it, and `setup_gui` writes it that way -- a blank field
    # reads as something nobody got round to filling in.
    lineage_id: str = "auto"

    terminal: TerminalConfig = field(default_factory=TerminalConfig)

    # -- control host ----------------------------------------------------
    control_url: str = ""
    dashboard_key_env: str = "PH_DASHBOARD_KEY"
    verify_tls: bool = True
    bus: str = "http"                       # http | direct | local

    # -- direct bus (plan 4.4: one hop instead of two) -------------------
    direct_bind: str = "127.0.0.1:8771"
    direct_peer: str = ""

    # -- cadence ---------------------------------------------------------
    # 250 ms: detection latency is the dominant term in basis for MARKET entries
    # (plan 6.4). Pendings are indifferent to it. Lower it only with the measured
    # basis distribution in front of you.
    poll_interval_ms: int = 250
    heartbeat_seconds: float = 5.0
    drain_seconds: float = 10.0

    # -- mandate (plan 4.5) ----------------------------------------------
    # Refresh often, expire slowly. A role that refuses to hedge leaves a prop
    # trade naked, so a brief control-host blip must not stop it working.
    mandate_refresh_seconds: float = 60.0
    mandate_ttl_seconds: float = 900.0

    # -- hedging ---------------------------------------------------------
    # OFF by default. Phase 0 is shadow mode and the safe failure of a
    # misconfigured deployment is "computed everything, placed nothing".
    execute: bool = False
    # OFF by default (9 Dec 2026, the operator's call). The agent confirms if
    # EITHER this or the server's policy says so, so a True here would
    # override a server set to False; the Factory policy is the one home.
    require_confirm: bool = False
    # NOT a sizing input. The ratio lives on the mandate, already folded into
    # k_per_percent, and the agent must never multiply by it again. This field
    # exists only because the startup banner used to print it -- and printed
    # 0.50 while the server was sizing at 1.00, which is worse than printing
    # nothing at the exact moment someone decides whether to let it run.
    # Kept as a no-op so an older config still loads; read the real figure off
    # the mandate.
    hedge_ratio: float = 0.0
    mirror_brackets: bool = True
    max_hedge_lots: float = 100.0           # the server's policy replaces it
    # IN THE HEDGE BROKER'S POINTS, which is a per-symbol unit and the trap
    # here. This was 30 with the note "= $0.30 on gold" -- true for a 2-decimal
    # quote, where point = 0.01. Exness raw gold is 3-decimal, point = 0.001, so
    # 30 points is $0.03: about a tenth of the spread, and the alert fired on
    # the very first healthy fill (316 pts = $0.316, a normal bid-to-ask
    # crossing between two brokers plus half a second of latency).
    #
    # 300 is the same $0.30 expressed correctly. Treat it as a starting point,
    # not a measurement: the number that matters is the median basis your own
    # fills actually show, which is what Phase 0 is for.
    basis_alert_points: float = 300.0
    # 1800 s. A backstop BEHIND the mirrored brackets, which already exit both
    # legs at the same price with no live link, so it can afford to be generous.
    deadman_seconds: float = 1800.0
    # alert | close_both. `alert` by default: closing the hedge alone CREATES the
    # one-legged position the pairing invariant forbids, so a loose hedge is
    # reported rather than unwound.
    on_basis_blowout: str = "alert"
    symbol_map: dict[str, str] = field(default_factory=dict)

    # -- prop-side guard rails -------------------------------------------
    watch_symbol: str | None = None
    starting_balance: float = 0.0
    max_loss_pct: float = 0.0

    # -- local state -----------------------------------------------------
    state_dir: str = ""
    log_level: str = "INFO"

    # ------------------------------------------------------------------ #
    @property
    def dashboard_key(self) -> str:
        return os.environ.get(self.dashboard_key_env, "")

    @property
    def db_path(self) -> Path:
        root = Path(self.state_dir) if self.state_dir else (
            Path.home() / ".prop_hedge")
        return root / f"{self.role}-{self.node_id or 'default'}.db"

    def pinned_lineage(self) -> str | None:
        """The lineage this host is pinned to, or None to follow the active one."""
        # **`lineage_id: 1` IS AN INT, AND YAML IS RIGHT TO SAY SO.** An
        # account id looks like a number, so writing it unquoted is the
        # obvious thing to do -- and it killed both agents on startup with
        # `'int' object has no attribute 'strip'`, a traceback that names a
        # string method and not the line of config that caused it.
        #
        # Coerced rather than validated: there is exactly one sensible
        # reading of `1`, and refusing it to make a point would be the
        # same failure with better manners.
        want = str(self.lineage_id if self.lineage_id is not None else "").strip()
        return None if not want or want.lower() == "auto" else want

    def validate(self) -> list[str]:
        """Everything wrong with this config, not just the first thing.

        An operator fixing a deployment at 3am should get the whole list.
        """
        bad: list[str] = []
        if self.role not in ("prop", "hedge"):
            bad.append(f"role must be 'prop' or 'hedge', got {self.role!r}")
        if not self.node_id:
            bad.append("node_id is required - it is how the dashboard names this host")
        if self.terminal.kind not in ("mt5", "fake"):
            bad.append(f"terminal.kind must be 'mt5' or 'fake', got "
                       f"{self.terminal.kind!r}")
        if self.terminal.kind == "mt5" and not self.terminal.terminal_path:
            # A simulated terminal has no path, by definition. Demanding one
            # would make the rehearsal config unwritable.
            bad.append("terminal.terminal_path is required")
        # Attaching without saying WHICH account is the dangerous half of
        # `attach_only`: the agent would adopt whatever the terminal happens to
        # be holding, and for a hedge role with `execute` on, "whatever" can be
        # a prop account. The login is the only thing that distinguishes a
        # correct attach from an attach to the wrong account.
        if self.terminal.attach_only and not self.terminal.login:
            bad.append("terminal.login is required when terminal.attach_only "
                       "is set - without it nothing can tell a correct attach "
                       "from an attach to the wrong account")
        # **THE DIRECT BUS NEEDS A CONTROL HOST JUST AS MUCH.** This read
        # `bus in ("http",)`, so a `direct` config with a blank `control_url`
        # passed validation cleanly. But `build_bus` constructs an `HttpBus`
        # MIRROR for the direct bus as well, and that mirror is the only
        # source of the mandate and the only route for the heartbeat: what
        # `direct` changes is where the EVENTS go, not where authority comes
        # from.
        #
        # So the agent would start, build a bus whose every request fails,
        # and run with no mandate -- refusing every hedge -- while the
        # dashboard showed both agents dead, because the heartbeats were
        # going nowhere either. Nothing in the logs would name the empty
        # field. The only mode that genuinely needs neither is `local`, which
        # is the in-process test bus.
        if self.bus != "local" and not self.control_url:
            bad.append(f"control_url is required for the {self.bus} bus - it "
                       f"is where the mandate and the heartbeat go, whatever "
                       f"carries the events")
        if self.bus != "local" and not self.dashboard_key:
            bad.append(f"${self.dashboard_key_env} is not set")
        if self.bus == "direct" and self.role == "prop" and not self.direct_peer:
            bad.append("direct_peer is required for the prop role on the direct bus")
        if self.poll_interval_ms < 50:
            bad.append("poll_interval_ms below 50 will hammer the terminal IPC")
        if self.mandate_ttl_seconds < self.mandate_refresh_seconds:
            bad.append("mandate_ttl_seconds must exceed mandate_refresh_seconds, "
                       "or the mandate expires before it is ever refreshed")
        if self.role == "hedge" and self.execute and not self.symbol_map:
            log.warning("no symbol_map: assuming the prop and hedge brokers use "
                        "identical symbol names, which Exness usually does not "
                        "(XAUUSD vs XAUUSDm)")
        return bad


# ---------------------------------------------------------------------------

def load(path: str | Path | None = None, **overrides: Any) -> Config:
    """YAML over defaults, env over YAML, kwargs over everything."""
    cfg = Config()

    if path:
        data = _read_yaml(Path(path))
        _apply(cfg, data)

    # PH_POLL_INTERVAL_MS -> poll_interval_ms, for container-style deployment
    for f in fields(Config):
        env = f"PH_{f.name.upper()}"
        if env in os.environ:
            _set(cfg, f.name, os.environ[env])

    for k, v in overrides.items():
        if v is not None:
            _set(cfg, k, v)
    return cfg


def _read_yaml(p: Path) -> dict[str, Any]:
    text = p.read_text(encoding="utf-8")
    try:
        import yaml
        return yaml.safe_load(text) or {}
    except ImportError:
        # The edge hosts are Windows boxes whose job is to run a terminal; not
        # needing a YAML library there is worth a small parser. Flat `key: value`
        # plus one level of `section:` indentation, which is all the file uses.
        return _mini_yaml(text)


def _mini_yaml(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    section: str | None = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indented = raw[0] in " \t"
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        key, _, val = line.strip().partition(":")
        key, val = key.strip(), val.strip()
        if not val:
            section = key
            out.setdefault(key, {})
            continue
        target = out[section] if (indented and section) else out
        if not indented:
            section = None
        target[key] = val
    return out


def _apply(cfg: Config, data: dict[str, Any]) -> None:
    for k, v in data.items():
        if k == "terminal" and isinstance(v, dict):
            for tk, tv in v.items():
                _set(cfg.terminal, tk, tv)
        else:
            _set(cfg, k, v)


def _set(obj: Any, name: str, value: Any) -> None:
    types = {f.name: f.type for f in fields(obj)}
    if name not in types:
        log.warning("unknown config key %r ignored", name)
        return
    t = str(types[name])
    if isinstance(value, str):
        if "bool" in t:
            value = value.strip().lower() in ("1", "true", "yes", "on")
        elif "int" in t and "None" not in t:
            value = int(value)
        elif "int" in t:
            value = int(value) if value else None
        elif "float" in t:
            value = float(value)
        elif "dict" in t:
            value = _pairs(value)
    setattr(obj, name, value)


def _pairs(s: str) -> dict[str, str]:
    """`XAUUSD:XAUUSDm, EURUSD:EURUSDm` or `{a: b}`."""
    s = s.strip().strip("{}")
    out: dict[str, str] = {}
    for part in s.split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            k, v = k.strip().strip("'\""), v.strip().strip("'\"")
            # Half a pair is no pair: ":XAUUSDm" mapped the EMPTY name, so
            # every real symbol read as unmapped and every fill was refused.
            if k and v:
                out[k] = v
    return out
