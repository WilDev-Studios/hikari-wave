"""Tests for `hikariwave.audio.store.FrameStore`. Only needs pytest: no Discord, FFmpeg or plugins."""

from __future__ import annotations

from hikariwave.audio import store as store_module
from hikariwave.audio.store import FrameStore
from hikariwave.config import BufferMode
from types import SimpleNamespace

import asyncio
import pytest
import random
import shutil

TIMEOUT = 5


def make_store(mode: BufferMode) -> FrameStore:
    """Create a store with a 1 second buffer and a fake connection."""

    tasks = SimpleNamespace(create=lambda coro, name=None: asyncio.create_task(coro, name=name))

    return FrameStore(SimpleNamespace(
        _config=SimpleNamespace(buffer=SimpleNamespace(mode=mode, duration=1)),
        _guild_id=123,
        _client=SimpleNamespace(_tasks=tasks, _bot_id=1),
    ))


def make_frame(number: int) -> bytes:
    return number.to_bytes(4, "big") + b"x" * (number % 200)


async def produce(store, start, stop, *, delay=None, end=True) -> None:
    generation = store._generation

    for number in range(start, stop):
        assert await store.store_frame(make_frame(number), generation)

        if delay is not None:
            await asyncio.sleep(delay)

    if end:
        await store.store_frame(None, generation)


async def consume(store, *, delay=None) -> list[int]:
    """Fetch until the end of the stream. Fails, rather than hanging, if a frame never comes."""

    numbers = []

    while (frame := await asyncio.wait_for(store.fetch_frame(), TIMEOUT)) is not None:
        number = int.from_bytes(frame[:4], "big")
        assert frame == make_frame(number)
        numbers.append(number)

        if delay is not None:
            await asyncio.sleep(delay)

    return numbers


@pytest.mark.parametrize("mode", [BufferMode.MEMORY, BufferMode.DISK])
@pytest.mark.parametrize("count", [0, 1, 49, 50, 51, 99, 100, 101, 150, 1000])
def test_burst_keeps_every_frame_in_order(mode, count):
    """Chunks were lost when frames arrived faster than the disk could write them."""

    async def run():
        store = make_store(mode)
        await produce(store, 0, count)
        assert await consume(store) == list(range(count))

    asyncio.run(run())


def test_fast_producer_that_yields():
    """Resizing a buffer that was still being written raised `BufferError`."""

    async def run():
        store = make_store(BufferMode.DISK)
        await produce(store, 0, 1000, delay=0)
        assert await consume(store) == list(range(1000))

    asyncio.run(run())


def test_live_buffer_running_dry_does_not_hang():
    """Nothing loaded the next chunk if the live buffer emptied before it was written."""

    async def run():
        store = make_store(BufferMode.DISK)
        await produce(store, 0, 60, end=False)
        consumer = asyncio.create_task(consume(store))
        await produce(store, 60, 400, delay=0.002)
        assert await consumer == list(range(400))

    asyncio.run(run())


def test_new_frames_do_not_overtake_pending_writes():
    """New frames went straight to the live buffer, ahead of a chunk still being written."""

    async def run():
        store = make_store(BufferMode.DISK)
        await produce(store, 0, 60, end=False)
        consumer = asyncio.create_task(consume(store))
        await asyncio.sleep(0.05)
        await produce(store, 60, 150)
        assert await consumer == list(range(150))

    asyncio.run(run())


def test_partial_chunk_is_playable_before_the_stream_ends():
    """Frames in an unfinished chunk couldn't be fetched, even with nothing else to play."""

    async def run():
        store = make_store(BufferMode.DISK)
        await produce(store, 0, 60, end=False)

        for number in range(60):
            assert await asyncio.wait_for(store.fetch_frame(), TIMEOUT) == make_frame(number)

    asyncio.run(run())


@pytest.mark.parametrize("mode", [BufferMode.MEMORY, BufferMode.DISK])
def test_wait_returns_for_short_streams(mode):
    """Waiting for more frames than the stream had never returned."""

    async def run():
        store = make_store(mode)
        await produce(store, 0, 10)
        await asyncio.wait_for(store.wait(frames=50), TIMEOUT)

    asyncio.run(run())


def test_wait_returns_once_enough_frames_are_stored():
    async def run():
        store = make_store(BufferMode.DISK)
        waiter = asyncio.create_task(store.wait(frames=75))

        await produce(store, 0, 74, delay=0, end=False)
        assert not waiter.done()

        await produce(store, 74, 75, end=False)
        await asyncio.wait_for(waiter, TIMEOUT)

    asyncio.run(run())


