from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from utils.embeds import COLORS

if TYPE_CHECKING:
    from bot import ModBot


class HelpCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(
        name="help",
        description="View the bot's moderation commands and what they do",
    )
    async def help(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        if not await self.bot.permissions.can_view_help(interaction.user):
            await interaction.followup.send(
                "You need to be staff, a developer, an owner, or have relevant Discord moderation permissions to view this help menu.",
                ephemeral=True,
            )
            return

        commands_list = self._get_command_lines(interaction.guild)
        if not commands_list:
            description = "No registered commands were found. Try syncing the bot's commands."
        else:
            description = "\\n".join(commands_list)

        embed = discord.Embed(
            title=f"{self.bot.user.name if self.bot.user else 'Moderation Bot'} | Help",
            description=description,
            color=COLORS.get("info", discord.Color.blurple()),
        )
        embed.set_footer(text=f"Requested by {interaction.user}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    def _get_command_lines(self, guild: discord.Guild) -> list[str]:
        """Return clickable mentions for every registered command in this server."""
        lines: list[str] = []
        roots = self.bot.tree.get_commands(guild=guild)

        for root in sorted(roots, key=lambda command: command.name):
            if isinstance(root, app_commands.Group):
                for command in sorted(root.walk_commands(), key=lambda item: item.qualified_name):
                    if isinstance(command, app_commands.Group):
                        continue
                    mention = getattr(command, "mention", None)
                    if not mention:
                        command_id = getattr(command, "id", None) or getattr(root, "id", None)
                        if command_id:
                            mention = f"</{command.qualified_name}:{command_id}>"
                        else:
                            mention = f"`/{command.qualified_name}`"
                    lines.append(f"{mention} — {command.description}")
            else:
                mention = getattr(root, "mention", None)
                if not mention:
                    command_id = getattr(root, "id", None)
                    mention = f"</{root.name}:{command_id}>" if command_id else f"`/{root.name}`"
                lines.append(f"{mention} — {root.description}")

        return lines


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(HelpCog(bot))
