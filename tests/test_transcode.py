"""Tests for converting audio with `hikari-wave-codec`, without FFmpeg."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, make_client, until
from hikariwave.audio import transcode as transcode_module
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.audio.source import AudioInput, BufferAudioSource, FileAudioSource
from hikariwave.audio.transcode import transcode

import array
import asyncio
import io
import math
import pytest
import wave

codec = pytest.importorskip("hikariwave_codec")

PLAYED = ["AudioBeginEvent", "AudioEndEvent"]


def make_wav(seconds=0.5):
    file = io.BytesIO()

    with wave.open(file, "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(44_100)
        wav.writeframes(array.array("h", (
            int(8_000 * math.sin(number / 16)) for number in range(int(seconds * 44_100)) for _ in range(2)
        )).tobytes())

    return file.getvalue()


class FakeStore:
    def __init__(self, limit=None):
        self.frames = []
        self.limit = limit

    async def store_frame(self, frame, generation):
        if len(self.frames) == self.limit:
            return False

        self.frames.append(frame)
        return True


def convert(content, *, bitrate="96k", channels=2, volume=1.0, store=None):
    store = store or FakeStore()
    handled = asyncio.run(transcode(AudioInput(content), None, bitrate, channels, volume, store, 0))
    return handled, store.frames


async def play(source):
    client = await make_client()
    client._ffmpeg = FFmpegPool(2, 4)
    client._config._encoder._path = "missing-ffmpeg"
    connection = await client.connect(GUILD_ID, CHANNEL_ID)
    client._bot.events.clear()

    await connection.player.play(source)
    await until(connection.player._player_task.done, timeout=20)
    await client.disconnect(guild_id=GUILD_ID)

    return [name for name in client._bot.names() if name.startswith("Audio")]


def test_plays_without_ffmpeg(server, tmp_path):
    path = tmp_path / "audio.wav"
    path.write_bytes(make_wav())

    assert asyncio.run(play(FileAudioSource(str(path), volume=0.5))) == PLAYED
    assert asyncio.run(play(BufferAudioSource(make_wav(), volume="-6dB", bitrate="64k", channels=1))) == PLAYED

    # Nothing is keeping the file open
    path.unlink()


def test_content_types(tmp_path):
    wav = make_wav()
    path = tmp_path / "audio.wav"
    path.write_bytes(wav)

    handled, expected = convert(wav)
    assert handled
    assert len(expected) == 26
    assert expected[-1] is None

    for content in (bytearray(wav), memoryview(wav), str(path)):
        assert convert(content) == (True, expected)


@pytest.mark.parametrize("first,second", [(1.0, "0dB"), (10 ** -0.5, "-10dB"), (10 ** 0.15, "+3dB")])
def test_volume_in_decibels(first, second):
    assert convert(make_wav(), volume=first) == convert(make_wav(), volume=second)
    assert convert(make_wav(), volume=0.25) != convert(make_wav(), volume=second)


@pytest.mark.parametrize("content", [b"", b"not audio" * 100, "missing.wav", "http://127.0.0.1:1/audio.mp3"])
def test_other_audio_is_left_for_ffmpeg(content):
    assert convert(content) == (False, [])


def test_stops_when_the_audio_is_replaced():
    handled, frames = convert(make_wav(5.0), store=FakeStore(limit=10))
    assert handled
    assert len(frames) == 10


def test_works_without_the_codec(monkeypatch):
    monkeypatch.setattr(transcode_module, "Encoder", None)
    assert convert(make_wav()) == (False, [])
