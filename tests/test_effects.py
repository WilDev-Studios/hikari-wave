"""Tests for sound effects."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, FakeSource, until
from hikariwave.audio import player as player_module
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.audio.player import AudioPlaybackState, Effect
from hikariwave.audio.source import BufferAudioSource
from hikariwave.audio.transcode import VolumeFilter
from hikariwave.event import AudioErrorEvent, AudioOrigin
from hikariwave.internal.constants import Opcode
from hikariwave.internal.result import ResultReason
from test_player import SILENCE, decrypt, with_player

import array
import asyncio
import io
import math
import pytest
import time
import wave

needs_codec = pytest.mark.skipif(VolumeFilter is None, reason="Needs hikari-wave-codec")


class FakeEffect(FakeSource):
    """Numbered like `FakeSource`, but from 1 million."""


class FakeEncoder:
    async def submit(self, source, store) -> None:
        connection = store._connection
        start = 1_000_000 if isinstance(source, FakeEffect) else 0

        async def encode() -> None:
            for number in range(source.frames):
                if not await store.store_frame((start + number).to_bytes(4, "big"), generation):
                    return

            await store.store_frame(None, generation)

        generation = store._generation
        task = connection._client._tasks.create(encode(), name="fake-ffmpeg")
        connection._player._encoders.add(task)
        task.add_done_callback(connection._player._encoders.discard)

    async def stop(self) -> None:
        pass


def with_fake_player(server, test) -> None:
    async def run(player, bot):
        player.connection.client._ffmpeg = FakeEncoder()
        await test(player, bot)

    with_player(server, run)


def get_numbers(server) -> tuple[list[int], list[int]]:
    """Get which frames of the audio and of the effects were sent."""

    numbers = [int.from_bytes(packet, "big") for packet in map(decrypt, server.packets) if packet != SILENCE]
    return [number for number in numbers if number < 1_000_000], [number - 1_000_000 for number in numbers if number >= 1_000_000]


def get_speaking(server) -> list[bool]:
    return [bool(data["speaking"]) for opcode, data in server.received if opcode == Opcode.SPEAKING]


def make_tone(seconds, frequency, amplitude=0.3) -> bytes:
    samples = array.array("h", (
        int(amplitude * 32_767 * math.sin(2 * math.pi * frequency * number / 48_000))
        for number in range(int(seconds * 48_000)) for _ in range(2)
    ))
    file = io.BytesIO()

    with wave.open(file, "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48_000)
        wav.writeframes(samples.tobytes())

    return file.getvalue()


def get_strength(packets, frequency) -> float:
    from hikariwave_codec import decode

    samples = array.array("h", decode([decrypt(packet) for packet in packets], channels=1))
    turn = 2 * math.pi * frequency / 48_000
    real = sum(sample * math.cos(turn * number) for number, sample in enumerate(samples))
    imaginary = sum(sample * math.sin(turn * number) for number, sample in enumerate(samples))
    return 2 * math.hypot(real, imaginary) / len(samples) / 32_767


def test_interrupting_continues_on_the_next_frame(server):
    async def test(player, bot):
        await player.play(FakeSource(60))
        await until(lambda: len(server.packets) >= 20)
        start = time.perf_counter()
        assert await player.play_sfx(FakeEffect(25), Effect.INTERRUPT)
        await until(lambda: get_numbers(server)[1])

        position = player.elapsed
        await asyncio.sleep(0.2)
        assert player.elapsed == position
        assert player.is_playing

        await until(lambda: "AudioEndEvent" in bot.names())
        assert get_numbers(server) == ([*range(60)], [*range(25)])

        # It took as long as both together
        assert time.perf_counter() - start == pytest.approx(65 * 0.02 + 0.1, abs=0.25)
        assert bot.names() == ["AudioBeginEvent", "AudioEndEvent"]
        assert len(player.history) == 1

    with_fake_player(server, test)


def test_plays_without_other_audio(server):
    async def test(player, bot):
        await player.play_sfx(FakeEffect(10), Effect.SOFTEN)
        await until(lambda: get_speaking(server) == [True, False])
        assert [decrypt(packet) for packet in server.packets[-5:]] == [SILENCE] * 5
        assert get_numbers(server) == ([], [*range(10)])
        assert player.state is AudioPlaybackState.IDLE
        assert bot.names() == []

    with_fake_player(server, test)


def test_plays_while_paused(server):
    async def test(player, bot):
        await player.play(FakeSource(40))
        await until(lambda: len(server.packets) >= 10)
        await player.pause()
        await until(lambda: get_speaking(server) == [True, False])
        before = get_numbers(server)[0]

        await player.play_sfx(FakeEffect(10), Effect.INTERRUPT)
        await until(lambda: get_speaking(server) == [True, False, True, False])
        assert get_numbers(server) == (before, [*range(10)])
        assert player.state is AudioPlaybackState.PAUSED

        await player.resume()
        await until(lambda: "AudioEndEvent" in bot.names())
        assert get_numbers(server)[0] == [*range(40)]

    with_fake_player(server, test)


@pytest.mark.parametrize("action", ["pause", "next", "end"])
def test_continues_when_the_audio_does_not(server, action):
    async def test(player, bot):
        await player.play(FakeSource(15 if action == "end" else 1_000))
        await until(lambda: len(server.packets) >= 10)
        await player.play_sfx(FakeEffect(40), Effect.INTERRUPT)
        await until(lambda: len(get_numbers(server)[1]) >= 10)

        if action != "end":
            await getattr(player, action)()

        await until(lambda: len(get_numbers(server)[1]) == 40)
        await until(lambda: get_speaking(server)[-1] is False)
        assert get_numbers(server)[1] == [*range(40)]
        assert get_speaking(server).count(False) == 1

    with_fake_player(server, test)


def test_new_audio_takes_over(server):
    async def test(player, bot):
        await player.play_sfx(FakeEffect(40), Effect.INTERRUPT)
        await until(lambda: len(get_numbers(server)[1]) >= 10)
        await player.play(FakeSource(20))
        await until(lambda: "AudioEndEvent" in bot.names())
        assert get_numbers(server) == ([*range(20)], [*range(40)])

    with_fake_player(server, test)


def test_replaces_the_last_one(server):
    async def test(player, bot):
        await player.play_sfx(FakeEffect(1_000))
        await until(lambda: len(get_numbers(server)[1]) >= 10)
        await player.play_sfx(FakeEffect(10))
        await until(lambda: get_speaking(server)[-1] is False)
        sent = get_numbers(server)[1]
        assert sent[-10:] == [*range(10)]
        assert len(sent) < 30

    with_fake_player(server, test)


def test_stopping_and_disconnecting(server):
    async def test(player, bot):
        await player.play_sfx(FakeEffect(1_000))
        await until(lambda: len(get_numbers(server)[1]) >= 5)
        await player.stop()
        count = len(server.packets)
        await asyncio.sleep(0.1)
        assert len(server.packets) == count

        await player.connection.disconnect()
        result = await player.play_sfx(FakeEffect(10))
        assert result.reason is ResultReason.DISCONNECTED
        await player.connection.client.connect(GUILD_ID, CHANNEL_ID)

    with_fake_player(server, test)


def test_nobody_hears_them_while_muted(server):
    async def test(player, bot):
        player.connection._mute = True
        await player.play_sfx(FakeEffect(10))
        await until(lambda: get_speaking(server) == [True, False])
        assert get_numbers(server) == ([], [])

    with_fake_player(server, test)


def test_damaged_effects(server):
    async def test(player, bot):
        player.connection.client._ffmpeg = FFmpegPool(1, 1)
        await player.play_sfx(BufferAudioSource(b"not audio"))
        await until(lambda: bot.events, timeout=10.0)
        event, = bot.events
        assert isinstance(event, AudioErrorEvent)
        assert event.origin is AudioOrigin.EFFECT
        assert event.error is not None

    with_player(server, test)


def test_refuses_other_types(server):
    async def test(player, bot):
        with pytest.raises(TypeError):
            await player.play_sfx("ding.wav")

        with pytest.raises(TypeError):
            await player.play_sfx(FakeEffect(1), 1)

    with_player(server, test)


def test_interrupts_without_the_codec(server, monkeypatch):
    monkeypatch.setattr(player_module, "VolumeFilter", None)

    async def test(player, bot):
        await player.play(FakeSource(30))
        await until(lambda: len(server.packets) >= 10)
        await player.play_sfx(FakeEffect(10), Effect.SOFTEN)
        await until(lambda: "AudioEndEvent" in bot.names())
        assert get_numbers(server) == ([*range(30)], [*range(10)])

    with_fake_player(server, test)


@needs_codec
@pytest.mark.parametrize("effect,loudness", [(Effect.NONE, 1.0), (Effect.SOFTEN, 0.3)])
@pytest.mark.parametrize("volume", [1.0, 0.05])
def test_plays_over_the_audio(server, effect, loudness, volume):
    async def test(player, bot):
        player.connection.client._ffmpeg = FFmpegPool(1, 1)
        await player.play(BufferAudioSource(make_tone(4.0, 440)))
        await until(lambda: len(server.packets) >= 30)
        await player.play_sfx(BufferAudioSource(make_tone(1.0, 1_000), volume=volume), effect)
        await until(lambda: player._effect is not None)
        start = len(server.packets)
        await until(lambda: player._effect is None)
        end = len(server.packets)
        await until(lambda: len(server.packets) >= end + 50)

        during = server.packets[start + 14:end - 4]
        assert get_strength(during, 440) == pytest.approx(0.3 * loudness, rel=0.1)
        assert get_strength(during, 1_000) == pytest.approx(0.3 * volume, rel=0.1)

        # It's back to normal afterwards, and nothing was skipped
        after = server.packets[end + 15:end + 50]
        assert get_strength(after, 440) == pytest.approx(0.3, rel=0.1)
        assert get_strength(after, 1_000) < 0.002
        assert player.elapsed == pytest.approx(len(server.packets) * 0.02, abs=0.05)

    with_player(server, test)
