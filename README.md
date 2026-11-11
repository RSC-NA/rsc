# RSC Bot

RSCBot is a Discord bot written in Python on [discord.py](https://discordpy.readthedocs.io/). It keeps its settings in PostgreSQL and talks to the RSC website's API.

This was designed for use within [RSC (Rocket Soccar Confederation)](https://www.rocketsoccarconfederation.com/), a Rocket League Amateur League that has leagues operating in NA, EU, and SSA.

- [RSC NA 3v3 Discord](https://discord.gg/rsc)
- [RSC NA 2v2 Discord](https://discord.gg/se6NwxKjpZ)
- [RSC EU 3v3 Discord](https://discord.gg/Bw4rvpG)
- [RSC SSA 3v3 Discord](https://discord.gg/h2ynTF4mNJ)

## Documentation

The full documentation lives in [docs/](docs/README.md): development setup, architecture, deployment, configuration, a guide for league staff, and a page for every module.

## Installation

You need Python 3.11, [uv](https://docs.astral.sh/uv/), a PostgreSQL 17 database and a [Discord bot account](https://discordpy.readthedocs.io/en/latest/discord.html) with the Presence, Server Members and Message Content intents turned on.

```sh
git clone https://github.com/RSC-NA/rsc.git
cd rsc
uv sync --locked
cp .env.example .env            # then set DISCORD_TOKEN, DATABASE_URL and OWNER_IDS
uv run alembic upgrade head     # create the database schema (needs DATABASE_URL exported in the shell)
uv run python -m rsc --sync     # register the slash commands once, and run the bot
```

Start it with `uv run python -m rsc` from then on. [Development](docs/development.md) has the full walk-through and [Configuration](docs/configuration.md) lists every setting.

[Deployment](docs/deployment.md) describes the production setup, with the systemd unit, the PostgreSQL container and the backups. The production bot still runs on Red-DiscordBot until the cutover described in [docs/plans/red-migration/](docs/plans/red-migration/plan.md).

## Configuration

After installation, you will need to configure some core values for each RSC discord. You can do this after inviting the bot to your RSC server and using the following commands.

- `/rsc key` - Set the RSC API key
- `/rsc url` - Set the RSC API url
- `/rsc league` - Select the league that correlates to the discord server

### Other Module Settings

There are a variety of settings available in a large number of modules for the bot. Please see the following for options.

- `/ballchasing` - Ballchasing Replay Settings
- `/combines` - Combine Settings
- `/moderation` - Mod Settings
- `/transactions` - Transactions Settings

## Development

### Rule File Management

The maintained Markdown versions of the RSC rules documents live in `rsc/resources/rules/`. These files are used by the bot's rulebook/LLM document loader, so review generated Markdown before committing updates.

To generate a Markdown version of the RSC rules document from a source PDF, place the PDF in `./inputpdf` and run:

```sh
marker_single ./inputpdf --output_dir ./converted/ --output_format markdown --force_ocr
```

After conversion, review the generated Markdown in `./converted/`, then update the appropriate file in `rsc/resources/rules/`, such as `RSC Rules.md`. Pay special attention to OCR formatting, table-of-contents artifacts, and numbered rule headings.

Numbered rule sections should remain Markdown headings with the rule number in the heading text, such as `## 1.1` or `### 2.3.1`, so the rule loader can split the rulebook into searchable documents reliably.
