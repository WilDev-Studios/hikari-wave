"""Tests for waiting until audio ends."""

from __future__ import annotations

from fakes import FakeSource, until
from hikariwave.audio.player import AudioPlaybackState, LoopMode
from test_player import with_player

import asyncio
import pytest


def test_waiting_for_the_current_audio(server):
    async def test(player, bot):
        await player.play(FakeSource(10))
        await player.add_queue(FakeSource(10))
        await player.wait()
        assert bot.names().count("AudioEndEvent") == 1

        await player.wait()
        assert bot.names().count("AudioEndEvent") == 2
        await asyncio.wait_for(player.wait(), 1)

    with_player(server, test)


def test_waiting_for_the_queue(server):
    async def test(player, bot):
        await player.add_queue_bulk([FakeSource(5), FakeSource(0), FakeSource(5)])
        await player.wait(queue=True)
        assert bot.names().count("AudioEndEvent") == 2
        assert player.state is AudioPlaybackState.IDLE

    with_player(server, test)


def test_waiting_after_replacing(server):
    async def test(player, bot):
        await player.play(FakeSource())
        await until(lambda: player.is_playing)
        await player.play(second := FakeSource(20))
        await player.wait()
        assert player.history[-1] is second

    with_player(server, test)


@pytest.mark.parametrize("action", ["next", "stop"])
def test_waiting_ends_early(server, action):
    async def test(player, bot):
        await player.play(FakeSource())
        await until(lambda: player.is_playing)
        waiting = [asyncio.create_task(player.wait()), asyncio.create_task(player.wait(queue=True))]
        await asyncio.sleep(0.05)
        assert not any(task.done() for task in waiting)

        await getattr(player, action)()
        await asyncio.wait_for(asyncio.gather(*waiting), 1)

    with_player(server, test)


def test_waiting_for_broken_audio(server):
    async def test(player, bot):
        await player.play(FakeSource(0))
        await asyncio.wait_for(player.wait(), 1)

    with_player(server, test)


def test_nothing_to_wait_for(server):
    async def test(player, bot):
        await asyncio.wait_for(player.wait(), 1)
        await player.add_queue(FakeSource(), autoplay=False)
        await asyncio.wait_for(player.wait(), 1)
        await asyncio.wait_for(player.wait(queue=True), 1)

        with pytest.raises(TypeError):
            await player.wait(queue=1)

    with_player(server, test)


def test_waiting_for_one_repeat(server):
    async def test(player, bot):
        player.set_loop(LoopMode.CURRENT)
        await player.play(FakeSource(10))
        await player.wait()
        await player.wait()
        assert bot.names().count("AudioEndEvent") == 2

    with_player(server, test)
