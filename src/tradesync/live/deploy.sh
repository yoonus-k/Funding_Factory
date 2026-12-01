#!/bin/bash
# =============================================================
# Trade Sync Engine - VPS Deployment Script
# Run this on your Ubuntu 24.04 VPS, FROM THE DIRECTORY HOLDING `tradesync/`:
#
#     bash tradesync/live/deploy.sh
#
# From Windows you do not run this by hand -- `tradesync/live/push.ps1` uploads the
# package and invokes it over SSH in one command. See docs/guide/deploy_hostinger.md.
#
# It ships the whole `tradesync` package, not a hand-picked subset. The live service
# is `tradesync.live.api:app` and the CLI is `python -m tradesync.live.fleetctl` -- one
# package, one copy of the seating rules, and the control centre can draw the
# real rotation calendar because the chart code is on the box.
#
# Phase 0 of docs/plans/copier/production_plan.md. What changed from the first version:
#
#   * The API requires a key on every endpoint.
#   * With DOMAIN set, Caddy terminates TLS and uvicorn binds to localhost
#     only -- port 8080 stops being reachable from the internet at all.
#     WITHOUT TLS THE API KEY IS SENT IN CLEARTEXT ON EVERY REQUEST, which
#     makes the auth close to decorative against anyone on the path.
#   * Restart=on-failure with a burst limit, not Restart=always. The old
#     setting turned a crash loop into an invisible state reset; the risk
#     state now survives a restart, but a service that will not stay up
#     should stop and say so rather than flap.
#   * Backups. An untested backup is not a backup -- restore one before
#     you trade this.
#
# THE SCRIPT IS RUN MORE THAN ONCE. Everything below is written for the second
# run, not the first, because that is the one that happens with real accounts
# attached. Four things were first-install-only and are now not:
#
#   * The code is STAGED and SWAPPED, not copied over the top. `cp -r` merges,
#     so a module deleted from the repo lived on in /opt/tradesync and kept
#     being importable -- a stale copy of a rule the whole design says exists
#     once. The previous tree is kept as `tradesync.old` for a one-line rollback.
#   * The service is STOPPED across the swap. uvicorn importing a half-copied
#     package is a crash loop whose cause is invisible ten minutes later.
#   * `tradesync.env` is PRESERVED. It was rewritten from the environment every
#     run, so a redeploy that did not re-export TRADESYNC_TELEGRAM_BOT_TOKEN silently
#     turned alerting off and left the box looking healthy.
#   * The firewall is actually ENABLED, after allowing SSH. `ufw allow` against
#     an inactive ufw returns success, changes nothing, and reads in the log
#     exactly like a firewall being configured.
# =============================================================

set -euo pipefail

DOMAIN="${DOMAIN:-}"                      # e.g. DOMAIN=sync.example.com bash deploy.sh
APP_DIR=/opt/tradesync
ENV_FILE="$APP_DIR/tradesync.env"

# LOCAL_ONLY=1 -- bind 127.0.0.1 and open NOTHING.
#
# For the deployment where the clients are on this box: MT5 under Wine reaches
# the API on loopback, so the request never touches a network. That is also why
# the EA endpoints carry no credential at all (see auth.py) and why this script
# refuses them at Caddy. It makes the usual no-domain compromise -- 0.0.0.0:8080
# in the clear -- not a compromise worth making but simply wrong, since the port
# would be open to the internet for a caller that was always going to be local.
# The dashboard comes over an SSH tunnel until a certificate exists.
LOCAL_ONLY="${LOCAL_ONLY:-0}"

echo "=== Trade Sync Engine Deployment ==="
if [ -z "$DOMAIN" ] && [ "$LOCAL_ONLY" != "1" ]; then cat <<'WARN'

  !! DOMAIN is not set, so this deploys plain HTTP on :8080.
  !! The dashboard key and everything it reads cross the internet in cleartext,
  !! and the EA endpoints -- which take no credential -- are open to the world.
  !! Point a domain at this box and re-run:  DOMAIN=sync.example.com bash deploy.sh
  !! If the clients are ON this box, you want LOCAL_ONLY=1 instead.

WARN
fi

