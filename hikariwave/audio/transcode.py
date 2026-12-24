from __future__ import annotations

from typing import TYPE_CHECKING
import asyncio
import io
import logging

from hikariwave.internal.dev import log_exception

try:
    from hikariwave_codec import Encoder, UnsupportedAudioError
except ImportError:
    Encoder = None

if TYPE_CHECKING:
    from hikariwave.audio.source import AudioInput
    from hikariwave.audio.store import FrameStore
    from typing import BinaryIO

__all__ = ()


logger: logging.Logger = logging.getLogger("wave.transcode")

BATCH_SIZE: int = 50

def _get_scale(volume: float | str) -> float:
    if isinstance(volume, str):
        return 10 ** (float(volume.removesuffix("dB")) / 20)

    return float(volume)

def _open(content: bytearray | bytes | memoryview | str) -> BinaryIO:
    if isinstance(content, str):
        return open(content, "rb")

    return io.BytesIO(content)

async def transcode(
    audio: AudioInput,
    bitrate: str,
    channels: int,
    volume: float | str,
    store: FrameStore,
    generation: int,
) -> bool:
    """
    Convert the audio into Opus and store it, if its format is supported.

    Parameters
    ----------
    audio : AudioInput
        Where to read the audio from.
    bitrate : str
        The bitrate to convert to.
    channels : int
        The amount of channels to convert to.
    volume : float | str
        The volume to play with.
    store : FrameStore
        Where to store the audio.
    generation : int
        The source generation.

    Returns
    -------
    bool
        If the audio was handled. If not, nothing was stored and it has to be converted by FFmpeg instead.
    """

    if Encoder is None or (isinstance(audio.content, str) and "://" in audio.content):
        return False

    try:
        file: BinaryIO = await asyncio.to_thread(_open, audio.content)
    except OSError as e:
        log_exception(e)
        return False

    stored: bool = False

    try:
        encoder = Encoder(
            file, bitrate=int(bitrate.removesuffix("k")) * 1000, channels=channels, volume=_get_scale(volume),
        )

        while packets := await asyncio.to_thread(encoder.read, BATCH_SIZE):
            for packet in packets:
                if not await store.store_frame(packet, generation):
                    return True

                stored = True
    except (OSError, UnsupportedAudioError) as e:
        log_exception(e)

        if not stored:
            logger.debug(f"Audio has to be converted by FFmpeg: {e}")
            return False

        logger.error(f"Audio stopped before its end: {e}")
    finally:
        file.close()

    await store.store_frame(None, generation)
    return True
