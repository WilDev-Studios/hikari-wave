from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import hikari

from hikariwave.event.events.base import WaveEvent
from hikariwave.internal.constants import Audio
from hikariwave.internal.ogg import opus_to_ogg

if TYPE_CHECKING:
    from hikariwave.audio.source import BufferAudioSource

__all__ = (
    "MemberEvent",
    "MemberDeafEvent",
    "MemberJoinEvent",
    "MemberLeaveEvent",
    "MemberMoveEvent",
    "MemberMuteEvent",
    "MemberSpeechEvent",
    "MemberStartSpeakingEvent",
    "MemberStopSpeakingEvent",
)


@dataclass(frozen=True, init=False, slots=True)
class MemberEvent(WaveEvent):
    """Base member event implementation."""

    member: hikari.Member
    """The member that this event references."""

@dataclass(frozen=True, init=False, slots=True)
class MemberDeafEvent(MemberEvent):
    """Dispatched when a member in a voice channel deafens/undeafens (themself/server)."""

    is_deaf: bool
    """If the member is deafened."""

@dataclass(frozen=True, init=False, slots=True)
class MemberJoinEvent(MemberEvent):
    """Dispatched when a member joins a voice channel."""

@dataclass(frozen=True, init=False, slots=True)
class MemberLeaveEvent(MemberEvent):
    """Dispatched when a member leaves a voice channel."""

@dataclass(frozen=True, init=False, slots=True)
class MemberMoveEvent(MemberEvent):
    """Dispatched when a member moves voice channels."""

    old_channel_id: hikari.Snowflake
    """The ID of the channel that was left."""

@dataclass(frozen=True, init=False, slots=True)
class MemberMuteEvent(MemberEvent):
    """Dispatched when a member in a voice channel mutes/unmutes (themself/server)."""

    is_mute: bool
    """If the member is muted."""

@dataclass(frozen=True, init=False, slots=True)
class MemberSpeechEvent(MemberEvent):
    """
    Dispatched when a member in a voice channel finishes speaking and you wish to handle their voice packets.
    Speech longer than 5 minutes is split into multiple events.
    """

    opus: list[bytes]
    """The Opus packets emitted from this member, each containing 20 milliseconds of audio."""

    @property
    def duration(self) -> float:
        """The length of the audio emitted from this member, in seconds."""
        return len(self.opus) * Audio.FRAME_LENGTH / 1000

    @property
    def ogg(self) -> bytes:
        """The audio emitted from this member as the contents of an `.ogg` file, converted on each access."""
        return opus_to_ogg(self.opus)

    def to_source(self) -> BufferAudioSource:
        """
        Create an audio source from this speech, to play it with an audio player.

        Returns
        -------
        BufferAudioSource
            The playable audio source.
        """

        # Would be circularly imported if file-wide
        from hikariwave.audio.source import BufferAudioSource
        return BufferAudioSource(self.ogg, self.duration)

@dataclass(frozen=True, init=False, slots=True)
class MemberStartSpeakingEvent(MemberEvent):
    """Dispatched when a member in a voice channel begins speaking."""

@dataclass(frozen=True, init=False, slots=True)
class MemberStopSpeakingEvent(MemberEvent):
    """Dispatched when a member in a voice channel stops speaking."""
