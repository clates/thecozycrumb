#!/usr/bin/env bash
# Nightly database backup, from step 7 of docs/add-a-backend.md. Not run by CI or deploy.sh:
# install it by hand as /srv/thecozycrumb/backup.sh (chmod 700) and run it from the deploy user's crontab:
#   15 7 * * * /srv/thecozycrumb/backup.sh
# Copy backups/ off the server every day, encrypted, because it holds customer details.
set -euo pipefail
umask 077
cd /srv/thecozycrumb
mkdir -p backups
out="backups/$(date +%F).dump"
docker compose --env-file .deploy.env exec -T db pg_dump -U cozycrumb -Fc cozycrumb > "$out.tmp"
mv "$out.tmp" "$out"
find backups -name '*.dump' -mtime +14 -delete
