#!/bin/bash
# Weekly security updates (run by crp-update.timer): OS packages, then the Postgres and Caddy images.
# Restarts and reboots are skipped when a transcription is in progress, since they would interrupt it.
set -euo pipefail
cd /opt/crp

busy=$(docker compose exec -T db psql -U crp -d crp -tAc \
  "SELECT count(*) FROM jobs WHERE status IN ('pending', 'transcribing')" 2>/dev/null || echo 0)

# Amazon Linux 2023 pins each server to one release; --releasever=latest picks up newer security fixes
dnf upgrade -y --refresh --security --releasever=latest

if [ "$busy" != "0" ]; then
  echo "$busy transcription(s) in progress: skipping container restarts and reboot this week"
  exit 0
fi

docker compose pull db caddy
docker compose up -d db caddy
docker image prune -f

# "needs-restarting -r" exits 1 when an update (e.g. a new kernel) needs a reboot; containers come back on their own
if ! dnf needs-restarting -r >/dev/null; then
  echo "Rebooting to finish updates"
  systemctl reboot
fi
