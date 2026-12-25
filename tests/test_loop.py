"""Tests for repeating the current audio or the whole queue."""

from __future__ import annotations

from fakes import FakeSource, until
from hikariwave.audio.player import AudioPlaybackState, LoopMode
from hikariwave.event import AudioOrigin
from test_player import with_player

import pytest


def get_started(bot) -> list:
    return [event for event in bot.events if type(event).__name__ == "AudioBeginEvent"]


async def until_started(bot, count: int) -> None:
    await until(lambda: len(get_started(bot)) >= count)


def test_repeating_the_current_audio(server):
    async def test(player, bot):
        first, second = FakeSource(10), FakeSource(10)
        assert player.loop is LoopMode.OFF
        player.set_loop(LoopMode.CURRENT)

        await player.add_queue_bulk([first, second])
        await until_started(bot, 3)
        assert [event.audio for event in get_started(bot)] == [first] * 3
        assert [event.origin for event in get_started(bot)] == [AudioOrigin.QUEUE, AudioOrigin.LOOP, AudioOrigin.LOOP]
        assert not player.history

        # Skipping it plays the next one, which is then repeated
        await player.next()
        await until(lambda: player.current is second)
        assert player.history == (first,)

        player.set_loop(LoopMode.OFF)
        await until(lambda: player.state is AudioPlaybackState.IDLE)
        assert player.history == (first, second)

    with_player(server, test)


def test_repeating_the_queue(server):
    async def test(player, bot):
        sources = [FakeSource(10), FakeSource(10), FakeSource(10)]
        player.set_loop(LoopMode.QUEUE)
        await player.add_queue_bulk(sources)
        await until_started(bot, 5)

        assert [event.audio for event in get_started(bot)][:5] == [*sources, *sources[:2]]
        assert len(player.queue) == 2

    with_player(server, test)


def test_repeating_a_queue_with_one_source(server):
    async def test(player, bot):
        player.set_loop(LoopMode.QUEUE)
        await player.play(FakeSource(10))
        await until_started(bot, 3)
        await player.next()
        await until_started(bot, 4)

        # Playing something else keeps it in the queue
        await player.play(other := FakeSource())
        await until(lambda: player.current is other and player.is_playing)
        assert len(player.queue) == 1

    with_player(server, test)


def test_going_back_in_a_repeated_queue(server):
    async def test(player, bot):
        first, second = FakeSource(), FakeSource()
        player.set_loop(LoopMode.QUEUE)
        await player.add_queue_bulk([first, second])
        await until(lambda: player.is_playing)
        await player.next()
        await until(lambda: player.current is second and player.is_playing)

        await player.previous()
        await until(lambda: player.current is first and player.is_playing)
        assert [queued.audio for queued in player.queue] == [second]

    with_player(server, test)


@pytest.mark.parametrize("mode", [LoopMode.CURRENT, LoopMode.QUEUE])
def test_broken_audio_is_not_repeated(server, mode):
    async def test(player, bot):
        player.set_loop(mode)
        await player.play(FakeSource(0))
        await until(lambda: "AudioErrorEvent" in bot.names())
        await until(lambda: player.state is AudioPlaybackState.IDLE)
        assert not player.queue

    with_player(server, test)


def test_invalid_mode(server):
    async def test(player, bot):
        with pytest.raises(TypeError):
            player.set_loop(1)

    with_player(server, test)
