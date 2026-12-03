# Shortcuts for running the bot and working on it. `make` lists the targets, read from the `##` comments below.
# docs/operations.md explains them. `make <Tab>` completes target names where the bash-completion package is installed.
#
# Each target runs in the folder this file is in, so `make -C ~/repos/rsc status` works from anywhere.
# Recipes never print a secret. A command that needs DATABASE_URL reads it from .env in the shell,
# and make prints only the command that reads it.

SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := help
MAKEFLAGS += --no-print-directory

ROOT := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
ifneq ($(CURDIR),$(ROOT))
$(error Run make in $(ROOT), or as make -C $(ROOT))
endif

SERVICE ?= rsc-bot.service
COMPOSE ?= docker compose
PYTHON := .venv/bin/python
WEB_HOST ?= localhost
WEB_PORT ?= 8008
# The unit's LogsDirectory. A bot started in a terminal writes to logs/ in the checkout.
LOG_DIR ?= $(if $(wildcard /var/log/rsc-bot),/var/log/rsc-bot,logs)
# The unit's StateDirectory, where /dev update keeps the record of an update in progress.
STATE_DIR ?= /var/lib/rsc-bot
BACKUP_DIR ?= $(HOME)/backup
TEST_ARGS ?= -n auto

# alembic reads DATABASE_URL from the environment and not from .env. The shell passes the line from
# the file, so the value is never part of a line make prints.
ALEMBIC = grep -q '^DATABASE_URL=' .env || { echo 'DATABASE_URL is not set in .env.' >&2; exit 1; }; \
	env "$$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic

.PHONY: help status start stop restart logs logfile health match-night update update-by-hand preflight \
	db-up db-down db-status db-logs psql migrate db-current backup \
	dev-sync run test lint typecheck

help: ## List the targets
	@awk 'BEGIN { FS = ":.*## " } /^##@ / { printf "\n%s\n", substr($$0, 5) } /^[a-z][a-z-]*:.*## / { printf "  %-15s %s\n", $$1, $$2 }' $(firstword $(MAKEFILE_LIST))

##@ The bot on the production host

status: ## Show whether rsc-bot.service runs, and its last journal lines
	systemctl status $(SERVICE) --no-pager || true

start: ## Start the bot (sudo)
	sudo systemctl start $(SERVICE)

stop: ## Stop the bot (sudo). It stays stopped until make start or the next boot
	sudo systemctl stop $(SERVICE)

restart: ## Restart the bot (sudo). DMs still in its queue are lost
	sudo systemctl restart $(SERVICE)

logs: ## Follow the journal. Needs the systemd-journal group, or run it with sudo journalctl
	journalctl -u $(SERVICE) -n 100 -f

logfile: ## Follow rsc.log in LOG_DIR (/var/log/rsc-bot on the host, logs/ elsewhere)
	tail -n 100 -F $(LOG_DIR)/rsc.log

health: ## Ask /healthz whether the bot is connected and reaches its database
	curl -s --max-time 5 -w ' %{http_code}\n' http://$(WEB_HOST):$(WEB_PORT)/healthz || echo 'No answer. The bot is not running, its cog did not load, or the port was taken.'

match-night: ## Run the checks from "Check before a match night" in docs/deployment.md
	@echo '== /healthz. Good is {"status": "ok", "failed": []} 200'; $(MAKE) -s health
	@echo '== The unit runs and has not just restarted'; systemctl status $(SERVICE) --no-pager -n 0 || true
	@echo '== The database container is Up and (healthy)'; $(COMPOSE) ps db || true
	@echo '== Warnings and errors in the last 6 hours'; journalctl -u $(SERVICE) -p warning --since -6h --no-pager || true
	@echo '== The last backup is from the last day'; ls -l $(BACKUP_DIR)/rsc_bot_db.dump || true
	@echo '== Free disk'; df -h / /var/lib/docker || true

update: ## Fetch and list what /dev update would bring. Changes nothing. Update with /dev update in Discord
	@RSC_SERVICE=$(SERVICE) RSC_STATE_DIR=$(STATE_DIR) scripts/update_by_hand.sh --plan

update-by-hand: ## Stop the bot, pull, install, check, migrate and start it (sudo). No rollback. Only when /dev update cannot
	@RSC_SERVICE=$(SERVICE) RSC_STATE_DIR=$(STATE_DIR) scripts/update_by_hand.sh

preflight: ## Load every command with no Discord login and no database (python -m rsc --check)
	$(PYTHON) -m rsc --check

##@ The database

db-up: ## Start PostgreSQL and wait until it accepts connections
	$(COMPOSE) up -d --wait db

db-down: ## Stop PostgreSQL. Its data is kept. The bot loses its database until make db-up
	$(COMPOSE) stop db

db-status: ## Show the database container and its health
	$(COMPOSE) ps db

db-logs: ## Show the database's last 50 log lines
	$(COMPOSE) logs --tail 50 db

psql: ## Open psql on the bot's database
	$(COMPOSE) exec db psql -U rsc -d rsc

migrate: ## Run alembic upgrade head with DATABASE_URL from .env
	$(ALEMBIC) upgrade head

db-current: ## Show the database's alembic revision
	$(ALEMBIC) current

backup: ## Run scripts/db_backup.sh now, as cron does. Replaces the latest dump and uploads it
	scripts/db_backup.sh

##@ Development

dev-sync: ## Install every dependency group. Refuses while rsc-bot.service runs, so not on the host
	@if systemctl is-active --quiet $(SERVICE) 2>/dev/null; then echo '$(SERVICE) is running here. The host installs with uv sync --locked --no-dev.' >&2; exit 1; fi
	uv sync --locked --all-groups

run: ## Start PostgreSQL, run the bot in the foreground and stop PostgreSQL when it exits. ARGS=--debug or ARGS=--sync
	@if pgrep -f -- '-m rsc( |$$)' >/dev/null; then echo 'A bot already runs on this machine. Two bots on one token answer every command twice.' >&2; exit 1; fi
	trap '$(COMPOSE) stop db' EXIT; $(COMPOSE) up -d --wait db; $(PYTHON) -m rsc $(ARGS)

test: ## Run the tests. TEST_ARGS sets pytest's options (-n auto)
	uv run pytest $(TEST_ARGS)

lint: ## Run every pre-commit hook on every file
	uvx pre-commit run --all-files

typecheck: ## Run the ty hook on every file
	uvx pre-commit run ty --all-files
