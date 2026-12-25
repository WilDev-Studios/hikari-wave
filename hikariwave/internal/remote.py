from __future__ import annotations

from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Mapping,
)
from concurrent.futures import (
    Future,
    wait,
)
from hikariwave.internal.download import download
from hikariwave.internal.playlist import (
    follow_playlist,
    is_playlist,
)
from typing import TYPE_CHECKING

import asyncio
import contextlib

if TYPE_CHECKING:
    from hikariwave.audio.source import AudioInput

__all__ = ()

MAX_SKIP: int = 256 * 1024

class RemoteFile:
    """
    A file or livestream on the web.

    `read` and `seek` have to be called from another thread, since they wait for the event loop.
    """

    __slots__ = (
        "seeking",
        "_url", "_headers", "_refresh",
        "_loop", "_task",
        "_chunks", "_buffer", "_offset",
        "_position", "_size", "_closed",
        "_following",
    )

    def __init__(self, audio: AudioInput, refresh: Callable[[], Awaitable[AudioInput]]) -> None:
        """
        Create a new remote file. Has to be called from the event loop.

        Parameters
        ----------
        audio : AudioInput
            The audio to read, with a URL as its content.
        refresh : Callable[[], Awaitable[AudioInput]]
            Finds the audio again, in case its link stops working partway.
        """

        self.seeking: bool = False

        self._url: str = audio.content
        self._headers: Mapping[str, str] | None = audio.headers
        self._refresh: Callable[[], Awaitable[AudioInput]] = refresh

        self._loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        self._task: asyncio.Task[bytes] | None = None

        self._chunks: AsyncGenerator[bytes, None] | None = None
        self._buffer: bytes = b""
        self._offset: int = 0

        self._position: int = 0
        self._size: int | None = None
        self._closed: bool = False

        self._following: bool = False

    @property
    def can_seek(self) -> bool:
        """If the server allows starting from anywhere in the file."""
        return self._size is not None

    async def _read(self, size: int) -> bytes:
        self._task = asyncio.current_task()

        end: int = self._offset + len(self._buffer)

        if self._chunks and not self._offset <= self._position <= end + MAX_SKIP:
            await self._chunks.aclose()
            self._chunks = None

        if not self._chunks:
            self._buffer = b""
            self._offset = self._position
            self._chunks = download(
                self._url, self._headers, self._renew, start=self._position, live=True, on_size=self._set_size,
            )

        while self._offset + len(self._buffer) <= self._position:
            self._offset += len(self._buffer)
            self._buffer = await anext(self._chunks, b"")

            if not self._buffer:
                return b""

            if not self._offset and not self._following and is_playlist(self._buffer):
                await self._chunks.aclose()
                self._chunks = follow_playlist(self._url, self._headers, self._renew)
                self._following = True
                self._buffer = b""
                self._size = None

        start: int = self._position - self._offset
        data: bytes = self._buffer[start:start + size]
        self._position += len(data)
        return data

    async def _renew(self) -> tuple[str, Mapping[str, str] | None]:
        audio: AudioInput = await self._refresh()
        self._url, self._headers = audio.content, audio.headers
        return self._url, self._headers

    def _set_size(self, size: int) -> None:
        self._size = size

    async def close(self) -> None:
        """Stop downloading, and stop any thread that is waiting for it."""

        self._closed = True

        if self._task and not self._task.done():
            self._task.cancel()

            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

        if self._chunks:
            await self._chunks.aclose()

    def read(self, size: int) -> bytes:
        """
        Read the next part of the file, waiting for it to arrive.

        Parameters
        ----------
        size : int
            The most bytes to read.

        Returns
        -------
        bytes
            The next part, or nothing at the end of the file.
        """

        error: str = "Remote file is closed"

        if self._closed or not self._loop.is_running():
            raise ValueError(error)

        future: Future[bytes] = asyncio.run_coroutine_threadsafe(self._read(size), self._loop)

        while not wait((future,), timeout=1.0).done:
            if self._closed or not self._loop.is_running():
                future.cancel()
                raise ValueError(error)

        return future.result()

    def seek(self, offset: int, whence: int = 0) -> int:
        """
        Change where the next `read` starts.

        Parameters
        ----------
        offset : int
            The amount of bytes to move.
        whence : int
            Where to move from: `0` is the start, `1` is the current position, and `2` is the end.

        Returns
        -------
        int
            The new position.
        """

        self._position = max(0, offset + (0, self._position, self._size or 0)[whence])
        return self._position

    def seekable(self) -> bool:
        """
        Check if `seek` may be used.

        Returns
        -------
        bool
            If the file should be read out of order.
        """

        return self.seeking and self.can_seek
