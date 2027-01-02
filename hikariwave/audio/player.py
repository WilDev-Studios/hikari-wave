from __future__ import annotations

from collections import deque
from collections.abc import (
    Iterable,
    Sequence,
)
from dataclasses import dataclass
from enum import IntEnum
from hikariwave.audio.source.base import AudioSource
from hikariwave.audio.store import FrameStore
from hikariwave.audio.transcode import UnsupportedAudioError, VolumeFilter, get_scale
from hikariwave.event.events.audio import (
    AudioBeginEvent,
    AudioElapsedEvent,
    AudioEndEvent,
    AudioErrorEvent,
)
from hikariwave.event.types import (
    AudioEndReason,
    AudioOrigin,
)
from hikariwave.config import validate_volume
from hikariwave.internal.constants import Audio
from hikariwave.internal.dev import log_exception
from hikariwave.internal.result import (
    Result,
    ResultReason,
)
from typing import TYPE_CHECKING

import asyncio
import logging
import random
import secrets
import struct
import sys
import time

if TYPE_CHECKING:
    from hikariwave.connection import VoiceConnection

__all__ = (
    "AudioPlaybackState",
    "AudioPlayer",
    "Effect",
    "LoopMode",
    "QueuedAudio",
)


logger: logging.Logger = logging.getLogger("wave.player")

class AudioPlaybackState(IntEnum):
    """The state of an audio player's playback state."""

    BUFFERING = 0
    """Audio is being requested and encoded."""
    IDLE      = 1
    """No audio is being processed by the player."""
    PAUSED    = 2
    """Audio playback is temporarily stopped."""
    PLAYING   = 3
    """Audio playback is ongoing."""
    STOPPING  = 4
    """Audio playback is being halted."""

class Effect(IntEnum):
    """What happens to the current audio while a sound effect plays."""

    NONE      = 0
    """It keeps playing at the same volume."""
    SOFTEN    = 1
    """It keeps playing, but quieter."""
    INTERRUPT = 2
    """It waits, and continues from the same position afterwards."""

class LoopMode(IntEnum):
    """What an audio player repeats."""

    OFF     = 0
    """Nothing is repeated."""
    CURRENT = 1
    """The current audio is repeated, until it's skipped."""
    QUEUE   = 2
    """Finished and skipped audio goes to the end of the queue."""

@dataclass(frozen=True, slots=True)
class QueuedAudio:
    """Audio in queue."""

    audio: AudioSource
    """The audio in queue."""
    origin: AudioOrigin
    """The origin of the audio."""

def validate_index(index: object) -> None:
    if not isinstance(index, int):
        error: str = "Provided index must be `int`"
        raise TypeError(error)

    if index < 0:
        error: str = "Provided index must be at least `0`"
        raise ValueError(error)

ACTIVE: tuple[AudioPlaybackState, ...] = (
    AudioPlaybackState.BUFFERING,
    AudioPlaybackState.PAUSED,
    AudioPlaybackState.PLAYING,
)

SOFT_VOLUME: float = 0.3
SOFT_STEP: float = 0.07

