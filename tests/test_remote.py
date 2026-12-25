"""Tests for playing links through `hikari-wave-codec`, using a small web server on this computer."""

from __future__ import annotations

from aiohttp import web
from concurrent.futures import Future
from fakes import CHANNEL_ID, GUILD_ID, make_client, until
from hikariwave.audio import transcode as transcode_module
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.audio.source import AudioInput, AudioSource, URLAudioSource
from hikariwave.audio.transcode import _threads, transcode
from hikariwave.internal import download as download_module
from hikariwave.internal import remote as remote_module
from hikariwave.internal.remote import RemoteFile
from test_download import DATA, FileServer
from test_transcode import FakeStore, convert, make_wav

import asyncio
import pytest
import shutil
import subprocess
import threading

pytest.importorskip("hikariwave_codec")
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg isn't installed")


@pytest.fixture(autouse=True)
def _small_ranges(monkeypatch):
    monkeypatch.setattr(download_module, "RANGE_SIZE", 200_000)
    monkeypatch.setattr(download_module, "RETRY_DELAY", 0.01)


def convert_link(files, **settings):
    async def run():
        store = FakeStore()

        async with files.run():
            audio = AudioInput(files.url)
            handled = await transcode(audio, None, "96k", 2, settings.get("volume", 1.0), store, 0)

        return handled, store.frames

    return asyncio.run(run())


def make_audio(path, *options):
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=20", "-ac", "2", *options, str(path),
    ], check=True)
    return path.read_bytes()


def test_reading_and_seeking():
    async def run():
        files = FileServer()

        def use(file):
            assert not file.seekable()
            assert file.read(10) == DATA[:10]
            file.seeking = True
            assert file.seekable()

            assert file.seek(0, 2) == len(DATA)
            assert file.read(10) == b""
            assert file.seek(-100, 2) == len(DATA) - 100
            assert file.read(1_000) == DATA[-100:]

            requests = len(files.requests)
            assert file.seek(5) == 5
            assert file.read(5) == DATA[5:10]
            assert file.seek(10, 1) == 20
            assert file.read(5) == DATA[20:25]
            file.seek(100_000)
            assert file.read(5) == DATA[100_000:100_005]
            assert len(files.requests) == requests + 1

        async with files.run():
            file = RemoteFile(AudioInput(files.url), None)
            await asyncio.to_thread(use, file)
            await file.close()
            await until(lambda: files.active == 0)

    asyncio.run(run())


@pytest.mark.parametrize("options", [
    {},
    {"ranges": False},
    {"ranges": False, "length": False},
    {"drop_after": 50_000, "drops": 3},
])
def test_links_match_files(options):
    wav = make_wav(3.0)
    assert convert_link(FileServer(wav, **options), volume=0.5) == convert(wav, volume=0.5)


def test_livestream_continues_after_dropping():
    files = FileServer(make_wav(3.0), ranges=False, length=False, drop_after=100_000, drops=1)
    handled, frames = convert_link(files)
    assert handled
    assert len(files.requests) == 2
    assert len(frames) > 150


@needs_ffmpeg
@pytest.mark.parametrize("name,options,most_requests", [
    ("audio.mp3", (), 3),
    ("start.m4a", ("-c:a", "aac", "-movflags", "faststart"), 3),
    ("youtube.m4a", ("-c:a", "aac", "-movflags", "dash", "-frag_duration", "5000000"), 3),
    ("end.m4a", ("-c:a", "aac"), 8),
])
def test_formats_from_links(tmp_path, name, options, most_requests):
    data = make_audio(tmp_path / name, *options)
    files = FileServer(data)
    handled, frames = convert_link(files)

    assert handled
    assert len(frames) == pytest.approx(1_000, abs=10)
    assert len(files.requests) <= most_requests


def test_other_links_are_left_for_ffmpeg():
    assert convert_link(FileServer(b"#EXTM3U\n" * 100)) == (False, [])


@pytest.mark.parametrize("volume", [1.0, 0.5])
def test_refused_link_is_replaced(server, volume):
    class RefreshingSource(AudioSource):
        async def resolve(self, *, refresh=False):
            files.status = None if refresh else 403
            return AudioInput(files.url)

    files = FileServer(make_wav())

    async def run():
        client = await make_client()
        client._ffmpeg = FFmpegPool(1, 1)
        client._config._encoder._path = "missing-ffmpeg"
        connection = await client.connect(GUILD_ID, CHANNEL_ID)

        async with files.run():
            await connection.player.play(RefreshingSource(volume=volume))
            await until(connection.player._player_task.done)

        assert [name for name in client._bot.names() if name.startswith("Audio")] == ["AudioBeginEvent", "AudioEndEvent"]
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def test_stopping_a_silent_livestream(server):
    async def run():
        files = FileServer(make_wav(3.0)[:400_000], ranges=False, length=False)
        stopped = asyncio.Event()
        write_eof = web.StreamResponse.write_eof

        async def wait(response, data=b""):
            await stopped.wait()
            await write_eof(response, data)

        client = await make_client()
        client._ffmpeg = FFmpegPool(1, 1)
        connection = await client.connect(GUILD_ID, CHANNEL_ID)

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(web.StreamResponse, "write_eof", wait)

            async with files.run():
                await connection.player.play(URLAudioSource(files.url, volume=0.5))
                await until(lambda: "AudioBeginEvent" in client._bot.names())
                await asyncio.sleep(0.2)
                assert connection.player._encoders

                await connection.player.stop()
                await until(lambda: not connection.player._encoders)
                stopped.set()
                await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())

    # Every thread is free again
    done = threading.Barrier(5, timeout=5)
    assert len([_threads.submit(done.wait).result for _ in range(4)]) == 4
    done.wait()

def test_threads_end_when_the_bot_stops(monkeypatch):
    errors = []

    def never_answer(coroutine, loop):
        coroutine.close()
        return Future()

    monkeypatch.setattr(remote_module.asyncio, "run_coroutine_threadsafe", never_answer)

    async def run():
        file = RemoteFile(AudioInput("https://example.com"), None)

        def read():
            for _ in range(2):
                try:
                    file.read(1)
                except ValueError as e:
                    errors.append(e)

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        await asyncio.sleep(0.1)
        return thread

    thread = asyncio.run(run())
    thread.join(5)
    assert not thread.is_alive()
    assert len(errors) == 2

def test_livestreams_dont_block_other_audio():
    names = set()

    class Watched(RemoteFile):
        def read(self, size):
            names.add(threading.current_thread().name.rpartition("_")[0])
            return super().read(size)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(transcode_module, "RemoteFile", Watched)

        assert convert_link(FileServer(make_wav(3.0)))[0]
        assert names == {"wave-transcode"}

        assert convert_link(FileServer(make_wav(3.0), ranges=False, length=False))[0]
        assert "wave-live" in names
