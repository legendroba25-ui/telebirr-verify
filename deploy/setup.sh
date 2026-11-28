#!/usr/bin/env bash
# One-time setup of the verification API ("brain") on this server.
# Usage: bash /srv/verify/code/deploy/setup.sh api.robel.bond https://robel.bond/fetch.php
# Creates the settings and secrets (no editor needed), starts the API behind HTTPS,
# and turns on automatic updates. Safe to run again: existing secrets are kept.
set -euo pipefail
DOMAIN=${1:?API domain, e.g. api.robel.bond}
BRIDGE=${2:?bridge URL, e.g. https://robel.bond/fetch.php}
BASE=/srv/verify
[ "$(id -u)" = 0 ] || { echo "Please run as root."; exit 1; }
command -v docker >/dev/null || { echo "Docker is missing (it is installed with the shop bot setup)."; exit 1; }
mkdir -p "$BASE/data" "$BASE/caddy" "$BASE/backups"
ENV="$BASE/verify.env"
if [ ! -s "$ENV" ]; then
  umask 077
  cat > "$ENV" <<CONF
API_DOMAIN=$DOMAIN
TELEBIRR_PROXY_URL=$BRIDGE
TELEBIRR_PROXY_SECRET=$(openssl rand -hex 32)
GATEWAY_SECRET=$(openssl rand -hex 32)
DB_PATH=/data/marketplace.db
API_RATE_LIMIT_PER_HOUR=120
RECEIPT_CACHE_SECONDS=600
CONF
  echo "Created $ENV with new secrets."
fi
chmod 600 "$ENV"
# The bridge on the Ethiopian host needs the same secret: ready-made file to upload.
SECRET=$(grep '^TELEBIRR_PROXY_SECRET=' "$ENV" | cut -d= -f2-)
printf "<?php return '%s';\n" "$SECRET" > "$BASE/proxy_secret.php"
chmod 600 "$BASE/proxy_secret.php"
bash "$BASE/code/deploy/run.sh"
cat > /etc/systemd/system/verify-update.service <<'UNIT'
[Unit]
Description=Verification API: install a new version when there is one
After=network-online.target docker.service
[Service]
Type=oneshot
ExecStart=/bin/bash /srv/verify/code/deploy/update.sh
UNIT
cat > /etc/systemd/system/verify-update.timer <<'UNIT'
[Unit]
Description=Verification API: check for a new version every minute
[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
UNIT
cat > /etc/cron.daily/verify-backup <<'CRON'
#!/bin/sh
[ -f /srv/verify/data/marketplace.db ] && sqlite3 /srv/verify/data/marketplace.db ".backup /srv/verify/backups/marketplace-$(date +%F).db" 2>/dev/null || cp /srv/verify/data/marketplace.db "/srv/verify/backups/marketplace-$(date +%F).db" 2>/dev/null
find /srv/verify/backups -name 'marketplace-*.db' -mtime +14 -delete
CRON
chmod 755 /etc/cron.daily/verify-backup
systemctl daemon-reload
systemctl enable --now verify-update.timer >/dev/null
echo
echo "Done. Next: download $BASE/proxy_secret.php to your PC and upload it to the Ethio hosting (see the guide)."
echo "Check:  curl -s https://$DOMAIN/health"
