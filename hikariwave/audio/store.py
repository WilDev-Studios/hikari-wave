from __future__ import annotations

from collections import deque
from hikariwave.config import (
    BufferConfig,
    BufferMode,
)
from hikariwave.internal.constants import Audio
from hikariwave.internal.dev import log_exception
from typing import TYPE_CHECKING

import aiofiles
import asyncio
import os

if TYPE_CHECKING:
    from hikariwave.connection import VoiceConnection

__all__ = ()


ENDING_SECONDS: int = 20
MAX_BUFFERED_SECONDS: int = 600

class FrameStore:
    """
    First-in, first-out frame buffer that can overflow to disk.

    In `DISK` mode, a frame is always in exactly one of these places, oldest to newest.

    1. `_live_buffer`  - in memory, ready to be fetched.
    2. `_disk_queue`   - chunks written to disk, waiting to be loaded.
    3. `_write_queue`  - full chunks waiting to be written.
    4. `_active_chunk` - in memory, the chunk currently being filled.

    `_backlog_frames` counts every frame in 2-4, including chunks in the middle of being written or
    loaded. While it isn't zero, new frames must join the back of the backlog, and the stream
    hasn't ended.
    """

    __slots__ = (
        "_connection", "_name", "_error", "_volume", "_skip",
        "_live_buffer", "_generation", "_frames_per_second", "_memory_limit",
        "_frame_limit", "_space", "_is_disk",
        "_active_chunk", "_chunk_frame_limit", "_write_queue", "_disk_queue", "_backlog_frames",
        "_file_index", "_low_mark", "_high_mark", "_refilling", "_writing", "_clearing",
        "_clear_lock", "_eos_written", "_event", "_read_task", "_write_task",
    )

    def __init__(self, connection: VoiceConnection, name: str = '1') -> None:
        """
        Create a new frame storage object.

        Parameters
        ----------
        connection : VoiceConnection
            The current active connection.
        name : str
            The folder to use on disk, which has to be different for each store of a connection.
        """

        self._connection: VoiceConnection = connection
        self._name: str = name
        self._error: Exception | None = None
        self._volume: float = 1.0
        self._skip: int = 0

        self._live_buffer: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._generation: int = 0
        self._frames_per_second: int = 1000 // Audio.FRAME_LENGTH

        self._configure()

        self._space: asyncio.Event = asyncio.Event()
        self._active_chunk: list[bytes] = []

        self._write_queue: deque[tuple[int, bytes, int]] = deque()
        self._disk_queue: deque[tuple[int, int]] = deque()
        self._backlog_frames: int = 0
        self._file_index: int = 0

        self._refilling: bool = False
        self._writing: bool = False
        self._clearing: bool = False
        self._clear_lock: asyncio.Lock = asyncio.Lock()

        self._eos_written: bool = False

        self._event: asyncio.Event = asyncio.Event()
        self._read_task: asyncio.Task[None] | None = None
        self._write_task: asyncio.Task[None] | None = None

        if self._is_disk:
            os.makedirs(self._cache_dir, exist_ok=True)

    @property
    def _cache_dir(self) -> str:
        return f"wavecache/{self._connection._client._bot_id}/{self._connection._guild_id}/{self._name}"

    def _chunk_path(self, file_index: int) -> str:
        return f"{self._cache_dir}/{file_index}.wcf"

    def _configure(self) -> None:
        buffer: BufferConfig = self._connection._config.buffer
        self._is_disk: bool = buffer.mode == BufferMode.DISK

        self._memory_limit: int = buffer.duration * self._frames_per_second if self._is_disk else 0
        self._frame_limit: int = max(MAX_BUFFERED_SECONDS * self._frames_per_second, self._memory_limit * 2)
        self._chunk_frame_limit: int = self._memory_limit
        self._low_mark: int = self._memory_limit // 4
        self._high_mark: int = self._memory_limit

    def _delete_cache(self) -> None:
        try:
            filenames: list[str] = os.listdir(self._cache_dir)
        except OSError as e:
            log_exception(e)
            return

        for filename in filenames:
            if not filename.endswith(".wcf"):
                continue

            try:
                os.remove(os.path.join(self._cache_dir, filename))
            except OSError as e:
                log_exception(e)

    def _queue_active_chunk(self) -> None:
        data: bytes = b''.join(
            len(frame).to_bytes(2, "big") + frame for frame in self._active_chunk
        )

        self._file_index += 1
        self._write_queue.append((self._file_index, data, len(self._active_chunk)))
        self._active_chunk = []
        self._start_writer()

    async def _read_chunk(self, file_index: int, count: int, generation: int) -> None:
        path: str = self._chunk_path(file_index)
        content: bytes = b''

        try:
            async with aiofiles.open(path, "rb") as file:
                content: bytes = await file.read()

            os.remove(path)
        except Exception as e:
            log_exception(e)
        finally:
            if generation == self._generation:
                offset: int = 0

                while offset + 2 <= len(content):
                    length: int = int.from_bytes(content[offset:offset + 2], "big")
                    offset += 2

                    if offset + length > len(content):
                        break

                    self._live_buffer.put_nowait(content[offset:offset + length])
                    offset += length

                self._backlog_frames -= count
                self._refilling = False
                self._event.set()

    def _refill(self) -> None:
        if self._refilling or self._live_buffer.qsize() > self._low_mark:
            return

        if self._disk_queue:
            file_index, count = self._disk_queue.popleft()

            self._refilling = True
            self._read_task = self._connection._client._tasks.create(
                self._read_chunk(file_index, count, self._generation), name="store-reader",
            )
        elif self._active_chunk and self._backlog_frames == len(self._active_chunk):
            for frame in self._active_chunk:
                self._live_buffer.put_nowait(frame)

            self._active_chunk = []
            self._backlog_frames = 0

    def _start_writer(self) -> None:
        if self._writing or self._clearing or not self._write_queue:
            return

        self._writing = True
        self._write_task = self._connection._client._tasks.create(
            self._write_chunks(self._generation), name="store-writer",
        )

    async def _write_chunks(self, generation: int) -> None:
        try:
            while generation == self._generation and self._write_queue:
                file_index, data, count = self._write_queue.popleft()
                written: bool = False

                try:
                    os.makedirs(self._cache_dir, exist_ok=True)

                    async with aiofiles.open(self._chunk_path(file_index), "wb") as file:
                        await file.write(data)

                    written = True
                except Exception as e:
                    log_exception(e)
                finally:
                    if generation == self._generation:
                        if written:
                            self._disk_queue.append((file_index, count))
                        else:
                            self._backlog_frames -= count

                        self._event.set()
        finally:
            if generation == self._generation:
                self._writing = False

    async def clear(self) -> None:
        """
        Clear all internal buffers and stop any operations.
        """

        async with self._clear_lock:
            tasks: list[asyncio.Task[None]] = [
                task for task in (self._read_task, self._write_task)
                if task is not None and not task.done()
            ]

            self._generation += 1
            self._clearing = True

            was_disk: bool = self._is_disk
            self._configure()

            self._live_buffer = asyncio.Queue()
            self._active_chunk = []
            self._write_queue.clear()
            self._disk_queue.clear()
            self._backlog_frames = 0
            self._error = None
            self._skip = 0

            self._refilling = False
            self._writing = False
            self._eos_written = False
            self._read_task = None
            self._write_task = None
            self._event.clear()
            self._space.set()

            try:
                if tasks:
                    _, stuck = await asyncio.wait(tasks, timeout=2.0)

                    for task in stuck:
                        task.cancel()

                    if stuck:
                        await asyncio.gather(*stuck, return_exceptions=True)
            finally:
                if was_disk:
                    self._delete_cache()

                self._clearing = False
                self._start_writer()

    async def fetch_frame(self) -> bytes | None:
        """
        Fetch the next available frame, waiting for one if necessary.

        Returns
        -------
        bytes | None
            The next frame, or `None` if the stream has ended.
        """

        while True:
            if self._is_disk:
                self._refill()

            if not self._live_buffer.empty():
                frame: bytes | None = self._live_buffer.get_nowait()
                self._space.set()

                if frame is None:
                    self._eos_written = False

                return frame

            if self._is_disk and self._eos_written and not self._backlog_frames:
                return None

            self._event.clear()
            await self._event.wait()

    @property
    def is_empty(self) -> bool:
        """If the stream has ended with nothing left to play."""

        marker: int = 0 if self._is_disk else 1
        return self._eos_written and not self._backlog_frames and self._live_buffer.qsize() <= marker

    @property
    def is_ending(self) -> bool:
        """If the whole stream has been stored, and there isn't much left to play."""

        frames: int = self._live_buffer.qsize() + self._backlog_frames
        return self._eos_written and frames <= ENDING_SECONDS * self._frames_per_second

    @property
    def is_ready(self) -> bool:
        """If the next frame can be fetched without waiting."""

        if self._is_disk:
            self._refill()

        return not self._live_buffer.empty()

    def skip(self, frames: int) -> bool:
        """
        Skip the next frames, including ones that haven't been stored yet.

        Parameters
        ----------
        frames : int
            The amount of frames to skip.

        Returns
        -------
        bool
            If they were skipped, which isn't possible if some of them are on disk.
        """

        stored: int = self._live_buffer.qsize() - (1 if self._eos_written and not self._is_disk else 0)

        if self._backlog_frames and frames > stored:
            return False

        for _ in range(min(frames, stored)):
            self._live_buffer.get_nowait()

        if not self._eos_written:
            self._skip += max(0, frames - stored)

        self._space.set()
        return True

    async def store_frame(self, frame: bytes | None, generation: int) -> bool:
        """
        Store a frame.

        Parameters
        ----------
        frame : bytes | None
            The frame to store, or `None` to mark the end of the stream.
        generation : int
            The current source's generation ID, to prevent stale audio from extended FFmpeg processes.

        Returns
        -------
        bool
            If the frame was stored.
        """

        if frame is not None and self._skip and generation == self._generation:
            self._skip -= 1
            return True

        while (
            frame is not None and generation == self._generation and
            self._live_buffer.qsize() + self._backlog_frames >= self._frame_limit
        ):
            self._space.clear()
            await self._space.wait()

        if generation != self._generation:
            return False

        if frame is None:
            self._eos_written = True

            if not self._is_disk:
                self._live_buffer.put_nowait(None)
        elif not self._is_disk or (
            not self._backlog_frames and self._live_buffer.qsize() < self._high_mark
        ):
            self._live_buffer.put_nowait(frame)
        else:
            self._active_chunk.append(frame)
            self._backlog_frames += 1

            if len(self._active_chunk) >= self._chunk_frame_limit:
                self._queue_active_chunk()

        self._event.set()
        return True

    async def wait(self, *, frames: int = 0) -> None:
        """
        Wait until the store is available to read from.

        Parameters
        ----------
        frames : int
            If provided, the minimum amount of frames in store before continuing.
            If the stream ends with fewer frames than this, this returns anyway.
        """

        while (
            not self._eos_written
            and self._live_buffer.qsize() + self._backlog_frames < frames
        ):
            self._event.clear()
            await self._event.wait()
