"""Tests for `AudioPlayer`, sending to a pretend voice server."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, RTP_HEADER_SIZE, FakeSource, make_client, until
from hikariwave.audio.player import AudioPlaybackState
from hikariwave.event import (
    AudioEndEvent,
    AudioEndReason,
)
from hikariwave.internal.constants import Audio, Opcode
from hikariwave.internal.encrypt import Encrypt
from hikariwave.internal.result import ResultReason
from hikariwave.networking.gateway import VoiceGateway
from hikariwave.networking.server import VoiceServer

import asyncio
import pytest
import struct
import time

SILENCE = b"\xF8\xFF\xFE"


def with_player(server, test, **attributes) -> None:
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        client._bot.events.clear()

        for name, value in attributes.items():
            setattr(connection.player, name, value)

        await test(connection.player, client._bot)
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def decrypt(packet: bytes) -> bytes:
    return Encrypt.decrypt_aead_aes256_gcm_rtpsize(bytes([1] * 32), packet)


def test_every_packet_is_valid(server):
    async def test(player, bot):
        await player.play(FakeSource(10))
        await until(lambda: "AudioEndEvent" in bot.names())

        assert [decrypt(packet) for packet in server.packets] == [
            *(number.to_bytes(4, "big") for number in range(10)), *[SILENCE] * 5,
        ]
        assert len({packet[-4:] for packet in server.packets}) == 15

    with_player(server, test)


def test_counters_use_their_whole_range(server):
    async def test(player, bot):
        await player.play(FakeSource(5))
        await until(lambda: "AudioEndEvent" in bot.names())

        headers = [struct.unpack(">BBHII", packet[:RTP_HEADER_SIZE]) for packet in server.packets]
        assert [header[2] for header in headers[:4]] == [65534, 65535, 0, 1]
        assert [header[3] for header in headers[:3]] == [2**32 - Audio.SAMPLES_PER_FRAME, 0, Audio.SAMPLES_PER_FRAME]
        assert [struct.unpack("<I", packet[-4:])[0] for packet in server.packets[:3]] == [2**32 - 1, 0, 1]

    with_player(server, test, _sequence=65534, _timestamp=2**32 - Audio.SAMPLES_PER_FRAME, _nonce=2**32 - 1)


def test_audio_that_cannot_be_played_is_skipped(server):
    async def test(player, bot):
        await player.add_queue_bulk([FakeSource(0), FakeSource(10)])
        await until(lambda: "AudioEndEvent" in bot.names())
        await until(lambda: player.state is AudioPlaybackState.IDLE)

        assert bot.names() == ["AudioErrorEvent", "AudioBeginEvent", "AudioEndEvent"]
        assert len(player.history) == 1

    with_player(server, test)


def test_previous_while_idle(server):
    async def test(player, bot):
        await player.play(FakeSource(5))
        await until(player._player_task.done)
        await player.previous()
        await until(lambda: bot.names().count("AudioEndEvent") == 2)

    with_player(server, test)


def test_next_skips_the_last_audio(server):
    async def test(player, bot):
        await player.play(FakeSource())
        await until(lambda: server.packets)
        await player.next()
        await until(lambda: player.state is AudioPlaybackState.IDLE)

        assert bot.names() == ["AudioBeginEvent", "AudioEndEvent"]

    with_player(server, test)


@pytest.mark.parametrize("pause", [False, True])
def test_stop_sends_one_end_event(server, pause):
    async def test(player, bot):
        await player.play(FakeSource())
        await until(lambda: "AudioBeginEvent" in bot.names())

        if pause:
            await player.pause()

        await player.stop()
        await player.stop()

        assert bot.names() == ["AudioBeginEvent", "AudioEndEvent"]
        assert player.current is None

    with_player(server, test)


def test_resume_speaks_and_continues_immediately(server):
    async def test(player, bot):
        await player.play(FakeSource())
        await until(lambda: len(server.packets) > 40)
        await player.pause()
        await asyncio.sleep(0.05)

        before = len(server.packets)
        started = time.perf_counter()
        await player.resume()
        await until(lambda: len(server.packets) > before + 5)

        assert time.perf_counter() - started < 0.4

        speaking = [data["speaking"] for opcode, data in server.received if opcode == Opcode.SPEAKING]
        assert [bool(value) for value in speaking] == [True, False, True]

    with_player(server, test)

def test_failed_results_explain_why(server):
    async def test(player, bot):
        for action in (player.next, player.pause, player.resume):
            result = await action()
            assert not result
            assert result.reason is ResultReason.NO_TRACK

        assert await player.play(FakeSource())
        await until(lambda: player.is_playing)
        assert (await player.resume()).reason is ResultReason.PLAYING

        assert await player.pause()
        assert (await player.pause()).reason is ResultReason.PAUSED

    with_player(server, test)

def test_timestamps_include_silence_between_audio(server):
    async def test(player, bot):
        await player.play(FakeSource(5))
        await until(lambda: "AudioEndEvent" in bot.names())
        await asyncio.sleep(0.5)

        await player.play(FakeSource(5))
        await until(lambda: bot.names().count("AudioEndEvent") == 2)

        headers = [struct.unpack(">BBHII", packet[:RTP_HEADER_SIZE]) for packet in server.packets]
        gap = (headers[10][3] - headers[9][3]) / Audio.SAMPLING_RATE

        assert headers[10][2] == headers[9][2] + 1
        assert 0.45 < gap < 1

    with_player(server, test)

def test_player_survives_unexpected_errors(server, monkeypatch):
    async def test(player, bot):
        send = VoiceServer.send
        failures = [RuntimeError("unexpected")]

        async def fail_once(voice, data):
            if failures:
                raise failures.pop()

            await send(voice, data)

        monkeypatch.setattr(VoiceServer, "send", fail_once)

        await player.play(FakeSource())
        await player.add_queue(FakeSource(5))
        await player.wait(queue=True)

        assert [name for name in bot.names() if name.startswith("Audio")] == [
            "AudioBeginEvent", "AudioErrorEvent", "AudioBeginEvent", "AudioEndEvent",
        ]
        assert player.state is AudioPlaybackState.IDLE
        assert not player._encoders

        await player.play(FakeSource())
        await until(lambda: player.is_playing)

    with_player(server, test)

def test_end_events_say_why(server):
    async def test(player, bot):
        async def play_and(action):
            await player.play(FakeSource())
            await until(lambda: player.is_playing)
            await action()
            await until(lambda: not player.is_playing or player.current is not None)

        await player.play(FakeSource(3))
        await player.wait()

        await play_and(player.next)
        await player.wait(queue=True)
        await play_and(lambda: player.play(FakeSource()))
        await until(lambda: bot.names().count("AudioBeginEvent") == 4)
        await player.previous()
        await until(lambda: bot.names().count("AudioBeginEvent") == 5)
        await player.stop()

        assert [event.reason for event in bot.events if isinstance(event, AudioEndEvent)] == [
            AudioEndReason.FINISHED,
            AudioEndReason.SKIPPED,
            AudioEndReason.REPLACED,
            AudioEndReason.SKIPPED,
            AudioEndReason.STOPPED,
        ]

    with_player(server, test)

@pytest.mark.parametrize("skipped", [True, False])
def test_stopping_right_after_audio_still_ends_it(server, skipped):
    async def test(player, bot):
        await player.play(FakeSource(1000 if skipped else 5))
        await until(lambda: player.is_playing)

        if skipped:
            await player.next()

        # The last moment of silence is still being sent
        await until(lambda: player.current is None)
        await player.stop()

        reasons = [event.reason for event in bot.events if isinstance(event, AudioEndEvent)]
        assert reasons == [AudioEndReason.SKIPPED if skipped else AudioEndReason.FINISHED]

    with_player(server, test)


def test_audio_that_never_began_has_no_end(server, monkeypatch):
    set_speaking = VoiceGateway.set_speaking

    async def slow(*args):
        await asyncio.sleep(0.2)
        await set_speaking(*args)

    monkeypatch.setattr(VoiceGateway, "set_speaking", slow)

    async def test(player, bot):
        await player.play(FakeSource())
        await until(lambda: player.is_playing)
        await player.stop()
        assert "AudioEndEvent" not in bot.names()

    with_player(server, test)
