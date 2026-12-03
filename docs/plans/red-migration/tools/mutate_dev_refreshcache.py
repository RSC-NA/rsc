"""Mutation check for `/dev refreshcache`: break one behaviour at a time and show which tests notice.

    python3 -I docs/plans/red-migration/tools/mutate_dev_refreshcache.py [text]

A refresh reads every cache again on a running bot. A reader never sees a cache part filled, a
read that fails leaves its cache alone, only an owner may run it, and two never run at once.
Each mutation edits one source file, runs the tests that cover the command and the startup path
it shares, and puts the file back. It prints the tests that failed. A mutation no test notices
is printed as SURVIVED, and the exit code is then 1. With an argument, only the mutations whose
name holds that text are run. Run it on a clean tree, because it rewrites files under rsc/.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
TESTS = ["tests/test_dev_refreshcache.py", "tests/test_startup.py", "tests/test_seasons.py"]

CORE, DEV = "rsc/core.py", "rsc/dev.py"
PREPARING = '        log.debug("Preparing caches", guild=guild)\n'
DROP_NAMES = "self._tier_cache.pop(guild.id, None)\n{0}self._franchise_cache.pop(guild.id, None)\n{0}self._team_cache.pop(guild.id, None)\n"
STEP_FAILED = "                failures[step] = result\n"
REFRESH_LOCK = "        async with self._setup_lock:\n            failures: dict[str, BaseException] = {}\n"
OWNER_CHECK = "    @app_commands.check(_is_owner)\n    async def refreshcache("
BUSY_REPLY = "            await interaction.response.send_message(view=busy, ephemeral=True)\n            return\n        async with self._refreshing:\n"
DEFER = '            await interaction.response.defer()\n            log.info(f"Cache refresh started'
RAW_REASON = 'f"{type(error).__name__}: {error}".removesuffix(": ")'
SECRETS = '{*secrets_of(self.bot.settings), *self.bot.store.settings.secrets()} - {""}'
FAILED_STRIPE = '            "-# The log has each error in full.",\n            colour=discord.Colour.red(),\n'
REFRESHED_STRIPE = "        REFRESHED_FOOTNOTE,\n        colour=discord.Colour.green(),\n"

MUTATIONS = [
    ("the tier names a refresh reads are not put in the cache", "rsc/tiers/tiers.py",
     "                self._tier_cache[guild.id] = merge_name_cache(\n", "                _ = merge_name_cache(\n"),
    ("the franchise names a refresh reads are not put in the cache", "rsc/franchises/franchises.py",
     "                self._franchise_cache[guild.id] = merged\n", "                pass\n"),
    ("the team names a refresh reads are not put in the cache", "rsc/teams/teams.py",
     "                self._team_cache[guild.id] = merged\n", "                pass\n"),
    ("a refresh empties the name caches before it reads, so a command meanwhile sees none", CORE,
     PREPARING, PREPARING + "        " + DROP_NAMES.format("        ")),
    ("a read that fails drops the names the server had", CORE,
     STEP_FAILED, STEP_FAILED + "                " + DROP_NAMES.format("                ")),
    ("one read that fails stops the caches beside it", CORE,
     "        results = await asyncio.gather(*steps.values(), return_exceptions=True)\n",
     "        results = await asyncio.gather(*steps.values())\n"),
    ("a season read that fails is not reported", CORE,
     '"seasons": self.load_season_cache(guild),', '"seasons": self.prepare_season_cache(guild),'),
    ("anyone may refresh", DEV, OWNER_CHECK, "    async def refreshcache("),
    ("a second refresh starts while one runs", DEV, "        if self._refreshing.locked():\n", "        if False:\n"),
    ("the refusal of a second refresh is shown to the channel", DEV,
     BUSY_REPLY, BUSY_REPLY.replace("ephemeral=True", "ephemeral=False")),
    ("a refresh does not wait for a setup, and a ready does not wait for a refresh", CORE,
     REFRESH_LOCK, REFRESH_LOCK.replace("self._setup_lock", "asyncio.Lock()")),
    ("a failed refresh has a green card", DEV, FAILED_STRIPE, FAILED_STRIPE.replace("red", "green")),
    ("a clean refresh has a red card", DEV, REFRESHED_STRIPE, REFRESHED_STRIPE.replace("green", "red")),
    ("the result is shown only to the owner", DEV, DEFER, DEFER.replace("defer()", "defer(ephemeral=True)")),
    ("the reason is shown with its secrets", DEV, f"scrub({RAW_REASON}, secrets)", RAW_REASON),
    ("a server's API key is not treated as a secret", DEV, SECRETS, '{*secrets_of(self.bot.settings)} - {""}'),
    ("the bot's own token is not treated as a secret", DEV, SECRETS, '{*self.bot.store.settings.secrets()} - {""}'),
    ("markdown in a reason is live", DEV,
     'discord.utils.escape_markdown(" ".join(text.split())[:REASON_LIMIT])', '" ".join(text.split())[:REASON_LIMIT]'),
    ("a mention in the card can ping", DEV, ", allowed_mentions=discord.AllowedMentions.none())", ")"),
    ("a card may be longer than Discord takes", DEV, "REFRESH_BLOCKS_LIMIT = 3000\n", "REFRESH_BLOCKS_LIMIT = 300000\n"),
    ("the servers that failed are not listed first", DEV, "key=lambda server: not server.failures", "key=lambda server: 0"),
    ("a bot without the cog is not noticed", DEV, "            if result is None:\n", "            if False:\n"),
    ("the log does not say who started a refresh", DEV,
     '            log.info(f"Cache refresh started by user {interaction.user.id}.")\n', ""),
    ("the log does not say what each server loaded", DEV, " Servers: {servers}.", ""),
    ("the settings are not read again", CORE, "                await self.store.settings.refresh()\n", "                pass\n"),
    ("the rule files are not parsed again", CORE, "await load_rulebooks(force=True)", "await load_rulebooks()"),
    ("the live emoji is not looked for", CORE,
     "        failures: dict[str, BaseException] = {}\n        await self.prepare_application_emojis()\n",
     "        failures: dict[str, BaseException] = {}\n"),
    ("permission answers are kept after a refresh", CORE, "        self.invalidate_elevated_role_cache(guild)\n", ""),
    ("the reportmatch link is kept after a refresh", CORE, "        self._reportmatch_mentions.pop(guild.id, None)\n", ""),
    ("ballchasing groups are kept after a refresh", CORE, "        self._bc_group_cache.pop(guild.id, None)\n", ""),
    ("LLM tool answers are kept after a refresh", CORE, "        self._llm_tool_cache.forget(guild.id)\n", ""),
    ("a server that fails loses its permission answers", CORE, "                if not server.failures:\n", "                if True:\n"),
]

for name, rel, old, _ in MUTATIONS:
    found = (ROOT / rel).read_text().count(old)
    assert found == 1, f"{name}: the text to replace appears {found} times in {rel}"

chosen = [mutation for mutation in MUTATIONS if all(text in mutation[0] for text in sys.argv[1:])]
survived = 0
for name, rel, old, new in chosen:
    path = ROOT / rel
    original = path.read_text()
    path.write_text(original.replace(old, new))
    try:
        run = subprocess.run(
            ["uv", "run", "pytest", "-q", "-n", "8", "-p", "no:cacheprovider", *TESTS],
            cwd=ROOT,
            capture_output=True,
            text=True,
            # The shell may export another checkout's venv, which uv would then complain about.
            env={k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"},
        )
    finally:
        path.write_text(original)
    # "ERROR tests/" and not "ERROR", which is also how a captured log line of a failing test starts.
    failed = [line.split(" - ")[0].split(" ", 1)[1] for line in run.stdout.splitlines() if line.startswith(("FAILED tests/", "ERROR tests/"))]
    verdict = "CAUGHT" if failed else "SURVIVED"
    survived += not failed
    print(f"{verdict}: {name} ({len(failed)} failing)", flush=True)
    for test in failed[:4]:
        print(f"    {test}", flush=True)
    if not failed:
        print(run.stdout[-400:], flush=True)
print(f"{len(chosen) - survived}/{len(chosen)} caught")
sys.exit(1 if survived else 0)
