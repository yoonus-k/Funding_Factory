"""Operating the MT5 terminals from the control centre.

**THE CONTROL PLANE HAD NO IDEA WHAT A TERMINAL WAS.** It knew about NODES --
EA identities that have posted telemetry -- so a parked `MT5-4` was invisible
to every surface, and the only way to see what was on the box was to SSH in
and look. `tradesync/live/terminals.py` is the missing half; this is its HTTP
face.

Its own module rather than more of `control_api.py`, because the thing it
operates is not the fleet: these endpoints shell out to `/usr/local/bin/mt5`
and touch the Wine tree, which is the agent half of the system reached from
the control half. Keeping that in one file makes the boundary visible.

**EVERYTHING IS BEHIND THE DASHBOARD KEY**, which is the right tier: these
start and stop the processes that place orders, the same weight as the kill
switch that key already carries.

**AND EVERY ACTION IS AUDITED** through `safety.audit`, like every other
control operation -- which also announces it on Telegram for free, since
`notify.AUDIT_EVENTS` hangs off that one chokepoint. A terminal being stopped
is exactly what the channel exists to say out loud.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from tradesync.live import terminals
from tradesync.live.db import get_db
from tradesync.live.guards import safety
from tradesync.live.routes.auth import ACTOR, DASHBOARD

router = APIRouter()


# **`/live/terminals`, NOT `/terminals`, AND THE REASON IS CLASSIFICATION.**
# `deploy.sh` says a new endpoint "has to be classified here deliberately
# rather than inheriting a prefix's answer by accident", so this one was.
#
# The honest version: Caddy's matcher is a DENY-list of the loopback-only
# paths, and everything else passes through to be guarded by the dashboard
# key in `auth.py` -- so a bare `/terminals` would have been protected just
# as well. What it would not have been is *classified*. `/live/*` already
# means "a read surface behind the dashboard key" and is where
# `/live/calendar` sits; putting this there keeps the Caddyfile's list of
# named exceptions meaningful instead of growing a path that matches nothing
# in it and is fine only by luck.
@router.get("/live/terminals", dependencies=[DASHBOARD])
def terminals_list():
    """Every terminal on the box, its state, and what the database knows.

    Read-only and cheap enough for the page's two-second poll: a few `open()`
    calls and a glance at `/proc`, no subprocess. `Password=` is never read.
    """
    with get_db() as conn:
        return terminals.snapshot(conn)


def _row(n: str, conn=None) -> dict | None:
    return next((t for t in terminals.snapshot(conn)["terminals"]
                 if t["n"] == str(n)), None)


def _audited(n: str, args: list[str], label: str, actor: str,
             before: dict | None = None) -> dict:
    """One `mt5` call, audited, with its output handed back to the page."""
    result = terminals.run_action(str(n), args, label)
    with get_db() as conn:
        safety.audit(conn, actor, f"terminal_{label}", "terminal", str(n),
                     before=before,
                     after={"ok": result.get("ok"), "args": args[1:]})
        conn.commit()
    return result


@router.post("/control/terminals/{n}/start")
def terminal_start(n: str, body: dict | None = None, actor: str = ACTOR):
    """Wake a terminal. Naming it also releases it from the park list.

    The CPU budget is a WARNING and not a refusal: the operator may be
    starting one in order to stop another, and a tool that refuses on a
    measurement it took itself is a tool people learn to work around.
    """
    state = terminals.snapshot(None)
    warning = None
    if state["running"] >= state["budget"]:
        warning = (f"{state['running']} terminals already running on "
                   f"{state['cores']} vCPU (load {state['load'][0]}). Past "
                   f"~2.0 load they start missing polls, which reads as a "
                   f"copier bug rather than as a full machine.")
    result = _audited(n, ["start", str(n)], "start", actor)
    result["warning"] = warning
    return result


@router.post("/control/terminals/{n}/stop")
def terminal_stop(n: str, body: dict | None = None, actor: str = ACTOR):
    """Stop a terminal and park it, so a reboot does not bring it back.

    **IT REFUSES WHILE THE ACCOUNT HOLDS A POSITION.** That is the rule
    `mt5 heal` already keeps, for the same reason: reconnecting is cheap when
    the account is flat and is not when it is not. `force` is the way past,
    and it has to be asked for.

    The master gets the same treatment for a different reason -- stopping it
    copies nothing at all while every slave below goes on reading perfectly
    healthy, which is the worst-looking state this system has.
    """
    body = body or {}
    force = bool(body.get("force"))
    with get_db() as conn:
        row = _row(n, conn)
    if row is None:
        return JSONResponse(status_code=404,
                            content={"ok": False, "error": f"no MT5-{n}"})
    account = row.get("account") or {}
    open_now = int(account.get("open_positions") or 0)
    if open_now and not force:
        return {"ok": False, "needs_force": True,
                "error": f"account {account.get('account_id')} "
                         f"({account.get('label')}) holds {open_now} open "
                         f"position(s). Stopping its terminal leaves them "
                         f"with nothing managing them."}
    if row.get("is_master") and not force:
        return {"ok": False, "needs_force": True,
                "error": "MT5-M is the SIGNAL SOURCE. Stopping it copies "
                         "nothing at all, while every slave below goes on "
                         "reporting perfectly healthy."}
    return _audited(n, ["stop", str(n)], "stop", actor,
                    before={"state": row["state"]})


@router.post("/control/terminals/{n}/configure")
def terminal_configure(n: str, body: dict, actor: str = ACTOR):
    """Point a terminal at an account: the preset first, then the ini.

    In that order, because `writeini --params` has to name a file that
    already exists -- and without it the EA falls back to its SOURCE default
    `SLAVE_ID`, which the router has never heard of and therefore routes
    nothing, silently.

    A running terminal keeps the configuration it booted with, so this is
    LATENT until a restart. The result says so and the page repeats it.
    """
    login = str(body.get("login") or "").strip()
    server = str(body.get("server") or "").strip()
    slave_id = str(body.get("slave_id") or "").strip()
    expert = str(body.get("expert") or "").strip()
    symbol = str(body.get("symbol") or "XAUUSD").strip()
    period = str(body.get("period") or "H1").strip()

    if not login or not server:
        return {"ok": False, "error": "login and server are both required"}
    for label, value in (("SLAVE_ID", slave_id), ("symbol", symbol),
                         ("period", period), ("login", login)):
        if value and not terminals.SAFE_ID.match(value):
            return {"ok": False, "error": f"not a usable {label}: {value!r}"}
    if expert and not terminals.SAFE_ID.match(expert.replace("\\", "_")):
        return {"ok": False, "error": f"not a usable expert name: {expert!r}"}
    if not terminals.SAFE_SERVER.match(server):
        return {"ok": False, "error": f"not a usable server name: {server!r}"}

    # **A ROLE SUPERSEDES THE TYPED EXPERT, AND THAT IS THE POINT.** The
    # expert name, the preset filename and which identity key goes in it are
    # three facts that have to agree, and typing them separately is how they
    # stop agreeing -- an `Expert=Trade_S` with no preset reports as the
    # source default `Slave_01`, which the router routes nothing to. With a
    # role given, all three come out of `terminals.ROLES`, so they cannot
    # disagree and a new role needs no change here.
    #
    # The free-text path stays for a terminal running something this table
    # has never heard of; `role` is what the panel sends.
    role = str(body.get("role") or "").strip()
    if role and role not in terminals.ROLES:
        return {"ok": False, "error": f"not a role: {role!r}"}
    ident = slave_id
    params = ""
    if role:
        spec = terminals.ROLES[role]
        expert = spec["expert"] or ""
        params = spec["preset"] or ""
        if spec["id_key"] and not ident:
            return {"ok": False,
                    "error": f"a {role} needs its {spec['id_label']}"}
        if not spec["id_key"]:
            ident = ""

    steps = []
    if ident:
        spec = terminals.ROLES.get(role) if role else None
        flag = (spec or {}).get("id_flag") or "--slave-id"
        preset_args = ["preset", str(n), flag, ident]
        if params:
            preset_args += ["--name", params]
        api_url, why = terminals._role_api_url(role) if role else ("", "")
        if why:
            return {"ok": False, "error": why}
        if api_url:
            preset_args += ["--api-url", api_url]
        got = terminals.run_action(str(n), preset_args, "configure")
        steps.append({"step": "preset", **got})
        if not got["ok"]:
            # `mt5 preset` refuses a SLAVE_ID another terminal already uses,
            # and that refusal has to stop the whole thing -- writing the ini
            # afterwards would point this terminal at somebody else's node.
            return {"ok": False, "steps": steps,
                    "error": got.get("out") or got.get("error")}

    args = ["writeini", str(n), "--login", login, "--server", server,
            "--symbol", symbol, "--period", period]
    # No `--expert` means no `Expert=` line, which is a hedge terminal and is
    # correct -- `writeini` defaults to it so the dangerous direction has to
    # be asked for explicitly.
    if expert:
        args += ["--expert", expert]
        if ident:
            args += ["--params", params or "trade_slave.set"]
    got = terminals.run_action(str(n), args, "configure")
    steps.append({"step": "writeini", **got})

    with get_db() as conn:
        safety.audit(conn, actor, "terminal_configure", "terminal", str(n),
                     after={"login": login, "server": server,
                            "slave_id": ident, "expert": expert,
                            "role": role or None})
        conn.commit()

    running = (_row(n) or {}).get("state") == "running"
    return {"ok": got["ok"], "steps": steps, "latent": running,
            "out": got.get("out", ""),
            "note": ("This terminal is RUNNING and keeps its current "
                     "configuration until it is restarted. Nothing has "
                     "changed yet." if running else None)}


@router.post("/control/terminals/{n}/password")
def terminal_password(n: str, body: dict, actor: str = ACTOR):
    """Store a terminal's broker password.

    **THE VALUE IS PIPED TO `mt5 setpass` ON STDIN, NEVER AS AN ARGUMENT.**
    Arguments are visible in `ps` to every process on the box, which is the
    whole reason that command was written to prompt rather than to take a
    flag. It lands in a root-owned 0600 `startup.ini` and nothing here ever
    reads it back.

    It is not logged, not echoed, not returned, and **not in the audit
    payload** -- the audit records that a password was set on this terminal
    and by whom, and nothing else. `safety.audit` feeds the Telegram channel,
    so a value in `after` would be a value in a group chat.
    """
    password = body.get("password") or ""
    result = terminals.set_password(str(n), password)
    with get_db() as conn:
        safety.audit(conn, actor, "terminal_password", "terminal", str(n),
                     after={"set": bool(result.get("ok"))})
        conn.commit()
    # `out` would carry only the prompt mt5 writes to stderr, never the
    # password -- but there is no reason to hand any of it back.
    return {"ok": bool(result.get("ok")),
            "error": None if result.get("ok")
            else (result.get("error") or "mt5 setpass failed"),
            "note": "It takes effect when the terminal next starts."}


@router.get("/live/terminal-roles")
def terminal_roles():
    """The roles a terminal can be given, and what each one needs.

    The page builds its selects from THIS rather than from a hardcoded list,
    so a role added to `terminals.ROLES` appears in the dropdown, in the new-
    terminal form and in the row menu without a line of browser code changing.
    That is the whole reason the table exists in one place.
    """
    return {"roles": [
        {"role": name,
         "label": spec["label"],
         "note": spec["note"],
         "expert": spec["expert"],
         "preset": spec["preset"],
         "needs_ident": bool(spec["id_key"]),
         "ident_label": spec["id_label"],
         "ident_hint": spec["id_hint"],
         "wants_key": spec["wants_key"]}
        for name, spec in terminals.ROLES.items()]}


@router.post("/control/terminals/{n}/role")
def terminal_role(n: str, body: dict, actor: str = ACTOR):
    """Change what a terminal IS.

    **THE ROLE IS THE ACT, NOT A LABEL.** There is no role column to set:
    being a slave *is* carrying `Trade_S` with a `SLAVE_ID`, and being a hedge
    *is* carrying no expert at all. So this writes the preset and the ini, and
    what `/live/terminals` reports afterwards is read back off those files --
    which is why the panel can never claim a role the terminal does not have.

    `preview: true` returns the plan and changes nothing. The dialog calls it
    first, because "make MT5-2 a slave" is three file changes on a live
    trading box and the operator should see them listed rather than trust a
    word.

    One transition needs `confirm: true`: attaching an expert to a terminal
    that carries none. That is the 20 Nov 2026 incident -- a missing
    `Expert=` on the hedge broker's terminal read as a fault and "fixed",
    loading `Trade_S` beside the hedge agent's own positions, which the slave
    EA's duplicate-guard adopts. It is allowed, because repurposing a box is
    a real need, but it is never a side effect.
    """
    role = str(body.get("role") or "").strip()
    ident = str(body.get("ident") or "").strip()

    if bool(body.get("preview")):
        return terminals.role_plan(str(n), role, ident)

    result = terminals.set_role(str(n), role, ident,
                                confirm=bool(body.get("confirm")))
    if not result.get("ok"):
        # A refusal that is only waiting for a confirmation is not a failure,
        # and the page needs to tell those apart to know whether to re-ask.
        return result

    with get_db() as conn:
        safety.audit(conn, actor, "terminal_role", "terminal", str(n),
                     before={"role": result.get("from")},
                     after={"role": role, "ident": ident})
        conn.commit()
    return result


@router.post("/control/terminals/{n}/key")
def terminal_key(n: str, body: dict, actor: str = ACTOR):
    """Write a master terminal's `MASTER_KEY` into the preset the EA reads.

    **`{"sync": true}` IS THE PATH THAT SHOULD BE USED**, and the panel makes
    it the one-click option: the server copies its own `TRADESYNC_MASTER_KEY`
    into the preset. The key never reaches the browser, never crosses the
    wire, never sits in a form field and cannot be mistyped. `{"key": "..."}`
    is the escape hatch for setting a value the server does not have yet.

    Why this exists at all: MT5 rebuilds an expert's inputs from its `.set`
    file every time it attaches, so a key typed into the running EA's input
    box survives exactly until the terminal closes. Rotating the server key
    and typing the new one into the box therefore LOOKS like it worked, right
    up until the next restart puts the dead key back and every master post is
    refused. The preset is the only place that makes it stick.

    The value is not logged, not echoed, not returned and **not in the audit
    payload** -- `safety.audit` feeds the Telegram channel, so a value in
    `after` would be a value in a group chat. What is recorded is that a key
    was set, on which terminal, by whom, and whether it came from the server
    or was typed.

    It does NOT restart the terminal. The EA only re-reads the preset when it
    attaches, but restarting the master drops the signal feed for every slave
    behind it, so that stays a separate, deliberate click.
    """
    from_server = bool(body.get("sync"))
    result = terminals.set_master_key(
        str(n), key=str(body.get("key") or ""), from_server=from_server)
    ok = bool(result.get("ok"))
    with get_db() as conn:
        safety.audit(conn, actor, "terminal_key", "terminal", str(n),
                     after={"set": ok,
                            "source": "server" if from_server else "manual"})
        conn.commit()
    return {"ok": ok,
            "error": None if ok
            else (result.get("error") or "mt5 setkey failed"),
            "note": "Written to the preset. Restart the terminal for the EA "
                    "to pick it up."}


@router.post("/control/terminals")
def terminal_create(body: dict, actor: str = ACTOR):
    """Make a new terminal by cloning an existing one.

    A portable MT5 tree is self-contained, so cloning is both faster and more
    reproducible than running the installer again -- six installer runs give
    six subtly different trees, and the difference surfaces months later as
    one terminal behaving unlike its siblings.

    `mt5 clone` strips the source's identity: its `startup.ini` (the login),
    its presets (the SLAVE_ID), its chart profile (the attached expert) and
    its logs. The compiled EAs are kept, because they are the same build for
    every terminal and copying them is the point.

    **It is born PARKED.** Creating a terminal must not start one: it has no
    login and no password yet, and a terminal started without them sits on a
    dialog nobody is looking at.
    """
    source = str(body.get("source") or "1").strip()
    new = str(body.get("n") or "").strip()
    if not terminals.SAFE_N.match(source):
        return {"ok": False, "error": f"not a terminal: {source!r}"}
    if not new.isdigit() or not terminals.SAFE_N.match(new):
        return {"ok": False, "error": "the new terminal must be a number"}
    if (terminals.DRIVE_C / f"MT5-{new}").exists():
        return {"ok": False, "error": f"MT5-{new} already exists"}

    # **THE ROLE IS ASKED FOR AT BIRTH, AND THE DEFAULT IS "NO EA".** A clone
    # is born with its source's identity stripped, so without this it is
    # whatever the operator remembers to configure later -- and the thing
    # people forget is the preset, which leaves the EA reporting as the source
    # default `Slave_01` that the router has never heard of. Saying the role
    # up front is the one moment it is obvious what this terminal is for.
    #
    # It is still born PARKED with no login, so the files cannot be written
    # yet: `writeini` needs a login and a server. The role is recorded on the
    # creation audit and the panel's next step is Configure, which carries the
    # same select.
    role = str(body.get("role") or "").strip()
    if role and role not in terminals.ROLES:
        return {"ok": False, "error": f"not a role: {role!r}"}

    result = _audited(new, ["clone", source, new], "create", actor,
                      before={"source": source, "role": role or None})
    if result.get("ok") and role:
        result["role_pending"] = role
        result["note"] = (
            f"MT5-{new} is created PARKED with no login, so it has no files "
            f"to make it a {role} yet. Configure it with a login and a "
            f"server, and set the role in the same dialog.")
    return result


@router.post("/control/terminals/{n}/delete")
def terminal_delete(n: str, body: dict, actor: str = ACTOR):
    """Remove a terminal directory. The id has to be typed back.

    A dialog that can be dismissed with the return key is not a confirmation
    -- the rule `account_delete` already follows. `mt5 destroy` refuses while
    the terminal is running, and refuses the master outright.

    **It removes a DIRECTORY, not an evaluation.** The account, its trades,
    its seat history and its fee are untouched; they live in the database and
    nothing here can reach them.
    """
    if str(body.get("confirm") or "") != str(n):
        return {"ok": False, "error": f"type {n} to confirm"}
    return _audited(n, ["destroy", str(n), "--confirm", str(n)],
                    "delete", actor)


@router.post("/control/terminals/{n}/install-ea")
def terminal_install_ea(n: str, body: dict, actor: str = ACTOR):
    """Copy a compiled EA onto a terminal, from another terminal that has it.

    **It accepts no upload and it does not compile.** The box has no
    MetaEditor -- every `.ex5` here was built on a PC and copied up -- so the
    only thing this can honestly do is distribute a build that is already
    present. The source is named as a terminal number and never as a path,
    so nothing outside the Wine tree is reachable from a browser.
    """
    source = str(body.get("source") or "1").strip()
    expert = str(body.get("expert") or "").strip()
    if not terminals.SAFE_N.match(source):
        return {"ok": False, "error": f"not a terminal: {source!r}"}
    if not expert or not terminals.SAFE_ID.match(expert.replace("\\", "_")):
        return {"ok": False, "error": f"not a usable expert name: {expert!r}"}
    relative = expert.replace("\\", "/")
    path = (terminals.DRIVE_C / f"MT5-{source}" / "MQL5" / "Experts"
            / f"{relative}.ex5")
    if not path.is_file():
        return {"ok": False, "error": f"MT5-{source} has no {expert}.ex5"}
    return _audited(n, ["install-ea", str(path), str(n)], "install_ea",
                    actor, before={"expert": expert, "source": source})
