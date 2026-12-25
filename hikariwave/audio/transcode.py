from __future__ import annotations

from collections.abc import (
    Awaitable,
    Callable,
)
from concurrent.futures import ThreadPoolExecutor
from typing import (
    TYPE_CHECKING,
    Any,
)
import asyncio
import io
import logging

from hikariwave.internal.dev import log_exception
from hikariwave.internal.download import (
    DownloadError,
    DownloadRefusedError,
)
from hikariwave.internal.remote import RemoteFile

try:
    from hikariwave_codec import Encoder, UnsupportedAudioError, VolumeFilter
except ImportError:
    Encoder = None
    UnsupportedAudioError = None
    VolumeFilter = None

if TYPE_CHECKING:
    from hikariwave.audio.source import AudioInput
    from hikariwave.audio.store import FrameStore
    from typing import BinaryIO

__all__ = ()


logger: logging.Logger = logging.getLogger("wave.transcode")

BATCH_SIZE: int = 50

_threads: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=64, thread_name_prefix="wave-transcode")
_live_threads: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=2048, thread_name_prefix="wave-live")

async def _run(function: Callable[..., Any], *args: Any, live: bool = False) -> Any:
    return await asyncio.get_running_loop().run_in_executor(_live_threads if live else _threads, function, *args)

def get_scale(volume: float | str) -> float:
    if isinstance(volume, str):
        return 10 ** (float(volume.removesuffix("dB")) / 20)

    return float(volume)

def _open(content: bytearray | bytes | memoryview | str) -> BinaryIO:
    if isinstance(content, str):
        return open(content, "rb")

    return io.BytesIO(content)

async def _store_packets(
    file: BinaryIO | RemoteFile,
    settings: dict[str, Any],
    store: FrameStore,
    generation: int,
) -> bool:
    encoder = await _run(lambda: Encoder(file, **settings))
    stored: bool = False
    live: bool = False

    try:
        while packets := await _run(encoder.read, BATCH_SIZE, live=live):
            live = isinstance(file, RemoteFile) and not file.can_seek
            for packet in packets:
                if not await store.store_frame(packet, generation):
                    return True

                stored = True
    except (DownloadError, OSError, UnsupportedAudioError) as e:
        if not stored:
            raise

        log_exception(e)
        logger.error(f"Audio stopped before its end: {e}")

    await store.store_frame(None, generation)
    return True

async def transcode(
    audio: AudioInput,
    refresh: Callable[[], Awaitable[AudioInput]],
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
    refresh : Callable[[], Awaitable[AudioInput]]
        Finds the audio again, in case its link stops working partway.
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

    if Encoder is None:
        return False

    settings: dict[str, Any] = {
        "bitrate": int(bitrate.removesuffix("k")) * 1000,
        "channels": channels,
        "volume": get_scale(volume),
    }

    try:
        if not isinstance(audio.content, str) or not audio.content.startswith(("http://", "https://")):
            with await _run(_open, audio.content) as file:
                return await _store_packets(file, settings, store, generation)

        remote: RemoteFile = RemoteFile(audio, refresh)

        try:
            return await _store_packets(remote, settings, store, generation)
        except UnsupportedAudioError:
            if not remote.can_seek:
                raise
        finally:
            await remote.close()

        remote = RemoteFile(audio, refresh)
        remote.seeking = True

        try:
            await _run(remote.read, 1)
            remote.seek(0)
            return await _store_packets(remote, settings, store, generation)
        finally:
            await remote.close()
    except DownloadRefusedError:
        raise
    except (DownloadError, OSError, UnsupportedAudioError) as e:
        log_exception(e)
        logger.debug(f"Audio has to be converted by FFmpeg: {e}")
        return False
