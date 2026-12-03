#!/bin/bash
# Update the checkout by hand with the refusals of /dev update. `make update` and `make update-by-hand` run it.
#
#   update_by_hand.sh --plan   fetch and say what an update would bring. Nothing else changes.
#   update_by_hand.sh          stop the bot, fast-forward, install, check, migrate and start it,
#                              as "Update" in docs/deployment.md does.
#
# /dev update is the way to update a running bot, because it keeps serving until every step has
# passed and rolls a failed build back. This script has no rollback. It stops the bot first, and
# a step that fails leaves the bot stopped on the new commit. Running it again finishes the job.
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")/.." || exit 1

service="${RSC_SERVICE:-rsc-bot.service}"
state_dir="${RSC_STATE_DIR:-/var/lib/rsc-bot}"
plan=false
[[ ${1-} == --plan ]] && plan=true

refuse() {
	printf 'Not updated. %s\n' "$1" >&2
	exit 1
}

running() {
	systemctl is-active --quiet "$service" 2>/dev/null
}

# The record /dev update writes before it changes anything. While it exists the boot guard owns the
# checkout, and would undo or redo a change made here at the next start.
if [[ -d $state_dir && ! -x $state_dir ]]; then
	refuse "$state_dir cannot be read, so an update in progress cannot be ruled out. Run this as the bot's user."
fi
if [[ -e $state_dir/pending_update.json ]]; then
	refuse "An update from /dev update is in progress ($state_dir/pending_update.json). Wait for its report in Discord."
fi

branch="$(git symbolic-ref --quiet --short HEAD)" ||
	refuse "The checkout is on a detached HEAD, so there is no branch to follow. Check out a branch first."
dirty="$(git status --porcelain)"
if [[ -n $dirty ]]; then
	printf '%s\n' "$dirty" >&2
	refuse "The checkout has changes that are not committed, and an update could overwrite them."
fi
old="$(git rev-parse HEAD)"
git fetch --quiet origin "+refs/heads/$branch:refs/remotes/origin/$branch" || refuse "git fetch failed. The output is above."
new="$(git rev-parse "refs/remotes/origin/$branch")"
git merge-base --is-ancestor "$old" "$new" ||
	refuse "History diverged. $branch is at ${old:0:7}, which origin/$branch at ${new:0:7} does not contain. Fix the checkout first."

if $plan; then
	if [[ $new == "$old" ]]; then
		echo "Already up to date. $branch is at ${old:0:7}."
		exit 0
	fi
	echo "origin/$branch is ahead of ${old:0:7}. An update to ${new:0:7} would bring these commits."
	git log --oneline --no-merges "$old..$new"
	changed="$(git diff --name-only "$old" "$new")"
	grep -qxE 'uv\.lock|pyproject\.toml' <<<"$changed" && echo "Dependencies change." || echo "No dependency changes."
	grep -q '^rsc/db/migrations/versions/' <<<"$changed" && echo "The database schema changes." || echo "The database schema does not change."
	if grep -qx '\.python-version' <<<"$changed"; then
		echo "It changes .python-version, so /dev update refuses it. Run make update-by-hand."
	else
		echo "Run /dev update in a staff channel to install it."
	fi
	exit 0
fi

# A run that stopped part way leaves the bot stopped on the new commit, so only a running bot on
# the newest commit has nothing left to do.
if [[ $new == "$old" ]] && running; then
	echo "Already up to date. $branch is at ${old:0:7}, and $service is running."
	exit 0
fi
grep -q '^DATABASE_URL=' .env || refuse "DATABASE_URL is not set in .env, and the migration needs it."

step=""
trap 'echo "The update failed at $step. The checkout is at $(git rev-parse --short HEAD) and was at ${old:0:7}. Fix the cause and run make update-by-hand again. It finishes the steps and starts $service." >&2' ERR

step="sudo systemctl stop $service"
echo "$step"
sudo systemctl stop "$service"

step="git merge --ff-only ${new:0:7}"
echo "$step"
git merge --ff-only --quiet "$new"

step="uv sync --locked"
echo "UV_NO_DEV=1 $step"
UV_NO_DEV=1 uv sync --locked

step="python -m rsc --check"
echo "$step"
.venv/bin/python -m rsc --check

# alembic reads DATABASE_URL from the environment, never from .env.
step="alembic upgrade head"
echo "$step"
env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head

step="sudo systemctl start $service"
echo "$step"
sudo systemctl start "$service"

trap - ERR
echo "Started $service on ${new:0:7}. Run make health in a minute, and /dev sync if a command changed."
