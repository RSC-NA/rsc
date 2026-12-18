import discord

from rsc.enums import BulkRoleAction
from rsc.views import ConfirmLayoutView


def bulk_role_confirm(interaction: discord.Interaction, action: BulkRoleAction, role: discord.Role, count: int) -> ConfirmLayoutView:
    """The prompt before a bulk role add or removal."""
    return ConfirmLayoutView(
        interaction,
        title=f"Bulk {action.value.capitalize()} Role",
        description=f"This action will affect **{count}** user(s) in {role.mention}\n\n**Are you sure you want to do this?**",
        working_title="Updating Roles",
        cancelled_description="You have cancelled the bulk role action.",
    )
