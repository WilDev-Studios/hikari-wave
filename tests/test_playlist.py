"""Tests for playing livestreams and playlists, using a small web server on this computer."""

from __future__ import annotations

from aiohttp import ClientSession, web
from contextlib import asynccontextmanager
from hikariwave.audio.source import AudioInput
from hikariwave.audio.transcode import transcode
from hikariwave.internal import playlist as playlist_module
from hikariwave.internal.download import DownloadRefusedError
from hikariwave.internal.mpegts import TSDemuxer
from hikariwave.internal.playlist import _fetch, _find_variant, is_playlist
from test_transcode import FakeStore, make_wav

import asyncio
import pytest
import shutil
import subprocess

pytest.importorskip("hikariwave_codec")
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg isn't installed")

VIDEO = ("-f", "lavfi", "-i", "testsrc=duration=12:size=128x72:rate=10", "-c:v", "mpeg4", "-g", "10")
TS = ("-hls_segment_type", "mpegts")


@pytest.fixture(autouse=True)
def _no_delays(monkeypatch):
    monkeypatch.setattr(playlist_module, "RETRY_DELAY", 0.01)


def make_stream(folder, *options):
    """Create a playlist with 12 parts, each containing one second."""

    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=12", *options, "-ac", "2",
        "-f", "hls", "-hls_time", "1", "-hls_list_size", "0", "-hls_playlist_type", "vod", str(folder / "list.m3u8"),
    ], check=True)


