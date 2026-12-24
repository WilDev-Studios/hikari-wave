"""Tests for downloading audio, using a small web server on this computer."""

from __future__ import annotations

from contextlib import aclosing, asynccontextmanager
import asyncio

from aiohttp import web
import pytest

from fakes import CHANNEL_ID, GUILD_ID, make_client, until
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.audio.source import (
    AudioInput,
    AudioSource,
    URLAudioSource,
)
from hikariwave.internal import download as download_module
from hikariwave.internal.download import DownloadError, download
from hikariwave.internal.ogg import opus_to_ogg


DATA = bytes(range(256)) * 2000


@pytest.fixture(autouse=True)
def _small_ranges(monkeypatch):
    monkeypatch.setattr(download_module, "RANGE_SIZE", 200_000)
    monkeypatch.setattr(download_module, "RETRY_DELAY", 0.01)


class FileServer:
    """Serves a file, optionally misbehaving."""

    def __init__(self, data=DATA, *, ranges=True, length=True, drop_after=None, drops=0, errors=(), status=None):
        self.data = data
        self.ranges = ranges
        self.length = length
        self.drop_after = drop_after
        self.drops = drops
        self.errors = list(errors)
        self.status = status
        self.requests = []
        self.active = 0
        self.url = None

    async def handle(self, request):
        self.requests.append(request.headers)
        self.active += 1

        try:
            if self.status or (len(self.requests) > 1 and self.errors):
                return web.Response(status=self.status or self.errors.pop(0))

            body = self.data
            response = web.StreamResponse()

            if self.ranges:
                part = request.http_range
                body = self.data[part]
                response.set_status(206)
                response.headers["Content-Range"] = f"bytes {part.start}-{part.start + len(body) - 1}/{len(self.data)}"

            if self.length:
                response.content_length = len(body)

            await response.prepare(request)

            if self.drops:
                self.drops -= 1
                await response.write(body[:self.drop_after])
                await asyncio.sleep(0.02)
                request.transport.close()
                return response

            for start in range(0, len(body), 10_000):
                await response.write(body[start:start + 10_000])

            return response
        finally:
            self.active -= 1

    @asynccontextmanager
    async def run(self):
        app = web.Application()
        app.router.add_get("/audio", self.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{runner.addresses[0][1]}/audio"

        try:
            yield self
        finally:
            await runner.cleanup()


def fetch(files, headers=None):
    async def run():
        received = bytearray()
        error = None

        async with files.run():
            try:
                async for chunk in download(files.url, headers):
                    received.extend(chunk)
            except DownloadError as e:
                error = e

        return bytes(received), error

    return asyncio.run(run())


def test_downloads_in_ranges():
    files = FileServer()
    assert fetch(files, {"User-Agent": "test", "range": "bytes=5-"}) == (DATA, None)

    assert [request["Range"] for request in files.requests] == [
        "bytes=0-199999", "bytes=200000-399999", "bytes=400000-599999",
    ]
    assert all(request["User-Agent"] == "test" for request in files.requests)


def test_server_without_ranges():
    files = FileServer(ranges=False)
    assert fetch(files) == (DATA, None)
    assert len(files.requests) == 1


def test_resumes_after_drops():
    files = FileServer(drop_after=50_000, drops=4)
    assert fetch(files) == (DATA, None)
    assert files.requests[1]["Range"] == "bytes=50000-249999"


def test_resumes_after_server_errors():
    files = FileServer(errors=[503, 500, 429])
    assert fetch(files) == (DATA, None)


def test_gives_up_when_it_keeps_dropping():
    files = FileServer(drop_after=0, drops=100)
    received, error = fetch(files)
    assert received == b""
    assert error
    assert len(files.requests) == download_module.MAX_FAILURES + 1


@pytest.mark.parametrize("options,expected", [
    ({"status": 404}, 0),
    ({"status": 403}, 0),
    ({"ranges": False, "length": False}, 0),
    ({"errors": [403]}, 200_000),
    ({"ranges": False, "drop_after": 1000, "drops": 1}, 1000),
])
def test_downloads_that_cannot_continue(options, expected):
    files = FileServer(**options)
    received, error = fetch(files)
    assert received == DATA[:expected]
    assert files.url not in str(error)


def test_stopping_early_closes_the_connection():
    async def run():
        files = FileServer(DATA * 100, ranges=False)

        async with files.run():
            async with aclosing(download(files.url)) as chunks:
                await anext(chunks)
                assert files.active == 1

            await until(lambda: files.active == 0)

    asyncio.run(run())


@pytest.mark.parametrize("drops", [0, 1])
def test_opus_link_plays_without_ffmpeg(server, drops):
    async def run():
        packets = [b"\xFC" + bytes([number]) * 50 for number in range(25)]
        files = FileServer(opus_to_ogg(packets * 200), drop_after=100_000, drops=drops)

        client = await make_client()
        client._ffmpeg = FFmpegPool(1, 1)
        client._config._encoder._path = "missing-ffmpeg"
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        store = connection.player._store

        async with files.run():
            await connection.player.play(URLAudioSource(files.url))
            await until(lambda: "AudioBeginEvent" in client._bot.names())
            await until(lambda: not connection.player._encoders)
            assert store._live_buffer.qsize() + connection.player._frames >= 4999
            await connection.player.stop()

        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def test_waiting_does_not_break_the_download(monkeypatch):
    monkeypatch.setattr(download_module, "TIMEOUT", 0.1)
    monkeypatch.setattr(download_module, "RANGE_SIZE", 10_000_000)

    async def run():
        files = FileServer(DATA * 10)
        received = bytearray()

        async with files.run():
            async for chunk in download(files.url):
                if not received:
                    await asyncio.sleep(0.5)

                received.extend(chunk)

        assert received == DATA * 10

    asyncio.run(run())

@pytest.mark.parametrize("refused,expected", [
    (1, ["AudioBeginEvent", "AudioEndEvent"]),
    (2, ["AudioErrorEvent"]),
])
def test_refused_link_is_replaced(server, refused, expected):
    class RefreshingSource(AudioSource):
        async def resolve(self, *, refresh=False):
            files.refreshed.append(refresh)
            files.status = 403 if len(files.refreshed) <= refused else None
            return AudioInput(files.url)

    files = FileServer(opus_to_ogg([b"\xFC"] * 10))
    files.refreshed = []

    async def run():
        client = await make_client()
        client._ffmpeg = FFmpegPool(1, 1)
        client._config._encoder._path = "missing-ffmpeg"
        connection = await client.connect(GUILD_ID, CHANNEL_ID)

        async with files.run():
            await connection.player.play(RefreshingSource())
            await until(connection.player._player_task.done)

        assert [name for name in client._bot.names() if name.startswith("Audio")] == expected
        assert files.refreshed == [False, True]
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())

