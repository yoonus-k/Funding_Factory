#!/bin/bash
# =============================================================
# Trade Sync Engine - VPS Deployment Script
# Run this on your Ubuntu 24.04 VPS, FROM THE REPO ROOT:
#
#     bash wwa/live/deploy.sh
#
# It ships the whole `wwa` package, not a hand-picked subset. The live service
# is `wwa.live.api:app` and the CLI is `python -m wwa.live.fleetctl` -- one
# package, one copy of the seating rules, and the control centre can draw the
# real rotation calendar because the chart code is on the box.
#
# Phase 0 of docs/production_plan.md. What changed from the first version:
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
# =============================================================

set -euo pipefail

DOMAIN="${DOMAIN:-}"                      # e.g. DOMAIN=sync.example.com bash deploy.sh
AUTH_MODE="${WWA_AUTH_MODE:-enforce}"     # 'warn' only during the EA migration
APP_DIR=/opt/tradesync

echo "=== Trade Sync Engine Deployment ==="
[ -n "$DOMAIN" ] || cat <<'WARN'

  !! DOMAIN is not set, so this deploys plain HTTP on :8080.
  !! Your API keys will cross the internet in cleartext.
  !! Point a domain at this box and re-run:  DOMAIN=sync.example.com bash deploy.sh

WARN

# 1. System packages
echo "[1/7] Installing Python..."
apt update -y
apt install -y python3 python3-pip python3-venv sqlite3

# 2. Project directory
#
# The WHOLE package goes up, not a hand-picked subset. An earlier version copied
# twelve named files plus three more into a `wwa_src/` directory that
# seating_bridge.py loaded by path, to keep numpy and pandas off the box. That
# bought a deployment step which could silently ship a stale copy of the duty
# rule -- and it is moot now the control centre draws the real rotation
# calendar, which needs the chart code anyway. One package, one copy.
echo "[2/7] Setting up project directory..."
[ -d wwa/live ] || { echo "!! run this from the repo root: bash wwa/live/deploy.sh"; exit 1; }
mkdir -p "$APP_DIR"
cp -r wwa "$APP_DIR/"
cp wwa/live/requirements.txt "$APP_DIR/"
# Scratch state from a developer machine must not travel to the server.
find "$APP_DIR/wwa" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
rm -f "$APP_DIR/wwa/live/tradesync.db" "$APP_DIR/wwa/live/bootstrap_admin_key.txt"

chmod 700 "$APP_DIR"

# 3. Virtualenv
echo "[3/7] Creating virtual environment..."
cd "$APP_DIR"
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

# 4. Environment file -- config, not secrets in the unit file
echo "[4/7] Writing environment file..."
cat > "$APP_DIR/tradesync.env" <<EOF
WWA_AUTH_MODE=$AUTH_MODE
WWA_TRADESYNC_DB=$APP_DIR/tradesync.db
# Alerts. Unset = alerts are still recorded in the `alert` table, just not
# pushed. A dashboard showing a red dot only helps if someone is looking at it.
WWA_TELEGRAM_BOT_TOKEN=${WWA_TELEGRAM_BOT_TOKEN:-}
WWA_TELEGRAM_CHAT_ID=${WWA_TELEGRAM_CHAT_ID:-}
WWA_NOTIFY_MIN_SEVERITY=${WWA_NOTIFY_MIN_SEVERITY:-warn}
EOF
chmod 600 "$APP_DIR/tradesync.env"

# 5. systemd service
echo "[5/7] Creating systemd service..."
if [ -n "$DOMAIN" ]; then BIND=127.0.0.1; else BIND=0.0.0.0; fi
cat > /etc/systemd/system/tradesync.service <<EOF
[Unit]
Description=Trade Sync Engine API
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/tradesync.env
LimitNOFILE=65535
ExecStart=$APP_DIR/venv/bin/uvicorn wwa.live.api:app --host $BIND --port 8080 --timeout-keep-alive 5
# on-failure + a burst limit: a service that cannot start should stay down
# and be visible, not restart forever in the background.
Restart=on-failure
RestartSec=5
StartLimitIntervalSec=300
StartLimitBurst=5