@pytest.mark.parametrize("mode", [BufferMode.MEMORY, BufferMode.DISK])
def test_clear_while_busy(mode, tmp_path):
    async def run():
        store = make_store(mode)
        old_generation = store._generation

        await produce(store, 0, 1000)
        await store.fetch_frame()
        await asyncio.sleep(0)
        await store.clear()

        assert not list(tmp_path.rglob("*.wcf"))
        assert not await store.store_frame(make_frame(0), old_generation)

        await produce(store, 5000, 5400)
        assert await consume(store) == list(range(5000, 5400))

    asyncio.run(run())


def test_new_source_can_start_while_clearing():
    async def run():
        store = make_store(BufferMode.DISK)
        await produce(store, 0, 1000)
        await asyncio.sleep(0)

        clearing = asyncio.create_task(store.clear())
        also_clearing = asyncio.create_task(store.clear())
        await clearing
        await also_clearing

        clearing = asyncio.create_task(store.clear())
        await asyncio.sleep(0)
        await produce(store, 5000, 5400)
        await clearing
        assert await consume(store) == list(range(5000, 5400))

    asyncio.run(run())


def test_cache_files_are_deleted_after_playback(tmp_path):
    async def run():
        store = make_store(BufferMode.DISK)
        await produce(store, 0, 1000)
        await consume(store)

    asyncio.run(run())
    assert not list(tmp_path.rglob("*.wcf"))


def test_failed_write_skips_the_chunk_without_hanging(monkeypatch):
    real_open = store_module.aiofiles.open

    def failing_open(path, mode):
        if mode == "wb" and str(path).endswith("/1.wcf"):
            raise OSError("disk full")

        return real_open(path, mode)

    async def run():
        store = make_store(BufferMode.DISK)
        monkeypatch.setattr(store_module.aiofiles, "open", failing_open)
        await produce(store, 0, 200)
        assert await consume(store) == [*range(50), *range(100, 200)]

    asyncio.run(run())


@pytest.mark.parametrize("seed", range(20))
def test_random_timing(seed):
    """Mix bursts and pauses on both sides. Order must survive all of them."""

    rng = random.Random(seed)

    async def run():
        store = make_store(BufferMode.DISK)

        async def producer():
            for number in range(1500):
                await store.store_frame(make_frame(number), store._generation)

                if rng.random() < 0.05:
                    await asyncio.sleep(rng.choice([0, 0, 0.001, 0.005]))

            await store.store_frame(None, store._generation)

        async def consumer():
            numbers = []

            while (frame := await asyncio.wait_for(store.fetch_frame(), TIMEOUT)) is not None:
                numbers.append(int.from_bytes(frame[:4], "big"))

                if rng.random() < 0.05:
                    await asyncio.sleep(rng.choice([0, 0, 0.001, 0.005]))

            return numbers

        _, numbers = await asyncio.gather(producer(), consumer())
        assert numbers == list(range(1500))

    asyncio.run(run())


@pytest.mark.parametrize("mode", [BufferMode.MEMORY, BufferMode.DISK])
def test_storing_waits_once_enough_is_buffered(mode, monkeypatch):
    """Long audio was encoded in full, however much memory or disk it needed."""

    monkeypatch.setattr(store_module, "MAX_BUFFERED_SECONDS", 4)

    async def run():
        store = make_store(mode)
        producer = asyncio.create_task(produce(store, 0, 1000))
        await asyncio.sleep(0.05)
        assert store._live_buffer.qsize() + store._backlog_frames == 200

        assert await consume(store) == list(range(1000))
        await producer

        producer = asyncio.create_task(store_until_stale(store))
        await asyncio.sleep(0.05)
        await store.clear()
        assert await asyncio.wait_for(producer, TIMEOUT) is False

    async def store_until_stale(store) -> bool:
        generation = store._generation

        while await store.store_frame(b"frame", generation):
            pass

        return False

    asyncio.run(run())


def test_deleted_cache_is_recreated(tmp_path):
    """Every chunk written after the folder was deleted was lost."""

    async def run():
        store = make_store(BufferMode.DISK)
        shutil.rmtree(tmp_path / "wavecache")
        await produce(store, 0, 500)
        assert await consume(store) == list(range(500))

    asyncio.run(run())
