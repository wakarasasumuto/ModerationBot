"""Safe interaction replies."""
from __future__ import annotations

import logging
from typing import Any

import discord

log = logging.getLogger(__name__)


async def respond(interaction: discord.Interaction, **kwargs: Any) -> None:
    """Reply to an interaction whether or not it has been acknowledged yet.

    Replies are ephemeral by default.  ``None`` values are dropped so callers
    can pass optional ``embed=`` / ``view=`` arguments freely.  Failures (for
    example an expired interaction) are logged, never raised.
    """
    kwargs.setdefault("ephemeral", True)
    payload = {k: v for k, v in kwargs.items() if v is not None}
    try:
        if interaction.response.is_done():
            await interaction.followup.send(**payload)
        else:
            await interaction.response.send_message(**payload)
    except discord.HTTPException:
        log.warning("Could not respond to interaction %s", interaction.id, exc_info=True)