@pytest.mark.parametrize("errors,size,expected", [
    ([403], len(DATA), len(DATA)),
    ([403, 403], len(DATA), 200_000),
    ([403], len(DATA) - 1, 200_000),
])
def test_link_refused_partway_is_replaced(errors, size, expected):
    async def run():
        first, second = FileServer(errors=[403] * 10), FileServer(DATA[:size])
        second.status = 403 if len(errors) > 1 else None
        received = bytearray()

        async def renew():
            return second.url, {"User-Agent": "new"}

        async with first.run(), second.run():
            try:
                async for chunk in download(first.url, None, renew):
                    received.extend(chunk)
            except DownloadError:
                pass

        assert received == DATA[:expected]
        assert second.requests[0]["Range"] == "bytes=200000-399999"
        assert second.requests[0]["User-Agent"] == "new"

    asyncio.run(run())


def test_song_continues_with_a_new_link(server):
    class RefreshingSource(AudioSource):
        async def resolve(self, *, refresh=False):
            return AudioInput(second.url if refresh else first.url)

    packets = [b"\xFC" + bytes([number]) * 50 for number in range(25)] * 200
    first, second = FileServer(opus_to_ogg(packets), errors=[403] * 10), FileServer(opus_to_ogg(packets))

    async def run():
        client = await make_client()
        client._ffmpeg = FFmpegPool(1, 1)
        client._config._encoder._path = "missing-ffmpeg"
        connection = await client.connect(GUILD_ID, CHANNEL_ID)

        async with first.run(), second.run():
            await connection.player.play(RefreshingSource())
            await until(lambda: "AudioBeginEvent" in client._bot.names())
            await until(lambda: not connection.player._encoders)
            assert connection.player._store._live_buffer.qsize() + connection.player._frames >= 4999
            assert second.requests
            await connection.player.stop()

        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())
