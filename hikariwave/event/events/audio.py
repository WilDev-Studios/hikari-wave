from __future__ import annotations

from dataclasses import dataclass
from hikariwave.event.events.base import WaveEvent
from hikariwave.event.types import (
    AudioEndReason,
    AudioOrigin,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hikariwave.audio.source.base import AudioSource

__all__ = (
    "AudioEvent",
    "AudioBeginEvent",
    "AudioElapsedEvent",
    "AudioEndEvent",
    "AudioErrorEvent",
    "AudioMediaEvent",
    "AudioMetadataEvent",
)

@dataclass(frozen=True, init=False, slots=True)
class AudioEvent(WaveEvent):
    """Base audio event implementation."""

    audio: AudioSource
    """The audio this event is referencing."""

@dataclass(frozen=True, init=False, slots=True)
class AudioBeginEvent(AudioEvent):
    """Dispatched when audio begins playing in a voice channel."""

    origin: AudioOrigin
    """The origin from which this audio is being played."""

@dataclass(frozen=True, init=False, slots=True)
class AudioElapsedEvent(AudioEvent):
    """Dispatched when audio progresses."""

    hours: int
    """The total amount of hours elapsed."""
    minutes: int
    """The total amount of minutes elapsed."""
    seconds: int
    """The total amount of seconds elapsed."""

@dataclass(frozen=True, init=False, slots=True)
class AudioEndEvent(AudioEvent):
    """Dispatched when audio stops playing in a voice channel."""

    reason: AudioEndReason
    """Why this audio stopped playing."""

@dataclass(frozen=True, init=False, slots=True)
class AudioErrorEvent(AudioEvent):
    """Dispatched when audio couldn't be played and was skipped."""

    error: Exception | None
    """The error that stopped this audio from playing, if known."""
    origin: AudioOrigin
    """The origin from which this audio was going to be played."""

@dataclass(frozen=True, init=False, slots=True)
class AudioMediaEvent(AudioEvent):
    """
    Dispatched when an audio's media source is resolved and ready to use.
    Only for `YouTubeAudioSource`: when it's played, or earlier if it was created with a `connection`.
    """

@dataclass(frozen=True, init=False, slots=True)
class AudioMetadataEvent(AudioEvent):
    """
    Dispatched when an audio's metadata is resolved and ready to use.
    Only for `YouTubeAudioSource`: when it's played, or earlier if it was created with a `connection`.
    """
