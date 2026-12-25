"""Tests for loading the next audio while the current one still plays."""

from __future__ import annotations

from fakes import RTP_HEADER_SIZE, FakeFFmpeg, FakeSource, until
from hikariwave.config import BufferConfig, BufferMode, Config
from test_player import with_player

import asyncio
import pytest
import time


class SlowFFmpeg(FakeFFmpeg):
    """Needs a moment before each source starts, like looking up a video."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.loading = []

    async def submit(self, source, store) -> None:
        self.loading.append(source)

        async def encode() -> None:
            await asyncio.sleep(self.delay)
            await FakeFFmpeg.submit(self, source, store)

        connection = store._connection
        task = connection._client._tasks.create(encode(), name="slow-ffmpeg")
        connection._player._encoders.add(task)
        task.add_done_callback(connection._player._encoders.discard)


def use_slow_ffmpeg(player, delay: float) -> SlowFFmpeg:
    ffmpeg = player.connection.client._ffmpeg = SlowFFmpeg(delay)
    return ffmpeg


@pytest.mark.parametrize("buffer", [BufferConfig(), BufferConfig(BufferMode.DISK, duration=1)])
def test_next_audio_starts_right_away(server, buffer):
    async def test(player, bot):
        player.connection.set_config(Config(buffer=buffer))
        ffmpeg = use_slow_ffmpeg(player, 1.0)
        sources = [FakeSource(120), FakeSource(130), FakeSource(10)]
        started = []

        await player.add_queue_bulk(sources)

        for number, source in enumerate(sources):
            await until(lambda source=source: player.current is source and player.is_playing)
            started.append(time.perf_counter())
            assert len(ffmpeg.loading) == number + 1

        await until(lambda: not player.is_playing and player.current is None)
        assert ffmpeg.loading == sources
        assert list(player.history) == sources

        # 2.4 and 2.6 seconds of audio, with 0.1 seconds of silence after each
        assert started[1] - started[0] == pytest.approx(2.5, abs=0.3)
        assert started[2] - started[1] == pytest.approx(2.7, abs=0.3)

        # Every frame was sent once, and in order
        assert len(server.packets) == 120 + 130 + 10 + 3 * 5
        assert all(len(packet) > RTP_HEADER_SIZE for packet in server.packets)

    with_player(server, test)


def test_skipping_uses_the_loaded_audio(server):
    async def test(player, bot):
        ffmpeg = use_slow_ffmpeg(player, 0.2)
        first, second = FakeSource(500), FakeSource(500)
        await player.add_queue_bulk([first, second])
        await until(lambda: ffmpeg.loading == [first, second])
        await asyncio.sleep(0.4)

        ffmpeg.delay = 10
        await player.next()
        await until(lambda: player.current is second and player.is_playing, timeout=1)
        assert ffmpeg.loading == [first, second]

    with_player(server, test)


def test_skipping_while_the_next_audio_loads(server):
    async def test(player, bot):
        ffmpeg = use_slow_ffmpeg(player, 0.5)
        first, second = FakeSource(500), FakeSource(500)
        await player.add_queue_bulk([first, second])
        await until(lambda: ffmpeg.loading == [first, second])

        await player.next()
        await until(lambda: player.current is second and player.is_playing)
        assert ffmpeg.loading == [first, second]

    with_player(server, test)


def test_changing_the_queue_loads_something_else(server):
    async def test(player, bot):
        ffmpeg = use_slow_ffmpeg(player, 0.1)
        first, second, third = FakeSource(500), FakeSource(500), FakeSource(500)
        await player.add_queue_bulk([first, second, third])
        await until(lambda: ffmpeg.loading == [first, second])

        await player.remove_queue(second)
        await until(lambda: ffmpeg.loading == [first, second, third])

        await player.clear_queue()
        await until(lambda: player._preloaded is None)
        assert player._spare._live_buffer.empty()

        await player.next()
        await until(lambda: player.current is None)
        assert len(player.history) == 1

    with_player(server, test)


def test_playing_something_else_drops_the_loaded_audio(server):
    async def test(player, bot):
        ffmpeg = use_slow_ffmpeg(player, 0.1)
        first, second, other = FakeSource(500), FakeSource(500), FakeSource(500)
        await player.add_queue_bulk([first, second])
        await until(lambda: ffmpeg.loading == [first, second])

        await player.play(other)
        await until(lambda: player.current is other and player.is_playing)
        await until(lambda: ffmpeg.loading == [first, second, other, second])

    with_player(server, test)


def test_long_audio_is_loaded_later(server):
    async def test(player, bot):
        ffmpeg = use_slow_ffmpeg(player, 0.0)
        await player.add_queue_bulk([FakeSource(2_000), FakeSource()])
        await until(lambda: len(server.packets) > 80)
        assert len(ffmpeg.loading) == 1

    with_player(server, test)


def test_stopping_also_stops_loading(server):
    async def test(player, bot):
        ffmpeg = use_slow_ffmpeg(player, 5.0)
        ffmpeg.delay = 0.1
        await player.add_queue_bulk([FakeSource(500), FakeSource()])
        await until(lambda: player.is_playing)
        ffmpeg.delay = 5.0
        await until(lambda: len(ffmpeg.loading) == 2)

        await player.stop()
        assert not player._encoders
        assert player._preloaded is None

    with_player(server, test)


def test_audio_that_could_not_be_loaded_early_is_skipped(server):
    async def test(player, bot):
        use_slow_ffmpeg(player, 0.0)
        await player.add_queue_bulk([FakeSource(100), FakeSource(0), FakeSource(10)])
        await until(lambda: bot.names().count("AudioEndEvent") == 2)
        assert bot.names() == [
            "AudioBeginEvent", "AudioEndEvent", "AudioErrorEvent", "AudioBeginEvent", "AudioEndEvent",
        ]

    with_player(server, test)
