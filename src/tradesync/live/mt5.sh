#!/bin/bash
# The five terminals: start them, stop them, say where they are.
#
# Two things this exists to get right.
#
# PORTABLE. Each terminal is its own install at C:\MT5-N with its own Config,
# Profiles, logs and MQL5\Experts. Started WITHOUT /portable, MT5 keeps its
# data in an AppData folder instead -- a different MQL5 tree, where the EA
# distributed to MT5-N is not.
#
# THE DISPLAY. A terminal draws into whichever X session started it, and cannot
# be moved to another one afterwards. That is how MT5-1 and MT5-2 became
# invisible: they were launched inside an RDP session that a later reconnect
# replaced with a fresh one. This always targets the session you are actually
# sitting in.
#
# THE TASKBAR ORDER. XFCE orders window buttons by when the WINDOW APPEARED, not
# by when the process started -- so a fixed `sleep 4` between launches does not
# order them. Wine plus MT5's splash plus the broker login takes ten to twenty
# seconds and varies per terminal, so the five raced and the taskbar came up in
# whatever order they happened to finish: a row of account numbers in no order
# at all, none of which says which MT5-N it is. `start` now WAITS for each
# window to map before starting the next, and labels it `MT5-N` as it goes.
set -u
export WINEPREFIX=/root/.wine
export WINEDEBUG=-all
# **M IS THE MASTER AND IT USED TO BE MISSING FROM THIS LINE.** On 1 September
# a package upgrade restarted the display stack; the five slaves came back
# because systemd manages them through this script, and the SIGNAL SOURCE did
# not, because it was not in this list. The fleet then sat perfectly healthy
# with nothing to copy -- the worst-looking state there is, since every slave
# reads online. It is last so the slaves still come up left to right.
# **DERIVED, NOT TYPED.** It was the literal `'1 2 3 4 5 M'`, which is a list
# that has to be remembered -- and once a terminal can be CREATED from the
# dashboard, a hand-written list is one that silently stops covering the
# newest one. `mt5 start` would skip it, `mt5-fleet.service` would never
# manage it, and the next package upgrade would leave it down with everything
# around it looking healthy. Read off the filesystem, numerics first and in
# order, master last so the slaves still come up left to right.
#
# The literal remains as the fallback for the case where the prefix is not
# there at all, so this script still parses and prints usage off-box.
_discover_all() {
    found=$(ls -d /root/.wine/drive_c/MT5-* 2>/dev/null \
            | sed 's|.*/MT5-||' | grep -E '^[0-9]+$' | sort -n | tr '\n' ' ')
    [ -d /root/.wine/drive_c/MT5-M ] && found="$found M"
    printf '%s' "$found"
}
ALL=$(_discover_all)
[ -z "$ALL" ] && ALL='1 2 3 4 5 M'
WINDOW_TIMEOUT=90          # seconds to wait for a terminal's window to appear

# The profile MT5 actually loads in portable mode. Cleared before every launch:
# see clean_profile().
PROFILE_REL='MQL5/Profiles/Charts/Default'

# Charts restored into the profile before every launch. `[StartUp]` in
# startup.ini attaches exactly ONE expert, so a template is the only way a
# terminal can come back carrying more than one. Kept outside the deployed
# package so a redeploy cannot take it with the code.
TEMPLATE_DIR=/opt/tradesync/mt5-templates

# **WHICH EXPERTS THE LAUNCHER MAY PUT ON A TERMINAL.**
#
# 27 October. The master's template held a SECOND chart: SessionsStrategy on
# XAUUSD M2, saved on 2 September with `expertmode=5` -- live trading allowed.
# It was put there deliberately, back when that strategy was meant to be the
# signal source, and then it was simply never taken away. Every `mt5 start M`,
# every `mt5 restart`, and every unattended `mt5 heal` copied the chart back in
# and the terminal re-attached a TRADING EA to the master account. It took a
# losing trade, Trade_M published it the way it publishes everything on that
# account, and four slaves copied it down the ladder. Nothing in the fleet
# malfunctioned: the copier did exactly its job on a signal nobody meant to
# send.
#
# So the launcher no longer restores whatever happens to be lying in the
# template directory. The signal source is a DECLARED set of experts, anything
# else is refused out loud at the moment it is refused rather than discovered
# afterwards in the trade history, and a retired strategy is removed in ONE
# place -- this line -- instead of depending on a file being deleted from a box.
#
# `savetemplate` applies the same list when it captures, and `ea` applies it to
# what is actually LOADED, which is the only way to catch one attached by hand
# in the GUI. By hand in the GUI is where this chart came from.
ALLOWED_EXPERTS='Trade_M Trade_S'

# The expert named in a .chr, or empty when the chart carries none. Chart files
# are UTF-16 with CRLF, which is why `tr -d` is load-bearing in every reader.
expert_in_chart() {
    iconv -f UTF-16LE -t UTF-8 "$1" 2>/dev/null | tr -d '\r' \
        | grep -A1 '<expert>' | grep -m1 '^name=' | cut -d= -f2
}

# A chart with no expert on it trades nothing, so it is always allowed.
expert_is_allowed() {
    local want=$1 e
    [ -z "$want" ] && return 0
    for e in $ALLOWED_EXPERTS; do [ "$e" = "$want" ] && return 0; done
    return 1
}

# ---------------------------------------------------------------------------
# AUTO-HEAL
# ---------------------------------------------------------------------------
# A terminal can be running, logged in and idle -- that is what both the 1 and
# 2 September outages actually looked like. MT5 drops the expert on a symbol
# synchronization timeout and never retries, so the process list, the window
# list and the broker connection all say healthy while nothing is copied.
# `heal` restarts a terminal that is in that state, and the guards below are
# what make it safe to do unattended.
# Overridable so the decision can be exercised without waiting four minutes
# or restarting anything: HEAL_DRY=1 HEAL_STALE_SECONDS=1 mt5 heal.
HEAL_STALE_SECONDS=${HEAL_STALE_SECONDS:-240}    # >> node_stale_seconds
HEAL_COOLDOWN_SECONDS=${HEAL_COOLDOWN_SECONDS:-900}   # never a restart loop
HEAL_DRY=${HEAL_DRY:-}      # set to 1 to say what it would do and stop
HEAL_STATE=/var/lib/mt5-heal
HEAL_INHIBIT=/opt/tradesync/no-heal   # touch this and heal does nothing
# **A TERMINAL THAT IS DOWN ON PURPOSE.**
#
# The watchdog cannot tell "a human stopped this" from "this died", so until
# now there was no way to take ONE terminal out of service: stop it and heal
# started it again within two minutes. That mattered the day Hostinger capped
# the box at 30% CPU and six terminals wanted sixty-six.
#
# `mt5 stop N` parks it, `mt5 start N` releases it. A bare `mt5 start` or
# `mt5 stop` -- which is what mt5-fleet.service runs at boot and shutdown --
# changes nothing here, so a parking decision survives a reboot.
PARK_DIR=/opt/tradesync/parked
TRADESYNC_ENV=/opt/tradesync/tradesync.env
# **A RESTART THAT NEVER WORKS IS NOT A REPAIR.** After this many consecutive
# restarts with the terminal still not reporting, the watchdog stops calling
# it a transient and says so loudly. 4 at a 900s cooldown is an hour.
#
# 17-25 October: MT5-M took a LiveUpdate to a build that will not run under
# this Wine, died before writing a log, and heal restarted it every fifteen
# minutes for EIGHT DAYS -- some seven hundred times. Every one of them was
# logged as a restart and none of them said the restarts were not working, so
# the only outward sign was a `node_stale` WARN that nothing escalates and
# `/health` does not count. The signal source was down for eight days on a
# box that watches itself every two minutes.
HEAL_GIVEUP=${HEAL_GIVEUP:-4}
VENV_PYTHON=/opt/tradesync/venv/bin/python

