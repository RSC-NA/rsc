#!/bin/bash
# Dump the bot's PostgreSQL database and upload the dump. Run it from cron as the bot's user.
# docs/deployment.md has the cron line and the restore.
#
# The dump holds every guild's API keys, so it is created readable by its owner only.
# The previous dump stays in place until the new one is complete, and any failure exits non-zero.
set -euo pipefail
umask 077

backup_dir="${RSC_BACKUP_DIR:-$HOME/backup}"
dump="$backup_dir/rsc_bot_db.dump"
object="${RSC_BACKUP_OBJECT:-gs://rsc-storage-bucket/rsc_bot_db.dump}"

# compose.yaml is beside this script's folder. It names the project and the db service.
cd "$(dirname "$(readlink -f "$0")")/.."

mkdir -p "$backup_dir"
partial="$(mktemp "$dump.XXXXXX")"
trap 'rm -f "$partial"' EXIT

docker compose exec -T db pg_dump -U rsc -d rsc --format=custom >"$partial"
# pg_restore reads the dump's table of contents. A file that is not a dump fails here.
docker compose exec -T db pg_restore --list <"$partial" >/dev/null

chmod 600 "$partial"
mv -f "$partial" "$dump"

gcloud storage cp "$dump" "$object"
