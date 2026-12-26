"""Tests that configuration options do what they say."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, FakeSource, make_client, until
from hikariwave.audio import ffmpeg as ffmpeg_module
from hikariwave.audio.ffmpeg import FFmpegProcess, FFmpegWorker
from hikariwave.audio.source import AudioSource, BufferAudioSource, URLAudioSource
from hikariwave.config import BufferConfig, BufferMode, Config, EncoderConfig
from hikariwave.internal.result import ResultReason

import asyncio
import pytest


def with_connection(test) -> None:
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        client._bot.events.clear()
        await test(connection, client._bot)
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def test_max_queue(server):
    async def test(connection, _):
        connection.set_config(Config(max_queue=3))
        player = connection.player
        sources = [FakeSource() for _ in range(5)]

        assert (await player.add_queue(sources[0], autoplay=False)).success
        assert (await player.add_queue_bulk(sources[1:], autoplay=False)).reason is ResultReason.FULL_QUEUE
        assert [queued.audio for queued in player.queue] == sources[:3]
        assert (await player.add_queue(sources[4], autoplay=False)).reason is ResultReason.FULL_QUEUE

    with_connection(test)


def test_max_history(server):
    async def test(connection, bot):
        connection.set_config(Config(max_history=2))
        sources = [FakeSource(1) for _ in range(4)]
        await connection.player.add_queue_bulk(sources)
        await until(lambda: bot.names().count("AudioEndEvent") == 4)
        assert list(connection.player.history) == sources[2:]

    with_connection(test)


@pytest.mark.parametrize("source_volume,player_volume,expected", [
    (None, None, "volume=0.7"),
    (None, 0.5, "volume=0.5"),
    (None, 0.0, "volume=0.0"),
    (0.0, 0.5, "volume=0.0"),
    ("-3dB", 0.5, "volume=-3dB"),
])
def test_volume_order(server, monkeypatch, source_volume, player_volume, expected):
    started = []

    async def start(self, args, *, stdin):
        started.extend(args)
        raise OSError("not starting FFmpeg")

    monkeypatch.setattr(FFmpegProcess, "start", start)
    monkeypatch.setattr(ffmpeg_module, "VolumeFilter", None)

    async def test(connection, _):
        connection.set_config(Config(volume=0.7))
        connection.player._volume = player_volume

        source = FakeSource()
        source._content, source._bitrate, source._channels, source._volume = "audio.mp3", None, None, source_volume

        with pytest.raises(OSError):
            await FFmpegWorker(asyncio.Semaphore(1)).encode(source, connection.player._store, 0)

        assert expected in started
        assert "-nostdin" in started
        assert source._volume == source_volume

    with_connection(test)


def test_buffer_changes_apply_to_the_next_audio(server, tmp_path):
    async def test(connection, _):
        player, store = connection.player, connection.player._store
        await player.play(FakeSource())
        await until(lambda: len(server.packets) > 3)

        connection.set_config(Config(buffer=BufferConfig(BufferMode.DISK, duration=2)))
        assert not store._is_disk

        await player.play(FakeSource())
        await until(lambda: len(list(tmp_path.rglob("*.wcf"))) > 3)
        assert store._chunk_frame_limit == 100

        connection.set_config(Config())
        await player.play(FakeSource())
        await until(lambda: not store._is_disk and not list(tmp_path.rglob("*.wcf")))

    with_connection(test)

def test_encoder_settings_can_be_read():
    encoder = EncoderConfig(path="other-ffmpeg")
    assert Config(encoder=encoder).encoder is encoder

def test_config_defaults_and_mistakes():
    Config(buffer=None, encoder=None, max_history=None, max_queue=None)
    assert BufferConfig(BufferMode.DISK).duration == 20

    for mistake in ({"max_total": 0}, {"max_per_core": -1}):
        with pytest.raises(ValueError, match="at least `1`"):
            EncoderConfig(**mistake)

    for mistake in ({"max_total": "8"}, {"path": 5}):
        with pytest.raises(TypeError):
            EncoderConfig(**mistake)


def test_player_volume_is_the_one_in_use(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        assert connection.player.volume == 1.0

        connection.player.set_volume(0.5)
        assert connection.player.volume == 0.5

        connection.player.set_volume(None)
        connection.set_config(Config(volume=0.25))
        assert connection.player.volume == 0.25
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())

def test_objects_print_nicely(server):
    class Custom(AudioSource):
        def __init__(self):
            pass

    assert repr(Custom()) == "Custom(name=None, duration=None)"
    assert repr(BufferAudioSource(b"audio", 5.0, name="Song")) == "BufferAudioSource(name='Song', duration=5.0)"
    assert repr(Config()).startswith("Config(bitrate='96k', buffer=BufferConfig(mode=MEMORY, duration=None), channels=2")

    # Links can be private
    assert "example" not in repr(URLAudioSource("https://example.com/secret"))

    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        assert repr(client) == "VoiceClient(connections=[VoiceConnection(guild_id=1, channel_id=2, state=CONNECTED)])"
        assert repr(connection.player) == "AudioPlayer(state=IDLE, current=None, queued=0)"
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())
