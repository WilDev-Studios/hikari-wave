"""Tests for audio sources and the YouTube utilities. Nothing here contacts YouTube."""

from __future__ import annotations

import asyncio
import pytest
import threading
import time

from hikariwave.audio.source import URLAudioSource, YouTubeAudioSource
from hikariwave.audio.source import youtube as youtube_module
from hikariwave.utils.youtube import YouTube, YouTubeSearchResult


class FakeYouTube:
    lookups = 0
    running = 0
    most = 0
    lock = threading.Lock()

    def __init__(self, _) -> None:
        pass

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
