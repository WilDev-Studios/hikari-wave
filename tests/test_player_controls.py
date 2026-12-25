"""Tests for skipping, pausing, replacing and going back, including while audio is still loading."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, FakeFFmpeg, FakeSource, make_client, until
from hikariwave.audio.player import AudioPlaybackState
from hikariwave.internal.result import ResultReason
from test_player import with_player

import asyncio
import pytest


class SlowFFmpeg(FakeFFmpeg):
    """Only starts sending audio once told to, like a slow download."""

    def __init__(self) -> None:
        self.ready = asyncio.Event()

    async def submit(self, source, connection) -> None:
        async def encode() -> None:
            await self.ready.wait()
            await FakeFFmpeg.submit(self, source, connection)

        task = connection._client._tasks.create(encode(), name="slow-ffmpeg")
        connection._player._encoders.add(task)
        task.add_done_callback(connection._player._encoders.discard)


async def start_loading(player, source) -> SlowFFmpeg:
    ffmpeg = player.connection.client._ffmpeg = SlowFFmpeg()
    await player.play(source)
    await until(lambda: player._encoders)
    assert player.state is AudioPlaybackState.BUFFERING
    return ffmpeg


def test_loading_audio_can_be_skipped(server):
    async def test(player, bot):
        second = FakeSource()
        ffmpeg = await start_loading(player, FakeSource())
        await player.add_queue(second)
        assert await player.next()

        await until(lambda: player.current is second)
        ffmpeg.ready.set()
        await until(lambda: player.is_playing)

        assert bot.names() == ["AudioBeginEvent"]
        assert not player.history

    with_player(server, test)


def test_loading_audio_can_be_replaced(server):
    async def test(player, bot):
        ffmpeg = await start_loading(player, FakeSource())
        replacement = FakeSource()
        await player.play(FakeSource())
        await player.play(replacement)

        await until(lambda: player.current is replacement)
        ffmpeg.ready.set()
        await until(lambda: player.is_playing)

        assert not player.queue
        assert bot.names() == ["AudioBeginEvent"]

    with_player(server, test)


@pytest.mark.parametrize("loads_first", [False, True])
def test_loading_audio_can_be_paused(server, loads_first):
    async def test(player, bot):
        ffmpeg = await start_loading(player, FakeSource())
        assert await player.pause()
        assert player.state is AudioPlaybackState.PAUSED

        if loads_first:
            ffmpeg.ready.set()
            await asyncio.sleep(0.1)

        assert not server.packets
        assert not bot.names()

        assert await player.resume()
        ffmpeg.ready.set()
        await until(lambda: player.is_playing and server.packets)

    with_player(server, test)


def test_stopping_loading_audio_sends_no_events(server):
    async def test(player, bot):
        await start_loading(player, FakeSource())
        await player.pause()
        await player.stop()

        assert player.state is AudioPlaybackState.IDLE
        assert not bot.names()

    with_player(server, test)


def test_stalled_audio_can_be_skipped(server):
    class StalledFFmpeg(FakeFFmpeg):
        async def submit(self, source, connection) -> None:
            for _ in range(10):
                await connection._player._store.store_frame(b"audio", connection._player._store._generation)

    async def test(player, bot):
        player.connection.client._ffmpeg = StalledFFmpeg()
        await player.play(FakeSource())
        await until(lambda: len(server.packets) == 10)
        await player.next()
        await until(lambda: player.state is AudioPlaybackState.IDLE)

    with_player(server, test)


def test_pausing_between_audio(server):
    async def test(player, bot):
        await player.add_queue_bulk([FakeSource(5), FakeSource()])
        await until(lambda: len(server.packets) > 5)
        await player.pause()
        await asyncio.sleep(0.3)
        assert player.state is AudioPlaybackState.PAUSED

        await player.resume()
        await until(lambda: player.is_playing)

    with_player(server, test)


def test_previous_goes_back_through_the_history(server):
    async def test(player, bot):
        sources = [FakeSource() for _ in range(3)]
        await player.add_queue_bulk(sources)

        async def playing(number):
            await until(lambda: player.current is sources[number] and player.is_playing)

        await playing(0)
        await player.next()
        await playing(1)
        await player.next()
        await playing(2)

        await player.previous()
        await playing(1)
        await player.previous()
        await playing(0)

        assert (await player.previous()).reason is ResultReason.EMPTY_HISTORY
        assert not player.history
        assert [queued.audio for queued in player.queue] == sources[1:]

        await player.next()
        await playing(1)
        assert list(player.history) == sources[:1]

    with_player(server, test)


def test_previous_twice_at_once(server):
    async def test(player, bot):
        sources = [FakeSource() for _ in range(3)]
        await player.add_queue_bulk(sources)

        for number in range(2):
            await until(lambda number=number: player.current is sources[number] and player.is_playing)
            await player.next()

        await until(lambda: player.current is sources[2] and player.is_playing)
        await player.previous()
        await player.previous()
        await until(lambda: player.current is sources[0] and player.is_playing)

        assert [queued.audio for queued in player.queue] == sources[1:]

    with_player(server, test)


def test_resume_starts_a_waiting_queue(server):
    async def test(player, bot):
        await player.add_queue(FakeSource(), autoplay=False)
        assert player.state is AudioPlaybackState.IDLE
        assert await player.resume()
        await until(lambda: player.is_playing)

    with_player(server, test)


def test_nothing_plays_after_disconnecting(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        player = connection.player

        await player.play(FakeSource(5))
        await until(lambda: player.history)
        await connection.disconnect()

        for action in (
            player.play(FakeSource()), player.add_queue(FakeSource()),
            player.add_queue_bulk([FakeSource()]), player.previous(),
        ):
            assert (await action).reason is ResultReason.DISCONNECTED

        assert player.state is AudioPlaybackState.IDLE

    asyncio.run(run())
