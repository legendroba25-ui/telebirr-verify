#!/usr/bin/env bash
# Build the API and (re)start it together with Caddy (HTTPS). Used by setup.sh and update.sh.
set -euo pipefail
BASE=/srv/verify
cd "$BASE/code"
docker build -q -f deploy/Dockerfile -t verify-api . >/dev/null
docker network inspect verify-net >/dev/null 2>&1 || docker network create verify-net >/dev/null
docker stop -t 15 verify >/dev/null 2>&1 || true
docker rm verify >/dev/null 2>&1 || true
docker run -d --name verify --network verify-net --restart unless-stopped \
  --log-opt max-size=10m --log-opt max-file=3 \
  --env-file "$BASE/verify.env" -v "$BASE/data:/data" verify-api >/dev/null
if ! docker ps --format '{{.Names}}' | grep -qx verify-caddy; then
  docker rm -f verify-caddy >/dev/null 2>&1 || true
  docker run -d --name verify-caddy --network verify-net --restart unless-stopped \
    --log-opt max-size=10m --log-opt max-file=3 -p 80:80 -p 443:443 \
    -e API_DOMAIN="$(grep '^API_DOMAIN=' "$BASE/verify.env" | cut -d= -f2-)" \
    -v "$BASE/code/deploy/Caddyfile:/etc/caddy/Caddyfile:ro" -v "$BASE/caddy:/data" caddy:2 >/dev/null
fi
echo "API running: $(git -C "$BASE/code" log -1 --format='%h %s')"
