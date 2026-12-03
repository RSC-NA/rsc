import json
import logging

import discord
from discord.ui import TextInput
from pydantic import TypeAdapter

from rsc import const
from rsc.admin.models import CreateMatchData
from rsc.embeds import SuccessEmbed

log = logging.getLogger("rsc.franchises.modals")


class BulkMatchModal(discord.ui.Modal, title="Import RSC matches into API"):
    matches: TextInput = TextInput(
        label="Match Data (JSON FORMAT)",
        style=discord.TextStyle.long,
        placeholder='[{"day":1,"type":"REG","format":"BO3","home":"Team1","away":"Team2"}]',
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.interaction = interaction

    async def parse_matches(self) -> list[CreateMatchData]:
        matches = json.loads(self.matches.value)
        adapter = TypeAdapter(list[CreateMatchData])
        return adapter.validate_python(matches)


class BulkRetireModal(discord.ui.Modal, title="Bulk Retire Players"):
    discord_ids: TextInput = TextInput(
        label="Discord IDs (one per line)",
        style=discord.TextStyle.paragraph,
        placeholder="123456789012345678\n234567890123456789",
        required=True,
        max_length=4000,
    )

    def __init__(self, timeout: float | None = None):
        super().__init__(timeout=timeout)
        self.interaction: discord.Interaction | None = None

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.interaction = interaction

    def parse_discord_ids(self) -> tuple[list[int], list[str]]:
        discord_ids: list[int] = []
        invalid_ids: list[str] = []
        seen_ids: set[int] = set()

        for raw_value in self.discord_ids.value.splitlines():
            value = raw_value.strip()
            if not value:
                continue

            if value.startswith("<@") and value.endswith(">"):
                value = value[2:-1].removeprefix("!")

            if not value.isdecimal():
                invalid_ids.append(raw_value.strip())
                continue

            discord_id = int(value)
            if discord_id not in seen_ids:
                discord_ids.append(discord_id)
                seen_ids.add(discord_id)

        return discord_ids, invalid_ids


class AgmMessageModal(discord.ui.Modal, title="AGM Promotion Message"):
    agm_msg: TextInput = TextInput(
        label="Message to send",
        style=discord.TextStyle.paragraph,
        placeholder="Enter the AGM promotion message here...",
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        embed = SuccessEmbed(description="AGM promotion message has been configured.")
        await interaction.response.send_message(embed=embed, ephemeral=True)


class GmTransferMessageModal(discord.ui.Modal, title="GM Transfer Message"):
    gm_msg: TextInput = TextInput(
        label="Message to send",
        style=discord.TextStyle.paragraph,
        placeholder="Enter the message posted to the new GM after a franchise transfer...",
        required=True,
        max_length=const.GM_TRANSFER_MSG_MAX_LENGTH,
    )

    def __init__(self, current: str | None, **kwargs):
        super().__init__(**kwargs)
        self.gm_msg.default = current

    async def on_submit(self, interaction: discord.Interaction) -> None:
        embed = SuccessEmbed(description="GM transfer message has been configured.")
        await interaction.response.send_message(embed=embed, ephemeral=True)


class LeagueDatesModal(discord.ui.Modal, title="Import League Dates"):
    date_input: TextInput = TextInput(
        label="Date String",
        style=discord.TextStyle.paragraph,
        placeholder="Enter dates here with formatting...",
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        embed = SuccessEmbed(description="Dates command has been configured.")
        await interaction.response.send_message(embed=embed, ephemeral=True)


class IntentMissingModal(discord.ui.Modal, title="Missing Intent to Play Message"):
    intent_msg: TextInput = TextInput(
        label="Message to missing players",
        style=discord.TextStyle.paragraph,
        placeholder="Enter the message to ping missing intent players here...",
        required=True,
        max_length=const.INTENT_MISSING_MSG_MAX_LENGTH,
    )

    async def on_submit(self, interaction: discord.Interaction):
        embed = SuccessEmbed(description="Missing intent ping message has been configured.")
        await interaction.response.send_message(embed=embed, ephemeral=True)


class FranchiseRebrandModal(discord.ui.Modal, title="Franchise Rebrand"):
    name_input: TextInput = TextInput(
        label="Name",
        style=discord.TextStyle.short,
        required=True,
    )
    prefix_input: TextInput = TextInput(
        label="Prefix",
        style=discord.TextStyle.short,
        required=True,
        max_length=const.FRANCHISE_PREFIX_MAX_LENGTH,
    )
    team_input: TextInput = TextInput(
        label="Teams (New line separated, high to low tiers)",
        style=discord.TextStyle.paragraph,
        required=True,
    )

    def __init__(self, timeout: float | None = None):
        super().__init__(timeout=timeout)
        self.name: str = ""
        self.prefix: str = ""
        self.teams: list[str] = []

    async def on_submit(self, interaction: discord.Interaction):
        await self.parse_data()
        self.interaction = interaction

    async def parse_data(self):
        self.name = self.name_input.value.strip()
        self.prefix = self.prefix_input.value.strip()
        self.teams = self.team_input.value.splitlines()
