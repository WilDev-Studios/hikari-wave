from __future__ import annotations

from enum import IntEnum

__all__ = (
    "AudioEndReason",
    "AudioOrigin",
    "VoiceWarningType",
)


class AudioEndReason(IntEnum):
    """Why audio stopped playing."""

    FINISHED = 0
    """The audio played until its end."""
    SKIPPED  = 1
    """Other audio was chosen from the queue or history, i.e. `next()`, `previous()`, or `skip_to()`."""
    REPLACED = 2
    """Other audio was played directly, i.e. `play()`."""
    STOPPED  = 3
    """The player was stopped, or the bot left the voice channel."""

class AudioOrigin(IntEnum):
    """The origin of a queued audio."""

    HISTORY = 0
    """Audio playing from player history."""
    PLAY    = 1
    """Audio playing from a direct call, i.e. `play()`."""
    QUEUE   = 2
    """Audio playing from player queue."""
    LOOP    = 3
    """Audio playing again, because of the player's loop mode."""
    EFFECT  = 4
    """A sound effect, i.e. `play_sfx()`."""

class VoiceWarningType(IntEnum):
    """A type of voice warning."""

    JITTER      = 0
    """Maximum jitter has been exceeded."""
    PACKET_LOSS = 1
    """Maximum packet loss has been exceeded."""
