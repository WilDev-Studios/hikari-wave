from __future__ import annotations

from typing import Any, TYPE_CHECKING
from weakref import WeakKeyDictionary
import asyncio
import logging
import re
import time

from hikariwave.audio.source.base import (
    AudioInput,
    AudioSource,
    validate_content,
    validate_name,
)
from hikariwave.config import (
    validate_bitrate,
    validate_channels,
    validate_volume,
)
from hikariwave.event.events.audio import (
    AudioMediaEvent,
    AudioMetadataEvent,
)
from hikariwave.internal.dev import log_exception
from hikariwave.internal.error import SourceError

try:
    from yt_dlp.YoutubeDL import YoutubeDL as YT
except ImportError:
    YT = None

if TYPE_CHECKING:
    from hikariwave.connection import VoiceConnection

__all__ = ("YouTubeAudioSource",)


logger: logging.Logger = logging.getLogger("wave.youtube")

ERROR_PREFIX: re.Pattern[str] = re.compile(r"^(\x1b\[[\d;]*m)*ERROR:(\x1b\[[\d;]*m)*\s*(\[[^\]]+\]\s*)?([\w-]+: )?")
FORMAT_OPTIONS: dict[str, Any] = {
    "format": "bestaudio/best[height<=360][acodec^='mp4a.40.2']/best",
    "format_sort": ["lang", "channels:2", "acodec:opus"],
}
MAX_METADATA_LOOKUPS: int = 3
QUICK_RETRY_DELAY: float = 60.0

_metadata_slots: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()

