"""Tests for continuing audio from another position."""

from __future__ import annotations

from fakes import FakeFFmpeg, FakeSource, until
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.audio.source import BufferAudioSource
from hikariwave.config import BufferConfig, BufferMode, Config
from hikariwave.internal.result import ResultReason
from test_player import decrypt, with_player

import asyncio
import pytest
import time


def get_numbers(server) -> list[int]:
    """The frames that were sent, without silence."""

    return [int.from_bytes(frame, "big") for packet in server.packets if len(frame := decrypt(packet)) == 4]


class SlowerFFmpeg(FakeFFmpeg):
    """Only stores a few seconds at first, like a slow download."""

    async def submit(self, source, store) -> None:
        async def encode() -> None:
            generation = store._generation

            for number in range(source.frames):
                if number >= 200 and number % 40 == 0:
                    await asyncio.sleep(0.02)

                if not await store.store_frame(number.to_bytes(4, "big"), generation):
                    return

            await store.store_frame(None, generation)

        connection = store._connection
        task = connection._client._tasks.create(encode(), name="slower-ffmpeg")
        connection._player._encoders.add(task)
        task.add_done_callback(connection._player._encoders.discard)


async def check(server, player, position: float) -> None:
    """Seek, and check that it plays on from there in real time."""

    before = len(get_numbers(server))
    assert await player.seek(position)
    assert player.elapsed == pytest.approx(position, abs=0.02)
    await until(lambda: len(get_numbers(server)) >= before + 2)

    started = time.perf_counter()
    await until(lambda: len(get_numbers(server)) >= before + 27)
    assert time.perf_counter() - started == pytest.approx(0.5, abs=0.15)

    # One more frame could already have been on its way
    first = int(position * 50)
    numbers = get_numbers(server)[before + 1:before + 27]
    assert numbers[0] in (first, first + 1)
    assert numbers == list(range(numbers[0], numbers[0] + 26))


@pytest.mark.parametrize("ffmpeg", [FakeFFmpeg, SlowerFFmpeg])
@pytest.mark.parametrize("buffer", [BufferConfig(), BufferConfig(BufferMode.DISK, duration=2)])
def test_seeking(server, ffmpeg, buffer):
    async def test(player, bot):
        player.connection.set_config(Config(buffer=buffer))
        player.connection.client._ffmpeg = ffmpeg()
        await player.play(FakeSource(3_000))
        await until(lambda: player.is_playing)

        for position in (1.5, 0, 30, 12.5, 58):
            await check(server, player, position)

        await until(lambda: "AudioEndEvent" in bot.names())
        assert get_numbers(server)[-1] == 2_999
        assert bot.names() == ["AudioBeginEvent", "AudioEndEvent"]

    with_player(server, test)


def test_seeking_while_paused(server):
    async def test(player, bot):
        await player.play(FakeSource())
        await until(lambda: len(server.packets) > 5)
        await player.pause()
        await asyncio.sleep(0.05)
        count = len(get_numbers(server))
        assert await player.seek(20)
        await asyncio.sleep(0.1)
        assert len(get_numbers(server)) <= count + 1

        await player.resume()
        await until(lambda: get_numbers(server)[-1] > 1_005)

    with_player(server, test)


def test_seeking_past_the_end(server):
    async def test(player, bot):
        await player.play(FakeSource(200))
        await until(lambda: player.is_playing)
        assert await player.seek(100)
        await until(lambda: "AudioEndEvent" in bot.names())
        assert "AudioErrorEvent" not in bot.names()

        await player.play(source := FakeSource(200))
        source._duration = 4.0
        await until(lambda: player.is_playing)

        for position in (4.0, -1, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                await player.seek(position)

        with pytest.raises(TypeError):
            await player.seek("1:00")

    with_player(server, test)


def test_not_seekable(server):
    class LiveSource(FakeSource):
        is_live = True

    async def test(player, bot):
        assert (await player.seek(1)).reason is ResultReason.NO_TRACK
        await player.play(LiveSource())
        await until(lambda: player.is_playing)
        assert (await player.seek(1)).reason is ResultReason.NOT_SEEKABLE

    with_player(server, test)


def test_seeking_real_audio(server):
    pytest.importorskip("hikariwave_codec")
    from test_transcode import make_wav

    async def test(player, bot):
        player.connection.client._ffmpeg = FFmpegPool(1, 1)
        await player.play(BufferAudioSource(make_wav(5.0)))
        await until(lambda: len(server.packets) > 30)
        await player.seek(4)
        await player.seek(0.5)
        await player.seek(4)
        started = time.perf_counter()
        await until(lambda: "AudioEndEvent" in bot.names())
        assert time.perf_counter() - started == pytest.approx(1.1, abs=0.3)

    with_player(server, test)