have_wmctrl() { command -v wmctrl >/dev/null 2>&1; }

# SAY SO WHERE SOMEBODY LOOKS. `node_stale` is a warn and `/health` does not
# count warns, so eight days of a dead signal source looked exactly like a
# healthy box. This raises a CRITICAL against the node, which `/health` does
# count and the channel does push -- once, because `raise_alert` dedupes on
# the key and a condition that persists is one alert re-sighted.
#
# It clears itself: `safety.check_stale_nodes` clears `node_stale` when the
# node reports again, and this is cleared from the same place for the same
# reason -- see `clear_heal_alert` below, called when a terminal comes back.
heal_is_not_working() {
    local n=$1 node=$2 age=$3 tries=$4
    [ -x "$VENV_PYTHON" ] || return 0
    "$VENV_PYTHON" - "$n" "$node" "$age" "$tries" <<'PY' 2>/dev/null || true
import os, sqlite3, sys
sys.path.insert(0, "/opt/tradesync")
os.environ.setdefault("TRADESYNC_DB", "/opt/tradesync/tradesync.db")
from tradesync.live.guards import safety

n, node, age, tries = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
conn = sqlite3.connect(os.environ["TRADESYNC_DB"], timeout=30.0)
conn.row_factory = sqlite3.Row
conn.isolation_level = None
safety.raise_alert(
    conn, "mt5_heal_failing", "critical",
    f"MT5-{n} ({node}) has been restarted {tries} times and still is not "
    f"reporting - silent for {age // 3600}h. The watchdog cannot fix this; "
    f"look at the terminal's own log, it is the only thing that says why.",
    dedupe_key=f"mt5_heal_failing:{n}", node_id=node,
    detail={"terminal": f"MT5-{n}", "node_id": node, "stale_seconds": age,
            "restarts": tries,
            "log": f"/root/.wine/drive_c/MT5-{n}/logs/",
            "note": "a terminal that restarts cleanly and still never reports "
                    "is usually one that cannot START: an MT5 LiveUpdate to a "
                    "build this Wine will not run dies before writing a log "
                    "at all. Compare its terminal64.exe with the others."})
conn.commit()
PY
}

# ...and the counter resets the moment it works. Without this the alert
# outlives the fault: the terminal comes back, nothing clears the count, and
# the next unrelated blip starts at four.
clear_heal_alert() {
    local n=$1
    rm -f "$HEAL_STATE/$1" 2>/dev/null || true
    [ -x "$VENV_PYTHON" ] || return 0
    "$VENV_PYTHON" - "$n" <<'PY' 2>/dev/null || true
import os, sqlite3, sys
sys.path.insert(0, "/opt/tradesync")
os.environ.setdefault("TRADESYNC_DB", "/opt/tradesync/tradesync.db")
from tradesync.live.guards import safety
conn = sqlite3.connect(os.environ["TRADESYNC_DB"], timeout=30.0)
conn.row_factory = sqlite3.Row
conn.isolation_level = None
safety.clear_alert(conn, f"mt5_heal_failing:{sys.argv[1]}")
conn.commit()
PY
}

# The window belonging to terminal N. Matched on _NET_WM_PID rather than on the
# title, because MT5's title is its LOGIN -- the one thing that does not tell you
# which of the five terminals you are looking at.
#
# It takes the instance number and not a pid because `pgrep -f MT5-N.terminal64`
# matches TWO processes -- Wine's launcher and the terminal itself -- and only
# the second owns a window. Taking `head -1`, as `pid_of` does, picked the
# launcher on three of the five terminals here.
window_of() {
    have_wmctrl || return 1
    local pid win
    for pid in $(pgrep -f "MT5-$1.terminal64.exe" 2>/dev/null); do
        win=$(wmctrl -lp 2>/dev/null | awk -v p="$pid" '$3==p { print $1; exit }')
        [ -n "$win" ] && { echo "$win"; return 0; }
    done
    return 1
}

title_of() {
    wmctrl -lp 2>/dev/null | awk -v w="$1" \
        '$1==w { $1=""; $2=""; $3=""; $4=""; sub(/^ +/,""); print; exit }'
}

# Put MT5-N in front of the login, so the taskbar answers "which terminal is
# this?" without opening it. Harmless if the terminal later rewrites its own
# title -- run `mt5 label` again.
label_window() {
    local n=$1 win=$2 title
    title=$(title_of "$win")
    case "$title" in
        "MT5-$n"*) return 0 ;;                # already labelled
    esac
    wmctrl -i -r "$win" -N "MT5-$n · ${title:-MetaTrader 5}" 2>/dev/null
}

# Block until this terminal's window is on screen. Returns 1 on timeout -- which
# is worth seeing rather than sleeping through, since a terminal that never draws
# is usually one that failed its login.
wait_for_window() {
    local n=$1 waited=0 win
    if ! have_wmctrl; then
        # No way to detect the window. Fall back to a wait long enough to cover
        # a slow login, and say why it is a guess.
        sleep 20
        return 0
    fi
    while [ $waited -lt $WINDOW_TIMEOUT ]; do
        win=$(window_of "$n")
        if [ -n "$win" ]; then
            label_window "$n" "$win"
            echo "MT5-$n  window up after ${waited}s"
            return 0
        fi
        sleep 2
        waited=$((waited + 2))
    done
    echo "MT5-$n  no window after ${WINDOW_TIMEOUT}s -- check launch.log" >&2
    return 1
}

current_display() {
    [ -n "${DISPLAY:-}" ] && { echo "$DISPLAY"; return; }
    local sock
    sock=$(ls -t /tmp/.X11-unix/X* 2>/dev/null | head -1)
    [ -n "$sock" ] && echo ":${sock##*/X}"
}

pid_of()     { pgrep -f "MT5-$1.terminal64.exe" | head -1; }

# The id the EA posts under, read from the preset the EA is actually launched
# with rather than from a table here -- a second list would be a second thing
# to keep in step, and getting it wrong means healing the wrong terminal.
node_of() {
    local f
    if [ "$1" = "M" ]; then
        f="/root/.wine/drive_c/MT5-M/MQL5/Presets/trade_master.set"
        grep -aiE '^MASTER_ID=' "$f" 2>/dev/null | tr -d '\r' | head -1 | cut -d= -f2
    else
        f="/root/.wine/drive_c/MT5-$1/MQL5/Presets/trade_slave.set"
        grep -aiE '^SLAVE_ID=' "$f" 2>/dev/null | tr -d '\r' | head -1 | cut -d= -f2
    fi
}
display_of() { tr '\0' '\n' < /proc/$1/environ 2>/dev/null | sed -n 's/^DISPLAY=//p' | head -1; }

# wmctrl needs a display and an SSH session has none, so every window lookup
# came back empty and `label` reported five terminals with no windows. Adopt the
# session on the box, which is the same one `start_one` launches into.
: "${DISPLAY:=$(current_display)}"
export DISPLAY