[Install]
WantedBy=multi-user.target
EOF

# 6. TLS
if [ -n "$DOMAIN" ]; then
  echo "[6/7] Installing Caddy for TLS on $DOMAIN..."
  if ! command -v caddy >/dev/null; then
    apt install -y debian-keyring debian-archive-keyring apt-transport-https curl
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
      | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
      > /etc/apt/sources.list.d/caddy-stable.list
    apt update -y && apt install -y caddy
  fi
  cat > /etc/caddy/Caddyfile <<EOF
$DOMAIN {
    encode gzip
    reverse_proxy 127.0.0.1:8080
    log {
        output file /var/log/caddy/tradesync.log
        # The API key travels in a header, so it is not in the request line --
        # but do not add header logging here without stripping X-API-Key.
    }
}
EOF
  systemctl enable caddy
  systemctl restart caddy
  ufw allow 80/tcp  || true
  ufw allow 443/tcp || true
  ufw delete allow 8080/tcp 2>/dev/null || true
else
  echo "[6/7] Skipping TLS (no DOMAIN). Opening 8080..."
  ufw allow 8080/tcp || true
fi

# 7. Backups -- every 15 minutes, kept for 7 days
echo "[7/7] Installing backup timer..."
mkdir -p /var/backups/tradesync
cat > /usr/local/bin/tradesync-backup <<EOF
#!/bin/bash
set -e
# .backup is the only safe way to copy a live SQLite file; cp of a WAL
# database mid-write gives you a torn snapshot.
sqlite3 "$APP_DIR/tradesync.db" ".backup '/var/backups/tradesync/\$(date -u +%Y%m%dT%H%M%SZ).db'"
find /var/backups/tradesync -name '*.db' -mtime +7 -delete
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
Description=Trade Sync DB backup every 15 minutes
[Timer]
OnCalendar=*:0/15
Persistent=true
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable tradesync tradesync-backup.timer
systemctl restart tradesync
systemctl start tradesync-backup.timer

BASE="http://$(hostname -I | awk '{print $1}'):8080"
[ -n "$DOMAIN" ] && BASE="https://$DOMAIN"

cat <<EOF

=== Deployment Complete ===
  API           : $BASE
  Auth mode     : $AUTH_MODE
  Health        : curl $BASE/health
  Logs          : journalctl -u tradesync -f
  Backups       : /var/backups/tradesync (every 15 min, 7 day retention)

SAFETY: reconciliation runs on every telemetry post, alerts are recorded and
pushed to Telegram if configured, and a restart routes nothing until each
account has reported again. Check it:
  ./venv/bin/python -m wwa.live.fleetctl alerts -v
  ./venv/bin/python -m wwa.live.fleetctl recon

ROUTING IS UNCONDITIONAL. A slave receives the signals routed to it and nothing
else. Until a policy exists the router has no opinion and every slave is refused
with a 503, so DO THIS BEFORE YOU POINT TERMINALS AT THE BOX:
  cd $APP_DIR
  ./venv/bin/python -m wwa.live.fleetctl policy import --file ./wwa/config/defaults.yaml
  ./venv/bin/python -m wwa.live.fleetctl seat --account 1 --phase eval1
  ./venv/bin/python -m wwa.live.fleetctl overlap    # ~10% is the Revolving Door

NEXT -- mint a key per node, then put it in each EA's API_KEY input:
  cd $APP_DIR && ./venv/bin/python -m wwa.live.keys add --node Master_01 --role master
  cd $APP_DIR && ./venv/bin/python -m wwa.live.keys add --node Slv_1     --role slave
  cd $APP_DIR && ./venv/bin/python -m wwa.live.keys add --node browser   --role dashboard

On a first install a bootstrap admin key was written to:
  $APP_DIR/bootstrap_admin_key.txt
Revoke it once your real keys work:
  cd $APP_DIR && ./venv/bin/python -m wwa.live.keys revoke --node bootstrap

REHEARSE A RESTORE before trading this:
  sqlite3 /tmp/restore-test.db ".restore '/var/backups/tradesync/<file>.db'"
EOF
