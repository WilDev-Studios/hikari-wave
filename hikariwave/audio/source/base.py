from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from hikariwave.config import (
    validate_bitrate,
    validate_channels,
    validate_volume,
)
from hikariwave.internal.dev import log_exception

__all__ = (
    "AudioInput",
    "AudioSource",
)

def validate_content(content: object, name: str, expected: tuple[object]) -> type:
    if not isinstance(content, expected):
        types: str = ", ".join(f"`{type_.__name__}`" for type_ in expected)
        error: str = f"Provided {name} must be {types}, not `{type(content).__name__}`"

        raise TypeError(error)

    try:
        if len(content) == 0:
            error: str = f"Provided {name} can't be empty"
            raise ValueError(error)
    except TypeError as e:
        log_exception(e)
        pass

    return content

def validate_duration(duration: object) -> float:
    if not isinstance(duration, (float, int)):
        error: str = "Provided duration must be `float`"
        raise TypeError(error)

    if duration <= 0:
        error: str = "Provided duration must be greater than `0`"
        raise ValueError(error)

    return float(duration)

def validate_name(name: object) -> str:
    if not isinstance(name, str):
        error: str = "Provided name must be `str`"
        raise TypeError(error)

    if len(name) == 0:
        error: str = "Provided name cannot be empty"
        raise ValueError(error)

    return name

@dataclass(frozen=True, slots=True)
class AudioInput:
    """Where the audio of a source is read from."""

    content: bytearray | bytes | memoryview | str
    """The audio data, or the URL or filepath to read it from."""
    headers: Mapping[str, str] | None = None
    """If provided, the HTTP headers to send when `content` is a URL."""

class AudioSource:
    """
    Base audio source implementation.

    To create a custom source, inherit from this class and override `resolve`.
    """

    _bitrate: str | None = None
    _channels: int | None = None
    _content: bytearray | bytes | memoryview | str | None = None
    _duration: float | None = None
    _name: str | None = None
    _volume: float | str | None = None

    def __init__(
        self,
        *,
        bitrate: str | None = None,
        channels: int | None = None,
        duration: float | None = None,
        name: str | None = None,
        volume: float | str | None = None,
    ) -> None:
        """
        Create an audio source.

        Parameters
        ----------
        bitrate : str | None
            If provided, the bitrate in which to play this source back at.
        channels : int | None
            If provided, the amount of channels this source plays with.
        duration : float | None
            If provided, the duration of this source - Required if using player timestamp properties/fields.
        name : str | None
            If provided, an internal name used for display purposes.
        volume : float | str | None
            If provided, overrides the player's set/default volume.
            Can be scaled (`0.5`, `1.0`, `2.0`, etc.) or dB-based (`-3dB`, etc.).
        """

        self._bitrate: str | None = validate_bitrate(bitrate) if bitrate is not None else None
        self._channels: int | None = validate_channels(channels) if channels is not None else None
        self._duration: float | None = validate_duration(duration) if duration is not None else None
        self._name: str | None = validate_name(name) if name is not None else None
        self._volume: float | str | None = validate_volume(volume) if volume is not None else None

    def __eq__(self, other: object) -> bool:
        if type(self) is not type(other):
            return False

        if self._content is None:
            return self is other

        return self._content == other._content

    def __hash__(self) -> int:
        if self._content is None:
            return object.__hash__(self)

        return hash((type(self), self._content))

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r}, duration={self.duration!r})"

    @property
    def bitrate(self) -> str | None:
        """If provided, the bitrate in which this source is played back at."""
        return self._bitrate

    @property
    def channels(self) -> int | None:
        """If provided, the amount of channels this source plays with."""
        return self._channels

    @property
    def duration(self) -> float | None:
        """The duration of the source, if provided/found."""
        return self._duration

    @property
    def is_live(self) -> bool:
        """If this source is a livestream, as far as is known."""
        return False

    @property
    def name(self) -> str | None:
        """If provided, the name assigned to this source for display purposes."""
        return self._name

    async def resolve(self, *, refresh: bool = False) -> AudioInput:
        """
        Find where to read this source's audio from.
        Called by the player each time this source is about to be played.

        Parameters
        ----------
        refresh : bool
            If the last result didn't work, so anything remembered from it (like an expired URL) should be replaced.

        Returns
        -------
        AudioInput
            Where to read the audio from.
        """

        if self._content is None:
            error: str = f"`{type(self).__name__}` must override `resolve`"
            raise NotImplementedError(error)

        return AudioInput(self._content)

    @property
    def volume(self) -> float | str | None:
        """If provided, the overriding volume for this source."""
        return self._volume
