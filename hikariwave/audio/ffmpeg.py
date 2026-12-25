from __future__ import annotations

from typing import TYPE_CHECKING
import asyncio
import contextlib
import logging
import os

from hikariwave.audio.passthrough import pass_through
from hikariwave.audio.source import (
    AudioInput,
    AudioSource,
)
from hikariwave.audio.transcode import transcode
from hikariwave.internal.constants import Audio
from hikariwave.internal.dev import log_exception
from hikariwave.internal.download import DownloadRefusedError

if TYPE_CHECKING:
    from hikariwave.audio.store import FrameStore
    from hikariwave.connection import VoiceConnection

logger: logging.Logger = logging.getLogger("wave.ffmpeg")

__all__ = ()

class _StaleEncode(Exception):...

class FFmpegProcess:
    """FFmpeg encoder process."""

    __slots__ = ("_process",)

    def __init__(self) -> None:
        """
        Create a new FFmpeg process handler.
        """

        self._process: asyncio.subprocess.Process = None

    async def start(self, args: list[str], *, stdin: bool) -> asyncio.subprocess.Process:
        """
        Start the internal process.

        Parameters
        ----------
        args : list[str]
            The arguments to pass to the FFmpeg process.
        stdin : bool
            If `STDIN` should be pipeable.

        Returns
        -------
        asyncio.subprocess.Process
            The internal, active process.
        """

        try:
            self._process = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE if stdin else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as e:
            error: str = "This audio needs FFmpeg, which isn't installed or couldn't be found"
            raise FileNotFoundError(error) from e

        return self._process

    async def terminate(self) -> None:
        """
        Kill the internal process.
        """

        if not self._process:
            return

        for stream in (self._process.stdin, self._process.stdout, self._process.stderr):
            if not stream or not hasattr(stream, "_transport"):
                continue

            with contextlib.suppress(Exception):
                stream._transport.close()

        if self._process.returncode is None:
            self._process.terminate()

            try:
                await asyncio.wait_for(self._process.wait(), 1.5)
            except TimeoutError as e:
                log_exception(e)

                self._process.kill()
                await self._process.wait()

        self._process = None

