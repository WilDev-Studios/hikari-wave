"""Tests for connecting, disconnecting, recovering and moving."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, MEMBER_ID, OTHER_CHANNEL_ID, FakeBot, FakeSocket, FakeSource, make_client, make_state, until
from hikariwave.client import VoiceClient
from hikariwave.config import Config
from hikariwave.internal.constants import Opcode
from hikariwave.internal.error import ClientError, GatewayError
from hikariwave.networking.server import VoiceServer
from types import SimpleNamespace

import asyncio
import fakes
import hikari
import pytest
import struct
import traceback

REAL_VOICE_SERVER_CONNECT = VoiceServer.connect


async def start_playing(server):
    client = await make_client()
    connection = await client.connect(GUILD_ID, CHANNEL_ID)
    await connection.player.play(FakeSource())
    await until(lambda: len(server.packets) > 3)

    client._bot.requested.clear()
    return client, connection


async def assert_still_playing(server) -> None:
    before = len(server.packets)
    await until(lambda: len(server.packets) > before + 3)


def assert_cleaned_up(client) -> None:
    assert not client.connections
    assert not client._connectionsr
    assert not client._connecting
    assert not client._cache._channels
    assert not client._tasks._tasks


def test_connect_and_disconnect(server):
    async def run():
        client, _ = await start_playing(server)
        await client.disconnect(guild_id=GUILD_ID)
        await asyncio.sleep(0.01)

        assert client._bot.requested == [None]
        assert client._bot.names() == ["BotJoinEvent", "AudioBeginEvent", "AudioEndEvent", "BotLeaveEvent"]
        assert_cleaned_up(client)

        sent = len(server.packets)
        await asyncio.sleep(0.1)
        assert len(server.packets) == sent

    asyncio.run(run())


def test_failed_connection_leaves_the_channel(server):
    async def run():
        server.online = False
        client = await make_client()

        with pytest.raises(GatewayError):
            await client.connect(GUILD_ID, CHANNEL_ID)

        await asyncio.sleep(0.01)
        assert client._bot.requested == [CHANNEL_ID, None]
        assert_cleaned_up(client)

        server.online = True
        await client.connect(GUILD_ID, CHANNEL_ID)
        await client.disconnect(channel_id=CHANNEL_ID)

    asyncio.run(run())


@pytest.mark.parametrize("target", [{"guild_id": GUILD_ID}, {"channel_id": CHANNEL_ID}])
def test_disconnect_cancels_a_connection_in_progress(server, target):
    async def run():
        server.ready = False
        client = await make_client()
        connecting = asyncio.create_task(client.connect(GUILD_ID, CHANNEL_ID))
        await until(lambda: server.count(Opcode.IDENTIFY))

        await client.disconnect(**target)

        with pytest.raises(ClientError):
            await connecting

        await asyncio.sleep(0.01)
        assert client._bot.requested == [CHANNEL_ID, None]
        assert_cleaned_up(client)

    asyncio.run(run())


def test_cancelling_connect_stays_a_cancellation(server):
    async def run():
        server.ready = False
        client = await make_client()
        connecting = asyncio.create_task(client.connect(GUILD_ID, CHANNEL_ID))
        await until(lambda: server.count(Opcode.IDENTIFY))

        connecting.cancel()

        with pytest.raises(asyncio.CancelledError):
            await connecting

        await asyncio.sleep(0.01)
        assert_cleaned_up(client)

    asyncio.run(run())


def test_overlapping_connect_is_rejected(server):
    async def run():
        client = await make_client()
        first = asyncio.create_task(client.connect(GUILD_ID, CHANNEL_ID))
        await asyncio.sleep(0)

        with pytest.raises(ClientError):
            await client.connect(GUILD_ID, OTHER_CHANNEL_ID)

        assert (await first).channel_id == CHANNEL_ID
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def test_dropped_connection_resumes(server):
    async def run():
        client, _ = await start_playing(server)
        server.socket.drop()

        await until(lambda: "VoiceReconnectEvent" in client._bot.names())
        await assert_still_playing(server)

        assert server.count(Opcode.RESUME) == 1
        assert server.count(Opcode.IDENTIFY) == 1
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def test_refused_resume_starts_a_new_session(server):
    async def run():
        server.resumable = False
        client, _ = await start_playing(server)
        server.socket.drop()

        await until(lambda: "VoiceReconnectEvent" in client._bot.names())
        await assert_still_playing(server)

        assert server.count(Opcode.IDENTIFY) == 2
        assert client._bot.requested == [CHANNEL_ID]
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


def test_unrecoverable_connection_leaves(server, monkeypatch):
    async def run():
        client, _ = await start_playing(server)

        sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", lambda delay, *args: sleep(min(delay, 0.01), *args))

        server.online = False
        server.socket.drop()

        await until(lambda: "BotLeaveEvent" in client._bot.names())
        await sleep(0.01)
        assert client._bot.requested[-1] is None
        assert_cleaned_up(client)

    asyncio.run(run())


@pytest.mark.parametrize("closed_first", [False, True])
def test_being_moved_keeps_playing(server, closed_first):
    async def run():
        client, connection = await start_playing(server)
        socket = server.socket

        if closed_first:
            socket.drop(4014)
            await asyncio.sleep(0.02)

        await client._bot.send_state(OTHER_CHANNEL_ID)
        await client._bot.send_server("wss://moved")

        if not closed_first:
            socket.drop(4014)

        await until(lambda: "VoiceReconnectEvent" in client._bot.names())
        await assert_still_playing(server)

        assert server.urls[-1].startswith("wss://moved")
        assert connection.channel_id == OTHER_CHANNEL_ID
        assert client.get_connection(channel_id=OTHER_CHANNEL_ID) is connection
        assert client._bot.requested == []

        moves = [event for event in client._bot.events if type(event).__name__ == "BotMoveEvent"]
        assert [(move.old_channel_id, move.channel_id) for move in moves] == [(CHANNEL_ID, OTHER_CHANNEL_ID)]

        await client.disconnect(channel_id=OTHER_CHANNEL_ID)
        await asyncio.sleep(0.01)
        assert_cleaned_up(client)

    asyncio.run(run())


def test_being_kicked_cleans_up(server):
    async def run():
        client, _ = await start_playing(server)
        server.socket.drop(4014)
        await client._bot.send_state(None)
        await asyncio.sleep(0.01)

        assert client._bot.requested == []
        assert client._bot.names()[-1] == "BotLeaveEvent"
        assert_cleaned_up(client)

    asyncio.run(run())


@pytest.mark.parametrize("shard_connected", [True, False])
def test_stopping_the_bot_closes_cleanly(server, shard_connected):
    async def run():
        client, _ = await start_playing(server)
        client._bot.shard_connected = shard_connected
        await client._bot.fire(hikari.StoppingEvent)
        server.socket.drop()
        await asyncio.sleep(0.05)

        assert client._bot.requested == ([None] if shard_connected else [])
        assert server.count(Opcode.RESUME) == 0
        assert_cleaned_up(client)

    asyncio.run(run())


def test_stopping_the_bot_cancels_a_connection_in_progress(server):
    async def run():
        server.ready = False
        client = await make_client()
        connecting = asyncio.create_task(client.connect(GUILD_ID, CHANNEL_ID))
        await until(lambda: server.count(Opcode.IDENTIFY))
        await client._bot.fire(hikari.StoppingEvent)

        with pytest.raises(ClientError):
            await connecting

        await asyncio.sleep(0.01)
        assert_cleaned_up(client)

    asyncio.run(run())


def test_starting_only_clears_this_bots_cache(tmp_path):
    ours = tmp_path / "wavecache" / "7" / "1" / "1.wcf"
    theirs = tmp_path / "wavecache" / "8" / "1" / "1.wcf"

    for path in (ours, theirs):
        path.parent.mkdir(parents=True)
        path.touch()

    asyncio.run(make_client())
    assert not ours.exists()
    assert theirs.exists()


def test_ip_discovery_survives_packet_loss():
    """This uses real UDP sockets, but only on this computer."""

    class Discovery(asyncio.DatagramProtocol):
        requests = 0

        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, _, address):
            Discovery.requests += 1

            if Discovery.requests > 1:
                self.transport.sendto(
                    struct.pack("!HHI", 2, 70, 1) + b"1.2.3.4".ljust(64, b"\0") + struct.pack("!H", 1234), address,
                )

    async def run():
        client = await make_client()
        voice = VoiceServer(SimpleNamespace(
            _client=client, _config=client._config, _channel_id=CHANNEL_ID, _guild_id=GUILD_ID,
        ))

        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            Discovery, local_addr=("127.0.0.1", 0),
        )
        port = transport.get_extra_info("sockname")[1]

        assert await REAL_VOICE_SERVER_CONNECT(voice, "127.0.0.1", port, 1) == ("1.2.3.4", 1234)
        assert Discovery.requests == 2

        await voice.disconnect()
        transport.close()

    asyncio.run(run())


def test_member_events_in_channels_without_the_bot():
    async def run():
        client = await make_client()
        bot = client._bot
        previous = None

        async def update(channel_id, **flags):
            nonlocal previous
            state = make_state(MEMBER_ID, channel_id, **flags)
            await bot.fire(hikari.VoiceStateUpdateEvent, SimpleNamespace(
                guild_id=GUILD_ID, old_state=previous, state=state,
            ))
            previous = state if channel_id else None

        await update(CHANNEL_ID)
        await update(CHANNEL_ID, mute=True)
        await update(CHANNEL_ID, mute=True, deaf=True)
        await update(OTHER_CHANNEL_ID, mute=True, deaf=True)
        await update(None)

        assert bot.names() == [
            "MemberJoinEvent", "MemberMuteEvent", "MemberDeafEvent", "MemberMoveEvent", "MemberLeaveEvent",
        ]

    asyncio.run(run())

def test_unknown_guilds_and_channels(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)

        assert client.get_connection(guild_id=GUILD_ID) is connection
        assert client.get_connection(guild_id=999) is None
        assert client.get_connection(channel_id=999) is None

        for unknown in ({"guild_id": 999}, {"channel_id": 999}):
            with pytest.raises(ClientError):
                await client.disconnect(**unknown)

        for unknown in ({"guild_id": 999}, {"old_channel_id": 999}):
            with pytest.raises(ClientError):
                await client.move(OTHER_CHANNEL_ID, **unknown)

        assert (await client.move(OTHER_CHANNEL_ID, guild_id=int(GUILD_ID))).channel_id == OTHER_CHANNEL_ID
        await client.disconnect(guild_id=int(GUILD_ID))

    asyncio.run(run())

@pytest.mark.parametrize("record,deaf,expected", [
    (False, None, True),
    (True, None, False),
    (False, False, False),
])
@pytest.mark.filterwarnings("ignore:Voice client set to record:RuntimeWarning")
def test_only_deafened_when_not_recording(server, record, deaf, expected):
    async def run():
        client = await make_client()
        client._config = Config(record=record)

        connection = await client.connect(GUILD_ID, CHANNEL_ID, mute=True, deaf=deaf)
        assert connection._deaf is expected

        connection = await client.move(OTHER_CHANNEL_ID, guild_id=GUILD_ID)
        assert (connection._mute, connection._deaf) == (True, expected)

        connection = await client.move(CHANNEL_ID, guild_id=GUILD_ID, mute=False, deaf=not expected)
        assert (connection._mute, connection._deaf) == (False, not expected)

        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())

def test_events_find_their_connection(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)

        joined = client._bot.events[-1]
        assert joined.get_connection() is connection
        assert joined.app is client._bot
        assert "_client" not in repr(joined)

        await client.disconnect(guild_id=GUILD_ID)
        assert joined.get_connection() is None

    asyncio.run(run())

def test_members_of_the_channel(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        members = connection.members
        assert set(members) == {MEMBER_ID}

        await client._bot.send_state(CHANNEL_ID, user_id=MEMBER_ID + 1)
        assert set(members) == {MEMBER_ID, MEMBER_ID + 1}

        await client._bot.send_state(None, user_id=MEMBER_ID)
        await client._bot.send_state(OTHER_CHANNEL_ID, user_id=MEMBER_ID + 1)
        assert not members

        await client.disconnect(guild_id=GUILD_ID)
        assert not connection.members

    asyncio.run(run())

def test_a_new_client_can_replace_a_closed_one(server):
    async def run():
        client = await make_client()
        bot = client._bot

        with pytest.raises(ClientError):
            VoiceClient(bot)

        await client.close()
        await client.close()
        assert not any(bot.listeners.values())

        bot.is_alive = True
        replacement = VoiceClient(bot)
        await client.close()
        await replacement.connect(GUILD_ID, CHANNEL_ID)
        await replacement.close()

    asyncio.run(run())

@pytest.mark.parametrize("message", [
    b"\0",
    '{"op": 5, "d": null}',
    '{"op": 5, "d": {"ssrc": 5}}',
    '[]',
])
def test_unexpected_messages_are_skipped(server, message):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)

        server.socket.incoming.put_nowait(message)
        server.socket.say(Opcode.SPEAKING, {"user_id": str(MEMBER_ID), "ssrc": 5, "speaking": 1})
        await until(lambda: connection._server._speakers == {5: MEMBER_ID})

        await client.disconnect(guild_id=GUILD_ID)
        assert not connection._gateway._task_listen

    asyncio.run(run())

def test_unsupported_encryption_is_explained(server, monkeypatch):
    monkeypatch.setattr(fakes, "ENCRYPTION_MODE", "unknown")

    async def run():
        client = await make_client()

        async with asyncio.timeout(2.0):
            with pytest.raises(GatewayError, match="supported encryption mode"):
                await client.connect(GUILD_ID, CHANNEL_ID)

    asyncio.run(run())

def test_connection_without_heartbeat_answers_is_replaced(server, monkeypatch):
    say = FakeSocket.say

    def say_with_fast_heartbeat(socket, opcode, data, **extra):
        if opcode == Opcode.HELLO:
            data = {"heartbeat_interval": 50}

        say(socket, opcode, data, **extra)

    monkeypatch.setattr(FakeSocket, "say", say_with_fast_heartbeat)

    async def run():
        client = await make_client()
        await client.connect(GUILD_ID, CHANNEL_ID)
        await until(lambda: "VoiceReconnectEvent" in client._bot.names())
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())

def test_guilds_and_channels_can_be_objects(server):
    class Thing(hikari.Unique):
        def __init__(self, id):
            self._id = id

        @property
        def id(self):
            return self._id

    async def run():
        client = await make_client()
        guild, channel = Thing(GUILD_ID), Thing(CHANNEL_ID)

        connection = await client.connect(guild, channel)
        assert client.get_connection(guild_id=guild) is connection
        assert client.get_connection(channel_id=channel) is connection
        await client.move(Thing(OTHER_CHANNEL_ID), guild_id=guild)
        await client.disconnect(channel_id=Thing(OTHER_CHANNEL_ID))

        with pytest.raises(TypeError, match="guild_id must be `int` or a `hikari` object, not `str`"):
            await client.connect("1", CHANNEL_ID)

    asyncio.run(run())

def test_missing_intent_is_explained():
    VoiceClient._VoiceClient__instance = None
    bot = FakeBot()
    bot.intents = hikari.Intents.GUILDS

    with pytest.raises(ClientError, match="GUILD_VOICE_STATES"):
        VoiceClient(bot)

    bot.intents |= hikari.Intents.GUILD_VOICE_STATES
    VoiceClient(bot)

def test_connecting_too_early_or_late_is_explained(server):
    async def run():
        VoiceClient._VoiceClient__instance = None
        client = VoiceClient(FakeBot())

        with pytest.raises(ClientError, match="hasn't started yet"):
            await client.connect(GUILD_ID, CHANNEL_ID)

        await client._bot.fire(hikari.StartedEvent)
        await client.close()

        with pytest.raises(ClientError, match="closed"):
            await client.connect(GUILD_ID, CHANNEL_ID)

    asyncio.run(run())

def test_refused_connection_is_explained(server):
    async def run():
        client = await make_client()

        async def never_answer(*_, **__):
            raise TimeoutError

        client._bot.wait_for = never_answer

        with pytest.raises(GatewayError, match="Check that both IDs are right") as error:
            await client.connect(GUILD_ID, CHANNEL_ID)

        assert len(error.traceback) == 2
        assert "TimeoutError" not in "".join(traceback.format_exception(error.value))

    asyncio.run(run())

def test_connecting_twice_gives_the_same_connection(server):
    async def run():
        client = await make_client()

        first, second = await asyncio.gather(*(client.connect(GUILD_ID, CHANNEL_ID) for _ in range(2)))
        assert first is second
        assert await client.connect(GUILD_ID, CHANNEL_ID) is first
        assert client._bot.names().count("BotJoinEvent") == 1

        with pytest.raises(ClientError, match="move"):
            await client.connect(GUILD_ID, OTHER_CHANNEL_ID)

        await client.disconnect(guild_id=GUILD_ID)

        # Giving up on joining doesn't affect others who are waiting
        first, second = (asyncio.create_task(client.connect(GUILD_ID, CHANNEL_ID)) for _ in range(2))
        await asyncio.sleep(0)

        with pytest.raises(ClientError, match="joining"):
            await client.connect(GUILD_ID, OTHER_CHANNEL_ID)

        second.cancel()
        assert await first is client.get_connection(guild_id=GUILD_ID)
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())
