from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from hikariwave.internal.dev import log_exception
from hikariwave.internal.download import TIMEOUT, DownloadError, DownloadRefusedError, download
from hikariwave.internal.mpegts import SYNC_BYTE, TSDemuxer
from urllib.parse import urljoin
from yarl import URL

import aiohttp
import asyncio
import logging
import re
import time

__all__ = ()

logger: logging.Logger = logging.getLogger("wave.playlist")

LIVE_PARTS: int = 3
MAX_FAILURES: int = 5
MAX_FIRST_FAILURES: int = 2
MAX_PART_SIZE: int = 64 * 1024 * 1024
MAX_STALL: float = 60.0
RETRY_DELAY: float = 0.5

ATTRIBUTE: re.Pattern[str] = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')

def is_playlist(data: bytes) -> bool:
    """
    Check if a file is a playlist, rather than audio.

    Parameters
    ----------
    data : bytes
        The start of the file.

    Returns
    -------
    bool
        If the file is a playlist.
    """

    start: bytes = data.removeprefix(b"\xEF\xBB\xBF").lstrip()[:10].lower()
    return start.startswith((b"#extm3u", b"[playlist]", b"http://", b"https://"))

@dataclass(slots=True)
class _Playlist:
    parts: list[str] = field(default_factory=list)
    first: int = 0
    duration: float = 5.0
    header: str | None = None
    ended: bool = False

def _get_attributes(line: str) -> dict[str, str]:
    return {name: value.strip('"') for name, value in ATTRIBUTE.findall(line.partition(":")[2])}

def _find_stream(text: str, url: str) -> str | None:
    """Find what to play in a playlist that doesn't contain parts, like the ones of radio stations."""

    for line in text.splitlines():
        if match := re.match(r"\s*(?:file\d+\s*=\s*)?(https?://\S+)", line, re.IGNORECASE):
            return urljoin(url, match[1])

    return None

def _find_variant(text: str, url: str) -> str | None:
    """Find the smallest version of a stream that has good audio."""

    tracks: list[str] = []
    variants: list[tuple[bool, int, str]] = []
    lines: list[str] = [line.strip() for line in text.splitlines() if line.strip()]

    for line, following in zip(lines, [*lines[1:], ""], strict=True):
        if line.startswith("#EXT-X-MEDIA:"):
            attributes: dict[str, str] = _get_attributes(line)

            if attributes.get("TYPE") == "AUDIO" and "URI" in attributes:
                position: int = 0 if attributes.get("DEFAULT") == "YES" else len(tracks)
                tracks.insert(position, attributes["URI"])
        elif line.startswith("#EXT-X-STREAM-INF:") and following and not following.startswith("#"):
            attributes: dict[str, str] = _get_attributes(line)
            codecs: str = attributes.get("CODECS", "")

            is_good: bool = not codecs or "mp4a.40.2" in codecs or "mp4a.40.34" in codecs
            bandwidth: str = attributes.get("BANDWIDTH", "")
            variants.append((not is_good, int(bandwidth) if bandwidth.isdecimal() else 0, following))

    if tracks:
        return urljoin(url, tracks[0])

    return urljoin(url, min(variants)[2]) if variants else None

def _parse(text: str, url: str) -> _Playlist:
    playlist: _Playlist = _Playlist()

    for line in text.splitlines():
        line: str = line.strip()
        name, _, value = line.partition(":")

        if name == "#EXT-X-MEDIA-SEQUENCE" and value.isdecimal():
            playlist.first = int(value)
        elif name == "#EXT-X-TARGETDURATION" and value.isdecimal():
            playlist.duration = max(1.0, float(value))
        elif name == "#EXT-X-ENDLIST":
            playlist.ended = True
        elif name == "#EXT-X-MAP" and playlist.header is None:
            attributes: dict[str, str] = _get_attributes(line)

            if "BYTERANGE" not in attributes and "URI" in attributes:
                playlist.header = urljoin(url, attributes["URI"])
        elif (name == "#EXT-X-KEY" and _get_attributes(line).get("METHOD") != "NONE") or name == "#EXT-X-BYTERANGE":
            error: str = f"Livestream uses an unsupported feature ({name.removeprefix('#EXT-X-').lower()})"
            raise DownloadError(error)
        elif line and not line.startswith("#"):
            playlist.parts.append(urljoin(url, line))

    return playlist

class _Reader:
    """Turns the parts of a stream into one continuous file."""

    __slots__ = ("_demuxer",)

    def __init__(self) -> None:
        self._demuxer: TSDemuxer = TSDemuxer()

    def read(self, part: bytes) -> bytes:
        while part.startswith(b"ID3") and len(part) > 10:
            size: int = sum((byte & 0x7F) << shift for byte, shift in zip(part[6:10], (21, 14, 7, 0), strict=True))
            part = part[10 + size:]

        if len(part) <= 188 or part[0] != SYNC_BYTE or part[188] != SYNC_BYTE:
            return part

        self._demuxer.reset()
        audio: bytes = self._demuxer.feed(part)

        if not self._demuxer.found:
            error: str = "Livestream has no supported audio"
            raise DownloadError(error)

        return audio

