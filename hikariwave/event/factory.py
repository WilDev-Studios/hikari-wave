from __future__ import annotations

from hikariwave.event.events.base import WaveEvent
from typing import (
    TYPE_CHECKING,
    Any,
    TypeVar,
)

if TYPE_CHECKING:
    from hikariwave.client import VoiceClient

__all__ = ()


WaveEventType = TypeVar("WaveEvent", bound=WaveEvent)

class EventFactory:
    """Responsible for emitting and handling all supplemental events."""

    __slots__ = (
        "_client",
    )

    def __init__(self, client: VoiceClient) -> None:
        """
        Create a new event factory.

        Parameters
        ----------
        client : VoiceClient
            The controlling voice system client, whose bot dispatches the events.
        """

        self._client: VoiceClient = client

    def emit(self, event: type[WaveEventType], **kwargs: Any) -> None:
        """
        Dispatch an event.

        Parameters
        ----------
        event : type[WaveEvent]
            The `hikari-wave` event to dispatch.
        kwargs : Any
            The key-value pairs of data to send directly to the event constructor.
        """

        instance: WaveEventType = object.__new__(event)
        object.__setattr__(instance, "_client", self._client)

        for key, value in kwargs.items():
            object.__setattr__(instance, key, value)

        self._client._bot.dispatch(instance)