class FFmpegWorker:
    """Manages a single FFmpeg process when requested."""

    __slots__ = ("_process",)

    def __init__(self) -> None:
        """
        Create a new worker.
        """

        self._process: FFmpegProcess = FFmpegProcess()

    async def _encode(
        self,
        source: AudioSource,
        connection: VoiceConnection,
        generation: int,
        refresh: bool,
    ) -> None:
        try:
            audio: AudioInput = await source.resolve(refresh=refresh)
            if not isinstance(audio, AudioInput):
                error: str = f"`{type(source).__name__}.resolve` must return `AudioInput`"
                raise TypeError(error)

            content: bytearray | bytes | memoryview | str = audio.content
            pipeable: bool = not isinstance(content, str)
            headers: str | None = None

            if audio.headers:
                headers = ''.join(f"{k}: {v}\r\n" for k, v in audio.headers.items())

            bitrate: str = source._bitrate or connection._config.bitrate
            channels: int = source._channels or connection._config.channels

            volume: float | str = connection._config.volume
            if source._volume is not None:
                volume = source._volume
            elif connection._player._volume is not None:
                volume = connection._player._volume

            store: FrameStore = connection._player._store

            async def renew() -> AudioInput:
                return await source.resolve(refresh=True)

            try:
                if volume == 1.0 and not source._bitrate:
                    if await pass_through(audio, renew, channels, store, generation):
                        return

                if await transcode(audio, renew, bitrate, channels, volume, store, generation):
                    return
            except DownloadRefusedError as e:
                log_exception(e)

                if not refresh:
                    raise RuntimeError(str(e)) from e

            args: list[str] = [
                connection._client._config._encoder._path,
                "-loglevel", "warning",
                "-nostdin",
            ]

            if headers:
                args.extend(["-headers", headers])

            if isinstance(content, str) and content.startswith(("http://", "https://")):
                args.extend(["-reconnect", '1', "-reconnect_streamed", '1', "-reconnect_delay_max", '5'])

            args.extend([
                "-i", "pipe:0" if pipeable else content,
                "-map", "0:a",
                "-af", f"volume={volume}",
                "-acodec", "libopus",
                "-f", "opus",
                "-ar", str(Audio.SAMPLING_RATE),
                "-ac", str(channels),
                "-b:a", bitrate,
                "-application", "audio",
                "-frame_duration", str(Audio.FRAME_LENGTH),
                "pipe:1",
            ])

            process: asyncio.subprocess.Process = await self._process.start(args, stdin=pipeable)
            stdin_task: asyncio.Task[None] = None

            if pipeable:
                stdin_task = connection._client._tasks.create(self._write_stdin(process.stdin, content), name="ffmpeg-stdin")

            stderr_task: asyncio.Task[None] = connection._client._tasks.create(self._drain_stderr(process.stderr), name="ffmpeg-stderr")

            try:
                frames: int = await self._read_frames(process.stdout, connection, generation)
            except _StaleEncode as e:
                log_exception(e)

                logger.debug("FFmpeg encode became stale; terminating process...")
                await self._process.terminate()
                return

            try:
                await asyncio.wait_for(process.wait(), 5.0)
            except TimeoutError as e:
                log_exception(e)
                process.kill()

            if stdin_task:
                with contextlib.suppress(asyncio.CancelledError):
                    await stdin_task

            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task

                if not frames:
                    await self._process.terminate()

                    error: str = f"FFmpeg produced no audio (exit code {process.returncode})"
                    raise RuntimeError(error)

                if process.returncode:
                    logger.error(f"FFmpeg stopped before the end of the audio (exit code {process.returncode})")

            if generation == connection._player._store._generation:
                await connection._player._store.store_frame(None, generation)

            await self._process.terminate()
        except asyncio.CancelledError as e:
            log_exception(e)

            logger.debug("FFmpeg encode cancelled; terminating process")

            await self._process.terminate()
            raise

    async def _drain_stderr(self, stderr: asyncio.StreamReader) -> None:
        while line := await stderr.readline():
            logger.warning("FFmpeg: %s", line.decode(errors="replace").rstrip())

    async def _flush_frames(self, frames: list[bytes], connection: VoiceConnection, generation: int) -> None:
        for frame in frames:
            stored: bool = await connection._player._store.store_frame(frame, generation)

            if not stored:
                raise _StaleEncode()

    async def _read_frames(self, stdout: asyncio.StreamReader, connection: VoiceConnection, generation: int) -> int:
        frames: list[bytes] = []
        total: int = 0

        BATCH_SIZE: int = 50

        while True:
            if generation != connection._player._store._generation:
                raise _StaleEncode()

            try:
                header: bytes = await stdout.readexactly(27)
            except asyncio.IncompleteReadError as e:
                if e.partial:
                    log_exception(e)

                break

            try:
                if not header.startswith(b"OggS"):
                    break

                segments: bytes = header[26]
                lacing: bytes = await stdout.readexactly(segments)

                packet: bytearray = bytearray()
                for size in lacing:
                    packet.extend(await stdout.readexactly(size))

                    if size >= 255:
                        continue

                    if packet.startswith(b"OpusHead") or packet.startswith(b"OpusTags"):
                        continue

                    frames.append(bytes(packet))
                    total += 1

                    if len(frames) >= BATCH_SIZE:
                        await self._flush_frames(frames, connection, generation)
                        frames.clear()

                    packet.clear()
            except asyncio.IncompleteReadError as e:
                log_exception(e)
                break

        if frames:
            await self._flush_frames(frames, connection, generation)

        return total

    async def _write_stdin(self, stdin: asyncio.StreamWriter, content: bytes) -> None:
        CHUNK_SIZE: int = 65536

        with contextlib.suppress(ConnectionError):
            for i in range(0, len(content), CHUNK_SIZE):
                stdin.write(content[i:i + CHUNK_SIZE])

                if i % (CHUNK_SIZE * 10) == 0:
                    await stdin.drain()

            await stdin.drain()
            stdin.close()
            await stdin.wait_closed()

    async def encode(self, source: AudioSource, connection: VoiceConnection, generation: int) -> None:
        """
        Encode an entire audio source and stream each Opus frame into the output.

        Parameters
        ----------
        source : AudioSource
            The audio source to read and encode.
        connection : VoiceConnection
            The active connection requesting this encoding.
        generation : int
            The source generation.
        """

        MAX_RETRIES: int = 3
        last_error: Exception = None

        for attempt in range(1, MAX_RETRIES + 1):
            if generation != connection._player._store._generation:
                return

            try:
                return await self._encode(source, connection, generation, attempt > 1)
            except RuntimeError as e:
                log_exception(e)
                last_error = e

                logger.debug(f"FFmpeg encode failed (attempt {attempt} / {MAX_RETRIES}).{' Retrying' if attempt < MAX_RETRIES else ''}")

                if attempt < MAX_RETRIES:
                    await asyncio.sleep(0.5)
                    continue

                break

        error: str = f"FFmpeg couldn't get any audio from this source after {MAX_RETRIES} attempts"
        raise RuntimeError(error) from last_error

    async def stop(self) -> None:
        """
        Stop the internal process.
        """

        await self._process.terminate()

