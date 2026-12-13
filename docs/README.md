# RSC Bot documentation

The RSC bot runs league operations for the [Rocket Soccar Confederation](https://www.rocketsoccarconfederation.com/) Discord servers: sign-ups, rosters and transactions, match reporting, stats, Combines and Dev League lobbies, and a rules assistant. It is a [discord.py](https://discordpy.readthedocs.io/) bot that keeps its settings in PostgreSQL and is backed by the RSC website's API.

## Start here

| If you are… | Read |
|---|---|
| League staff or a player wanting to know what the bot does | [Staff guide](staff-guide.md) |
| Setting up the bot in a server | [Configuration](configuration.md) |
| Running the production bot | [Deployment](deployment.md), then [Operations](operations.md) |
| Moving production off Red-DiscordBot | [Move the production bot off Red-DiscordBot](migration-from-red.md) |
| A developer new to the codebase | [Development](development.md), then [Architecture](architecture.md) |
| Looking for one feature | [Modules](modules/README.md) |

## Pages

**Using the bot**

- [Staff guide](staff-guide.md): what each role does with the bot, the server setup order, and the season calendar.
- [Command reference](commands.md): every slash command with its options and who can run it, generated from the code.
- [Configuration](configuration.md): every per-server setting, the roles and channels the bot expects, and the state it keeps.

**Running the bot**

- [Deployment](deployment.md): installing on the VPS, the systemd unit, updating, backups and restore, the bot in a container, the network, secrets, and what to check before a match night.
- [Operations](operations.md): logs, health checks, and fixes for common problems.
- [Move the production bot off Red-DiscordBot](migration-from-red.md): the one-time move of the production bot off Red-DiscordBot, the checks after it, and the rollback to Red.
- [Member data](member-data.md): what the bot stores about members, where, and for how long.
- [External services](external-services.md): the RSC API, the Dev League site and OpenAI, and why the bot no longer calls ballchasing.com.
- [Scripts](scripts.md): the one-off utilities in `scripts/`.

**Working on the bot**

- [Development](development.md): local setup, running a dev bot, tests, checks and code conventions.
- [Architecture](architecture.md): how the cog is assembled, its lifecycle, API access, permissions, background work and UI.
- [Modules](modules/README.md): one page per feature package.

**Records**

- [Plans and audits](plans/README.md): the code audit and the Discord UI refresh plan.
- [Integration notes](integrations/README.md): hand-off documents for the systems the bot talks to.

## Conventions in these docs

- Commands are written as Discord shows them, for example `/transactions sign`. The bot has no text-prefix commands.
- "Manage Server" and similar refer to Discord permissions. "Bot owner" means a user listed in the bot's `OWNER_IDS` setting.
- Code links are relative to the repo. The code is the source of truth; if a page disagrees with it, fix the page.
