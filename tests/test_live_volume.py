"""Tests for changing the volume of audio that's already playing."""

from __future__ import annotations

from fakes import until
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.audio.source import BufferAudioSource
from hikariwave.audio.transcode import Encoder, VolumeFilter
from hikariwave.config import Config
from hikariwave.internal.ogg import opus_to_ogg
from test_player import decrypt, with_player
from test_transcode import make_wav

import io
import pytest
import shutil
import subprocess

pytestmark = pytest.mark.skipif(
    VolumeFilter is None or shutil.which("ffmpeg") is None, reason="Needs hikari-wave-codec and FFmpeg",
)


def get_loudness(packets) -> float:
    pcm = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "pipe:1"],
        input=opus_to_ogg([decrypt(packet) for packet in packets]), check=True, stdout=subprocess.PIPE,
    ).stdout
    samples = memoryview(pcm).cast("h")
    return max(abs(sample) for sample in samples[len(samples) // 2:]) / 8_000


@pytest.mark.parametrize("before,after", [(None, 0.25), (0.5, 1.0), (0, 1.0), (1.0, 0), (1.0, "-6dB")])
@pytest.mark.parametrize("opus", [False, True])
def test_volume_changes_while_playing(server, before, after, opus):
    async def test(player, bot):
        player.connection.client._ffmpeg = FFmpegPool(1, 1)
        audio = make_wav(3.0)

        if opus:
            audio = opus_to_ogg(Encoder(io.BytesIO(audio)).read(200))

        player.set_volume(1.0 if before is None else before)
        await player.play(BufferAudioSource(audio))
        await until(lambda: len(server.packets) >= 40)
        count = len(server.packets)
        player.set_volume(after)
        await until(lambda: len(server.packets) >= count + 41)

        expected = {None: 1.0, "-6dB": 0.5}
        assert get_loudness(server.packets[:count]) == pytest.approx(expected.get(before, before), abs=0.08)
        assert get_loudness(server.packets[count + 1:count + 41]) == pytest.approx(expected.get(after, after), abs=0.08)
        assert bot.names() == ["AudioBeginEvent"]

    with_player(server, test)


def test_sources_keep_their_own_volume(server):
    async def test(player, bot):
        player.connection.client._ffmpeg = FFmpegPool(1, 1)
        await player.play(BufferAudioSource(make_wav(2.0), volume=0.5))
        await until(lambda: len(server.packets) >= 10)
        player.set_volume(1.0)
        await until(lambda: len(server.packets) >= 60)
        assert player._volume_filter is None

    with_player(server, test)


def test_connection_settings_change_the_volume(server):
    async def test(player, bot):
        player.connection.client._ffmpeg = FFmpegPool(1, 1)
        await player.play(BufferAudioSource(make_wav(2.0)))
        await until(lambda: len(server.packets) >= 10)
        player.connection.set_config(Config(volume=0.5))
        await until(lambda: len(server.packets) >= 60)
        assert get_loudness(server.packets[20:60]) == pytest.approx(0.5, abs=0.08)

    with_player(server, test)
