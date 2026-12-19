"""Helpers shared by the moderation commands."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, AsyncIterator, Awaitable, Iterable, TypeVar, cast

import discord

from core.cases import Case
from core.checks import check_basic_target, check_hierarchy, ensure_bot_permissions, resolve_member
from core.errors import BotPermissionError, DatabaseError, HierarchyError, ModerationError
from utils import embeds
from utils.embeds import Field
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)
T = TypeVar("T")


def audit_reason(moderator: discord.abc.User, reason: str) -> str:
    """Audit-log reason (Discord caps it at 512 characters)."""
    return embeds.truncate(f"{moderator.name} ({moderator.id}): {reason}", 512)


async def notify_target(user: discord.abc.User, embed: discord.Embed) -> discord.Message | None:
    """DM ``user``.  Returns the sent message, or None when DMs are closed / the user is a bot."""
    if getattr(user, "bot", False):
        return None
    try:
        return await user.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException):
        return None


async def discard_dm(message: discord.Message | None) -> None:
    """Best-effort removal of a DM that announced an action which then failed."""
    if message is None:
        return
    try:
        await message.delete()
    except discord.HTTPException:
        pass


@asynccontextmanager
async def api_action(
    bot: "ModBot", interaction: discord.Interaction, action: str, target_id: int | None
) -> AsyncIterator[None]:
    """Translate Discord API failures into a friendly error and log the failed attempt."""
    try:
        yield
    except discord.HTTPException as exc:
        if isinstance(exc, discord.Forbidden):
            message = "Discord refused the request - I'm missing a permission or the role hierarchy blocks it."
        elif isinstance(exc, discord.NotFound):
            message = "Discord couldn't find the user, member or message (they may have left or it was already removed)."
        else:
            message = f"Discord rejected the request ({exc.status}): {embeds.truncate(exc.text or 'unknown error', 150)}"
        log.warning("Discord API failure during %s (target=%s): %s", action, target_id, exc)
        if interaction.guild is not None:
            await bot.modlog.log_failure(
                interaction.guild, action=action, moderator=interaction.user, target_id=target_id, error=message
            )
        raise ModerationError(message) from exc


async def prepare_target(
    interaction: discord.Interaction,
    user: discord.abc.User,
    *,
    action: str,
    bot_perms: Iterable[str] = (),
    require_member: bool = True,
    bot_hierarchy: bool = True,
) -> tuple[discord.Member, discord.Member | discord.User]:
    """Validate the moderator → target relationship before anything is executed.

    Returns ``(moderator, target)``.  ``target`` is a ``Member`` unless the user
    isn't in the server and ``require_member`` is False.
    """
    bot = cast("ModBot", interaction.client)
    guild = interaction.guild
    moderator = interaction.user
    assert guild is not None and isinstance(moderator, discord.Member)
    try:
        ensure_bot_permissions(guild, *bot_perms)
        member = await resolve_member(guild, user)
        if member is not None:
            check_hierarchy(bot, guild, moderator, member, bot_hierarchy=bot_hierarchy)
            return moderator, member
        if require_member:
            raise ModerationError("That user is not a member of this server.")
        check_basic_target(bot, guild, moderator, user.id)
        return moderator, user
    except (HierarchyError, BotPermissionError) as exc:
        await bot.modlog.log_failure(guild, action=action, moderator=moderator, target_id=user.id, error=exc.message)
        raise


async def persist(awaitable: Awaitable[T]) -> T:
    """Run a DB write that follows an already-executed Discord action."""
    try:
        return await awaitable
    except DatabaseError as exc:
        log.critical("Action succeeded on Discord but could not be saved to the database", exc_info=exc)
        raise ModerationError(
            "The action was carried out on Discord, but I could not save the case to the database. "
            "Check the bot logs and record it manually."
        ) from exc


async def finish_action(
    bot: "ModBot",
    interaction: discord.Interaction,
    case: Case,
    *,
    target: discord.abc.User | None,
    moderator: discord.abc.User,
    dm_sent: bool | None = None,
    extra_fields: Iterable[Field] = (),
) -> None:
    """Post the case to the log channel and answer the moderator."""
    assert interaction.guild is not None
    extra = list(extra_fields)
    logged = await bot.modlog.log_case(interaction.guild, case, target=target, moderator=moderator, extra_fields=extra)
    embed = embeds.action_result_embed(
        case, target_label=embeds.label_for(target), dm_sent=dm_sent, logged=logged, extra_fields=extra
    )
    await respond(interaction, embed=embed)
