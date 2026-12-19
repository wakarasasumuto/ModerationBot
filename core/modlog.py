"""Posting moderation events to the configured log channel (never raises)."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Iterable

import discord

from core.cases import Case
from utils import embeds
from utils.embeds import Field

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)


class ModLogger:
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    async def channel_id_for(self, guild_id: int) -> int | None:
        try:
            stored = await self.bot.db.get_log_channel(guild_id)
        except Exception:  # database problems must never block moderation
            log.exception("Could not read the log channel setting")
            stored = None
        return stored or self.bot.settings.log_channel_id

    async def resolve_channel(self, guild: discord.Guild) -> discord.abc.Messageable | None:
        channel_id = await self.channel_id_for(guild.id)
        if channel_id is None:
            return None
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.HTTPException:
                log.warning("Log channel %s in guild %s is unavailable", channel_id, guild.id)
                return None
        if not isinstance(channel, discord.abc.Messageable):
            log.warning("Log channel %s in guild %s is not a text channel", channel_id, guild.id)
            return None
        return channel

    async def send(self, guild: discord.Guild, embed: discord.Embed) -> bool:
        """Post ``embed``; returns False (after logging why) if it could not be delivered."""
        try:
            channel = await self.resolve_channel(guild)
            if channel is None:
                return False
            perms = channel.permissions_for(guild.me)  # type: ignore[union-attr]
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                log.warning("Missing View/Send/Embed permissions in log channel for guild %s", guild.id)
                return False
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return True
        except discord.HTTPException:
            log.warning("Failed to post to the log channel of guild %s", guild.id, exc_info=True)
            return False
        except Exception:
            log.exception("Unexpected error while posting to the log channel of guild %s", guild.id)
            return False

    async def log_case(
        self,
        guild: discord.Guild,
        case: Case,
        *,
        target: discord.abc.User | None = None,
        moderator: discord.abc.User | None = None,
        extra_fields: Iterable[Field] = (),
    ) -> bool:
        embed = embeds.case_embed(
            case,
            target_name=getattr(target, "name", None),
            moderator_name=getattr(moderator, "name", None),
            include_status=False,
        )
        for name, value, inline in extra_fields:
            embed.add_field(name=name, value=embeds.truncate(value, 1024), inline=inline)
        return await self.send(guild, embed)

    async def log_event(
        self,
        guild: discord.Guild,
        *,
        title: str,
        color: int | None = None,
        description: str | None = None,
        fields: Iterable[Field] = (),
    ) -> bool:
        embed = embeds.event_embed(title, color=color or embeds.COLORS["config"], description=description, fields=fields)
        return await self.send(guild, embed)

    async def log_failure(
        self,
        guild: discord.Guild,
        *,
        action: str,
        moderator: discord.abc.User,
        target_id: int | None,
        error: str,
    ) -> bool:
        fields: list[Field] = [
            ("Action", embeds.label_action(action), True),
            ("Moderator", embeds.user_line(moderator.id, getattr(moderator, "name", None)), True),
        ]
        if target_id is not None:
            fields.append(("Target", embeds.user_line(target_id), True))
        fields.append(("Error", error, False))
        return await self.log_event(
            guild, title="Moderation action failed", color=embeds.COLORS["failure"], fields=fields
        )
