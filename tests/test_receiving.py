"""Tests for receiving voice packets, and for the UDP connection itself."""

from __future__ import annotations

from fakes import CHANNEL_ID, ENCRYPTION_MODE, GUILD_ID, MEMBER_ID, make_client, until
from hikariwave.config import Config
from hikariwave.connection import VoiceConnection
from hikariwave.event import VoiceWarningType
from hikariwave.internal.constants import Audio
from hikariwave.internal.encrypt import Encrypt
from hikariwave.internal.ogg import opus_to_ogg
from hikariwave.networking import server as server_module
from hikariwave.networking.server import RTPStats

import asyncio
import pytest
import struct

SSRC = 99
KEY = bytes([1] * 32)


def make_packet(sequence: int, opus: bytes = b"opus", *, frame: int | None = None) -> bytes:
    timestamp = (sequence if frame is None else frame) * Audio.SAMPLES_PER_FRAME & Audio.BIT_32U
    header = struct.pack(">BBHII", 0x80, 0x78, sequence, timestamp, SSRC)
    return getattr(Encrypt, f"encrypt_{ENCRYPTION_MODE}")(KEY, sequence, header, opus)


def with_receiver(test) -> None:
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        connection.set_config(Config(record=True))
        connection._server._speakers[SSRC] = MEMBER_ID
        client._bot.events.clear()

        voice = connection._server
        watcher = asyncio.create_task(voice._watch_silence())
        await test(voice, client._bot)
        watcher.cancel()
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def events_named(bot, name: str) -> list:
    return [event for event in bot.events if type(event).__name__ == name]


def test_speech_is_recorded(server):
    async def test(voice, bot):
        for sequence in range(1, 4):
            voice._rtp_packet(make_packet(sequence, b"frame%d" % sequence))

        await until(lambda: "MemberSpeechEvent" in bot.names())
        assert bot.names() == ["MemberStartSpeakingEvent", "MemberStopSpeakingEvent", "MemberSpeechEvent"]
        assert bot.events[-1].opus == [b"frame1", b"frame2", b"frame3"]
        assert bot.events[-1].ogg == opus_to_ogg(bot.events[-1].opus)
        assert bot.events[-1].duration == 0.06

        source = bot.events[-1].to_source()
        assert source.duration == 0.06
        assert (await source.resolve()).content == bot.events[-1].ogg

        assert all(event.channel_id == CHANNEL_ID and event.member.id == MEMBER_ID for event in bot.events)

    with_receiver(test)


def test_undecryptable_packets_are_skipped(server):
    async def test(voice, bot):
        voice._rtp_packet(make_packet(1))
        voice._rtp_packet(make_packet(2)[:-6] + b"broken")
        voice._rtp_packet(make_packet(3))
        await until(lambda: "MemberSpeechEvent" in bot.names())
        assert bot.events[-1].opus == [b"opus", Audio.SILENCE, b"opus"]

    with_receiver(test)


def test_long_speech_is_split(server, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_SPEECH_FRAMES", 10)

    async def test(voice, bot):
        for sequence in range(1, 26):
            voice._rtp_packet(make_packet(sequence))

        await until(lambda: len(events_named(bot, "MemberSpeechEvent")) == 3)
        assert [len(event.opus) for event in events_named(bot, "MemberSpeechEvent")] == [10, 10, 5]

    with_receiver(test)


def test_warnings_are_limited(server):
    async def test(voice, bot):
        for sequence in (1, 20):
            voice._rtp_packet(make_packet(sequence))

        await until(lambda: "MemberSpeechEvent" in bot.names())
        warnings = [event.type for event in events_named(bot, "VoiceWarningEvent")]
        assert warnings.count(VoiceWarningType.PACKET_LOSS) == 1

    with_receiver(test)


@pytest.mark.parametrize("sequences,lost", [
    ([1, 2, 3], 0),
    ([1, 2, 4, 3, 5], 0),
    ([1, 2, 2, 3], 0),
    ([1, 2, 5], 2),
    ([65534, 65535, 0, 1], 0),
])
def test_packet_loss(sequences, lost):
    stats = RTPStats()

    for index, sequence in enumerate(sequences):
        stats.update(sequence, index * Audio.SAMPLES_PER_FRAME, index * 0.02)

    assert stats._lost == lost


def test_connection_is_kept_alive(server, monkeypatch):
    monkeypatch.setattr(server_module, "KEEP_ALIVE_INTERVAL", 0.01)

    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        keep_alive = asyncio.create_task(connection._server._keep_alive())
        await until(lambda: len(server.packets) >= 3)
        keep_alive.cancel()

        assert server.packets[:3] == [struct.pack("<II", number, 0) for number in range(3)]
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def test_latency_is_never_negative(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        assert connection.latency is None

        server.socket.say(6, None)
        await until(lambda: connection.latency is not None)
        latency = connection.latency
        assert latency >= 0

        connection._gateway._heartbeat_sent += 60
        assert connection.latency == latency
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())

@pytest.mark.parametrize("packets,expected", [
    pytest.param([(1, 1), (3, 3), (2, 2)], "123", id="late"),
    pytest.param([(2, 2), (1, 1), (3, 3)], "123", id="late-first"),
    pytest.param([(1, 1), (2, 2), (2, 2), (3, 3)], "123", id="repeated"),
    pytest.param([(1, 1), (4, 4)], "1__4", id="lost"),
    pytest.param([(1, 1), (2, 5), (3, 6)], "1___23", id="pause"),
    pytest.param([(1, 1), (2, 5_000), (3, 5_001)], "123", id="wrong-timestamp"),
    pytest.param([(1, 5), (2, 2), (3, 3)], "123", id="older-timestamp"),
    pytest.param([(65534, -1), (0, 1), (65535, 0), (2, 3)], "450_2", id="numbers-start-over"),
])
def test_speech_is_put_together_correctly(server, packets, expected):
    async def test(voice, bot):
        for sequence, frame in packets:
            voice._rtp_packet(make_packet(sequence, str(sequence)[-1].encode(), frame=frame))

        await until(lambda: "MemberSpeechEvent" in bot.names())
        event = bot.events[-1]

        assert "".join("_" if opus == Audio.SILENCE else opus.decode() for opus in event.opus) == expected
        assert event.duration == len(expected) * 0.02

    with_receiver(test)

def test_servers_can_use_the_same_ssrc(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        other = VoiceConnection(client, 10, 20, "", "", "")

        server.socket.say(5, {"user_id": str(MEMBER_ID), "ssrc": SSRC, "speaking": 1})
        await until(lambda: connection._server._speakers)
        other._server._speakers[SSRC] = 60

        connection._server._rtp_packet(make_packet(1))
        other._server._rtp_packet(make_packet(1))
        assert [event.member.id for event in events_named(client._bot, "MemberStartSpeakingEvent")] == [MEMBER_ID]

        await client._bot.send_state(None, user_id=MEMBER_ID)
        assert events_named(client._bot, "MemberLeaveEvent")

        connection._server._rtp_packet(make_packet(2))
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())
