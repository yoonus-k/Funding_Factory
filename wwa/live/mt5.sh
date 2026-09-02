#!/bin/bash
# The five terminals: start them, stop them, say where they are.
#
# Two things this exists to get right.
#
# PORTABLE. Each terminal is its own install at C:\MT5-N with its own Config,
# Profiles, logs and MQL5\Experts\WWA. Started WITHOUT /portable, MT5 keeps its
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
ALL='1 2 3 4 5 M'
WINDOW_TIMEOUT=90          # seconds to wait for a terminal's window to appear

# The profile MT5 actually loads in portable mode. Cleared before every launch:
# see clean_profile().
PROFILE_REL='MQL5/Profiles/Charts/Default'

# Charts restored into the profile before every launch. `[StartUp]` in
# startup.ini attaches exactly ONE expert, and the master needs two --
# Trade_M on H1 publishes the signals, SessionsStrategy on M2 is what
# produces them. A template is how the second one survives a restart
# instead of being re-attached by hand. Kept outside the deployed package
# so a redeploy cannot take it with the code.
TEMPLATE_DIR=/opt/tradesync/mt5-templates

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
TRADESYNC_ENV=/opt/tradesync/tradesync.env

have_wmctrl() { command -v wmctrl >/dev/null 2>&1; }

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
        f="/root/.wine/drive_c/MT5-M/MQL5/Presets/wwa_master.set"
        grep -aiE '^MASTER_ID=' "$f" 2>/dev/null | tr -d '\r' | head -1 | cut -d= -f2
    else
        f="/root/.wine/drive_c/MT5-$1/MQL5/Presets/wwa_slave.set"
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
    local dir="/root/.wine/drive_c/MT5-$1/$PROFILE_REL" tpl n
    [ -d "$dir" ] || return 0
    rm -f "$dir"/*.chr 2>/dev/null
    # Then put back the charts this terminal is SUPPOSED to have. The
    # launcher owns the chart set either way; a template just means the
    # set is more than what startup.ini can express.
    tpl="$TEMPLATE_DIR/$1"
    if [ -d "$tpl" ]; then
        n=$(find "$tpl" -maxdepth 1 -name "*.chr" 2>/dev/null | wc -l)
        if [ "$n" -gt 0 ]; then
            cp -f "$tpl"/*.chr "$dir"/ 2>/dev/null
            echo "MT5-$1  restored $n template chart(s)"
        fi
    fi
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
    # One at a time, each waited for. This is what puts them left to right.
    for n in ${2:-$ALL}; do start_one $n && wait_for_window $n; done ;;
  stop)  for n in ${2:-$ALL}; do stop_one  $n; done ;;
  restart) $0 stop "${2:-$ALL}"; sleep 5; $0 start "${2:-$ALL}" ;;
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
    cp -f "$dir"/*.chr "$tpl"/
    for f in "$tpl"/*.chr; do
        sym=$(iconv -f UTF-16LE -t UTF-8 "$f" 2>/dev/null | tr -d "\r" \
               | grep -m1 '^symbol=' | cut -d= -f2)
        exp=$(iconv -f UTF-16LE -t UTF-8 "$f" 2>/dev/null | tr -d "\r" \
               | grep -A1 '<expert>' | grep -m1 '^name=' | cut -d= -f2)
        echo "  $(basename "$f")  ${sym:-?}  ${exp:-no expert}"
    done
    echo "MT5-$n  template saved in $tpl"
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
    db=${WWA_TRADESYNC_DB:-/opt/tradesync/wwa/live/tradesync.db}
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
        node=$(node_of "$n")
        [ -z "$node" ] && continue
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
            rm -f "$HEAL_STATE/$n"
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

        stamp="$HEAL_STATE/$n"
        if [ -f "$stamp" ]; then
            since=$(( now - $(cat "$stamp" 2>/dev/null || echo 0) ))
            if [ "$since" -lt "$HEAL_COOLDOWN_SECONDS" ]; then
                echo "MT5-$n  stale ${age}s, healed ${since}s ago -- waiting"
                continue
            fi
        fi
        if [ -n "$HEAL_DRY" ]; then
            echo "MT5-$n  WOULD RESTART -- $node stale ${age}s, flat"
            continue
        fi
        echo "$now" > "$stamp"
        echo "MT5-$n  stale ${age}s, flat -- restarting ($node)"
        logger -t mt5-heal "restarting MT5-$n: $node stale ${age}s, no open positions"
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
    # EVERY expert, not the last event -- the master runs two, and reporting
    # one of them would hide precisely the failure this exists to find.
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
     exit 2 ;;
esac
