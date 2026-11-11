#!/bin/bash
# Check a built bot image. CI runs this after `docker build`, and it is safe to run by hand.
#
#   docker build -t rsc-bot . && scripts/check_image.sh rsc-bot
#
# Nothing here logs in to Discord or needs a database.
set -euo pipefail

image="${1:?usage: scripts/check_image.sh <image>}"

fail() {
    echo "check_image: $1" >&2
    exit 1
}

docker run --rm "$image" python -m rsc --check

# The bot container migrates before it starts. This needs alembic.ini and the migrations, and no database.
docker run --rm "$image" alembic heads | grep -q '(head)' || fail "alembic cannot read the migrations in the image"

uid="$(docker run --rm "$image" id -u)"
[ "$uid" != "0" ] || fail "the image runs as root"

docker run --rm "$image" sh -c '! touch /app/.write-test 2>/dev/null' || fail "the bot's user can write to the code in /app"

docker run --rm "$image" sh -c 'touch "$STATE_DIRECTORY/.write-test" "$LOG_DIR/.write-test"' ||
    fail "the bot's user cannot write to the state or log folder"

docker run --rm "$image" python -c 'import importlib.util, sys; sys.exit(importlib.util.find_spec("pytest") is not None)' ||
    fail "the dev dependency group is installed"

docker run --rm "$image" sh -c '! ls -A /app | grep -vxE "\.venv|alembic\.ini|rsc"' ||
    fail "the image holds files other than .venv, alembic.ini and rsc"

docker image inspect "$image" --format '{{json .Config.Healthcheck.Test}}' | grep -q '/healthz' ||
    fail "the image has no health check on /healthz"

echo "check_image: $image passed"
