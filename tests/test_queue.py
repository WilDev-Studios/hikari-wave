"""Tests for changing the order of the queue."""

from __future__ import annotations

from fakes import FakeSource, until
from hikariwave.audio.player import LoopMode
from hikariwave.internal.result import ResultReason
from test_player import with_player

import pytest


def with_queue(server, test) -> None:
    """Start with audio playing, and four more named 0 to 3 in the queue."""

    async def run(player, bot):
        sources = [FakeSource() for _ in range(4)]

        def get_order() -> str:
            return "".join(str(sources.index(queued.audio)) if queued.audio in sources else "x" for queued in player.queue)

        await player.play(FakeSource())
        await until(lambda: player.is_playing)
        await player.add_queue_bulk(sources)
        await test(player, sources, get_order)

    with_player(server, run)


@pytest.mark.parametrize("index,expected", [(None, "0123x"), (0, "x0123"), (2, "01x23"), (4, "0123x"), (99, "0123x")])
def test_inserting(server, index, expected):
    async def test(player, sources, get_order):
        assert await player.add_queue(FakeSource(), index=index)
        assert get_order() == expected

    with_queue(server, test)


@pytest.mark.parametrize("index,new_index,expected", [(0, 3, "1230"), (3, 0, "3012"), (1, 2, "0213"), (1, 1, "0123")])
def test_moving(server, index, new_index, expected):
    async def test(player, sources, get_order):
        assert await player.move_queue(index, new_index)
        assert get_order() == expected

        for wrong in ((4, 0), (0, 4)):
            assert (await player.move_queue(*wrong)).reason is ResultReason.NOT_FOUND

        assert get_order() == expected

    with_queue(server, test)


def test_removing(server):
    async def test(player, sources, get_order):
        assert await player.remove_queue(1)
        assert get_order() == "023"
        assert await player.remove_queue(sources[3])
        assert get_order() == "02"

        assert (await player.remove_queue(2)).reason is ResultReason.NOT_FOUND
        assert (await player.remove_queue(sources[3])).reason is ResultReason.NOT_FOUND

        await player.clear_queue()
        assert (await player.remove_queue(0)).reason is ResultReason.EMPTY_QUEUE

    with_queue(server, test)


@pytest.mark.parametrize("mode,expected", [(LoopMode.OFF, "3"), (LoopMode.QUEUE, "301x"), (LoopMode.CURRENT, "3")])
def test_skipping_to(server, mode, expected):
    async def test(player, sources, get_order):
        player.set_loop(mode)
        assert await player.skip_to(2)
        await until(lambda: player.current is sources[2] and player.is_playing)
        assert get_order() == expected
        assert (await player.skip_to(9)).reason is ResultReason.NOT_FOUND

    with_queue(server, test)


def test_skipping_to_starts_a_waiting_queue(server):
    async def test(player, bot):
        second = FakeSource()
        await player.add_queue_bulk([FakeSource(), second], autoplay=False)
        assert await player.skip_to(1)
        await until(lambda: player.current is second and player.is_playing)

    with_player(server, test)


def test_invalid_indexes(server):
    async def test(player, sources, get_order):
        for call in (
            lambda index: player.add_queue(FakeSource(), index=index), lambda index: player.move_queue(index, 0),
            lambda index: player.move_queue(0, index), player.remove_queue, player.skip_to,
        ):
            with pytest.raises(ValueError):
                await call(-1)

            with pytest.raises(TypeError):
                await call("1")

        assert get_order() == "0123"

    with_queue(server, test)
