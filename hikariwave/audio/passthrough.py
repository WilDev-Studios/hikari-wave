from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING
import aiofiles
import asyncio
import logging

from hikariwave.internal.demux import OpusDemuxer, UnsupportedAudio
from hikariwave.internal.dev import log_exception

if TYPE_CHECKING:
    from hikariwave.audio.source import AudioInput
    from hikariwave.audio.store import FrameStore

__all__ = ()


logger: logging.Logger = logging.getLogger("wave.passthrough")

CHUNK_SIZE: int = 65536

async def _read(content: bytearray | bytes | memoryview | str) -> AsyncIterator[bytes]:
    if not isinstance(content, str):
        for start in range(0, len(content), CHUNK_SIZE):
            yield content[start:start + CHUNK_SIZE]
            await asyncio.sleep(0)

        return

    async with aiofiles.open(content, "rb") as file:
        while chunk := await file.read(CHUNK_SIZE):
            yield chunk

async def pass_through(audio: AudioInput, channels: int, store: FrameStore, generation: int) -> bool:
    """
    Store the audio as it is, if it's Opus that Discord can play.

    Parameters
    ----------
    audio : AudioInput
        Where to read the audio from.
    channels : int
        The amount of channels to play with.
    store : FrameStore
        Where to store the audio.
    generation : int
        The source generation.

    Returns
    -------
    bool
        If the audio was handled. If not, nothing was stored and it has to be converted instead.
    """

    if isinstance(audio.content, str) and "://" in audio.content:
        return False

    demuxer: OpusDemuxer = OpusDemuxer()
    stored: bool = False

    try:
        async for chunk in _read(audio.content):
            packets: list[bytes] = demuxer.feed(chunk)

            if demuxer.channels and demuxer.channels > channels:
                error: str = "Stereo audio has to be converted to mono"
                raise UnsupportedAudio(error)

            for packet in packets:
                if not await store.store_frame(packet, generation):
                    return True

                stored = True
    except (OSError, UnsupportedAudio) as e:
        log_exception(e)

        if not stored:
            logger.debug(f"Audio has to be converted: {e}")
            return False

        logger.error(f"Audio stopped before its end: {e}")

    if not stored:
        return False

    await store.store_frame(None, generation)
    return True