class AudioPlayer:
    """Audio playback system."""

    __slots__ = (
        "_connection", "_store",
        "_spare", "_preloaded", "_preload_encoders",
        "_effects", "_effect", "_effect_encoders", "_effect_task", "_softness", "_is_sending",
        "_current", "_nonce", "_sequence", "_timestamp", "_frames", "_last_sent",
        "_volume", "_volume_filter", "_priority",
        "_state", "_is_loading", "_is_rewinding", "_player_task",
        "_queue", "_history", "_encoders", "_begun", "_end_reason", "_is_closed", "_loop",
        "_again", "_playing", "_changed", "_has_seeked", "_event_pause",
        "_lock",
    )

    def __init__(
        self,
        connection: VoiceConnection,
    ) -> None:
        """
        Create a new connection-bound audio player.

        Parameters
        ----------
        connection : VoiceConnection
            The voice connection to bind this player to.
        """

        self._connection: VoiceConnection = connection
        self._store: FrameStore = FrameStore(self._connection)

        self._spare: FrameStore = FrameStore(self._connection, '2')
        self._preloaded: QueuedAudio | None = None
        self._preload_encoders: set[asyncio.Task[None]] = set()

        self._effects: FrameStore = FrameStore(self._connection, '3')
        self._effect: Effect | None = None
        self._effect_encoders: set[asyncio.Task[None]] = set()
        self._effect_task: asyncio.Task[None] | None = None
        self._softness: float = 1.0
        self._is_sending: bool = False

        self._current: AudioSource | None = None
        self._nonce: int = secrets.randbelow(Audio.BIT_32U)
        self._sequence: int = 0
        self._timestamp: int = 0
        self._frames: int = 0
        self._last_sent: float | None = None

        self._volume: float | int | str | None = None
        self._volume_filter: VolumeFilter | None = None
        self._priority: bool = False

        self._state: AudioPlaybackState = AudioPlaybackState.IDLE
        self._is_loading: bool = False
        self._is_rewinding: bool = False
        self._player_task: asyncio.Task[None] | None = None

        self._queue: deque[QueuedAudio] = deque()
        self._history: deque[AudioSource] = deque()
        self._encoders: set[asyncio.Task[None]] = set()
        self._begun: AudioSource | None = None
        self._end_reason: AudioEndReason = AudioEndReason.FINISHED
        self._is_closed: bool = False
        self._loop: LoopMode = LoopMode.OFF
        self._again: QueuedAudio | None = None
        self._playing: QueuedAudio | None = None
        self._changed: asyncio.Event = asyncio.Event()
        self._has_seeked: bool = False

        self._event_pause: asyncio.Event = asyncio.Event()
        self._event_pause.set()

        self._lock: asyncio.Lock = asyncio.Lock()

    def __repr__(self) -> str:
        return f"AudioPlayer(state={self._state.name}, current={self._current!r}, queued={len(self._queue)})"

    def __add_history(self, source: AudioSource) -> None:
        self._history.append(source)

        limit: int | None = self._connection._config.max_history
        while limit is not None and len(self._history) > limit:
            self._history.popleft()

    def __adjust_volume(self, opus: bytes, effect: bytes | None) -> bytes:
        volume: float = get_scale(self._get_volume(self._current)) * self.__soften()

        if self._volume_filter is None:
            if VolumeFilter is None or (volume == self._store._volume and effect is None):
                return opus

            self._volume_filter = VolumeFilter(
                bitrate=int((self._current.bitrate or self._connection._config.bitrate).removesuffix("k")) * 1000,
                channels=self._current.channels or self._connection._config.channels,
            )

        self._volume_filter.volume = volume / self._store._volume

        try:
            return self._volume_filter.process(opus, effect)
        except UnsupportedAudioError as e:
            log_exception(e)
            return effect or opus

    async def __drop_effect(self) -> None:
        tasks: list[asyncio.Task[None]] = list(self._effect_encoders)
        if self._effect_task:
            tasks.append(self._effect_task)

        for task in tasks:
            task.cancel()

        await asyncio.gather(*tasks, return_exceptions=True)

        self._effect = None
        self._effect_encoders = set()
        self._effect_task = None
        await self._effects.clear()

    async def __drop_preload(self) -> None:
        for encoder in self._preload_encoders:
            encoder.cancel()

        self._preload_encoders = set()
        self._preloaded = None
        await self._spare.clear()

    def __emit_end(self, reason: AudioEndReason) -> None:
        if self._begun is None:
            return

        self._connection._client._event_factory.emit(
            AudioEndEvent,
            audio=self._begun,
            channel_id=self._connection._channel_id,
            guild_id=self._connection._guild_id,
            reason=reason,
        )
        self._begun = None

    def __ensure_loop(self) -> None:
        if self._player_task is not None and not self._player_task.done():
            return

        self._player_task = self._connection._client._tasks.create(self.__player_loop(), name="player_loop")
        self._player_task.add_done_callback(lambda _: self.__set_ended())

    def __finish(self, source: AudioSource) -> None:
        if self._loop is LoopMode.CURRENT and self._state is not AudioPlaybackState.STOPPING:
            self._queue.appendleft(self._again)
            return

        if self._loop is LoopMode.QUEUE:
            self._queue.append(self._again)

        self.__add_history(source)

    def __generate_rtp(self) -> bytes:
        return struct.pack(
            ">BBHII",
            0x80,
            0x78,
            self._sequence,
            self._timestamp,
            self._connection._ssrc,
        )

    def _get_volume(self, source: AudioSource) -> float | int | str:
        if source._volume is not None:
            return source._volume

        return self._volume if self._volume is not None else self._connection._config.volume

    def __invalid_reason(self) -> ResultReason:
        return {
            AudioPlaybackState.IDLE: ResultReason.NO_TRACK,
            AudioPlaybackState.PAUSED: ResultReason.PAUSED,
            AudioPlaybackState.PLAYING: ResultReason.PLAYING,
        }.get(self._state, ResultReason.INVALID)

    async def __next_effect(self) -> bytes | None:
        if self._effect is None:
            return None

        if self._effects.is_empty:
            self._effect = None
            return None

        return await self._effects.fetch_frame() if self._effects.is_ready else None

    async def __play_effect(self, source: AudioSource, effect: Effect) -> None:
        await self._effects.wait(frames=5)

        if self._effects.is_empty:
            name: str = source.name or type(source).__name__
            logger.error("Skipping sound effect '%s': %s", name, self._effects._error or "It has no audio")

            self._connection._client._event_factory.emit(
                AudioErrorEvent,
                audio=source,
                channel_id=self._connection._channel_id,
                error=self._effects._error,
                guild_id=self._connection._guild_id,
                origin=AudioOrigin.EFFECT,
            )
            return

        self._effect = effect

        if not self._is_sending:
            await self._connection._gateway.set_speaking(True, self._priority)

        target: float = time.perf_counter()

        while self._effect is not None:
            if not self._is_sending:
                await self._connection._online.wait()

                opus: bytes | None = await self.__next_effect()
                if opus is not None and not self._connection._mute:
                    await self.__send_opus(opus)

            now: float = time.perf_counter()
            target = max(target + Audio.FRAME_LENGTH / 1000, now - Audio.FRAME_LENGTH / 1000)
            await asyncio.sleep(target - now)

        await self.__stop_speaking()

    async def __play_queue(self) -> None:
        try:
            while True:
                if not self._queue and self._current is None:
                    self._state = AudioPlaybackState.IDLE
                    self._event_pause.set()
                    return

                if not self._queue:
                    return

                queued: QueuedAudio = self._queue.popleft()
                self._current = queued.audio
                self._playing = queued
                self._again = QueuedAudio(queued.audio, AudioOrigin.LOOP)
                self._state = AudioPlaybackState.BUFFERING if self._event_pause.is_set() else AudioPlaybackState.PAUSED
                self._is_loading = True
                self._is_rewinding = False
                self._end_reason = AudioEndReason.FINISHED
                self._frames = 0
                self._volume_filter = None
                self._has_seeked = False

                is_loaded: bool = queued is self._preloaded
                if is_loaded:
                    self._store, self._spare = self._spare, self._store
                    self._preload_encoders = set()
                else:
                    await self._store.clear()

                await self.__drop_preload()

                if not await self.__player(queued.origin, is_loaded):
                    self._current = None
                    self.__set_ended()
                    continue

                finished: AudioSource = self._current
                self._current = None

                if not self._is_rewinding:
                    self.__finish(finished)

                await self.__stop_speaking()

                self.__emit_end(self._end_reason)
                self.__set_ended()

                if self._queue:
                    self._state = AudioPlaybackState.BUFFERING
        except asyncio.CancelledError:
            return

    async def __player(self, origin: AudioOrigin, is_loaded: bool) -> bool:
        if self._state is AudioPlaybackState.STOPPING:
            return False

        if not is_loaded:
            await self._connection._client._ffmpeg.submit(self._current, self._store)

        await self._store.wait(frames=5)
        await self._event_pause.wait()

        if self._state is AudioPlaybackState.STOPPING:
            return False

        if self._store.is_empty:
            name: str = self._current.name or type(self._current).__name__
            logger.error("Skipping `%s`: %s", name, self._store._error or "It has no audio")

            self._connection._client._event_factory.emit(
                AudioErrorEvent,
                audio=self._current,
                channel_id=self._connection._channel_id,
                error=self._store._error,
                guild_id=self._connection._guild_id,
                origin=origin,
            )
            return False

        if self._connection._is_suppressed:
            logger.warning(
                "Nobody can hear the bot, since it isn't allowed to speak. "
                "It needs the `Speak` permission, or `become_speaker()` in a Stage channel"
            )

        self._is_loading = False
        self._state = AudioPlaybackState.PLAYING
        await self._connection._gateway.set_speaking(True, self._priority)

        self._begun = self._current
        self._connection._client._event_factory.emit(
            AudioBeginEvent,
            audio=self._current,
            channel_id=self._connection._channel_id,
            guild_id=self._connection._guild_id,
            origin=origin,
        )

        frame_duration: float = Audio.FRAME_LENGTH / 1000
        frames_per_second: int = int(1000 / Audio.FRAME_LENGTH)
        last_second: int = -1

        muted_frames: int = 0
        start_time: float | None = None
        MAX_DRIFT: float = 0.050

        if self._effect is None:
            self._softness = 1.0

        while True:
            if not self._event_pause.is_set():
                self._is_sending = False
                await self._event_pause.wait()
                start_time = None

            if not self._connection._online.is_set():
                self._is_sending = False
                await self._connection._online.wait()
                start_time = None

            if self._state == AudioPlaybackState.STOPPING:
                break

            self._is_sending = True
            effect: bytes | None = await self.__next_effect()
            is_interrupted: bool = self._effect is Effect.INTERRUPT

            opus: bytes | None = effect if is_interrupted else await self._store.fetch_frame()
            if opus is None and not is_interrupted:
                break

            if self._has_seeked:
                self._has_seeked = False
                start_time = None
                last_second = -1

            if start_time is None:
                start_time = time.perf_counter() - (self._frames * frame_duration)

            if opus is not None and not self._connection._mute:
                muted_frames = 0
                await self.__send_opus(opus if is_interrupted else self.__adjust_volume(opus, effect))
            elif muted_frames < 5:
                muted_frames += 1
                await self.__send_opus(Audio.SILENCE)

            if is_interrupted:
                start_time += frame_duration
            else:
                self._frames += 1

            now: float    = time.perf_counter()
            target: float = start_time + (self._frames * frame_duration)
            drift: float  = target - now

            if drift > 0:
                if drift > 0.020:
                    logger.debug("Frame %d is %.3fs ahead of schedule", self._frames, drift)

                await asyncio.sleep(drift)
            else:
                if drift < -0.020:
                    logger.debug("Frame %d is %.3fs behind schedule", self._frames, -drift)

                if drift < -MAX_DRIFT:
                    logger.debug("Large frame drift detected, resyncing playback clock")
                    start_time = now - (self._frames * frame_duration)

            elapsed_seconds: int = self._frames // frames_per_second
            if elapsed_seconds > last_second:
                last_second = elapsed_seconds

                self._connection._client._event_factory.emit(
                    AudioElapsedEvent,
                    audio=self._current,
                    channel_id=self._connection._channel_id,
                    guild_id=self._connection._guild_id,
                    hours=elapsed_seconds // 3600,
                    minutes=elapsed_seconds // 60,
                    seconds=elapsed_seconds,
                )

                await self.__preload()

        self._is_sending = False

        return True

    async def __player_loop(self) -> None:
        while True:
            try:
                return await self.__play_queue()
            except Exception as e:
                logger.exception("Skipping audio because of an unexpected error")
                self.__set_failed(e)

    async def __preload(self) -> None:
        if self._loop is LoopMode.CURRENT:
            queued: QueuedAudio | None = self._again
        elif self._queue:
            queued = self._queue[0]
        else:
            queued = self._again if self._loop is LoopMode.QUEUE else None

        if queued is self._preloaded or not self._store.is_ending:
            return

        await self.__drop_preload()

        if queued is None:
            return

        running: set[asyncio.Task[None]] = set(self._encoders)
        self._preloaded = queued
        await self._connection._client._ffmpeg.submit(queued.audio, self._spare)
        self._preload_encoders = self._encoders - running

    def __queue_space(self) -> int:
        limit: int | None = self._connection._config.max_queue
        return sys.maxsize if limit is None else max(0, limit - len(self._queue))

    async def __send_opus(self, opus: bytes) -> None:
        self.__skip_gap()

        encrypted: bytes | None = self._connection._gateway._dave.encrypt_opus(opus)
        if encrypted is None:
            self._timestamp = (self._timestamp + Audio.SAMPLES_PER_FRAME) & Audio.BIT_32U
            return

        packet: bytes = self._connection._encryption_mode(
            self._connection._secret,
            self._nonce,
            self.__generate_rtp(),
            encrypted,
        )

        self._nonce = (self._nonce + 1) & Audio.BIT_32U
        self._sequence = (self._sequence + 1) & Audio.BIT_16U
        self._timestamp = (self._timestamp + Audio.SAMPLES_PER_FRAME) & Audio.BIT_32U

        await self._connection._server.send(packet)

    async def __send_silence(self) -> None:
        for _ in range(5):
            await self.__send_opus(Audio.SILENCE)
            await asyncio.sleep(Audio.FRAME_LENGTH / 1000)

    def __set_ended(self) -> None:
        self._playing = None
        self._changed.set()
        self._changed = asyncio.Event()

    def __set_failed(self, error: Exception) -> None:
        if self._current and self._playing:
            self._connection._client._event_factory.emit(
                AudioErrorEvent,
                audio=self._current,
                channel_id=self._connection._channel_id,
                error=error,
                guild_id=self._connection._guild_id,
                origin=self._playing.origin,
            )
            self._begun = None

        self.__emit_end(self._end_reason)

        for encoder in self._encoders - self._effect_encoders:
            encoder.cancel()

        self._is_sending = False
        self._current = None
        self._preloaded = None
        self.__set_ended()

    async def __skip(self, reason: AudioEndReason = AudioEndReason.SKIPPED) -> None:
        self._state = AudioPlaybackState.STOPPING
        self._end_reason = reason

        for encoder in self._encoders - self._preload_encoders - self._effect_encoders:
            encoder.cancel()

        await self._store.store_frame(None, self._store._generation)
        self._event_pause.set()

    def __skip_gap(self) -> None:
        now: float = time.perf_counter()

        if self._last_sent is not None:
            missed: int = int((now - self._last_sent) * 1000 / Audio.FRAME_LENGTH) - 1

            if missed >= 3:
                self._timestamp = (self._timestamp + missed * Audio.SAMPLES_PER_FRAME) & Audio.BIT_32U

        self._last_sent = now

    def __soften(self) -> float:
        target: float = SOFT_VOLUME if self._effect is Effect.SOFTEN else 1.0

        if self._softness < target:
            self._softness = min(target, self._softness + SOFT_STEP)
        else:
            self._softness = max(target, self._softness - SOFT_STEP)

        return self._softness

    async def __stop_speaking(self) -> None:
        if self._effect is not None or self._is_sending:
            return

        await self.__send_silence()

        if self._effect is None and not self._is_sending:
            await self._connection._gateway.set_speaking(False)

    async def add_queue(
        self,
        source: AudioSource,
        *,
        autoplay: bool = True,
        index: int | None = None,
    ) -> Result:
        """
        Add audio to the queue.

        Parameters
        ----------
        source : AudioSource
            The audio to add to the queue.
        autoplay : bool
            Play this audio if no audio is currently playing. If `False`, use `resume()` to start the queue.
        index : int | None
            If provided, where to put the audio in the queue, with `0` being the next one to play. Otherwise, it's added to the end.

        Returns
        -------
        Result
            The operation's return result.

        Raises
        ------
        TypeError
            - If `source` is not `AudioSource`.
            - If `autoplay` is not `bool`.
            - If `index` is provided and is not `int`.
        ValueError
            If `index` is provided and is negative.
        """

        if not isinstance(source, AudioSource):
            error: str = "Provided source must be `AudioSource`"
            raise TypeError(error)

        if not isinstance(autoplay, bool):
            error: str = "Provided autoplay must be `bool`"
            raise TypeError(error)

        if index is not None:
            validate_index(index)

        async with self._lock:
            if self._is_closed:
                return Result.failed(ResultReason.DISCONNECTED)

            if self.__queue_space() < 1:
                return Result.failed(ResultReason.FULL_QUEUE)

            self._queue.insert(len(self._queue) if index is None else index, QueuedAudio(source, AudioOrigin.QUEUE))

            if autoplay:
                self.__ensure_loop()

        return Result.succeeded()

    async def add_queue_bulk(
        self,
        sources: Iterable[AudioSource],
        *,
        autoplay: bool = True,
    ) -> Result:
        """
        Bulk add sources to the queue.
        If they don't all fit, as many as possible are added and the result is `FULL_QUEUE`.

        Parameters
        ----------
        sources : Iterable[AudioSource]
            The audio to add to the queue.
        autoplay : bool
            Play the first source if no audio is currently playing.

        Returns
        -------
        Result
            The operation's return result.

        Raises
        ------
        TypeError
            - If `sources` is not iterable or does not contain only `AudioSource`.
            - If `autoplay` is not `bool`.
        """

        if not isinstance(sources, Iterable):
            error: str = "Provided sources must be iterable"
            raise TypeError(error)

        new_sources: list[QueuedAudio] = []
        for source in sources:
            if not isinstance(source, AudioSource):
                error: str = "Provided sources must contain only `AudioSource`"
                raise TypeError(error)

            new_sources.append(QueuedAudio(source, AudioOrigin.QUEUE))

        if not isinstance(autoplay, bool):
            error: str = "Provided autoplay must be `bool`"
            raise TypeError(error)

        async with self._lock:
            if self._is_closed:
                return Result.failed(ResultReason.DISCONNECTED)

            space: int = self.__queue_space()
            self._queue.extend(new_sources[:space])

            if autoplay:
                self.__ensure_loop()

            if len(new_sources) > space:
                return Result.failed(ResultReason.FULL_QUEUE)

        return Result.succeeded()

    async def clear_history(self) -> Result:
        """
        Clear the previously played audio record.

        Returns
        -------
        Result
            The operation's return result.
        """

        async with self._lock:
            if not self._history:
                return Result.failed(ResultReason.EMPTY_HISTORY)

            self._history.clear()

        return Result.succeeded()

    async def clear_queue(self) -> Result:
        """
        Clear future audio from playing.

        Returns
        -------
        Result
            The operation's return result.
        """

        async with self._lock:
            if not self._queue:
                return Result.failed(ResultReason.EMPTY_QUEUE)

            self._queue.clear()

        return Result.succeeded()

    @property
    def connection(self) -> VoiceConnection:
        """The voice connection bound to this player."""
        return self._connection

    @property
    def current(self) -> AudioSource | None:
        """The audio currently playing, if any."""
        return self._current

    @property
    def elapsed(self) -> float:
        """Total amount of seconds currently elapsed by the playing audio."""
        return self._frames * (Audio.FRAME_LENGTH / 1000)

    @property
    def history(self) -> Sequence[AudioSource]:
        """A read-only snapshot of all previously played audio."""
        return tuple(self._history)

    @property
    def is_playing(self) -> bool:
        """If the player is currently playing audio."""
        return self._state is AudioPlaybackState.PLAYING

    @property
    def loop(self) -> LoopMode:
        """What is repeated, which is nothing by default."""
        return self._loop

    async def move_queue(self, index: int, new_index: int) -> Result:
        """
        Move audio to another place in the queue.

        Parameters
        ----------
        index : int
            Where the audio is in the queue, with `0` being the next one to play.
        new_index : int
            Where to move it.

        Returns
        -------
        Result
            The operation's return result.

        Raises
        ------
        TypeError
            If `index` or `new_index` are not `int`.
        ValueError
            If `index` or `new_index` are negative.
        """

        validate_index(index)
        validate_index(new_index)

        async with self._lock:
            if index >= len(self._queue) or new_index >= len(self._queue):
                return Result.failed(ResultReason.NOT_FOUND)

            queued: QueuedAudio = self._queue[index]
            del self._queue[index]
            self._queue.insert(new_index, queued)

        return Result.succeeded()

    async def next(self) -> Result:
        """
        Skip the current audio, playing the next in queue, if any.

        Returns
        -------
        Result
            The operation's return result.
        """

        async with self._lock:
            if self._state not in ACTIVE:
                return Result.failed(self.__invalid_reason())

            await self.__skip()

        return Result.succeeded()

    async def pause(self) -> Result:
        """
        Pause audio playback.

        Returns
        -------
        Result
            The operation's return result.
        """

        async with self._lock:
            if self._state not in (AudioPlaybackState.BUFFERING, AudioPlaybackState.PLAYING):
                return Result.failed(self.__invalid_reason())

            self._state = AudioPlaybackState.PAUSED
            self._event_pause.clear()

            if not self._is_loading:
                self._is_sending = False
                await self.__stop_speaking()

        return Result.succeeded()

    async def play(
        self,
        source: AudioSource,
    ) -> Result:
        """
        Play audio from a source.

        Parameters
        ----------
        source : AudioSource
            The audio to play.

        Returns
        -------
        Result
            The operation's return result.

        Raises
        ------
        TypeError
            If `source` is not `AudioSource`.
        """

        if not isinstance(source, AudioSource):
            error: str = "Provided source must be `AudioSource`"
            raise TypeError(error)

        async with self._lock:
            if self._is_closed:
                return Result.failed(ResultReason.DISCONNECTED)

            if self._queue and self._queue[0].origin is AudioOrigin.PLAY:
                self._queue.popleft()

            self._queue.appendleft(QueuedAudio(source, AudioOrigin.PLAY))

            if self._state in ACTIVE:
                await self.__skip(AudioEndReason.REPLACED)
            else:
                self.__ensure_loop()

        return Result.succeeded()

    async def play_sfx(
        self,
        source: AudioSource,
        effect: Effect = Effect.SOFTEN,
    ) -> Result:
        """
        Play a sound effect, without changing the queue or history.
        It also plays when nothing else does, or while the player is paused.
        Only one plays at a time, so this replaces the last one.

        Parameters
        ----------
        source : AudioSource
            The sound effect to play.
        effect : Effect
            What happens to the current audio in the meantime.
            Without `hikari-wave-codec`, this is always `INTERRUPT`.

        Returns
        -------
        Result
            The operation's return result.

        Raises
        ------
        TypeError
            - If `source` is not `AudioSource`.
            - If `effect` is not `Effect`.
        """

        if not isinstance(source, AudioSource):
            error: str = "Provided source must be `AudioSource`"
            raise TypeError(error)

        if not isinstance(effect, Effect):
            error: str = "Provided effect must be `Effect`"
            raise TypeError(error)

        if VolumeFilter is None:
            effect = Effect.INTERRUPT

        async with self._lock:
            if self._is_closed:
                return Result.failed(ResultReason.DISCONNECTED)

            await self.__drop_effect()

            running: set[asyncio.Task[None]] = set(self._encoders)
            await self._connection._client._ffmpeg.submit(source, self._effects)
            self._effect_encoders = self._encoders - running

            self._effect_task = self._connection._client._tasks.create(
                self.__play_effect(source, effect), name="player_effect",
            )

        return Result.succeeded()

    async def previous(self) -> Result:
        """
        Play previously played audio.

        Returns
        -------
        Result
            The operation's return result.
        """

        async with self._lock:
            if self._is_closed:
                return Result.failed(ResultReason.DISCONNECTED)

            if not self._history:
                return Result.failed(ResultReason.EMPTY_HISTORY)

            last_track: AudioSource = self._history.pop()

            if self._loop is LoopMode.QUEUE and self._queue and self._queue[-1].audio is last_track:
                self._queue.pop()

            if self._current is not None and self._state in ACTIVE:
                self._queue.appendleft(QueuedAudio(self._current, AudioOrigin.QUEUE))
                self._is_rewinding = True

            self._queue.appendleft(QueuedAudio(last_track, AudioOrigin.HISTORY))

            if self._state in ACTIVE:
                await self.__skip()
            else:
                self.__ensure_loop()

        return Result.succeeded()

    @property
    def progress(self) -> float:
        """
        The percentage of audio elapsed (`0.0` - `1.0`).

        Note
        ----
        Duration-based properties only work with sources with `duration` defined.
        """

        if self._current is None:
            return 0.0

        duration: float | None = getattr(self._current, "duration", None)
        if not duration:
            return 0.0

        return min(1.0, self.elapsed / duration)

    @property
    def queue(self) -> Sequence[QueuedAudio]:
        """A read-only snapshot of all audio to be played."""
        return tuple(self._queue)

    @property
    def remaining(self) -> float:
        """
        The remaining amount of seconds the current audio has to play.

        Note
        ----
        Duration-based properties only work with sources with `duration` defined.
        """

        if self._current is None:
            return 0.0

        duration: float | None = getattr(self._current, "duration", None)
        if duration is None:
            return 0.0

        return max(0.0, duration - self.elapsed)

    async def remove_queue(
        self,
        source: AudioSource | int,
    ) -> Result:
        """
        Remove audio from the queue.

        Parameters
        ----------
        source : AudioSource | int
            The audio to remove from the queue, or where it is, with `0` being the next one to play.

        Returns
        -------
        Result
            The operation's return result.

        Raises
        ------
        TypeError
            If `source` is not `AudioSource` or `int`.
        ValueError
            If `source` is `int` and is negative.
        """

        if isinstance(source, int):
            validate_index(source)
        elif not isinstance(source, AudioSource):
            error: str = "Provided source must be `AudioSource` or `int`"
            raise TypeError(error)

        async with self._lock:
            if not self._queue:
                return Result.failed(ResultReason.EMPTY_QUEUE)

            for index, queued in enumerate(self._queue):
                if index == source or queued.audio == source:
                    del self._queue[index]
                    return Result.succeeded()

        return Result.failed(ResultReason.NOT_FOUND)

    async def resume(self) -> Result:
        """
        Resume playback of paused audio, or start the queue if nothing is playing.

        Returns
        -------
        Result
            The operation's return result.
        """

        async with self._lock:
            if self._state is AudioPlaybackState.IDLE and self._queue:
                self.__ensure_loop()
                return Result.succeeded()

            if self._state != AudioPlaybackState.PAUSED:
                return Result.failed(self.__invalid_reason())

            if self._is_loading:
                self._state = AudioPlaybackState.BUFFERING
            else:
                await self._connection._gateway.set_speaking(True, self._priority)
                self._state = AudioPlaybackState.PLAYING

            self._event_pause.set()

        return Result.succeeded()

    async def seek(self, position: float) -> Result:
        """
        Continue the current audio from another position.
        Going back, or far ahead, has to read the audio from its start again.
        That takes a moment, depending on the position.

        Parameters
        ----------
        position : float
            The position in seconds, from the start of the audio.

        Returns
        -------
        Result
            The operation's return result.

        Raises
        ------
        TypeError
            If `position` is not `float` or `int`.
        ValueError
            If `position` is negative, or after the end of audio with a known duration.
        """

        if not isinstance(position, (float, int)):
            error: str = "Provided position must be `float`"
            raise TypeError(error)

        if not 0 <= position < float("inf"):
            error: str = "Provided position must be at least `0`"
            raise ValueError(error)

        async with self._lock:
            if self._state not in (AudioPlaybackState.PLAYING, AudioPlaybackState.PAUSED):
                return Result.failed(self.__invalid_reason())

            if self._current is None or self._is_loading:
                return Result.failed(ResultReason.INVALID)

            if self._current.is_live:
                return Result.failed(ResultReason.NOT_SEEKABLE)

            if self._current.duration is not None and position >= self._current.duration:
                error: str = "Provided position must be before the end of the audio"
                raise ValueError(error)

            frame: int = int(position * 1000 / Audio.FRAME_LENGTH)
            ahead: int = frame - self._frames

            if ahead < 0 or not self._store.skip(ahead):
                for encoder in self._encoders - self._preload_encoders - self._effect_encoders:
                    encoder.cancel()

                await self._store.clear()
                self._store.skip(frame)
                await self._connection._client._ffmpeg.submit(self._current, self._store)

            self._frames = frame
            self._has_seeked = True

        return Result.succeeded()

    def set_loop(self, mode: LoopMode) -> None:
        """
        Set what is repeated.
        Audio that couldn't be played isn't.

        Parameters
        ----------
        mode : LoopMode
            What to repeat.

        Raises
        ------
        TypeError
            If `mode` is not `LoopMode`.
        """

        if not isinstance(mode, LoopMode):
            error: str = "Provided mode must be `LoopMode`"
            raise TypeError(error)

        self._loop = mode

    def set_priority(
        self,
        priority: bool,
    ) -> None:
        """
        Set the priority speaking status of the audio.

        Parameters
        ----------
        priority : bool
            The priority speaking status.

        Raises
        ------
        TypeError
            If `priority` is not `bool`.
        """

        if not isinstance(priority, bool):
            error: str = "Provided priority must be `bool`"
            raise TypeError(error)

        self._priority = priority

    def set_volume(
        self,
        volume: float | int | str | None = None,
    ) -> None:
        """
        Set the volume of the player, including for the current audio.
        Sources with their own volume aren't affected.

        Parameters
        ----------
        volume : float | int | str | None
            The volume of the player. `None` uses the bounded connection's volume.

        Raises
        ------
        TypeError
            If `volume` is not `float`, `int`, `str`, or `None`.
        ValueError
            - If `volume` is `float` or `int`: not positive.
            - If `volume` is `str`: doesn't contain a number, doesn't end with `dB`, or (if provided) starts with anything other than `+` or `-`.
        """

        if volume is None:
            self._volume = None
        elif isinstance(volume, (float, int, str)):
            self._volume = validate_volume(volume)
        else:
            error: str = "Provided volume must be `float`, `int`, `str`, or `None`"
            raise TypeError(error)

    async def shuffle(self) -> Result:
        """
        Shuffle all audio in queue.

        Returns
        -------
        Result
            The operation's return result.
        """

        async with self._lock:
            if not self._queue:
                return Result.failed(ResultReason.EMPTY_QUEUE)

            queue: list[QueuedAudio] = list(self._queue)
            random.shuffle(queue)
            self._queue.clear()
            self._queue.extend(queue)

        return Result.succeeded()

    async def skip_to(self, index: int) -> Result:
        """
        Skip to audio in the queue. Everything before it is removed, or goes to the end if the queue is repeated.

        Parameters
        ----------
        index : int
            Where the audio is in the queue, with `0` being the next one to play.

        Returns
        -------
        Result
            The operation's return result.

        Raises
        ------
        TypeError
            If `index` is not `int`.
        ValueError
            If `index` is negative.
        """

        validate_index(index)

        async with self._lock:
            if self._is_closed:
                return Result.failed(ResultReason.DISCONNECTED)

            if index >= len(self._queue):
                return Result.failed(ResultReason.NOT_FOUND)

            skipped: list[QueuedAudio] = [self._queue.popleft() for _ in range(index)]

            if self._state in ACTIVE:
                await self.__skip()
            else:
                self.__ensure_loop()

            if self._loop is LoopMode.QUEUE:
                self._queue.extend(skipped)

        return Result.succeeded()

    @property
    def state(self) -> AudioPlaybackState:
        """Current playback state of the player."""
        return self._state

    async def stop(self) -> Result:
        """
        Stop all audio playback, including sound effects.

        Returns
        -------
        Result
            The operation's return result.
        """

        async with self._lock:
            self._queue.clear()

            reason: AudioEndReason = AudioEndReason.STOPPED if self._current else self._end_reason

            tasks: list[asyncio.Task[None]] = list(self._encoders)
            if self._player_task:
                tasks.append(self._player_task)

            for task in tasks:
                task.cancel()

            await asyncio.gather(*tasks, return_exceptions=True)

            self._player_task = None
            self._current = None
            self._is_loading = False
            self._frames = 0
            self._event_pause.set()
            self._state = AudioPlaybackState.IDLE
            self._is_sending = False

            await self._store.clear()
            await self.__drop_preload()
            await self.__drop_effect()

            self.__emit_end(reason)

        return Result.succeeded()

    @property
    def volume(self) -> float | int | str:
        """The current volume of the player, which is the connection's volume unless it was changed."""
        return self._connection._config._volume if self._volume is None else self._volume

    async def wait(self, *, queue: bool = False) -> None:
        """
        Wait until the current audio ends, is skipped, or can't be played.
        If nothing is playing or about to, this returns right away.

        Parameters
        ----------
        queue : bool
            If the whole queue should end instead.
            This waits forever if it's repeated.

        Raises
        ------
        TypeError
            If `queue` is not `bool`.
        """

        if not isinstance(queue, bool):
            error: str = "Provided queue must be `bool`"
            raise TypeError(error)

        def is_running() -> bool:
            return self._player_task is not None and not self._player_task.done()

        if queue:
            while is_running():
                await self._changed.wait()

            return

        target: QueuedAudio | None = self._playing if self._state in ACTIVE else None
        if target is None and self._queue:
            target = self._queue[0]

        while target is not None and is_running() and (target is self._playing or target in self._queue):
            await self._changed.wait()
