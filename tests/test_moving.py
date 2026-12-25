"""Tests for moving to another channel without losing the player."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, OTHER_CHANNEL_ID, FakeSource, until
from hikariwave.connection import ConnectionState
from hikariwave.internal.constants import Opcode
from hikariwave.internal.error import ClientError, GatewayError
from test_connection import assert_cleaned_up, assert_still_playing, start_playing

import asyncio
import logging
import pytest


@pytest.mark.parametrize("through_client", [True, False])
def test_moving_keeps_the_player(server, through_client):
    async def run():
        client, connection = await start_playing(server)
        source = connection.player.current
        await connection.player.add_queue(FakeSource())

        if through_client:
            assert await client.move(OTHER_CHANNEL_ID, guild_id=GUILD_ID, deaf=False) is connection
        else:
            await connection.move(OTHER_CHANNEL_ID, deaf=False)

        assert connection.channel_id == OTHER_CHANNEL_ID
        assert client._bot.voice_states[-1] == {"self_mute": False, "self_deaf": False}

        await until(lambda: "VoiceReconnectEvent" in client._bot.names())
        await assert_still_playing(server)
        assert connection.player.current is source
        assert len(connection.player.queue) == 1

        names = client._bot.names()
        assert names.count("BotMoveEvent") == 1
        assert not {"BotLeaveEvent", "AudioEndEvent"} & set(names)

        # Moving to where it already is only changes the settings
        await connection.move(OTHER_CHANNEL_ID, deaf=True)
        assert connection._deaf is True
        assert client._bot.names().count("BotMoveEvent") == 1

        await connection.disconnect()
        await asyncio.sleep(0.01)
        assert_cleaned_up(client)

        with pytest.raises(ClientError):
            await connection.move(CHANNEL_ID)

    asyncio.run(run())


def test_moving_is_not_allowed(server, monkeypatch):
    wait_for = asyncio.wait_for
    monkeypatch.setattr(asyncio, "wait_for", lambda awaitable, timeout: wait_for(awaitable, min(timeout, 0.1)))

    async def run():
        client, connection = await start_playing(server)
        client._bot.allowed = False

        with pytest.raises(GatewayError):
            await connection.move(OTHER_CHANNEL_ID, deaf=False)

        assert connection.channel_id == CHANNEL_ID
        assert connection._deaf is True
        await assert_still_playing(server)
        await connection.disconnect()

    asyncio.run(run())


def test_disconnecting_while_moving(server):
    async def run():
        client, connection = await start_playing(server)
        client._bot.allowed = False
        moving = asyncio.create_task(connection.move(OTHER_CHANNEL_ID))
        await asyncio.sleep(0.01)
        await connection.disconnect()

        with pytest.raises(ClientError):
            await asyncio.wait_for(moving, 1)

    asyncio.run(run())


def test_moving_waits_for_the_new_server(server, caplog):
    async def run():
        client, connection = await start_playing(server)
        bot = client._bot
        bot.allowed = False

        # Discord closes the old session first, then moves the bot, and then sends the new server
        moving = asyncio.create_task(connection.move(OTHER_CHANNEL_ID))
        await asyncio.sleep(0.01)
        server.socket.drop()
        await asyncio.sleep(0.05)
        await bot.send_state(OTHER_CHANNEL_ID)
        await moving
        await asyncio.sleep(0.3)
        assert connection.state is ConnectionState.CONNECTING

        await bot.send_server("wss://moved")
        await until(lambda: "VoiceReconnectEvent" in bot.names(), timeout=0.5)
        await assert_still_playing(server)

        assert server.urls[-1].startswith("wss://moved")
        assert server.count(Opcode.RESUME) == 0
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
        await connection.disconnect()

    asyncio.run(run())


def test_interruptions_after_moving_are_resumed(server):
    async def run():
        client, connection = await start_playing(server)
        await connection.move(OTHER_CHANNEL_ID)
        await until(lambda: "VoiceReconnectEvent" in client._bot.names())

        server.socket.drop()
        await until(lambda: client._bot.names().count("VoiceReconnectEvent") == 2, timeout=1)
        assert server.count(Opcode.RESUME) == 1
        await connection.disconnect()

    asyncio.run(run())