def _get_exact(url: str) -> URL:
    """Keep `aiohttp` from rewriting the link, since YouTube refuses every part of a livestream if its playlist's was."""

    return URL(url, encoded=re.fullmatch(r"[!-~]+", url) is not None)

async def _fetch(session: aiohttp.ClientSession, url: str, headers: Mapping[str, str] | None) -> tuple[bytes, str]:
    async with session.get(_get_exact(url), headers=headers) as response:
        if response.status in (401, 403, 404, 410):
            error: str = f"Server refused a part of the livestream (status {response.status})"
            raise DownloadRefusedError(error)

        response.raise_for_status()

        data: bytearray = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data.extend(chunk)

            if len(data) > MAX_PART_SIZE:
                error: str = "A part of the livestream is too large"
                raise DownloadError(error)

        return bytes(data), str(response.url)

async def follow_playlist(
    url: str,
    headers: Mapping[str, str] | None = None,
    renew: Callable[[], Awaitable[tuple[str, Mapping[str, str] | None]]] | None = None,
) -> AsyncIterator[bytes]:
    """
    Download what a playlist points to as one continuous stream, for as long as the livestream runs.

    Parameters
    ----------
    url : str
        The URL of the playlist.
    headers : Mapping[str, str] | None
        If provided, the HTTP headers to send.
    renew : Callable[[], Awaitable[tuple[str, Mapping[str, str] | None]]] | None
        If provided, gets a new URL and headers for the same livestream, in case the server stops accepting this one.

    Yields
    ------
    bytes
        The next part of the audio.

    Raises
    ------
    DownloadError
        - If the playlist can't be downloaded or doesn't lead to audio.
        - If the livestream stops working.
    """

    timeout: aiohttp.ClientTimeout = aiohttp.ClientTimeout(total=None, sock_connect=TIMEOUT, sock_read=TIMEOUT)

    async with aiohttp.ClientSession(timeout=timeout, trust_env=True, requote_redirect_url=False) as session:
        try:
            data, base = await _fetch(session, url, headers)
            text: str = data.decode("utf-8-sig", errors="replace")

            if variant := _find_variant(text, base):
                url = variant
                data, base = await _fetch(session, url, headers)
                text = data.decode("utf-8-sig", errors="replace")
        except (aiohttp.ClientError, TimeoutError) as e:
            error: str = f"Playlist couldn't be downloaded ({type(e).__name__})"
            raise DownloadError(error) from e

        if "#EXT-X-TARGETDURATION" in text:
            async for part in _follow_parts(session, _parse(text, base), url, headers, renew):
                yield part

            return

        stream: str | None = _find_stream(text, base)

    if not stream or stream == url:
        error: str = "Playlist doesn't lead to any audio"
        raise DownloadError(error)

    async with aclosing(download(stream, headers, live=True)) as chunks:
        async for chunk in chunks:
            yield chunk

async def _follow_parts(
    session: aiohttp.ClientSession,
    playlist: _Playlist,
    url: str,
    headers: Mapping[str, str] | None,
    renew: Callable[[], Awaitable[tuple[str, Mapping[str, str] | None]]] | None,
) -> AsyncIterator[bytes]:
    failures: int = 0
    has_played: bool = False
    header: str | None = None
    reader: _Reader = _Reader()
    updated: float = time.monotonic()

    number: int = playlist.first if playlist.ended else playlist.first + max(0, len(playlist.parts) - LIVE_PARTS)

    while True:
        if not playlist.first <= number <= playlist.first + len(playlist.parts):
            number = playlist.first + max(0, len(playlist.parts) - LIVE_PARTS)

        is_part: bool = True

        try:
            if playlist.header != header:
                data, _ = await _fetch(session, playlist.header, headers)
                header = playlist.header
                yield data

            while number < playlist.first + len(playlist.parts):
                data, _ = await _fetch(session, playlist.parts[number - playlist.first], headers)
                number += 1
                failures = 0
                has_played = True
                updated = time.monotonic()

                if audio := reader.read(data):
                    yield audio

            if playlist.ended:
                return

            if time.monotonic() - updated > MAX_STALL:
                error: str = "Livestream stopped"
                raise DownloadError(error)

            is_part = False
            await asyncio.sleep(playlist.duration / 2)

            data, base = await _fetch(session, url, headers)
            playlist = _parse(data.decode("utf-8-sig", errors="replace"), base)
        except (DownloadRefusedError, aiohttp.ClientError, TimeoutError) as e:
            log_exception(e)
            failures += 1

            if failures > (MAX_FAILURES if has_played else MAX_FIRST_FAILURES):
                error: str = "Livestream stopped working"
                raise DownloadError(error) from e

            logger.debug(f"Livestream dropped ({type(e).__name__}); continuing (attempt {failures} / {MAX_FAILURES})")
            await asyncio.sleep(RETRY_DELAY * failures)

            if failures > 1 and is_part:
                number += 1

            if renew and isinstance(e, DownloadRefusedError):
                try:
                    url, headers = await renew()
                except Exception as error:
                    message: str = f"Couldn't get a new link ({type(error).__name__})"
                    raise DownloadError(message) from error

            try:
                data, base = await _fetch(session, url, headers)
                playlist = _parse(data.decode("utf-8-sig", errors="replace"), base)
            except (DownloadRefusedError, aiohttp.ClientError, TimeoutError) as e:
                log_exception(e)
