"""Tests for audio sources and the YouTube utilities. Nothing here contacts YouTube."""

from __future__ import annotations

import asyncio
import pytest
import threading
import time

from fakes import CHANNEL_ID, GUILD_ID, make_client
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.audio.source import FileAudioSource, URLAudioSource, YouTubeAudioSource
from hikariwave.audio.source import youtube as youtube_module
from hikariwave.internal.error import SourceError
from hikariwave.utils import youtube as utils_module
from hikariwave.utils.youtube import YouTube, YouTubePartialVideo, YouTubeSearchResult


class FakeYouTube:
    lookups = 0
    running = 0
    most = 0
    lock = threading.Lock()

    def __init__(self, options) -> None:
        self.quick = bool(options.get("extractor_args"))

    def __enter__(self):
        return self

    def __exit__(self, *_) -> None:
        pass

    def extract_info(self, url, _):
        with self.lock:
            FakeYouTube.running += 1
            FakeYouTube.most = max(FakeYouTube.most, FakeYouTube.running)

        time.sleep(0.01)

        with self.lock:
            FakeYouTube.running -= 1

        FakeYouTube.lookups += 1
        return {"title": url, "duration": 1, "url": "https://media"}


@pytest.fixture(autouse=True)
def _fake_youtube(monkeypatch):
    FakeYouTube.lookups = 0
    FakeYouTube.most = 0
    monkeypatch.setattr(youtube_module, "YT", FakeYouTube)


def test_metadata_lookups_are_limited():
    async def run():
        sources = [YouTubeAudioSource(f"https://youtu.be/{number}") for number in range(30)]
        metadata = await asyncio.gather(*(source.resolve_metadata() for source in sources))

        assert [data["title"] for data in metadata] == [source.url_youtube for source in sources]
        assert FakeYouTube.most <= youtube_module.MAX_METADATA_LOOKUPS

    # The limit has to work again on another event loop
    asyncio.run(run())
    asyncio.run(run())


def test_youtube_sources_are_compared_by_url():
    async def run():
        first, same, other = (YouTubeAudioSource(f"https://youtu.be/{video}") for video in "aab")
        before = hash(first)
        first._content = "resolved"

        assert first == same
        assert first != other
        assert hash(first) == hash(same) == before

        await asyncio.gather(*(source.resolve_metadata() for source in (first, same, other)))

    asyncio.run(run())


@pytest.mark.parametrize("url", ["https://example.com/a.mp3", "HTTP://example.com/a.mp3"])
def test_web_addresses_are_accepted(url):
    assert URLAudioSource(url).url == url


@pytest.mark.parametrize("url", [
    "/etc/passwd", "C:\\Windows\\win.ini", "file:///etc/passwd", "concat:a|b", "pipe:0", "https://", "example.com/a.mp3",
])
def test_other_addresses_are_rejected(url):
    with pytest.raises(ValueError):
        URLAudioSource(url)


def test_search_results_with_missing_details():
    result = YouTubeSearchResult("query", {"entries": [
        None,
        {"url": "a", "title": "a", "age_limit": None, "thumbnails": [{"url": "x", "height": None, "width": None}]},
        {"url": "b", "title": "b", "thumbnails": None},
        {"url": "c", "title": "c", "age_limit": 18},
    ]})

    assert [video.title for video in result.videos] == ["a", "b"]
    assert YouTubeSearchResult("query", {"entries": None}).videos == []

def test_youtube_is_optional(monkeypatch):
    monkeypatch.setattr(youtube_module, "YT", None)

    async def run():
        with pytest.raises(ImportError, match=r"hikari-wave\[youtube\]"):
            YouTubeAudioSource("https://youtu.be/a")

        with pytest.raises(ImportError, match=r"hikari-wave\[youtube\]"):
            await YouTube.search("query")

    asyncio.run(run())

def test_youtube_is_only_contacted_when_needed():
    source = YouTubeAudioSource("https://youtu.be/a")
    assert FakeYouTube.lookups == 0
    assert source.duration is None

    asyncio.run(source.resolve_media())
    assert FakeYouTube.lookups == 1
    assert source.duration == 1

    metadata = asyncio.run(source.resolve_metadata())
    assert FakeYouTube.lookups == 1
    assert metadata["title"] == "https://youtu.be/a"