class PlaylistServer:
    """Serves a folder, optionally pretending that its playlist is live."""

    def __init__(self, folder, *, live=False, missing=(), refuse=()):
        self.folder = folder
        self.live = live
        self.missing = missing
        self.refuse = refuse
        self.updates = 0
        self.requests = []
        self.url = None

    def get_live(self):
        lines = (self.folder / "list.m3u8").read_text().splitlines()
        start = next(number for number, line in enumerate(lines) if line.startswith("#EXTINF"))
        parts = [lines[number:number + 2] for number in range(start, len(lines) - 1, 2)]
        end = min(4 + self.updates, len(parts))
        first = max(0, end - 4)
        self.updates += 1

        return "\n".join([
            *(line for line in lines[:start] if "SEQUENCE" not in line and "PLAYLIST-TYPE" not in line),
            f"#EXT-X-MEDIA-SEQUENCE:{100 + first}",
            *(line for part in parts[first:end] for line in part),
            *(["#EXT-X-ENDLIST"] if end == len(parts) else []),
        ])

    async def handle(self, request):
        name = request.match_info["name"]
        self.requests.append(name)

        if name in self.missing or request.path.startswith(self.refuse or "?"):
            return web.Response(status=404 if name in self.missing else 403)

        if self.live and name == "list.m3u8":
            return web.Response(text=self.get_live())

        return web.FileResponse(self.folder / name)

    @asynccontextmanager
    async def run(self):
        app = web.Application()
        app.router.add_get("/{link}/{name}", self.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self.url = f"http://127.0.0.1:{runner.addresses[0][1]}/first/"

        try:
            yield self
        finally:
            await runner.cleanup()


def play(files, name="list.m3u8"):
    async def run():
        async def renew():
            return AudioInput(files.url.replace("first", "second") + name)

        store = FakeStore()

        async with files.run():
            handled = await transcode(AudioInput(files.url + name), renew, "96k", 2, 0.5, store, 0)

        return handled, len(store.frames) - 1 if handled else 0

    return asyncio.run(run())


@needs_ffmpeg
@pytest.mark.parametrize("options", [
    (*TS, "-c:a", "aac"),
    (*VIDEO, *TS, "-c:a", "aac"),
    (*VIDEO, *TS, "-c:a", "mp3", "-ar", "44100"),
    ("-hls_segment_type", "fmp4", "-c:a", "aac"),
])
def test_finished_streams(tmp_path, options):
    make_stream(tmp_path, *options)
    handled, frames = play(PlaylistServer(tmp_path))
    assert handled
    assert frames == pytest.approx(600, abs=12)


@needs_ffmpeg
def test_audio_without_a_container(tmp_path):
    make_stream(tmp_path, *TS, "-c:a", "aac")
    tag = b"ID3\x04\x00\x00\x00\x00\x00\x05" + bytes(5)

    for path in tmp_path.glob("*.ts"):
        path.write_bytes(tag + TSDemuxer().feed(path.read_bytes()))

    handled, frames = play(PlaylistServer(tmp_path))
    assert handled
    assert frames == pytest.approx(600, abs=12)


@needs_ffmpeg
def test_livestream(tmp_path):
    make_stream(tmp_path, *VIDEO, *TS, "-c:a", "aac")
    files = PlaylistServer(tmp_path, live=True)
    handled, frames = play(files)

    # Starts close to what's live, and never misses a part or plays one twice
    parts = [name for name in files.requests if name.endswith(".ts")]
    assert parts == [f"list{number}.ts" for number in range(2, 12)]
    assert handled
    assert frames == pytest.approx(500, abs=12)


@needs_ffmpeg
def test_missing_part_is_skipped(tmp_path):
    make_stream(tmp_path, *TS, "-c:a", "aac")
    handled, frames = play(PlaylistServer(tmp_path, live=True, missing=("list5.ts",)))
    assert handled
    assert frames == pytest.approx(450, abs=12)


@needs_ffmpeg
def test_refused_link_is_replaced(tmp_path):
    make_stream(tmp_path, *TS, "-c:a", "aac")
    files = PlaylistServer(tmp_path, live=True)
    serve = files.handle

    async def handle(request):
        if request.match_info["name"] == "list5.ts":
            files.refuse = "/first"

        return await serve(request)

    files.handle = handle
    handled, frames = play(files)
    assert handled
    assert frames == pytest.approx(500, abs=12)


@pytest.mark.parametrize("path,expected", [
    ("/ip/1%2c2/a%7Eb%3D/list.m3u8", "/ip/1%2c2/a%7Eb%3D/list.m3u8"),
    ("/my radio/é.m3u8", "/my%20radio/%C3%A9.m3u8"),
])
def test_links_are_not_rewritten(path, expected):
    async def run():
        requests = []

        async def handle(request):
            requests.append(request.raw_path)
            return web.Response(text="audio")

        app = web.Application()
        app.router.add_get("/{path:.*}", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()

        try:
            async with ClientSession() as session:
                data, url = await _fetch(session, f"http://127.0.0.1:{runner.addresses[0][1]}{path}", None)
        finally:
            await runner.cleanup()

        assert data == b"audio"
        assert requests == [expected]
        assert url.endswith(expected)

    asyncio.run(run())


@needs_ffmpeg
def test_refused_stream_is_given_up_quickly(tmp_path):
    make_stream(tmp_path, *TS, "-c:a", "aac")
    files = PlaylistServer(tmp_path, live=True, missing=[f"list{number}.ts" for number in range(12)])
    assert play(files) == (False, 0)
    assert sum(name.endswith(".ts") for name in files.requests) == 3


@needs_ffmpeg
def test_stream_with_versions(tmp_path):
    make_stream(tmp_path, *VIDEO, *TS, "-c:a", "aac")
    (tmp_path / "main.m3u8").write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000\nlist.m3u8\n")
    handled, frames = play(PlaylistServer(tmp_path), "main.m3u8")
    assert handled
    assert frames == pytest.approx(600, abs=12)


@pytest.mark.parametrize("name,text", [
    ("radio.m3u", "http://{host}/first/audio.wav\n"),
    ("radio.m3u", "#EXTM3U\n#EXTINF:-1,Radio\nhttp://{host}/first/audio.wav\n"),
    ("radio.pls", "[playlist]\nNumberOfEntries=1\nFile1=http://{host}/first/audio.wav\nTitle1=Radio\n"),
])
def test_radio_playlists(tmp_path, name, text):
    (tmp_path / "audio.wav").write_bytes(make_wav(2.0))
    files = PlaylistServer(tmp_path)
    serve = files.handle

    async def handle(request):
        (tmp_path / name).write_text(text.format(host=request.host))
        return await serve(request)

    files.handle = handle
    assert play(files, name) == (True, 100)


@pytest.mark.parametrize("text", [
    "#EXTM3U\n",
    "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-ENDLIST\n",
    "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-KEY:METHOD=AES-128,URI=\"key\"\npart.ts\n#EXT-X-ENDLIST\n",
])
def test_unusable_playlists_are_left_for_ffmpeg(tmp_path, text):
    (tmp_path / "list.m3u8").write_text(text)
    assert play(PlaylistServer(tmp_path)) == (False, 0)


def test_refused_playlist_needs_a_new_link(tmp_path):
    (tmp_path / "list.m3u8").write_text("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmissing.m3u8\n")

    with pytest.raises(DownloadRefusedError):
        play(PlaylistServer(tmp_path))


def test_choosing_a_version():
    def find(*versions, extra=""):
        return _find_variant("#EXTM3U\n" + extra + "".join(
            f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},CODECS="{codecs}"\n{name}.m3u8\n'
            for name, bandwidth, codecs in versions
        ), "https://example.com/live/main.m3u8")

    low, medium, high = ("low", 1, "avc1,mp4a.40.5"), ("medium", 2, "avc1,mp4a.40.2"), ("high", 3, "avc1,mp4a.40.2")
    assert find(high, low, medium) == "https://example.com/live/medium.m3u8"
    assert find(low) == "https://example.com/live/low.m3u8"
    assert find() is None

    audio = '#EXT-X-MEDIA:TYPE=AUDIO,URI="other.m3u8"\n#EXT-X-MEDIA:TYPE=AUDIO,DEFAULT=YES,URI="/audio.m3u8"\n'
    assert find(high, extra=audio) == "https://example.com/audio.m3u8"


@pytest.mark.parametrize("data,expected", [
    (b"#EXTM3U\n", True), (b"\xEF\xBB\xBF#EXTM3U", True), (b"[playlist]", True), (b"\nhttp://example.com", True),
    (b"", False), (b"RIFF", False), (b"ID3", False), (b"<html>", False),
])
def test_is_playlist(data, expected):
    assert is_playlist(data) is expected