# ONE CHART PER LAUNCH, AND IT USED TO BE ONE MORE EVERY LAUNCH.
# `[StartUp]` in startup.ini opens a NEW chart each time the terminal starts,
# and MT5 saves the profile, so the count grows by one per restart -- measured
# on 2 September at chart01..chart11, eleven identical XAUUSD,H1 tabs on every
# slave. Worse than untidy: with eleven charts it is not obvious which one
# carries the EA, and when the terminal drops the expert on a symbol
# synchronization timeout the other ten look exactly the same.
#
# The launcher owns the chart set. A chart holds nothing we need -- the EA's
# state lives in global variables and in the backend (RecoverStateFromGlobals /
# RecoverStateFromBackend) -- so clearing it costs nothing and makes every
# start identical to every other.
clean_profile() {
    local dir="/root/.wine/drive_c/MT5-$1/$PROFILE_REL" tpl f exp kept=0
    [ -d "$dir" ] || return 0
    rm -f "$dir"/*.chr 2>/dev/null
    # Then put back the charts this terminal is SUPPOSED to have. The
    # launcher owns the chart set either way; a template just means the
    # set is more than what startup.ini can express.
    tpl="$TEMPLATE_DIR/$1"
    [ -d "$tpl" ] || return 0
    # ONE CHART AT A TIME, AND ONLY IF ITS EXPERT IS DECLARED. This used to be
    # `cp "$tpl"/*.chr`, which restores the DIRECTORY -- so a strategy left
    # behind in it was re-attached to a live account on every single start,
    # including the unattended ones. See ALLOWED_EXPERTS.
    for f in "$tpl"/*.chr; do
        [ -f "$f" ] || continue
        exp=$(expert_in_chart "$f")
        if ! expert_is_allowed "$exp"; then
            echo "MT5-$1  REFUSED template chart $(basename "$f"): it carries" \
                 "expert '$exp', which is not one of [$ALLOWED_EXPERTS]." \
                 "Delete it from $tpl, or add the expert to ALLOWED_EXPERTS" \
                 "if it really is meant to be trading." >&2
            continue
        fi
        cp -f "$f" "$dir"/ 2>/dev/null && kept=$((kept + 1))
    done
    [ "$kept" -gt 0 ] && echo "MT5-$1  restored $kept template chart(s)"
    return 0
}

start_one() {
    local n=$1 disp
    if [ -n "$(pid_of $n)" ]; then echo "MT5-$n  already running"; return 0; fi
    disp=$(current_display)
    if [ -z "$disp" ]; then
        echo "MT5-$n  NOT started: no X session. Connect over RDP first." >&2
        return 1
    fi
    # /config: attaches the EA. MT5 saves chart state only on a clean exit, so
    # an EA attached by hand does not survive being killed -- and a terminal
    # that comes back without it looks perfectly healthy while copying nothing.
    clean_profile $n
    DISPLAY=$disp setsid wine "C:\MT5-$n\terminal64.exe" /portable "/config:C:\MT5-$n\startup.ini"         >> /root/.wine/drive_c/MT5-$n/launch.log 2>&1 &
    echo "MT5-$n  starting on $disp"
}

# Kills EVERY process of this instance, not just the first. `pgrep -f` matches
# both Wine's launcher and the terminal, and on three of the five terminals here
# the launcher sorts first -- so killing `head -1` left the terminal running and
# `stop` reported success.
stop_one() {
    local pids; pids=$(pgrep -f "MT5-$1.terminal64.exe" 2>/dev/null | tr '\n' ' ')
    if [ -z "$pids" ]; then echo "MT5-$1  not running"; return 0; fi
    kill $pids 2>/dev/null
    # Give it a moment to go on its own; MT5 writes chart state on a clean exit
    # and that is where the attached EA is remembered.
    local waited=0
    while [ -n "$(pgrep -f "MT5-$1.terminal64.exe" 2>/dev/null)" ] && [ $waited -lt 15 ]; do
        sleep 1; waited=$((waited + 1))
    done
    [ -n "$(pgrep -f "MT5-$1.terminal64.exe" 2>/dev/null)" ] && \
        kill -9 $(pgrep -f "MT5-$1.terminal64.exe" | tr '\n' ' ') 2>/dev/null
    echo "MT5-$1  stopped (pids $pids)"
}

case "${1:-status}" in
  start)
    have_wmctrl || echo "note: wmctrl is not installed, so the terminals cannot be" \
                        "ordered or labelled reliably. apt install -y wmctrl" >&2
    # NAMING one releases it; starting the fleet does not. `mt5 start` with no
    # argument is what systemd runs at boot and it must not silently undo a
    # parking decision -- but `mt5 start 4` is a person asking for that one.
    mkdir -p "$PARK_DIR"
    for n in ${2:-}; do rm -f "$PARK_DIR/$n"; done
    # One at a time, each waited for. This is what puts them left to right.
    for n in ${2:-$ALL}; do
        if [ -e "$PARK_DIR/$n" ]; then
            echo "MT5-$n  parked -- 'mt5 start $n' brings it back"; continue
        fi
        start_one $n && wait_for_window $n
    done ;;
  stop)
    # Naming one PARKS it. Stopping the whole fleet does not, because that is
    # mt5-fleet.service's ExecStop and a reboot is not a decision.
    mkdir -p "$PARK_DIR"
    for n in ${2:-}; do touch "$PARK_DIR/$n"; done
    for n in ${2:-$ALL}; do stop_one  $n; done ;;
  unpark)
    mkdir -p "$PARK_DIR"
    for n in ${2:-$ALL}; do rm -f "$PARK_DIR/$n"; done
    echo "parked now: $(ls "$PARK_DIR" 2>/dev/null | tr '\n' ' ')" ;;
  parked) ls "$PARK_DIR" 2>/dev/null | tr '\n' ' '; echo ;;
  restart)
    # Bare `mt5 restart` must not unpark the fleet, so it calls through with no
    # argument rather than expanding $ALL into an explicit list.
    if [ -n "${2:-}" ]; then $0 stop "$2"; sleep 5; $0 start "$2"
    else $0 stop; sleep 5; $0 start; fi ;;
  label)
    # Re-title the terminals that are already up, without restarting anything.
    # Fixes "which of these five is MT5-3?"; does NOT reorder the taskbar, since
    # the order is when each window appeared and only a restart changes that.
    if ! have_wmctrl; then
        echo "wmctrl is not installed: apt install -y wmctrl" >&2; exit 2
    fi
    for n in ${2:-$ALL}; do
        [ -z "$(pid_of $n)" ] && { echo "MT5-$n  not running"; continue; }
        win=$(window_of $n)
        if [ -z "$win" ]; then echo "MT5-$n  running, no window on this display"; continue; fi
        label_window $n "$win"
        echo "MT5-$n  $(title_of "$win")"
    done ;;
  writeini)
    # GENERATE A TERMINAL'S startup.ini. `setpass` has always said "run the
    # installer" when the file was missing, and **there was no installer** --
    # every one of these was hand-written, which is how MT5-M came up with no
    # ini at all and therefore came back from a reboot IDLE, with every slave
    # below it reading perfectly healthy and nothing being copied.
    #
    # usage: mt5 writeini N --login L --server S [--symbol SYM] [--period P]
    #                        [--expert NAME]
    #
    # **NO `Expert=` LINE UNLESS ONE IS ASKED FOR, AND THAT DEFAULT IS THE
    # WHOLE POINT.** MT5-2 is the hedge terminal: it is driven by Python over
    # the MetaTrader5 package, not by an expert on a chart, so a missing
    # `Expert=` there is CORRECT. It was read as a fault on 20 Nov 2026 and
    # "fixed", which attached `Trade_S` to the hedge broker's terminal; the
    # heal timer then restarted it and loaded it, next to the hedge agent's own
    # XAU positions that the EA's duplicate-guard adopts. Defaulting to "no
    # expert" means the dangerous direction has to be typed out.
    #
    # **AND IT PRESERVES AN EXISTING PASSWORD.** Regenerating must not log a
    # terminal out: MT5 persists credentials only on a CLEAN exit, which an X
    # server being pulled out from under Wine is not, so `[Common]
    # Login/Password/Server` is what removes the dependency on a graceful
    # shutdown entirely.
    n=${2:-}
    [ -z "$n" ] && { echo "usage: mt5 writeini N --login L --server S" >&2; exit 2; }
    shift 2
    wi_login=""; wi_server=""; wi_symbol="XAUUSD"; wi_period="H1"; wi_expert=""; wi_params=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --login)  wi_login=${2:-}; shift 2 ;;
            --server) wi_server=${2:-}; shift 2 ;;
            --symbol) wi_symbol=${2:-}; shift 2 ;;
            --period) wi_period=${2:-}; shift 2 ;;
            --expert) wi_expert=${2:-}; shift 2 ;;
            --params) wi_params=${2:-}; shift 2 ;;
            *) echo "writeini: unknown argument $1" >&2; exit 2 ;;
        esac
    done
    [ -z "$wi_login" ] && { echo "writeini: --login is required" >&2; exit 2; }
    [ -z "$wi_server" ] && { echo "writeini: --server is required" >&2; exit 2; }
    dir="/root/.wine/drive_c/MT5-$n"
    [ -d "$dir" ] || { echo "MT5-$n  no terminal directory at $dir" >&2; exit 2; }

    # **`Expert=` IS A PATH UNDER `MQL5\Experts`, NOT A NAME, AND GETTING IT
    # WRONG IS SILENT.** MT5 looks for exactly what is written here; point it
    # at a file that is not there and the terminal starts, logs in, draws its
    # chart and attaches NOTHING -- process up, broker connected, window
    # there, nothing copied. That is the precise failure this whole launcher
    # exists to catch.
    #
    # It happened: `onboard.py` wrote `Expert=Trade_S` on a live box whose
    # slave EA is at `MQL5\Experts\TradeSync\Trade_S.ex5`, and the breakage
    # was invisible because the terminal was already running with the
    # previous config loaded. It would have surfaced on the next restart --
    # a heal, an apt upgrade, a reboot -- with two hedge positions open.
    #
    # So the name is RESOLVED against what is actually installed, and the
    # subdirectory comes from the filesystem rather than from whoever typed
    # the flag. A name given with its own path is respected as typed.
    if [ -n "$wi_expert" ]; then
        case "$wi_expert" in
            */*|*\\*) : ;;   # already qualified -- the caller knows better
            *)
                found=$(find "$dir/MQL5/Experts" -name "$wi_expert.ex5" \
                        -printf '%P\n' 2>/dev/null | sort | head -1)
                if [ -n "$found" ]; then
                    # %P is relative to Experts/; MT5 wants backslashes and
                    # no extension.
                    resolved=$(printf '%s' "${found%.ex5}" | tr '/' '\\')
                    if [ "$resolved" != "$wi_expert" ]; then
                        echo "MT5-$n  expert '$wi_expert' resolves to '$resolved'"
                    fi
                    wi_expert=$resolved
                else
                    echo "MT5-$n  !! no $wi_expert.ex5 under MQL5/Experts --" >&2
                    echo "         writing it anyway, but this terminal will" >&2
                    echo "         start with NO EXPERT until you install it:" >&2
                    echo "           mt5 install-ea <path to $wi_expert.ex5> $n" >&2
                fi ;;
        esac
    fi
    ini="$dir/startup.ini"
    # Carried over, never regenerated. An empty value is correct for a terminal
    # that has not had `setpass` run on it yet.
    wi_pass=""
    if [ -f "$ini" ]; then
        wi_pass=$(awk -F= '/^Password=/ { sub(/^Password=/, ""); print; exit }' "$ini")
        # **AND THE EA'S INPUTS, WHICH ARE AS LOAD-BEARING AS THE PASSWORD.**
        # `ExpertParameters` names a .set in MQL5\Presets, and for the slave
        # that file is what carries `SLAVE_ID`. Writing it empty does not
        # leave the EA unconfigured in some harmless way -- it falls back to
        # the SOURCE default, `Slave_01`, and **an unknown node id routes to
        # NOTHING**. The terminal then starts, logs in, attaches the expert
        # and copies not one trade, with every outward sign healthy.
        #
        # That is exactly what the first version of this did to a live box:
        # it wrote `ExpertParameters=` over a line naming `trade_slave.set`.
        # Preserved unless `--params` says otherwise, for the same reason the
        # password is.
        [ -z "$wi_params" ] && wi_params=$(awk -F= \
            '/^ExpertParameters=/ { sub(/^ExpertParameters=/, ""); print; exit }' "$ini")
        # **KEEP THE ONE IT IS REPLACING.** This overwrites a file that may be
        # the only record of how a working terminal was configured -- and on a
        # box being re-onboarded it is overwriting a LIVE one. Rolling back
        # has to be possible without remembering what was there. Root-owned
        # 0600 like the original, because it still holds the password.
        cp -p "$ini" "$ini.prev" 2>/dev/null && chmod 600 "$ini.prev" 2>/dev/null
    fi
    tmp=$(mktemp); chmod 600 "$tmp"
    {
        echo "[Common]"
        echo "Login=$wi_login"
        echo "Password=$wi_pass"
        echo "Server=$wi_server"
        echo "KeepPrivate=1"
        echo "NewsEnable=0"
        echo ""
        echo "[Charts]"
        echo "ProfileLast=Default"
        echo ""
        echo "[StartUp]"
        echo "Symbol=$wi_symbol"
        echo "Period=$wi_period"
        if [ -n "$wi_expert" ]; then
            echo "Expert=$wi_expert"
            echo "ExpertParameters=$wi_params"
        fi
        echo "AllowLiveTrading=1"
        echo "AllowDllImport=0"
        echo "Enabled=1"
    } > "$tmp"
    mv "$tmp" "$ini"; chmod 600 "$ini"; chown root:root "$ini" 2>/dev/null || true
    if [ -n "$wi_expert" ]; then
        echo "MT5-$n  startup.ini written  login $wi_login  $wi_symbol $wi_period  expert $wi_expert"
        if [ -n "$wi_params" ]; then
            echo "MT5-$n  inputs from MQL5\\Presets\\$wi_params"
            [ -f "$dir/MQL5/Presets/$wi_params" ] || \
                echo "MT5-$n  !! that preset file does not exist" >&2
        else
            # The slave's SLAVE_ID lives in that file. Without it the EA uses
            # the source default and the node id is unknown to the router,
            # which routes it NOTHING -- safe, and completely silent.
            echo "MT5-$n  !! NO ExpertParameters -- the EA will use its SOURCE" >&2
            echo "         defaults, so a slave reports as 'Slave_01' and an" >&2
            echo "         unknown node id is routed NOTHING. Set its inputs:" >&2
            echo "           mt5 writeini $n ... --params trade_slave.set" >&2
            avail=$(ls "$dir/MQL5/Presets/"*.set 2>/dev/null | xargs -r -n1 basename | tr '\n' ' ')
            [ -n "$avail" ] && echo "         presets on this terminal: $avail" >&2
        fi
    else
        echo "MT5-$n  startup.ini written  login $wi_login  $wi_symbol $wi_period  NO EXPERT (correct for the hedge terminal)"
    fi
    if [ -z "$wi_pass" ]; then
        echo "MT5-$n  no password yet -- run: mt5 setpass $n"
    else
        echo "MT5-$n  existing password preserved"
    fi
    # **THE CHANGE IS LATENT, AND THAT IS THE DANGEROUS PART.** A terminal
    # reads this file at START, so one that is already running keeps the
    # configuration it booted with -- and a mistake here therefore looks like
    # nothing at all until something restarts it: the heal timer, an apt
    # upgrade, a reboot. `install-ea` already says this about the EA; it is
    # more important here, because this file decides whether the terminal
    # logs in and what it attaches.
    if pid_of "$n" >/dev/null 2>&1 && [ -n "$(pid_of "$n")" ]; then
        echo "MT5-$n  RUNNING -- it keeps its current config until restarted."
        echo "         Nothing has changed yet. Check the lines above are"
        echo "         right, then: mt5 restart $n"
        echo "         (not while the account holds a position)"
    fi ;;

  clone)
    # MAKE A NEW TERMINAL FROM AN EXISTING ONE.
    #
    # usage: mt5 clone <source N> <new N>
    #
    # A portable MT5 tree is self-contained by definition, which is what
    # makes this both faster and more reproducible than running the installer
    # again -- six installer runs give six subtly different trees, and the
    # difference surfaces months later as one terminal behaving unlike its
    # siblings.
    #
    # **IT DOES NOT INHERIT IDENTITY.** Four things are stripped, and each
    # would be a real fault if carried over:
    #
    #   startup.ini   the source's LOGIN. A clone that logs into the account
    #                 it was copied from is two terminals on one login.
    #   MQL5/Presets  the source's SLAVE_ID. Worse than a wrong one: the
    #                 router hands both terminals the same decisions and
    #                 their telemetry overwrites one node row.
    #   Profiles      the source's charts, which carry its attached expert.
    #   logs          somebody else's history, which `mt5 ea` would read.
    #
    # The .ex5 files under MQL5/Experts ARE kept, deliberately -- they are
    # the same build for every terminal and copying them is the point.
    src=${2:-}; dst=${3:-}
    [ -z "$src" ] || [ -z "$dst" ] && { echo "usage: mt5 clone <source N> <new N>" >&2; exit 2; }
    case "$dst" in ''|*[!0-9]*) echo "clone: the new terminal must be a number" >&2; exit 2 ;; esac
    sdir="/root/.wine/drive_c/MT5-$src"
    ddir="/root/.wine/drive_c/MT5-$dst"
    [ -f "$sdir/terminal64.exe" ] || { echo "clone: MT5-$src is not a terminal" >&2; exit 2; }
    [ -e "$ddir" ] && { echo "clone: MT5-$dst already exists -- refusing" >&2; exit 2; }

    # The CPU budget is real and this is where someone finds out. ~0.35 of
    # load per running terminal was measured on 2 vCPU; past ~2.0 the
    # terminals start missing polls, which reads as a copier bug rather than
    # as a full machine. A warning, not a refusal: the operator may be
    # building one to replace another.
    running=0
    for t in $ALL; do [ -n "$(pid_of "$t")" ] && running=$((running + 1)); done
    cores=$(nproc 2>/dev/null || echo 2)
    if [ "$running" -ge $((cores * 2)) ]; then
        echo "clone: !! $running terminals already running on $cores vCPU." >&2
        echo "       Past ~2.0 load they miss polls. Creating it anyway;" >&2
        echo "       it stays PARKED until you start it." >&2
    fi

    echo "MT5-$dst  copying MT5-$src ..."
    cp -a "$sdir" "$ddir"
    rm -f "$ddir/startup.ini"
    rm -rf "$ddir/MQL5/Presets" "$ddir/logs" "$ddir/MQL5/Logs" \
           "$ddir/$PROFILE_REL"
    # Born parked, so that creating one never starts it. Waking it is a
    # separate act, after it has been given a login and a password.
    mkdir -p "$PARK_DIR" && touch "$PARK_DIR/$dst"
    echo "MT5-$dst  created, PARKED, with no login and no SLAVE_ID"
    echo "MT5-$dst  next:  mt5 preset $dst --slave-id <id>"
    echo "MT5-$dst         mt5 writeini $dst --login L --server S --expert Trade_S --params trade_slave.set"
    echo "MT5-$dst         mt5 setpass $dst"
    echo "MT5-$dst         mt5 start $dst" ;;

  destroy)
    # REMOVE A TERMINAL ENTIRELY. The opposite of clone, and the only
    # command here that deletes anything.
    #
    # usage: mt5 destroy N --confirm N
    #
    # The id has to be typed back, because a dialog you can dismiss with the
    # return key is not a confirmation -- the same rule `account_delete`
    # follows. It refuses while the terminal is running, since a tree pulled
    # out from under a live MT5 is how a profile gets corrupted.
    n=${2:-}; shift 2 2>/dev/null || shift $#
    dconfirm=""
    while [ $# -gt 0 ]; do
        case "$1" in --confirm) dconfirm=${2:-}; shift 2 ;; *) shift ;; esac
    done
    [ -z "$n" ] && { echo "usage: mt5 destroy N --confirm N" >&2; exit 2; }
    dir="/root/.wine/drive_c/MT5-$n"
    [ -d "$dir" ] || { echo "MT5-$n  no such terminal" >&2; exit 2; }
    [ "$n" = "M" ] && { echo "MT5-M is the master -- refusing" >&2; exit 2; }
    [ -n "$(pid_of "$n")" ] && { echo "MT5-$n is RUNNING -- stop it first" >&2; exit 2; }
    [ "$dconfirm" = "$n" ] || { echo "MT5-$n  rerun with --confirm $n" >&2; exit 2; }
    rm -rf "$dir"; rm -f "$PARK_DIR/$n"
    echo "MT5-$n  destroyed"
    echo "         its ACCOUNT and its trade record are untouched -- this"
    echo "         removed a directory, not an evaluation." ;;

  preset)
    # THE EA'S INPUTS, AS A FILE, WITH THE COLLISION GUARD THAT MATTERS.
    #
    # usage: mt5 preset N (--slave-id ID | --master-id ID)
    #                      [--api-url URL] [--name FILE.set]
    #
    # `startup.ini`'s `ExpertParameters` names one of these in MQL5\Presets,
    # and for a slave the only two inputs that have to be right per terminal
    # are in it. Everything else the EA ships with is a sane default.
    #
    # **SLAVE_ID IS IDENTITY AND A DUPLICATE IS WORSE THAN A WRONG ONE.** It
    # travels as `X-Node-Id`; an unknown id is routed NOTHING, which is safe
    # and silent, but a SHARED id is neither -- the router hands both
    # terminals the same decisions and their telemetry overwrites one node
    # row, so one account's balance and open positions are reported as the
    # other's. This refuses to write an id another terminal on this box is
    # already using, which is the one mistake cloning a terminal sets up for
    # you: a copied tree brings the seed's presets with it.
    #
    # **API_URL IS LOOPBACK AND NOT THE DOMAIN.** The slave endpoints never
    # leave this box and Caddy answers 403 to them from outside, so a slave
    # pointed at the domain fails loudly rather than quietly -- but it still
    # fails, so the default is the one that works.
    n=${2:-}
    [ -z "$n" ] && { echo "usage: mt5 preset N (--slave-id ID | --master-id ID)" >&2; exit 2; }
    shift 2
    ps_id=""; ps_url="http://127.0.0.1:8080"; ps_name=""; ps_kind="slave"
    while [ $# -gt 0 ]; do
        case "$1" in
            --slave-id)  ps_id=${2:-}; ps_kind="slave";  shift 2 ;;
            --master-id) ps_id=${2:-}; ps_kind="master"; shift 2 ;;
            --api-url)   ps_url=${2:-}; shift 2 ;;
            --name)      ps_name=${2:-}; shift 2 ;;
            *) echo "preset: unknown argument $1" >&2; exit 2 ;;
        esac
    done
    [ -z "$ps_id" ] && {
        echo "preset: --slave-id or --master-id is required" >&2; exit 2; }
    [ -z "$ps_name" ] && ps_name="trade_$ps_kind.set"
    dir="/root/.wine/drive_c/MT5-$n"
    [ -d "$dir" ] || { echo "MT5-$n  no terminal directory" >&2; exit 2; }

    for other in $ALL; do
        [ "$other" = "$n" ] && continue
        # Slaves only: a SHARED SLAVE_ID is what breaks routing. A master id
        # is never routed to, so it cannot collide in the way that matters.
        [ "$ps_kind" = "slave" ] || continue
        od="/root/.wine/drive_c/MT5-$other/MQL5/Presets"
        [ -d "$od" ] || continue
        if grep -lx "SLAVE_ID=$ps_id" "$od"/*.set >/dev/null 2>&1; then
            echo "MT5-$n  REFUSED: MT5-$other already uses SLAVE_ID=$ps_id" >&2
            echo "         Two terminals on one node id share routing" >&2
            echo "         decisions and overwrite each other's telemetry." >&2
            exit 2
        fi
    done

    mkdir -p "$dir/MQL5/Presets"
    out="$dir/MQL5/Presets/$ps_name"
    if [ "$ps_kind" = "master" ]; then
        # **AN EXISTING MASTER_KEY IS PRESERVED.** Rewriting this file to
        # change the master's id must not silently blank its key: the EA
        # would start, attach, post, and be refused -- with the terminal
        # looking perfectly healthy from every angle. The key is never an
        # argument here (arguments are visible in `ps`); `mt5 setkey` puts it
        # in on stdin.
        old_key=""
        [ -f "$out" ] && old_key=$(tr -d '\r' < "$out" | awk -F= \
            '/^MASTER_KEY=/ { sub(/^MASTER_KEY=/, ""); print; exit }')
        printf 'API_URL=%s\nMASTER_ID=%s\nMASTER_KEY=%s\n' \
            "$ps_url" "$ps_id" "$old_key" > "$out"
        chmod 600 "$out"
        echo "MT5-$n  wrote MQL5\\Presets\\$ps_name  MASTER_ID=$ps_id  API_URL=$ps_url"
        if [ -z "$old_key" ]; then
            echo "MT5-$n  MASTER_KEY is EMPTY -- set it with:  mt5 setkey $n"
            echo "MT5-$n  (or Sync from the server, on the terminals panel)"
        else
            echo "MT5-$n  kept the MASTER_KEY already in the file"
        fi
        echo "MT5-$n  point the ini at it:  mt5 writeini $n ... --params $ps_name"
        echo "MT5-$n  a master is NOT bound to an account -- node bind refuses one"
        exit 0
    fi

    printf 'API_URL=%s\nSLAVE_ID=%s\n' "$ps_url" "$ps_id" > "$out"
    echo "MT5-$n  wrote MQL5\\Presets\\$ps_name  SLAVE_ID=$ps_id  API_URL=$ps_url"
    echo "MT5-$n  point the ini at it:  mt5 writeini $n ... --params $ps_name"
    echo "MT5-$n  and bind it:  tradesync fleetctl node bind --node $ps_id --account <id>"
    echo "MT5-$n  (the node row appears by itself the first time the EA posts)" ;;

  install-ea)
    # DISTRIBUTE A COMPILED EA INTO EVERY TERMINAL THAT NEEDS IT.
    #
    # usage: mt5 install-ea <file.ex5> [N...]
    #
    # Neither copier EA has an `#include`, which is why each compiles
    # standalone and why this is a copy rather than a build. It goes to
    # `MQL5/Experts/` in each terminal's PORTABLE tree -- without `/portable`
    # MT5 keeps its data in an AppData tree where the distributed EA is not,
    # which is the whole reason the terminals are portable installs.
    #
    # **IT WRITES NO ini AND ATTACHES NOTHING.** Having the file present and
    # having it attached are different states on purpose: a terminal can carry
    # an EA it does not run, and the hedge terminal is exactly that case.
    src=${2:-}
    [ -z "$src" ] && { echo "usage: mt5 install-ea <file.ex5> [N...]" >&2; exit 2; }
    [ -f "$src" ] || { echo "install-ea: no such file: $src" >&2; exit 2; }
    case "$src" in *.ex5) ;; *) echo "install-ea: not an .ex5: $src" >&2; exit 2 ;; esac
    shift 2
    targets="$*"; [ -z "$targets" ] && targets="$ALL"
    base=$(basename "$src")
    for n in $targets; do
        dest="/root/.wine/drive_c/MT5-$n/MQL5/Experts"
        if [ ! -d "/root/.wine/drive_c/MT5-$n" ]; then
            echo "MT5-$n  no terminal directory -- skipped"; continue
        fi
        mkdir -p "$dest"
        if cmp -s "$src" "$dest/$base"; then
            echo "MT5-$n  $base already current"
        else
            cp "$src" "$dest/$base" && echo "MT5-$n  $base installed"
        fi
    done
    echo
    echo "A terminal that is RUNNING keeps the copy it loaded at start."
    echo "Restart the ones you changed:  mt5 restart $targets" ;;

  setpass)
    # THE PASSWORD IS TYPED HERE AND NOWHERE ELSE.
    # It is read without echo and written straight into the terminal's own
    # startup.ini, which is chmod 600 and root-owned. Nothing is logged, nothing
    # is passed as an argument (arguments are visible in `ps`), and nothing goes
    # through a shell history.
    n=${2:-}
    [ -z "$n" ] && { echo "usage: mt5 setpass N" >&2; exit 2; }
    ini="/root/.wine/drive_c/MT5-$n/startup.ini"
    [ -f "$ini" ] || { echo "MT5-$n  no startup.ini" >&2; exit 2; }
    grep -q '^\[Common\]' "$ini" || {
        echo "MT5-$n  startup.ini has no [Common] block -- run the installer" >&2
        exit 2; }
    printf 'Password for MT5-%s: ' "$n" >&2
    stty -echo 2>/dev/null; read -r pw; stty echo 2>/dev/null; echo >&2
    [ -z "$pw" ] && { echo "nothing typed, nothing changed" >&2; exit 2; }
    tmp=$(mktemp); chmod 600 "$tmp"
    awk -v pw="$pw" '/^Password=/ { print "Password=" pw; next } { print }'         "$ini" > "$tmp" && mv "$tmp" "$ini"
    chmod 600 "$ini"
    echo "MT5-$n  password stored; it will log itself in from now on"
    unset pw ;;

  setkey)
    # THE MASTER KEY IS TYPED HERE AND NOWHERE ELSE, for the same reason
    # `setpass` exists: read without echo, never an argument (arguments are
    # visible in `ps`), never a shell history entry.
    #
    # **IT GOES IN THE PRESET, NOT THE EA'S INPUT BOX.** MT5 rebuilds an
    # expert's inputs from the `.set` named by `ExpertParameters=` every time
    # it attaches, so a key typed into the running EA lasts exactly until the
    # terminal closes and then the old one is back. That is a real incident:
    # the key was rotated on the server, typed into the input box, and the
    # next restart silently reverted it.
    n=${2:-}
    [ -z "$n" ] && { echo "usage: mt5 setkey N   (key on stdin)" >&2; exit 2; }
    dir="/root/.wine/drive_c/MT5-$n"
    ini="$dir/startup.ini"
    [ -d "$dir" ] || { echo "MT5-$n  no such terminal" >&2; exit 2; }
    # Which preset? The one startup.ini actually launches with, so this can
    # never write a file the EA does not read.
    params=""
    [ -f "$ini" ] && params=$(tr -d '\r' < "$ini" | awk -F= \
        '/^ExpertParameters=/ { sub(/^ExpertParameters=/, ""); print; exit }' "$ini")
    [ -z "$params" ] && params="trade_master.set"
    set_file="$dir/MQL5/Presets/$params"
    [ -f "$set_file" ] || {
        echo "MT5-$n  $params does not exist -- write it with 'mt5 preset' first" >&2
        exit 2; }
    grep -aqi '^MASTER_KEY=' "$set_file" || {
        echo "MT5-$n  $params has no MASTER_KEY line -- this is not a master terminal" >&2
        exit 2; }
    printf 'Master key for MT5-%s: ' "$n" >&2
    stty -echo 2>/dev/null; read -r mk; stty echo 2>/dev/null; echo >&2
    [ -z "$mk" ] && { echo "nothing typed, nothing changed" >&2; exit 2; }
    tmp=$(mktemp); chmod 600 "$tmp"
    # Only the one line; everything else in the preset is left exactly as it
    # was. The EA reads API_URL and MASTER_ID from here too.
    awk -v mk="$mk" 'BEGIN{IGNORECASE=1} /^MASTER_KEY=/ { print "MASTER_KEY=" mk; next } { print }' \
        "$set_file" > "$tmp" && mv "$tmp" "$set_file"
    chmod 600 "$set_file"
    echo "MT5-$n  master key written to $params"
    echo "MT5-$n  RESTART the terminal for the EA to pick it up"
    unset mk ;;

  savetemplate)
    # CAPTURE WHAT IS ON SCREEN NOW AS THIS TERMINAL'S TEMPLATE.
    # MT5 serialises a chart -- expert, inputs and all -- only when it
    # exits, so this has to stop the terminal to read what it saved. That
    # is the whole reason the EA had to be re-attached by hand: nothing
    # ever captured it. Attach or re-tune the expert in the GUI, run this,
    # and every future start comes back with it.
    n=${2:-}
    [ -z "$n" ] && { echo "usage: mt5 savetemplate N" >&2; exit 2; }
    dir="/root/.wine/drive_c/MT5-$n/$PROFILE_REL"
    tpl="$TEMPLATE_DIR/$n"
    was_running=""
    [ -n "$(pid_of "$n")" ] && was_running=1
    if [ -n "$was_running" ]; then stop_one "$n" >/dev/null; sleep 3; fi
    if ! ls "$dir"/*.chr >/dev/null 2>&1; then
        echo "MT5-$n  nothing saved -- the terminal wrote no charts" >&2
        [ -n "$was_running" ] && { start_one "$n" >/dev/null; wait_for_window "$n" >/dev/null; }
        exit 1
    fi
    mkdir -p "$tpl"
    rm -f "$tpl"/*.chr
    # **CAPTURED CHART BY CHART, NOT DIRECTORY BY DIRECTORY.** What is on the
    # screen is whatever somebody attached in the GUI, and that is precisely
    # how an undeclared trading EA got into the master's template and stayed
    # there for eight weeks. A capture that silently preserves it would make
    # this command the way the hole gets re-opened.
    for f in "$dir"/*.chr; do
        [ -f "$f" ] || continue
        sym=$(iconv -f UTF-16LE -t UTF-8 "$f" 2>/dev/null | tr -d "\r" \
               | grep -m1 '^symbol=' | cut -d= -f2)
        exp=$(expert_in_chart "$f")
        if ! expert_is_allowed "$exp"; then
            echo "  $(basename "$f")  ${sym:-?}  $exp  NOT SAVED -- not one of" \
                 "[$ALLOWED_EXPERTS]" >&2
            continue
        fi
        cp -f "$f" "$tpl"/
        echo "  $(basename "$f")  ${sym:-?}  ${exp:-no expert}"
    done
    echo "MT5-$n  template saved in $tpl" \
         "($(find "$tpl" -maxdepth 1 -name '*.chr' | wc -l) chart(s))"
    if [ -n "$was_running" ]; then
        start_one "$n" >/dev/null && wait_for_window "$n"
    fi ;;

  heal)
    # ONE PASS OF THE WATCHDOG. Run by tradesync-heal.timer every two minutes.
    if [ -e "$HEAL_INHIBIT" ]; then
        echo "heal inhibited by $HEAL_INHIBIT"; exit 0
    fi
    [ -f "$TRADESYNC_ENV" ] || { echo "no $TRADESYNC_ENV" >&2; exit 0; }
    # shellcheck disable=SC1090
    set -a; . "$TRADESYNC_ENV"; set +a
    db=${TRADESYNC_DB:-/opt/tradesync/tradesync/live/tradesync.db}
    [ -f "$db" ] || { echo "no database at $db" >&2; exit 0; }

    # **STALENESS IS ONLY EVIDENCE IF THE THING RECORDING IT IS ALIVE.**
    # `last_ping` advances only when the API writes a slave sync, so if
    # tradesync is down every node freezes at once and all six terminals
    # look dead. Without this check the watchdog would restart the entire
    # fleet -- healthy, logged in, holding nothing wrong -- every fifteen
    # minutes, for as long as the API stayed down. The fault would be one
    # process and the response would be six terminals.
    if ! curl -sf --max-time 5 http://127.0.0.1:8080/health >/dev/null 2>&1; then
        echo "API is not answering -- terminals are not the fault here"
        logger -t mt5-heal "skipped: API down, staleness proves nothing"
        exit 0
    fi

    mkdir -p "$HEAL_STATE"
    now=$(date -u +%s)
    for n in ${2:-$ALL}; do
        # Parked on purpose. This watchdog exists to notice a terminal that
        # DIED; one taken out of service is not a fault, and restarting it is
        # the opposite of what was asked for. Asked FIRST, because a parked
        # terminal is left alone whether or not it is a fleet node.
        if [ -e "$PARK_DIR/$n" ]; then
            echo "MT5-$n  parked -- not healing"; continue
        fi

        node=$(node_of "$n")
        if [ -z "$node" ]; then
            # **A FACTORY TERMINAL IS NOT A SILENT SLAVE.**
            #
            # MT5-1 and MT5-2 carry the funding factory's prop and hedge
            # accounts. They have no Trade_S, so no preset, so no node, so
            # nothing of theirs ever writes `last_ping` -- and on 11 Nov 2026
            # that read as death: their OLD slave rows (Slave_01, Slave_02)
            # went stale the moment the EA came off, and this watchdog stopped
            # both terminals every sixteen minutes to cure it.
            #
            # It got worse than a flap. One stop raced the prop agent's
            # reconnect, and `MetaTrader5.initialize(path=...)` starts a
            # terminal it cannot reach -- without `/config:startup.ini`, so
            # without credentials. MT5-1 came back sitting on a login dialog.
            # (The agent now refuses to be that second starter; see
            # `_terminal_is_running` in prop_hedge/mt5/session.py.)
            #
            # So for a terminal with no node, staleness cannot be the test and
            # being alive is: start it if it is down, and otherwise say
            # nothing. `start_one` is the only thing that knows about
            # startup.ini, which is the whole point.
            if [ -n "$(pid_of "$n")" ]; then continue; fi
            echo "MT5-$n  down, no fleet node -- starting it"
            if [ -n "$HEAL_DRY" ]; then
                echo "  (dry run, nothing started)"; continue
            fi
            logger -t mt5-heal "MT5-$n was not running and is not parked; started it"
            start_one "$n" >/dev/null && wait_for_window "$n" >/dev/null
            continue
        fi
        row=$(sqlite3 "$db" "SELECT CAST((julianday('now') -
                 julianday(last_ping)) * 86400 AS INT),
                 COALESCE(account_id, 0) FROM node WHERE node_id='$node'"               2>/dev/null)
        [ -z "$row" ] && continue
        age=${row%%|*}; acct=${row##*|}
        [ -z "$age" ] && continue

        # **THE NODE IS REPORTING, SO ANY EARLIER HEAL IS CONCLUDED.**
        # Clearing the stamp here is what makes the cooldown count
        # consecutive FAILURES instead of counting time since the last
        # restart. Without it a heal that worked blocks the next real
        # outage for the rest of the window -- measured at fifteen
        # minutes of a fleet with no signal source, the watchdog
        # declining to act and saying so once every two minutes.
        if [ "$age" -lt "$HEAL_STALE_SECONDS" ]; then
            # IT IS REPORTING, so whatever was wrong is over: the attempt
            # count goes with the state file, and so does any `heal is not
            # working` alert raised while it was not. An alert that outlives
            # its condition is one nobody believes the next time.
            clear_heal_alert "$n"
            continue
        fi

        # **NEVER RESTART A TERMINAL HOLDING A POSITION.** Reconnecting is
        # cheap when the account is flat and is not when it is not: the EA
        # would come back mid-trade and have to re-derive what it owns. A
        # stale terminal with something open is a human's problem, and the
        # alert for it has already been raised.
        if [ "$acct" != "0" ]; then
            open=$(sqlite3 "$db" "SELECT COUNT(*) FROM execution
                     WHERE account_id=$acct AND status='open'" 2>/dev/null)
            if [ "${open:-0}" != "0" ]; then
                echo "MT5-$n  stale ${age}s but holds $open position(s) -- left alone"
                continue
            fi
        fi

        # The state file is "<when> <consecutive restarts that did not
        # work>". A bare timestamp is what it held before, and a bare
        # timestamp cannot tell a terminal that came back from one that has
        # been restarted seven hundred times.
        stamp="$HEAL_STATE/$n"
        tries=0
        if [ -f "$stamp" ]; then
            read -r last tries < "$stamp" 2>/dev/null || true
            last=${last:-0}; tries=${tries:-0}
            since=$(( now - last ))
            if [ "$since" -lt "$HEAL_COOLDOWN_SECONDS" ]; then
                echo "MT5-$n  stale ${age}s, healed ${since}s ago -- waiting"
                continue
            fi
        fi
        # This terminal is stale AGAIN after the last restart, so that restart
        # did not work. Counted here rather than after the attempt, because
        # the only evidence a restart worked is the node reporting afterwards
        # -- which is exactly what `age` above has just said it has not done.
        tries=$(( tries + 1 ))
        # COUNTED BEFORE THE DRY-RUN GATE, so `HEAL_DRY=1` can say whether
        # this pass would escalate. The whole point of the flag is to exercise
        # the decision without restarting anything, and a dry run that cannot
        # reach the decision is not exercising it.
        if [ -n "$HEAL_DRY" ]; then
            echo "MT5-$n  WOULD RESTART -- $node stale ${age}s, flat, attempt $tries"
            [ "$tries" -ge "$HEAL_GIVEUP" ] &&                 echo "MT5-$n  WOULD RAISE mt5_heal_failing -- $tries restarts, still silent"
            continue
        fi
        echo "$now $tries" > "$stamp"
        echo "MT5-$n  stale ${age}s, flat -- restarting ($node), attempt $tries"
        logger -t mt5-heal "restarting MT5-$n: $node stale ${age}s, no open positions (attempt $tries)"
        if [ "$tries" -ge "$HEAL_GIVEUP" ]; then
            heal_is_not_working "$n" "$node" "$age" "$tries"
        fi
        stop_one "$n"; sleep 3; start_one "$n" && wait_for_window "$n"
    done ;;

  ea)
    # WHICH EXPERTS ARE ACTUALLY ON THESE TERMINALS.
    # `status` answers "is the process up", and through both the 1 and the 2
    # September outages the answer was yes on all five while the fleet copied
    # nothing: MT5 drops an expert on a symbol synchronization timeout and a
    # removed expert never retries. The terminal log is the only place that
    # says so, and it is UTF-16, which is why nobody read it.
    #
    # EVERY expert, not the last event: a terminal can carry more than one
    # and reporting only the last would hide precisely the failure this exists
    # to find. It also NAMES anything outside ALLOWED_EXPERTS, because an EA
    # attached by hand in the GUI is invisible to every file-level guard in
    # this script -- and by hand in the GUI is how SessionsStrategy came to be
    # trading the master account for eight weeks.
    for n in ${2:-$ALL}; do
        log="/root/.wine/drive_c/MT5-$n/logs/$(date -u +%Y%m%d).log"
        if [ ! -f "$log" ]; then echo "MT5-$n  no log for today"; continue; fi
        # tr -d '\r' is load-bearing: the converted lines keep their CRLF, so
        # every end-of-line pattern silently fails without it.
        out=$(iconv -f UTF-16LE -t UTF-8 "$log" 2>/dev/null | tr -d '\r' \
              | sed -nE 's/.*expert ([^ ]+) \(([^)]+)\) (loaded successfully|removed).*/\1|\2|\3/p' \
              | awk -F'|' '{ last[$1"|"$2] = $3 }
                            END { for (k in last) print k "|" last[k] }' \
              | sort)
        if [ -z "$out" ]; then
            echo "MT5-$n  no expert has been loaded today"; continue
        fi
        echo "$out" | while IFS='|' read -r name chart state; do
            if ! expert_is_allowed "$name"; then
                echo "MT5-$n  $name ($chart)  **UNDECLARED EXPERT** -- it is" \
                     "trading an account nobody asked it to. Take it off the" \
                     "chart, and delete its .ex5 from MT5-$n/MQL5/Experts so" \
                     "it cannot be attached again." >&2
                continue
            fi
            case "$state" in
                "loaded successfully")
                    echo "MT5-$n  $name ($chart)  attached" ;;
                *)  echo "MT5-$n  $name ($chart)  REMOVED -- not running" ;;
            esac
        done
    done ;;

  status)
    echo "X sessions on this box: $(ls /tmp/.X11-unix/ 2>/dev/null | sed 's/^X/:/' | tr '\n' ' ')"
    echo "you are looking at:     $(current_display)"
    echo
    for n in $ALL; do
        pid=$(pid_of $n)
        if [ -n "$pid" ]; then
            d=$(display_of $pid)
            if [ "$d" = "$(current_display)" ] || [ "${d%.0}" = "$(current_display)" ]; then
                echo "MT5-$n  running  pid $pid  on $d  <- visible here"
            else
                echo "MT5-$n  running  pid $pid  on $d  (another session -- you cannot see it)"
            fi
        else
            echo "MT5-$n  stopped"
        fi
    done ;;
  *) echo "usage: mt5 {start|stop|restart|label|ea|heal} [N...]" >&2
     echo "       mt5 status   |   mt5 setpass N   |   mt5 savetemplate N" >&2
     echo "       mt5 setkey N   (master key, on stdin)" >&2
     echo "       mt5 writeini N --login L --server S [--symbol SYM]" >&2
     echo "                      [--period H1] [--expert Trade_S]" >&2
     echo "                      [--params trade_slave.set]  <- the EA's inputs;" >&2
     echo "                          a slave without it reports as Slave_01" >&2
     echo "                      (no --expert = no Expert= line, which is" >&2
     echo "                       CORRECT for the hedge terminal)" >&2
     echo "       mt5 clone <source N> <new N>   |   mt5 destroy N --confirm N" >&2
     echo "       mt5 preset N --slave-id ID [--api-url URL] [--name F.set]" >&2
     echo "       mt5 install-ea <file.ex5> [N...]" >&2
     exit 2 ;;
esac