def test_youtube_link_is_used_once_available(monkeypatch):
    available_at = time.time() + 0.3
    extract_info = FakeYouTube.extract_info
    monkeypatch.setattr(FakeYouTube, "extract_info", lambda *args: {
        **extract_info(*args), "available_at": available_at,
    })

    audio = asyncio.run(YouTubeAudioSource("https://youtu.be/a").resolve())
    assert audio.content == "https://media"
    assert time.time() >= available_at

@pytest.mark.parametrize("quick,expected", [
    ({"url": "quick"}, "quick"),
    ({"url": "quick", "vcodec": "none", "protocol": "https"}, "quick"),
    ({"url": "video", "vcodec": "avc1"}, "slow"),
    ({"url": "playlist", "vcodec": "none", "protocol": "m3u8_native"}, "slow"),
    ({"url": "quick", "vcodec": "avc1", "protocol": "m3u8_native", "is_live": True}, "quick"),
    (RuntimeError("unavailable"), "slow"),
])
def test_youtube_is_asked_the_quick_way_first(monkeypatch, quick, expected):
    lookups = []

    def extract_info(self, url, _):
        lookups.append(self.quick)

        if not self.quick:
            return {"url": "slow"}

        if isinstance(quick, Exception):
            raise quick

        return quick

    monkeypatch.setattr(FakeYouTube, "extract_info", extract_info)

    async def run():
        source = YouTubeAudioSource("https://youtu.be/a")
        assert (await source.resolve()).content == expected
        assert lookups == ([True] if expected == "quick" else [True, False])

        # Refused right away
        lookups.clear()
        assert (await source.resolve(refresh=True)).content == "slow"
        assert lookups == [False]

        # Expired much later
        lookups.clear()
        source._resolved_at -= 3600
        assert (await source.resolve(refresh=True)).content == expected
        assert lookups[0]

    asyncio.run(run())


def test_missing_deno_is_logged_once(caplog, monkeypatch):
    monkeypatch.setattr(youtube_module._Logger, "warned", False)

    for _ in range(2):
        youtube_module._Logger().warning("No supported JavaScript runtime could be found.")
        youtube_module._Logger().warning("Something else")

    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "Deno" in warnings[0].message

@pytest.mark.parametrize("available,expected", [
    (["opus", "aac", "surround"], "opus"),
    (["aac", "surround"], "aac"),
    (["surround"], "surround"),
    (["dubbed opus", "aac"], "aac"),
])
def test_stereo_opus_is_preferred(available, expected):
    yt_dlp = pytest.importorskip("yt_dlp")

    formats = {
        "opus": {"acodec": "opus", "audio_channels": 2, "abr": 140},
        "aac": {"acodec": "mp4a.40.2", "audio_channels": 2, "abr": 256},
        "surround": {"acodec": "ec-3", "audio_channels": 6, "abr": 384},
        "dubbed opus": {"acodec": "opus", "audio_channels": 2, "abr": 140, "language_preference": -1},
    }

    with yt_dlp.YoutubeDL({"quiet": True, **youtube_module.FORMAT_OPTIONS}) as ydl:
        info = ydl.process_ie_result({
            "id": "id", "title": "title", "extractor": "test", "extractor_key": "Test", "formats": [
                {"language_preference": 10, **formats[name], "format_id": name, "url": f"https://media/{name}", "vcodec": "none"}
                for name in available
            ],
        }, download=False)

    assert info["url"] == f"https://media/{expected}"

def test_livestreams_use_the_smallest_video():
    yt_dlp = pytest.importorskip("yt_dlp")

    with yt_dlp.YoutubeDL({"quiet": True, **youtube_module.FORMAT_OPTIONS}) as ydl:
        info = ydl.process_ie_result({
            "id": "id", "title": "title", "extractor": "test", "extractor_key": "Test", "is_live": True, "formats": [
                {
                    "format_id": str(height), "url": f"https://media/{height}", "vcodec": "avc1", "acodec": acodec,
                    "height": height, "protocol": "m3u8_native", "ext": "mp4",
                }
                for height, acodec in ((144, "mp4a.40.5"), (240, "mp4a.40.5"), (360, "mp4a.40.2"), (1080, "mp4a.40.2"))
            ],
        }, download=False)

    assert info["url"] == "https://media/360"