# 0. Does the certificate have a chance of being issued?
#
# Let's Encrypt validates over port 80 against the name's A record. If that
# record does not point here, Caddy fails, retries, and keeps failing -- and by
# then uvicorn is bound to 127.0.0.1 and 8080 is closed, so the API is
# unreachable from anywhere. Refusing now is a five-second fix; discovering it
# after the switch is an outage with no obvious cause.
if [ -n "$DOMAIN" ] && [ "${SKIP_DNS_CHECK:-0}" != "1" ]; then
  echo "[0/8] Checking $DOMAIN resolves to this box..."
  resolved=$(getent hosts "$DOMAIN" | awk '{print $1}' | head -1 || true)
  public=$(curl -fsS --max-time 10 https://api.ipify.org 2>/dev/null || true)
  [ -n "$public" ] || public=$(hostname -I | awk '{print $1}')
  if [ -z "$resolved" ]; then
    echo "!! $DOMAIN does not resolve. Create an A record pointing at $public,"
    echo "!! wait for it to propagate, then re-run. (SKIP_DNS_CHECK=1 to override.)"
    exit 1
  fi
  if [ "$resolved" != "$public" ]; then
    echo "!! $DOMAIN resolves to $resolved but this box is $public."
    echo "!! Fix the A record, or SKIP_DNS_CHECK=1 if you are behind a proxy."
    exit 1
  fi
  echo "      $DOMAIN -> $resolved  ok"
fi

# 1. System packages
echo "[1/8] Installing Python..."
apt update -y
apt install -y python3 python3-pip python3-venv sqlite3 ufw curl

# 2. Stage the new code
#
# The WHOLE package goes up, not a hand-picked subset. An earlier version copied
# twelve named files plus three more into a `tradesync_src/` directory that
# seating_bridge.py loaded by path, to keep numpy and pandas off the box. That
# bought a deployment step which could silently ship a stale copy of the duty
# rule -- and it is moot now the control centre draws the real rotation
# calendar, which needs the chart code anyway. One package, one copy.
#
# Staged next to the install rather than swapped in place, so the window where
# the service is down is the `mv` in step 6 and not the whole upload.
echo "[2/8] Staging the package..."
[ -d tradesync/live ] || { echo "!! run this from the directory holding tradesync/: bash tradesync/live/deploy.sh"; exit 1; }
mkdir -p "$APP_DIR"
chmod 700 "$APP_DIR"
STAGE="$APP_DIR/.stage"
rm -rf "$STAGE"
mkdir -p "$STAGE"
cp -r tradesync "$STAGE/"
cp tradesync/live/requirements.txt "$APP_DIR/"
# Scratch state and live credentials from a developer machine must not travel
# to the server. The bootstrap key is re-minted here if the key table is empty.
find "$STAGE/tradesync" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
rm -f "$STAGE/tradesync/live/tradesync.db" "$STAGE/tradesync/live/tradesync.db-wal" \
      "$STAGE/tradesync/live/tradesync.db-shm" "$STAGE/tradesync/live/bootstrap_admin_key.txt"

# 3. Virtualenv -- built before the service stops, so the outage is the swap only
echo "[3/8] Creating virtual environment..."
cd "$APP_DIR"
[ -d venv ] || python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

# 4. Environment file -- config, not secrets in the unit file
#
# Written once. A redeploy leaves it alone: it is the only place the Telegram
# credentials live, and regenerating it from an environment that no longer has
# them is how alerting gets switched off by accident. Edit it directly and
# `systemctl restart tradesync`.
# TWO credentials, one per thing reachable from off this box -- see auth.py.
#
#   TRADESYNC_DASHBOARD_KEY  the control centre. Entered once in the browser.
#   TRADESYNC_MASTER_KEY     the master EA, which runs on the TRADER'S machine and
#                      posts trades in over the public domain. Deliberately not
#                      the dashboard key: that one halts the fleet and resets
#                      the database, and it has no business in an MT5 input.
#
# Both are minted here once and never regenerated. A redeploy that rotated the
# dashboard key would log the operator out of their own control centre with no
# warning; one that rotated the master key would stop every trade being copied
# and say nothing about it. Pass either variable to set a specific value.
DASH_KEY="${TRADESYNC_DASHBOARD_KEY:-}"
MSTR_KEY="${TRADESYNC_MASTER_KEY:-}"

if [ -f "$ENV_FILE" ]; then
  echo "[4/8] Keeping existing $ENV_FILE (edit it by hand to change alerting)."
  # Only add a key if there is not one already, or rewrite it if the caller
  # explicitly supplied one on the command line.
  if [ -n "$DASH_KEY" ]; then
    if grep -q '^TRADESYNC_DASHBOARD_KEY=' "$ENV_FILE"; then
      sed -i "s|^TRADESYNC_DASHBOARD_KEY=.*|TRADESYNC_DASHBOARD_KEY=$DASH_KEY|" "$ENV_FILE"
    else
      echo "TRADESYNC_DASHBOARD_KEY=$DASH_KEY" >> "$ENV_FILE"
    fi
    echo "      dashboard key REPLACED -- re-enter it in the browser."
  elif ! grep -q '^TRADESYNC_DASHBOARD_KEY=' "$ENV_FILE"; then
    DASH_KEY="$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')"
    echo "TRADESYNC_DASHBOARD_KEY=$DASH_KEY" >> "$ENV_FILE"
  fi
  if [ -n "$MSTR_KEY" ]; then
    if grep -q '^TRADESYNC_MASTER_KEY=' "$ENV_FILE"; then
      sed -i "s|^TRADESYNC_MASTER_KEY=.*|TRADESYNC_MASTER_KEY=$MSTR_KEY|" "$ENV_FILE"
    else
      echo "TRADESYNC_MASTER_KEY=$MSTR_KEY" >> "$ENV_FILE"
    fi
    echo "      master key REPLACED -- update the master EA's MASTER_KEY input."
  elif ! grep -q '^TRADESYNC_MASTER_KEY=' "$ENV_FILE"; then
    MSTR_KEY="$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')"
    echo "TRADESYNC_MASTER_KEY=$MSTR_KEY" >> "$ENV_FILE"
  fi
  # `TRADESYNC_AUTH_MODE` was the per-node key system's migration switch. It is dead
  # config now, and a stale row in an env file is how a setting comes back.
  sed -i '/^TRADESYNC_AUTH_MODE=/d' "$ENV_FILE"
else
  echo "[4/8] Writing environment file..."
  [ -n "$DASH_KEY" ] || \
    DASH_KEY="$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')"
  [ -n "$MSTR_KEY" ] || MSTR_KEY="$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')"
  cat > "$ENV_FILE" <<EOF
# The dashboard key. Entered once in the browser, then kept in localStorage.
TRADESYNC_DASHBOARD_KEY=$DASH_KEY
# The master EA's key. The master is the signal source and runs on the trader's
# own machine, so its posts cross the internet and are authenticated. The SLAVE
# terminals carry no credential -- they reach the API over loopback.
TRADESYNC_MASTER_KEY=$MSTR_KEY
TRADESYNC_DB=$APP_DIR/tradesync.db
# THE CHANNEL. Unset = every message is still WRITTEN to the \`notification\`
# table and marked \`dropped\`, so you can read what would have gone out before
# you turn it on. A dashboard showing a red dot only helps if someone is
# looking at it.
#
# Mint the bot with @BotFather, make the supergroup, enable Topics, and add the
# bot as an admin with post / edit / pin. These land on the box that holds the
# trading keys, so they are yours to create.
TRADESYNC_TELEGRAM_BOT_TOKEN=${TRADESYNC_TELEGRAM_BOT_TOKEN:-}
TRADESYNC_TELEGRAM_CHAT_ID=${TRADESYNC_TELEGRAM_CHAT_ID:-}
# message_thread_id of each topic. Unset is degraded but working: that topic's
# messages fall to the group's general thread instead of its own.
TRADESYNC_TELEGRAM_ALERT_THREAD=${TRADESYNC_TELEGRAM_ALERT_THREAD:-}
TRADESYNC_TELEGRAM_ACTIVITY_THREAD=${TRADESYNC_TELEGRAM_ACTIVITY_THREAD:-}
# The plain domain, for "open in dashboard". NEVER a key: a Telegram group is a
# place messages get forwarded out of, and the dashboard key halts the fleet
# and resets the database.
TRADESYNC_DASHBOARD_URL=${TRADESYNC_DASHBOARD_URL:-${DOMAIN:+https://$DOMAIN}}
EOF
fi
chmod 600 "$ENV_FILE"

# 5. systemd service
echo "[5/8] Creating systemd service..."
if [ -n "$DOMAIN" ] || [ "$LOCAL_ONLY" = "1" ]; then BIND=127.0.0.1; else BIND=0.0.0.0; fi
cat > /etc/systemd/system/tradesync.service <<EOF
[Unit]
Description=Trade Sync Engine API
After=network.target
# These two belong in [Unit], not [Service]. systemd logged
# "Unknown key name 'StartLimitIntervalSec' in section 'Service', ignoring"
# on every reload and applied no limit at all -- so the burst guard below was
# decoration, and a service crash-looping on a bad config would have restarted
# forever exactly as the comment says it must not.
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
LimitNOFILE=65535
# --no-access-log, because the fleet polls and the access log is not the
# record. Five terminals produced ~20 lines a second of "GET /trades/active
# 200 OK", and journald stored it, rsyslog copied it into /var/log/syslog and
# Caddy logged its own: 1.3 GB in three days to say nothing happened. What DID
# happen is in the database -- every routing decision, every execution, every
# operator action in audit_log -- which is where the control centre reads it
# from. Errors, tracebacks and startup messages are unaffected; they are not
# access-log lines.
ExecStart=$APP_DIR/venv/bin/uvicorn tradesync.live.api:app --host $BIND --port 8080 --timeout-keep-alive 5 --no-access-log
# on-failure + a burst limit: a service that cannot start should stay down
# and be visible, not restart forever in the background.
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload

# 6. Swap the code in -- the only moment the API is down
#
# From here on a failure leaves the service stopped, so say how to get back
# rather than dying on a bare `set -e` with no output but the shell's.
echo "[6/8] Swapping in the new package..."
trap 'echo "
!! Deploy failed with the service stopped. The previous tree is at $APP_DIR/tradesync.old:
!!   rm -rf $APP_DIR/tradesync && mv $APP_DIR/tradesync.old $APP_DIR/tradesync && systemctl start tradesync" >&2' ERR
systemctl stop tradesync 2>/dev/null || true
rm -rf "$APP_DIR/tradesync.old"
[ -d "$APP_DIR/tradesync" ] && mv "$APP_DIR/tradesync" "$APP_DIR/tradesync.old"
mv "$STAGE/tradesync" "$APP_DIR/tradesync"
rm -rf "$STAGE"
systemctl enable tradesync >/dev/null
systemctl start tradesync
# Past the swap: a later failure in Caddy or the backup timer is not an API
# outage, and the health check at the end reports on the service itself.
trap - ERR

# 7. TLS and the firewall
#
# `ufw allow` against an inactive ufw succeeds and does nothing, which is worse
# than no firewall because it reads like one. SSH is allowed FIRST and the
# enable is unconditional-but-announced: a box holding live trading credentials
# should not be sitting on the internet with every port open.
echo "[7/8] Firewall and TLS..."
ufw allow 22/tcp >/dev/null || true

# Ports this box needs that the deploy knows nothing about.
#
# A VPS that also runs the MT5 terminals has a desktop session on it, and
# turning on a firewall that has only heard of SSH and the API cuts XRDP off at
# the knees. The operator then discovers it when their RDP client stops
# connecting, with nothing obviously linking that to a deploy which "only
# touched the API". Name them and they survive:
#
#     TRADESYNC_ALLOW_PORTS=3389/tcp,5900/tcp bash tradesync/live/deploy.sh
ALLOW_PORTS="${TRADESYNC_ALLOW_PORTS:-}"
for p in ${ALLOW_PORTS//,/ }; do
  ufw allow "$p" >/dev/null || true
  echo "      keeping open: $p"
done
if [ -n "$DOMAIN" ]; then
  if ! command -v caddy >/dev/null; then
    apt install -y debian-keyring debian-archive-keyring apt-transport-https
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
      | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
      > /etc/apt/sources.list.d/caddy-stable.list
    apt update -y && apt install -y caddy
  fi
  # THE SLAVE WIRE PROTOCOL IS REFUSED HERE, AND THE MASTER'S IS NOT.
  #
  # That asymmetry is the whole topology in one rule:
  #
  #   slaves   run on THIS box, in Wine, and call 127.0.0.1. They carry no
  #            credential, because a key would authenticate a call to itself
  #            (auth.py). That reasoning holds exactly as long as nothing off
  #            the box can reach their endpoints -- so Caddy refuses them.
  #
  #   master   runs on the TRADER'S machine, wherever they are, and posts the
  #            trades everything else is derived from. It has to answer the
  #            public domain, so refusing it here is not an option; it presents
  #            TRADESYNC_MASTER_KEY instead and the app checks it.
  #
  # `/trades/*` cannot be one rule, because the master POSTS to /trades/open
  # and the slaves GET /trades/active. Each path is listed by which side owns
  # it, not by its prefix -- and a new endpoint therefore has to be classified
  # here deliberately rather than inheriting a prefix's answer by accident.
  #
  # 403, not 404: a path that lies about existing is a path someone debugs for
  # an hour.
  #
  # Everything the browser needs -- the page, /dashboard/data, /control/*,
  # /live/*, /admin/* -- passes through and is guarded by the dashboard key.
  cat > /etc/caddy/Caddyfile <<EOF
$DOMAIN {
    encode gzip

    # Slave-only, and Telegram, which is an on-box signal source.
    @loopback_only {
        path /trades/active /orders/pending /slaves/* /executions/closed /telegram/*
    }
    respond @loopback_only "this endpoint is reachable on loopback only" 403

    reverse_proxy 127.0.0.1:8080
    log {
        output file /var/log/caddy/tradesync.log
        # The dashboard key travels in a header, so it is not in the request
        # line -- do not add header logging here without stripping X-API-Key.
    }
}
EOF
  systemctl enable caddy
  systemctl restart caddy
  ufw allow 80/tcp  >/dev/null || true
  ufw allow 443/tcp >/dev/null || true
  ufw delete allow 8080/tcp 2>/dev/null || true
elif [ "$LOCAL_ONLY" = "1" ]; then
  echo "      LOCAL_ONLY -- bound to 127.0.0.1, no port opened."
  # A leftover rule from an earlier no-domain deploy would leave 8080 open to
  # the internet for a service that no longer listens there. Tidy it away.
  ufw delete allow 8080/tcp 2>/dev/null || true
else
  echo "      No DOMAIN -- opening 8080 in the clear."
  ufw allow 8080/tcp >/dev/null || true
fi
if [ "${TRADESYNC_SKIP_FIREWALL:-0}" = "1" ]; then
  echo "      TRADESYNC_SKIP_FIREWALL=1 -- leaving ufw as it is ($(ufw status | head -1))."
else
  ufw --force enable >/dev/null
  echo "      $(ufw status | head -1) -- SSH allowed, so this session survives."
fi

# 7b. The CLI wrapper -- the ONLY supported way to run the CLI on this box
#
# `cd /opt/tradesync && ./venv/bin/python -m tradesync.live.fleetctl ...` is what this
# script and the README used to print, and it is WRONG: it inherits no
# environment, so `db.py` falls back to <package>/tradesync.db and quietly
# creates a SECOND database. The service reads tradesync.env and opens
# /opt/tradesync/tradesync.db; the operator's commands then write somewhere
# else. Observed live: a fleet policy imported into the fallback file while the
# running service reported "no policy" and refused every slave with a 503.
#
# One entry point that sources the same env file systemd does, so there is one
# database by construction rather than by remembering.
cat > /usr/local/bin/tradesync <<EOF
#!/bin/bash
# Run a tradesync.live CLI against the SERVICE's database. Usage:
#   tradesync fleetctl policy import --file ./tradesync/config/defaults.yaml
#   tradesync rehearse --signals 40
set -euo pipefail
[ \$# -ge 1 ] || { echo "usage: tradesync <fleetctl|rehearse> [args...]" >&2; exit 2; }
set -a; . $ENV_FILE; set +a
cd $APP_DIR
exec $APP_DIR/venv/bin/python -m "tradesync.live.\$1" "\${@:2}"
EOF
chmod +x /usr/local/bin/tradesync

# 8. Backups -- every 15 minutes, kept for 7 days
echo "[8/8] Installing backup timer..."
mkdir -p /var/backups/tradesync
# **ONE A DAY, GZIPPED, SEVEN KEPT. It was ninety-six a day, uncompressed,
# eight days kept -- and this script put that back on every deploy.**
#
# 8 Nov 2026, Hostinger warning: /var/backups/tradesync held 769 full copies
# at 59 GB of an 80 GB used disk, on 96 GB total. Nothing was broken, which is
# why nothing caught it. The timer fired every 15 minutes and retention
# deleted at 8 days, both exactly as written: 96 x 8 = 768 files. The policy
# was sized when the database was 5 MB -- the August copies still in
# $APP_DIR are 5.6 MB -- and at 100 MB a copy it is 77 GB in steady state.
#
# The database is in steady state too and its size is also by design:
# telemetry is written on change, and with a floating position open "on
# change" is every five-second tick. 65,000 rows a day during a trading week,
# 1,713 on the Saturday when nothing moved.
#
# Measured here: 104,407,040 -> 22,495,173 gzipped. Seven days costs 154 MB.
#
# AND THIS BLOCK IS WHY IT CAME BACK. The first fix was applied to the box;
# the next deploy rewrote the script and the timer from here and restored the
# 15-minute policy within the hour. A machine fixed by hand is fixed until the
# next deploy; the fix has to live where the file is written.
cat > /usr/local/bin/tradesync-backup <<EOF
#!/bin/bash
set -e
DIR=/var/backups/tradesync
KEEP=7
STAMP=\$(date -u +%Y%m%dT%H%M%SZ)
TMP="\$DIR/.\$STAMP.db"        # dot-prefixed: the retention below never sees
                               # a half-written file, and nor does a restore.

# .backup is the only safe way to copy a live SQLite file; cp of a WAL
# database mid-write gives you a torn snapshot.
sqlite3 "$APP_DIR/tradesync.db" ".backup '\$TMP'"

# TO RESTORE:  zcat /var/backups/tradesync/<stamp>.db.gz > /tmp/restore.db
#              sqlite3 /tmp/restore.db "PRAGMA integrity_check;"
nice -n 10 gzip -6 "\$TMP"
mv "\$TMP.gz" "\$DIR/\$STAMP.db.gz"

# SEVEN AND NOT ONE. A backup protects against two different things: losing
# the box, where the latest copy is all you need -- and finding out that the
# data went wrong some time ago, where the latest copy is the broken one.
# At 22 MB apiece the extra six days cost 132 MB.
#
# BY COUNT, NOT BY AGE. An mtime rule deletes every copy you own if the box
# has been off for a week, which is the one moment you would want them.
ls -1t "\$DIR"/2*T*Z.db.gz 2>/dev/null | tail -n +\$((KEEP + 1)) | xargs -r rm -f
# ...and any uncompressed leftover from the old policy.
find "\$DIR" -maxdepth 1 -name '2*T*Z.db' -delete
EOF
chmod +x /usr/local/bin/tradesync-backup
cat > /etc/systemd/system/tradesync-backup.service <<'EOF'
[Unit]
Description=Trade Sync DB backup
[Service]
Type=oneshot
ExecStart=/usr/local/bin/tradesync-backup
EOF
cat > /etc/systemd/system/tradesync-backup.timer <<'EOF'
[Unit]
Description=Trade Sync DB backup, once a day
[Timer]
# 21:55 UTC, five minutes before the trading day rolls over at 22:00 UTC
# (01:00 Riyadh), so each file holds one complete settled trading day.
OnCalendar=*-*-* 21:55:00
Persistent=true
[Install]
WantedBy=timers.target
EOF

# 8b. The news calendar -- pulled on a timer, never on a request.
#
# THE FLEET'S OWN POLL IS THE BLACKOUT CLOCK; this is only the CALENDAR clock.
# Five terminals asking every 500 ms means the guard is evaluated ten times a
# second, so a window that opened a second ago is already acted on with nothing
# scheduled at all. What does need scheduling is the fetch -- and it must never
# happen inside a request, because an outbound HTTPS call with a twenty-second
# timeout in the path the slaves hit ten times a second is how the copier gets
# wedged.
#
# Half-hourly. Stored events do not go bad: what a refresh catches is an event
# ADDED or MOVED upstream.
echo "[8/8] Installing news calendar timer..."
cat > /usr/local/bin/tradesync-news <<EOF
#!/bin/bash
set -euo pipefail
set -a; . $ENV_FILE; set +a
cd $APP_DIR
exec $APP_DIR/venv/bin/python -m tradesync.live.fleetctl news refresh
EOF
chmod +x /usr/local/bin/tradesync-news
cat > /etc/systemd/system/tradesync-news.service <<'EOF'
[Unit]
Description=Trade Sync economic calendar refresh
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/bin/tradesync-news
EOF
cat > /etc/systemd/system/tradesync-news.timer <<'EOF'
[Unit]
Description=Refresh the economic calendar every 30 minutes
[Timer]
OnCalendar=*:0/30
# A box that was off must pull immediately rather than wait for the next half
# hour: the guard is only as good as the calendar behind it.
Persistent=true
OnBootSec=2min
[Install]
WantedBy=timers.target
EOF

# THE DAILY REPORT. Same shape as the news timer and for the same reason: an
# outbound HTTPS call must never happen on the path five terminals poll ten
# times a second. `notify digest` writes one outbox row and drains it.
#
# **Hourly, not daily, and the report itself decides whether it is due.** A
# fixed OnCalendar would have to hard-code the firm's reset hour into a unit
# file, where changing it means a redeploy -- and `notify_digest_hour_utc`
# already answers that question from the policy, which is the one place it can
# be changed without one. `dedupe_key` is the trading day, so the twenty-three
# hours that are not due cost one INSERT OR IGNORE and post nothing.
echo "[8/8] Installing the ledger reconciliation timer..."
# **THE GATE IN FRONT OF MULTI-HEDGE PHASE 1 IS A COUNT OF DAYS**, and a
# count of days needs something that runs on days. It recomputes sunk, K
# and the stage totals from the pair rows and compares them with the
# ledger; the verdict is stored per day in `factory_recon` so "clean for
# two weeks" is a SELECT rather than somebody's memory.
#
# Not in the API process: this walks every pair row and the API is
# serving five terminals at ten calls a second. Same rule as the news
# fetch.
cat > /usr/local/bin/tradesync-recon <<EOF
#!/bin/bash
set -euo pipefail
set -a; . $ENV_FILE; set +a
cd $APP_DIR
exec $APP_DIR/venv/bin/python -m tradesync.live.fleetctl factory recon --actor timer
EOF
chmod +x /usr/local/bin/tradesync-recon
cat > /etc/systemd/system/tradesync-recon.service <<'EOF'
[Unit]
Description=Trade Sync factory ledger reconciliation
[Service]
Type=oneshot
# It EXITS 1 on drift, which is the honest exit code for a check -- and
# systemd would then log a unit failure every day the books disagree.
# That is wanted: the alert is the operator's channel, the journal is the
# box's, and a quiet failure in both is how a fortnight of drift passes
# for a fortnight of clean.
ExecStart=/usr/local/bin/tradesync-recon
EOF
cat > /etc/systemd/system/tradesync-recon.timer <<'EOF'
[Unit]
Description=Reconcile the factory ledger against the pair rows, daily
[Timer]
# 22:10 UTC -- after the 21:00 firm-day roll and after the 21:55 backup,
# so the day being judged is closed and a copy of it already exists.
OnCalendar=*-*-* 22:10
# A box that was off still owes that day a verdict: a missing day breaks
# the streak exactly as a drifting one does, because nothing was checked.
Persistent=true
[Install]
WantedBy=timers.target
EOF

echo "[8/8] Installing the daily report timer..."
cat > /usr/local/bin/tradesync-digest <<EOF
#!/bin/bash
set -euo pipefail
set -a; . $ENV_FILE; set +a
cd $APP_DIR
exec $APP_DIR/venv/bin/python -m tradesync.live.fleetctl notify digest --if-due
EOF
chmod +x /usr/local/bin/tradesync-digest
cat > /etc/systemd/system/tradesync-digest.service <<'EOF'
[Unit]
Description=Trade Sync daily report to the channel
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/bin/tradesync-digest
EOF
cat > /etc/systemd/system/tradesync-digest.timer <<'EOF'
[Unit]
Description=Post the daily report at the firm's own reset hour
[Timer]
OnCalendar=*:02
# A box that was off through the reset hour still owes you the report, and the
# dedupe key stops a catch-up run posting a second one.
Persistent=true
OnBootSec=5min
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable tradesync-digest.timer >/dev/null
systemctl start tradesync-digest.timer
systemctl enable tradesync-backup.timer >/dev/null
systemctl start tradesync-backup.timer
systemctl enable tradesync-news.timer >/dev/null
systemctl start tradesync-news.timer
systemctl enable tradesync-recon.timer >/dev/null
systemctl start tradesync-recon.timer

echo "[8/8] Installing the terminal launcher and its watchdog..."

# THE LAUNCHER IS PART OF THE DEPLOY, AND IT WAS NOT.
# `mt5.sh` shipped in the package and was copied to /usr/local/bin by hand, so
# a rebuilt box came up with whatever was there before -- including, twice, an
# `ALL` line that did not contain the master.
if [ -f "$APP_DIR/tradesync/live/mt5.sh" ]; then
    # **STRIP CR, OR THE SHEBANG IS `#!/bin/bash` AND NOTHING RUNS.** This
    # repo is edited from Windows, where a careless write turns every LF into
    # CRLF -- and the error Linux gives for it is "cannot execute: required
    # file not found", which names neither the file nor the reason. The
    # watchdog then cannot run either, so the one thing that would have said
    # the launcher was broken is broken by the same change.
    sed 's/
$//' "$APP_DIR/tradesync/live/mt5.sh" > /tmp/mt5.install
    if bash -n /tmp/mt5.install 2>/dev/null; then
        install -m 755 /tmp/mt5.install /usr/local/bin/mt5
        echo "      /usr/local/bin/mt5 installed"
    else
        # NEVER INSTALL A LAUNCHER THAT DOES NOT PARSE. Leaving the working
        # one in place keeps the fleet up; replacing it with a broken one
        # takes the terminals down at the next restart and the watchdog with
        # them.
        echo "      /usr/local/bin/mt5 NOT installed: mt5.sh does not parse" >&2
    fi
    rm -f /tmp/mt5.install
fi

# NOTHING RESTARTS THE FLEET EXCEPT A HUMAN.
# `apt-daily-upgrade.timer` runs at 06:00 UTC with RandomizedDelaySec=60m --
# which is why the fleet died at 06:03 on 1 September and 06:53 on 2 September,
# one job with a different random offset. unattended-upgrades called
# needrestart, needrestart bounced mt5-display/mt5-fleet/mt5-view, and every
# terminal came back and dropped its expert on a symbol synchronization
# timeout. Upgrades still install; nothing bounces itself.
mkdir -p /etc/needrestart/conf.d
cat > /etc/needrestart/conf.d/90-tradesync-fleet.conf <<'EOF'
$nrconf{override_rc} = {
    qr(^mt5-)      => 0,
    qr(^tradesync) => 0,
    qr(^xrdp)      => 0,
};
$nrconf{restart} = "l";
EOF

cat > /etc/systemd/system/tradesync-heal.service <<'EOF'
[Unit]
# `safety.check_stale_nodes` says a terminal has gone silent within a minute.
# This is what does something about it: on 1 and 2 September the terminals were
# running, logged in and idle, so every outward sign read healthy while nothing
# was copied. It restarts a terminal ONLY when that account is flat.
Description=Restart an MT5 terminal that has stopped reporting
After=tradesync.service mt5-fleet.service
Requires=mt5-display.service

[Service]
Type=oneshot
# **KillMode=process OR THE TERMINAL IT JUST STARTED IS KILLED WITH THE UNIT.**
# A oneshot deactivates the moment ExecStart returns, and the default
# control-group kill takes everything in the cgroup with it -- including the
# terminal heal had started four seconds earlier. setsid does not escape a
# cgroup. Measured 2 September: heal restarted the master correctly, the window
# came up, and systemd killed it in the same second the service finished.
# mt5-fleet.service gets away with control-group only because RemainAfterExit
# keeps it active for ever.
KillMode=process
Environment=DISPLAY=:20
ExecStart=/usr/local/bin/mt5 heal
TimeoutStartSec=300
EOF

cat > /etc/systemd/system/tradesync-heal.timer <<'EOF'
[Unit]
Description=Check every two minutes that each terminal is still reporting

[Timer]
# Not at boot: the fleet needs time to come up before anything concludes it
# has failed to.
OnBootSec=10min
OnUnitActiveSec=2min
AccuracySec=15s

[Install]
WantedBy=timers.target
EOF

mkdir -p /var/lib/mt5-heal
# Chart templates. `[StartUp]` attaches exactly ONE expert and the master needs
# two, so the second lives here and clean_profile restores it before every
# launch. Outside the deployed package on purpose: a redeploy must not take it.
mkdir -p /opt/tradesync/mt5-templates
systemctl daemon-reload
systemctl enable tradesync-heal.timer >/dev/null
systemctl start tradesync-heal.timer

# Verify, rather than assert. "Deployment Complete" printed by a script that
# only ran `systemctl start` says nothing about whether the process survived
# importing itself.
BASE="http://$(hostname -I | awk '{print $1}'):8080"
[ "$LOCAL_ONLY" = "1" ] && BASE="http://127.0.0.1:8080  (SSH tunnel to reach it)"
[ -n "$DOMAIN" ] && BASE="https://$DOMAIN"

sleep 3
if curl -fsS --max-time 10 http://127.0.0.1:8080/health >/dev/null 2>&1; then
  HEALTH="ok"
else
  HEALTH="NOT ANSWERING"
fi

cat <<EOF

=== Deployment Complete ===
  API           : $BASE
  Keys          : dashboard + master, in $ENV_FILE (printed below)
  Local health  : $HEALTH
  Health        : curl $BASE/health
  Logs          : journalctl -u tradesync -f
  Backups       : /var/backups/tradesync (daily 21:55 UTC, gzipped, 7 kept)
  Rollback      : systemctl stop tradesync && rm -rf $APP_DIR/tradesync \\
                    && mv $APP_DIR/tradesync.old $APP_DIR/tradesync && systemctl start tradesync
EOF

if [ "$HEALTH" != "ok" ]; then
  cat <<EOF

  !! The service is not answering on 127.0.0.1:8080. Nothing below matters
  !! until it does. Start here:
  !!     journalctl -u tradesync -n 50 --no-pager
  !! The previous tree is still at $APP_DIR/tradesync.old -- see Rollback above.
EOF
  exit 1
fi

cat <<EOF

SAFETY: reconciliation runs on every telemetry post, alerts are recorded and
pushed to Telegram if configured, and a restart routes nothing until each
account has reported again. Check it:
  tradesync fleetctl alerts -v
  tradesync fleetctl recon

ROUTING IS UNCONDITIONAL. A slave receives the signals routed to it and nothing
else. Until a policy exists the router has no opinion and every slave is refused
with a 503, so DO THIS BEFORE YOU POINT TERMINALS AT THE BOX:
  cd $APP_DIR
  tradesync fleetctl policy import --file ./tradesync/config/defaults.yaml
  tradesync fleetctl seat --account 1 --phase eval1
  tradesync fleetctl overlap    # ~10% is the Revolving Door

THE DASHBOARD KEY. Open $BASE, paste it once, and this browser remembers it:
  $(grep '^TRADESYNC_DASHBOARD_KEY=' "$ENV_FILE" | cut -d= -f2-)

THE MASTER KEY -- for the master EA only, on the trader's own machine:
  $(grep '^TRADESYNC_MASTER_KEY=' "$ENV_FILE" | cut -d= -f2-)
Not the same value as the dashboard key, and not interchangeable: this one
opens trades, that one can halt the fleet and reset the database.

THE TWO EAs ARE CONFIGURED DIFFERENTLY, because they are in different places.

  SLAVES -- on this box, one per prop account:
    API_URL   = http://127.0.0.1:8080   (loopback -- NOT the domain)
    SLAVE_ID  = the node id you bound with \`fleetctl node bind\`
    (no key: those endpoints never leave this box, and Caddy 403s them from
     outside, so pointing a slave at the domain fails loudly)

  MASTER -- on the trader's machine, wherever that is. It is the SIGNAL SOURCE,
  not a member of the fleet: no seat, no ladder rung, no phase, and its lot
  size is not copied. Do not bind it to an account -- \`node bind\` refuses.
    API_URL     = $BASE                 (the domain -- it is off this box)
    MASTER_ID   = a name, e.g. Master_01
    MASTER_KEY  = the master key above
  Add $BASE to Tools > Options > Expert Advisors > Allow WebRequest.

EACH SLAVE SIZES ITSELF. Lots come from the prop account's own risk percent
applied to the master's stop distance, so set it per account:
  tradesync fleetctl account risk --account 1 --pct 1.0
A master trade with no stop loss cannot be sized and is SKIPPED, unless the
slave's NO_STOP_LOTS input says otherwise.

REHEARSE A RESTORE before trading this:
  zcat /var/backups/tradesync/<file>.db.gz > /tmp/restore-test.db
  sqlite3 /tmp/restore-test.db "PRAGMA integrity_check;"
EOF