class _Logger:
    """Passes on the only `yt-dlp` message that users have to act on."""

    warned: bool = False

    def debug(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        logger.debug(message)

    def warning(self, message: str) -> None:
        logger.debug(message)

        if "JavaScript runtime" in message and not _Logger.warned:
            _Logger.warned = True
            logger.warning("Deno isn't installed, so some YouTube audio can't be played: https://deno.com")

def get_source_error(error: Exception) -> SourceError:
    """Turn an error from `yt-dlp` into a readable one."""

    log_exception(error)

    message: str = ERROR_PREFIX.sub("", str(error)).split("; please report this issue")[0]
    return SourceError(message or type(error).__name__)

def require_youtube() -> None:
    """Raise a helpful error if the optional YouTube support isn't installed."""

    if YT is not None:
        return

    error: str = "YouTube support isn't installed. Install it with: pip install \"hikari-wave[youtube]\""
    raise ImportError(error)

class YouTubeAudioSource(AudioSource):
    """YouTube audio source implementation."""

    __slots__ = (
        "_url",
        "_bitrate",
        "_channels",
        "_connection",
        "_duration",
        "_name",
        "_volume",
        "_available_at",
        "_resolved_at",
        "_content",
        "_headers",
        "_media_task",
        "_metadata",
        "_metadata_task",
    )

    def __init__(
        self,
        url: str,
        *,
        bitrate: str | None = None,
        channels: int | None = None,
        connection: VoiceConnection | None = None,
        name: str | None = None,
        volume: float | str | None = None,
    ) -> None:
        """
        Create a YouTube audio source.

        Parameters
        ----------
        url : str
            The YouTube URL of the audio source.
        bitrate : str | None
            If provided, the bitrate in which to play this source back at.
        channels : int | None
            If provided, the amount of channels this source plays with.
        connection : VoiceConnection | None
            If provided, the connection to send `AudioMediaEvent` and `AudioMetadataEvent` for, before this source is played. Playing it sets this automatically.
        name : str | None
            If provided, a name used for display purposes, instead of the video's title.
        volume : float | str | None
            If provided, overrides the player's set/default volume. Can be scaled (`0.5`, `1.0`, `2.0`, etc.) or dB-based (`-3dB`, etc.).

        Important
        ---------
        This source depends on YouTube's undocumented internal APIs via `yt-dlp`. As a result, it is best-effort and may break without notice if YouTube changes its internal behavior.
        Functionality may require updating the pinned `yt-dlp` version to restore compatibility.

        Creating this source doesn't contact YouTube. Video metadata, like the title and duration, is retrieved when the source is played, or earlier by using `resolve_metadata`.
        Using `resolve_metadata` will ensure this metadata is retrieved before using the `metadata` property.
        Enhanced video metadata, like media URLs, is extracted on request internally by the player (to ensure non-expired timestamps and nonces). Using `resolve_media` does this as well.

        Raises
        ------
        ImportError
            If `yt-dlp` is not installed. Install it with `hikari-wave[youtube]`.
        TypeError
            - If `url` is not `str`.
            - If `bitrate` is provided and not `str`.
            - If `channels` is provided and not `int`.
            - If `connection` is provided and not `VoiceConnection`.
            - If `name` is provided and not `str`.
            - If `volume` is provided and not `float` or `str`.
        ValueError
            - If `url` is empty.
            - If `bitrate` is provided, and is not between `6k` and `510k`.
            - If `channels` is provided and not `1` or `2`.
            - If `name` is provided and is empty.
            - If `volume` is provided and is either a `float` and is not positive or a `str` and does not end with `dB`, contain a number, or (if provided) doesn't begin with `-` or `+`.
        """

        require_youtube()

        self._url: str = validate_content(url, "url", (str,))

        self._bitrate: str | None = validate_bitrate(bitrate) if bitrate is not None else None
        self._channels: int | None = validate_channels(channels) if channels is not None else None
        self._connection: VoiceConnection | None = connection
        self._name: str | None = validate_name(name) if name is not None else None
        self._volume: float | str | None = validate_volume(volume) if volume is not None else None

        self._available_at: float = 0
        self._resolved_at: float | None = None
        self._content: str | None = None
        self._duration: float | None = None
        self._headers: dict[str, str] = {}
        self._metadata: dict[str] = {}

        self._metadata_task: asyncio.Task[None] | None = None
        self._media_task: asyncio.Task[None] | None = None

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, YouTubeAudioSource):
            return False

        return self._url == other._url

    def __hash__(self) -> int:
        return hash((type(self), self._url))

    async def _extract_media(self, quick: bool) -> None:
        def extract(quick: bool) -> dict[str, Any]:
            with YT({
                "quiet": True,
                "logger": _Logger(),
                "extractor_args": {
                    "youtube": {
                        "player_client": [
                            "visionos",
                        ],
                    },
                } if quick else {},
                **FORMAT_OPTIONS,
                "noplaylist": True,
                "extract_flat": False,
                "retries": 3,
                "fragment_retries": 3,
                "skip_unavailable_fragments": True,
                "rm_cache_dir": True,
                "player_js_variant": "main",
            }) as ydl:
                return ydl.extract_info(self._url, False)

        info: dict[str, Any] | None = None

        if quick:
            try:
                info = await asyncio.to_thread(extract, True)
            except Exception as e:
                log_exception(e)

            if info and not info.get("is_live") and (
                info.get("vcodec", "none") != "none" or
                info.get("protocol", "https") != "https"
            ):
                info = None

        if not info:
            try:
                info = await asyncio.to_thread(extract, False)
            except Exception as e:
                raise get_source_error(e) from e

        self._resolved_at = time.monotonic()
        self._available_at = info.get("available_at") or 0
        self._content = info["url"]
        self._headers = info.get("http_headers", {})

        if not self._metadata:
            self._set_metadata(info)

        if self._connection:
            self._connection._client._event_factory.emit(
                AudioMediaEvent,
                audio=self,
                channel_id=self._connection._channel_id,
                guild_id=self._connection._guild_id,
            )

    async def _extract_metadata(self) -> None:
        def extract() -> dict[str, Any]:
            with YT({
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "simulate": True,
                "skip_download": True,
                "noplaylist": True,
            }) as ydl:
                return ydl.extract_info(self._url, False)

        slots: asyncio.Semaphore = _metadata_slots.setdefault(
            asyncio.get_running_loop(), asyncio.Semaphore(MAX_METADATA_LOOKUPS),
        )

        async with slots:
            try:
                info: dict[str, Any] = await asyncio.to_thread(extract)
            except Exception as e:
                raise get_source_error(e) from e

        if not self._metadata:
            self._set_metadata(info)

    def _set_metadata(self, info: dict[str, Any]) -> None:
        self._metadata = info
        self._duration = info.get("duration")

        if self._connection:
            self._connection._client._event_factory.emit(
                AudioMetadataEvent,
                audio=self,
                channel_id=self._connection._channel_id,
                guild_id=self._connection._guild_id,
            )

    @property
    def channel(self) -> str | None:
        """The name of the channel that uploaded the video, if discovered."""
        return self._metadata.get("channel") or self._metadata.get("uploader")

    @property
    def connection(self) -> VoiceConnection | None:
        """The voice connection this source sends events for: the last one it was played in, or the one provided."""
        return self._connection

    @property
    def duration(self) -> float | None:
        """The duration of the media source URL, if discovered - Use `resolve_metadata` or `resolve_media` to attain if not discovered."""
        return self._duration

    @property
    def is_live(self) -> bool:
        """If the video is a livestream, if discovered - Use `resolve_metadata` or `resolve_media` to attain if not discovered."""
        return bool(self._metadata.get("is_live"))

    @property
    def metadata(self) -> dict[str, Any]:
        """The metadata of the YouTube media provided, if discovered - Use `resolve_metadata` or `resolve_media` to attain if not discovered."""
        return self._metadata.copy()

    @property
    def name(self) -> str | None:
        """The name assigned to this source for display purposes, or otherwise the video's title, if discovered."""
        return self._name or self.title

    async def resolve(self, *, refresh: bool = False) -> AudioInput:
        """
        Find where to read this video's audio from.
        Called by the player.

        Parameters
        ----------
        refresh : bool
            If the media URL should be replaced with a new one.

        Returns
        -------
        AudioInput
            Where to read the audio from.
        """

        content: str = await self.resolve_media(refresh)

        if (wait := self._available_at - time.time()) > 0:
            logger.info(f"Waiting {wait:.0f} seconds for YouTube to allow playback")
            await asyncio.sleep(wait)

        return AudioInput(content, self._headers)

    async def resolve_media(self, force: bool = False) -> str:
        """
        Resolve the video's media URL and enhanced metadata.

        Parameters
        ----------
        force : bool
            If already previously resolved, re-resolve and overwrite the metadata.

        Returns
        -------
        str
            The internal video media URL used for playback.

        Raises
        ------
        SourceError
            If the video can't be found.
        """

        if self._media_task and not self._media_task.done():
            await asyncio.shield(self._media_task)
            return self.url_media

        if self._content and not force:
            return self.url_media

        loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
        quick: bool = self._resolved_at is None or time.monotonic() - self._resolved_at > QUICK_RETRY_DELAY

        self._media_task = loop.create_task(self._extract_media(quick))
        await asyncio.shield(self._media_task)

        return self.url_media

    async def resolve_metadata(self) -> dict[str, Any]:
        """
        Resolve the video's basic metadata.

        Returns
        -------
        dict[str, Any]
            The metadata of this video, once discovered.

        Raises
        ------
        SourceError
            If the video can't be found.
        """

        if self._metadata_task and not self._metadata_task.done():
            await asyncio.shield(self._metadata_task)
            return self.metadata

        if self._metadata:
            return self.metadata

        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        self._metadata_task = loop.create_task(self._extract_metadata())
        await asyncio.shield(self._metadata_task)

        return self.metadata

    @property
    def thumbnail(self) -> str | None:
        """The URL of the video's thumbnail, if discovered."""

        if thumbnail := self._metadata.get("thumbnail"):
            return thumbnail

        thumbnails: list[dict[str, Any]] = self._metadata.get("thumbnails") or []
        return thumbnails[-1].get("url") if thumbnails else None

    @property
    def title(self) -> str | None:
        """The title of the video, if discovered - Use `resolve_metadata` to attain if not discovered."""
        return self._metadata.get("title")

    @property
    def url_media(self) -> str | None:
        """The media source URL that the YouTube URL points to, if discovered - Use `resolve_media` to attain if not discovered."""
        return self._content

    @property
    def url_youtube(self) -> str:
        """The URL to the audio source."""
        return self._url