@pytest.mark.parametrize("name", ["resolve_media", "resolve_metadata"])
def test_cancelling_one_lookup_keeps_the_others(monkeypatch, name):
    lookups = []

    def extract_info(*_):
        lookups.append(1)
        time.sleep(0.2)
        return {"url": "https://media", "title": "Song"}

    monkeypatch.setattr(FakeYouTube, "extract_info", extract_info)

    async def run():
        source = YouTubeAudioSource("https://youtu.be/a")
        first, second = (asyncio.create_task(getattr(source, name)()) for _ in range(2))
        await asyncio.sleep(0.05)

        first.cancel()
        assert await second
        assert first.cancelled()
        assert len(lookups) == 1

    asyncio.run(run())

@pytest.mark.parametrize("message,expected", [
    ("ERROR: [youtube] dQw4w9WgXcQ: Private video", "Private video"),
    ("\x1b[0;31mERROR:\x1b[0m [youtube] a-b_c: Video unavailable", "Video unavailable"),
    ("ERROR: Unsupported URL; please report this issue on https://github.com", "Unsupported URL"),
    ("", "ValueError"),
])
def test_youtube_errors_are_readable(server, caplog, monkeypatch, message, expected):
    def extract_info(*_):
        raise ValueError(message)

    monkeypatch.setattr(FakeYouTube, "extract_info", extract_info)
    monkeypatch.setattr(utils_module, "YT", FakeYouTube)

    async def run():
        for lookup in (YouTubeAudioSource("a").resolve_metadata(), YouTubeAudioSource("a").resolve(), YouTube.search("a")):
            with pytest.raises(SourceError) as error:
                await lookup

            assert str(error.value) == expected

        client = await make_client()
        client._ffmpeg = FFmpegPool(1, 1)
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        await connection.player.play(YouTubeAudioSource("a", name="Song"))
        await connection.player.wait()

        assert [record.getMessage() for record in caplog.records] == [f"Skipping `Song`: {expected}"]
        assert not caplog.records[0].exc_info
        assert isinstance(client._bot.events[-1].error, SourceError)
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())

def test_files_can_be_paths(tmp_path):
    path = tmp_path / "song.mp3"
    path.write_bytes(b"audio")
    assert FileAudioSource(path) == FileAudioSource(str(path))
    assert FileAudioSource(path).filepath == str(path)

    with pytest.raises(FileNotFoundError):
        FileAudioSource(tmp_path / "missing.mp3")

    with pytest.raises(TypeError, match="filepath must be `str`, not `int`"):
        FileAudioSource(5)

def test_youtube_details_are_easy_to_get(server, monkeypatch):
    info = {"url": "file.mp3", "title": "Title", "channel": "Channel", "thumbnails": [{"url": "small"}, {"url": "big"}]}
    monkeypatch.setattr(FakeYouTube, "extract_info", lambda *_: info)

    async def run():
        source = YouTubeAudioSource("https://youtu.be/a")
        assert (source.name, source.title, source.channel, source.thumbnail) == (None, None, None, None)

        await source.resolve_metadata()
        assert (source.name, source.title, source.channel, source.thumbnail) == ("Title", "Title", "Channel", "big")
        assert YouTubeAudioSource("https://youtu.be/a", name="Name").name == "Name"

        video = YouTubePartialVideo({"url": "https://youtu.be/b", "title": "Video", "duration": 5.0})
        assert video.to_source() == YouTubeAudioSource("https://youtu.be/b")
        assert (video.to_source().name, video.to_source().duration) == ("Video", 5.0)

        # Playing it is enough to get its events
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        client._ffmpeg = FFmpegPool(1, 1)
        await connection.player.play(YouTubeAudioSource("https://youtu.be/a"))
        await connection.player.wait()

        assert {"AudioMediaEvent", "AudioMetadataEvent"} <= set(client._bot.names())
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())
