"""/staff - the staff line-up, grouped by tier.

Members are found through the tier roles from ``.env`` (ROLE_HEAD_ADMIN, ROLE_ADMINISTRATOR,
ROLE_SENIOR_MODERATOR, ROLE_MODERATOR, ROLE_TRIAL_MODERATOR). Somebody with several tier roles
is listed once, under their highest tier.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Mapping

import discord
from discord import app_commands
from discord.ext import commands

from config import TIER_LABELS, TIER_ORDER
from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

FIELD_LIMIT = 1000  # Discord allows 1024 characters per embed field
MAX_FIELDS_PER_TIER = 3


def build_lineup(members: Iterable[discord.Member], tier_roles: Mapping[str, frozenset[int]]) -> dict[str, list[discord.Member]]:
    """Each (non-bot) member once, under the highest tier they hold; sorted by name."""
    lineup: dict[str, list[discord.Member]] = {tier: [] for tier in TIER_ORDER}
    for member in members:
        if member.bot:
            continue
        role_ids = {role.id for role in member.roles}
        for tier in TIER_ORDER:
            if role_ids & tier_roles.get(tier, frozenset()):
                lineup[tier].append(member)
                break
    for people in lineup.values():
        people.sort(key=lambda m: m.display_name.lower())
    return lineup


def _chunks(mentions: list[str]) -> list[str]:
    """Pack mentions (one per line) into strings that fit an embed field."""
    chunks: list[str] = []
    current = ""
    for mention in mentions:
        addition = mention if not current else "\n" + mention
        if len(current) + len(addition) > FIELD_LIMIT:
            chunks.append(current)
            current = mention
        else:
            current += addition
    if current:
        chunks.append(current)
    return chunks


def staff_embed(guild: discord.Guild, lineup: Mapping[str, list[discord.Member]], tier_roles: Mapping[str, frozenset[int]]) -> discord.Embed:
    total = sum(len(people) for people in lineup.values())
    embed = embeds.info_embed(title="Staff team")
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
    for tier in TIER_ORDER:
        people = lineup.get(tier, [])
        label = f"{TIER_LABELS[tier]} · {len(people)}"
        if not tier_roles.get(tier):
            embed.add_field(name=label, value="*No role configured*", inline=False)
            continue
        if not people:
            embed.add_field(name=label, value="*Nobody yet*", inline=False)
            continue
        chunks = _chunks([m.mention for m in people])
        for index, chunk in enumerate(chunks[:MAX_FIELDS_PER_TIER]):
            embed.add_field(name=label if index == 0 else "\u200b", value=chunk, inline=False)
        if len(chunks) > MAX_FIELDS_PER_TIER:
            shown = sum(c.count("\n") + 1 for c in chunks[:MAX_FIELDS_PER_TIER])
            embed.add_field(name="\u200b", value=f"*…and {len(people) - shown} more*", inline=False)
    embed.set_footer(text=f"{total} staff member{'' if total == 1 else 's'}")
    return embed


class StaffCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="staff", description="Show the staff team, grouped by rank")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 30.0)  # per member: keeps the channel from being flooded
    async def staff(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        if not guild.chunked:
            await guild.chunk()
        tier_roles = self.bot.settings.tier_roles
        lineup = build_lineup(guild.members, tier_roles)
        await respond(interaction, embed=staff_embed(guild, lineup, tier_roles))


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(StaffCog(bot))
