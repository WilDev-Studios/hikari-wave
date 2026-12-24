from __future__ import annotations

from dataclasses import (
    dataclass,
    field,
)
from typing import TYPE_CHECKING

import hikari

if TYPE_CHECKING:
    from hikariwave.client import VoiceClient
    from hikariwave.connection import VoiceConnection

__all__ = ("WaveEvent",)


@dataclass(frozen=True, init=False, slots=True)
class WaveEvent(hikari.Event):
    """Base event listener for all `hikari-wave` supplemental events, for convenience."""

    _client: VoiceClient = field(repr=False, compare=False)

    channel_id: hikari.Snowflake
    """The ID of the channel."""
    guild_id: hikari.Snowflake
    """The ID of the guild the channel is in."""

    @property
    def app(self) -> hikari.RESTAware:
        """The bot this event belongs to."""
        return self._client.bot

    def get_connection(self) -> VoiceConnection | None:
        """
        Get the voice connection of the guild this event happened in.

        Returns
        -------
        VoiceConnection | None
            If connected, the active voice connection to the guild.
        """

        return self._client._connections.get(self.guild_id)
