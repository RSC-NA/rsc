#!/bin/bash
# Dump the bot's PostgreSQL database and upload the dump. Run it from cron as the bot's user.
# docs/deployment.md has the cron line and the restore.
#
# The dump holds every guild's API keys, so it is created readable by its owner only.
# The previous dump stays in place until the new one is complete, and any failure exits non-zero.
# One dated copy a day is kept beside the latest dump, RSC_BACKUP_KEEP of them (7 unless set).
# A database that was emptied or imported over by mistake then does not replace the only good
# dump at the next run. The bucket gets the latest dump only.
set -euo pipefail
umask 077

backup_dir="${RSC_BACKUP_DIR:-$HOME/backup}"
dump="$backup_dir/rsc_bot_db.dump"
object="${RSC_BACKUP_OBJECT:-gs://rsc-storage-bucket/rsc_bot_db.dump}"
keep="${RSC_BACKUP_KEEP:-7}"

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

# A hard link, so the day's copy takes no space until the next run replaces the latest dump.
ln -f "$dump" "$backup_dir/rsc_bot_db.$(date +%F).dump"
find "$backup_dir" -maxdepth 1 -name 'rsc_bot_db.????-??-??.dump' | sort -r | tail -n "+$((keep + 1))" | xargs -r rm -f

gcloud storage cp "$dump" "$object"