class FFmpegPool:
    """Manages all FFmpeg workers and deploys them when needed."""

    __slots__ = (
        "_enabled",
        "_max", "_total",
        "_available", "_unavailable",
    )

    def __init__(self, max_per_core: int, max_global: int) -> None:
        """
        Create a FFmpeg process pool.

        Parameters
        ----------
        max_per_core : int
            The maximum amount of processes that can be spawned per logical CPU core.
        max_global : int
            The maximum, hard-cap amount of processes that can be spawned.
        """

        self._enabled: bool = True

        self._max: int = min(max_global, os.cpu_count() * max_per_core)
        self._total: int = 0

        self._available: asyncio.Queue[FFmpegWorker] = asyncio.Queue()
        self._unavailable: set[FFmpegWorker] = set()

    async def submit(self, source: AudioSource, connection: VoiceConnection) -> None:
        """
        Submit and schedule an audio source to be encoded into Opus and stream output into a buffer.

        Parameters
        ----------
        source : AudioSource
            The audio source to read and encode.
        connection : VoiceConnection
            The active connection requesting this encoding.
        """

        if not self._enabled:
            return

        if self._available.empty() and self._total < self._max:
            worker: FFmpegWorker = FFmpegWorker()
            self._total += 1
        else:
            worker: FFmpegWorker = await self._available.get()

        self._unavailable.add(worker)
        generation: int = connection._player._store._generation

        async def _run() -> None:
            try:
                await worker.encode(source, connection, generation)
            except asyncio.CancelledError as e:
                log_exception(e)
                raise
            except Exception as e:
                log_exception(e)

                if isinstance(e, FileNotFoundError):
                    logger.error(e)
                else:
                    logger.exception("FFmpeg worker crashed")

                if generation == connection._player._store._generation:
                    connection._player._error = e

                await connection._player._store.store_frame(None, generation)

        def _release(_: asyncio.Task[None]) -> None:
            if worker not in self._unavailable:
                return

            self._unavailable.remove(worker)
            self._available.put_nowait(worker)

        encoder: asyncio.Task[None] = connection._client._tasks.create(_run(), name="ffmpeg-encoder")
        encoder.add_done_callback(_release)

        connection._player._encoders.add(encoder)
        encoder.add_done_callback(connection._player._encoders.discard)

    async def stop(self) -> None:
        """
        Stop future scheduling and terminate every worker process.
        """

        self._enabled = False

        await asyncio.gather(
            *(unavailable.stop() for unavailable in self._unavailable)
        )
        self._available = asyncio.Queue()
        self._unavailable.clear()

        self._total = 0
