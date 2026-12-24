"""Tests for playing Opus without converting it. The ones that need FFmpeg are skipped without it."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, make_client, until
from hikariwave.audio import transcode
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.audio.passthrough import pass_through
from hikariwave.audio.source import AudioInput, BufferAudioSource
from hikariwave.internal.demux import (
    OggDemuxer,
    OpusDemuxer,
    packet_duration,
)
from hikariwave.internal.ogg import opus_to_ogg

import asyncio
import pytest
import shutil
import struct
import subprocess

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg isn't installed")

STEREO_20MS = 0xFC
PACKETS = [bytes([STEREO_20MS]) + bytes([number]) * (number * 9 % 1200) for number in range(100)]
OGG = opus_to_ogg(PACKETS)


class FakeStore:
    """Collects frames, up to an optional limit."""

    def __init__(self, limit=None):
        self.frames = []
        self.limit = limit

    async def store_frame(self, frame, generation):
        if len(self.frames) == self.limit:
            return False

        self.frames.append(frame)
        return True


def play(content, *, channels=2, store=None):
    store = store or FakeStore()
    handled = asyncio.run(pass_through(AudioInput(content), None, channels, store, 0))
    return handled, store.frames


def make_audio(path, *options):
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=3", "-ac", "2", *options, str(path),
    ], check=True)


def ffmpeg_packets(path):
    ogg = subprocess.run([
        "ffmpeg", "-loglevel", "error", "-i", str(path), "-vn", "-c", "copy", "-f", "ogg", "pipe:1",
    ], check=True, stdout=subprocess.PIPE).stdout

    return OggDemuxer().feed(ogg)


@pytest.mark.parametrize("size", [1, 7, 1000, len(OGG)])
def test_ogg_can_arrive_in_any_size(size):
    demuxer = OpusDemuxer()
    packets = []

    for start in range(0, len(OGG), size):
        packets += demuxer.feed(OGG[start:start + size])

    assert packets == PACKETS
    assert demuxer.channels == 2


@pytest.mark.parametrize("packet,duration", [
    (b"", 0),
    (b"\xFC", 20),
    (b"\xF8", 20),
    (b"\x08", 20),
    (b"\x18", 60),
    (b"\x78", 20),
    (b"\xE0", 2.5),
    (b"\xF1", 20),
    (b"\xF3\x02", 20),
    (b"\xF3", 0),
])
def test_packet_duration(packet, duration):
    assert packet_duration(packet) == duration


def test_opus_is_stored_as_it_is(tmp_path):
    path = tmp_path / "speech.ogg"
    path.write_bytes(OGG)

    for content in (OGG, bytearray(OGG), memoryview(OGG), str(path)):
        assert play(content) == (True, [*PACKETS, None])


def test_streams_can_follow_each_other():
    assert play(OGG + OGG) == (True, [*PACKETS, *PACKETS, None])


@pytest.mark.parametrize("content", [
    b"",
    b"Og",
    b"RIFF and more",
    b"OggS" + bytes(100),
    b"\x1A\x45\xDF\xA3" + bytes(100),
    opus_to_ogg([]),
    opus_to_ogg([b"\x18"] * 5),
    OGG.replace(b"OpusHead\x01\x02", b"OpusHead\x01\x06"),
    OGG.replace(struct.pack("<IhB", 48000, 0, 0), struct.pack("<IhB", 48000, 256, 0)),
    "missing.ogg",
    "file:missing.ogg",
    "http://127.0.0.1:1/audio.ogg",
])
def test_other_audio_is_left_for_ffmpeg(content):
    assert play(content) == (False, [])


def test_stereo_is_converted_to_mono_by_ffmpeg():
    assert play(OGG, channels=1) == (False, [])


def test_damaged_audio_plays_until_the_damage():
    handled, frames = play(OGG * 5 + b"damaged" * 100)
    assert handled
    assert frames[-1] is None
    assert len(frames) > 100
    assert frames[:-1] == (PACKETS * 5)[:len(frames) - 1]


def test_stops_when_the_audio_is_replaced():
    assert play(OGG, store=FakeStore(limit=10)) == (True, PACKETS[:10])


@pytest.mark.parametrize("settings,expected", [
    ({}, ["AudioBeginEvent", "AudioEndEvent"]),
    ({"volume": 0.5}, ["AudioErrorEvent"]),
    ({"bitrate": "64k"}, ["AudioErrorEvent"]),
    ({"channels": 1}, ["AudioErrorEvent"]),
])
def test_ffmpeg_is_only_used_when_needed(server, monkeypatch, settings, expected):
    monkeypatch.setattr(transcode, "Encoder", None)

    async def run():
        client = await make_client()
        client._ffmpeg = FFmpegPool(1, 1)
        client._config._encoder._path = "missing-ffmpeg"

        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        await connection.player.play(BufferAudioSource(opus_to_ogg(PACKETS[:10]), **settings))
        await until(connection.player._player_task.done)

        assert [name for name in client._bot.names() if name.startswith("Audio")] == expected
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


@needs_ffmpeg
@pytest.mark.parametrize("name,options", [
    ("audio.ogg", ()),
    ("audio.webm", ()),
    ("audio.mkv", ()),
    ("live.webm", ("-live", "1")),
])
def test_matches_ffmpeg(tmp_path, name, options):
    path = tmp_path / name
    make_audio(path, "-c:a", "libopus", *options)

    expected = ffmpeg_packets(path)
    assert len(expected) >= 150
    assert play(str(path)) == (True, [*expected, None])

    demuxer, packets = OpusDemuxer(), []
    for byte in path.read_bytes():
        packets += demuxer.feed(bytes([byte]))

    assert packets == expected


@needs_ffmpeg
@pytest.mark.parametrize("name,options", [
    ("audio.mp3", ()),
    ("vorbis.ogg", ("-c:a", "libvorbis")),
    ("vorbis.webm", ("-c:a", "libvorbis")),
    ("long.webm", ("-c:a", "libopus", "-frame_duration", "60")),
])
def test_formats_that_need_converting(tmp_path, name, options):
    path = tmp_path / name
    make_audio(path, *options)
    assert play(str(path)) == (False, [])
