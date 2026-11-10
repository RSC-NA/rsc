"""The extension that adds the RSC cog to the bot.

Kept apart from `rsc.core` because discord.py runs an extension's module again when it loads it.
Running `rsc.core` twice would register every subcommand twice on the shared command groups.
"""

from rsc.bot import RSCBot
from rsc.core import RSC


async def setup(bot: RSCBot) -> None:
    await bot.add_cog(RSC(bot))
