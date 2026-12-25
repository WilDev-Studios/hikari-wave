"""Tests for muting and deafening the bot, and the details of a connection."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, make_client
from hikariwave.config import Config
from hikariwave.connection import ConnectionState
from hikariwave.internal.error import ClientError

import asyncio
import pytest


def test_muting_and_deafening(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        assert connection.state is ConnectionState.CONNECTED
        assert (connection.is_mute, connection.is_deaf) == (False, True)

        await connection.set_mute(True)
        await connection.set_deaf(False)
        assert (connection.is_mute, connection.is_deaf) == (True, False)
        assert client._bot.voice_states[-2:] == [
            {"self_mute": True, "self_deaf": True}, {"self_mute": True, "self_deaf": False},
        ]

        with pytest.raises(TypeError):
            await connection.set_mute(1)

        config = Config(volume=0.5)
        connection.set_config(config)
        assert connection.config is config

        await connection.disconnect()
        assert connection.state is ConnectionState.DISCONNECTED

        # It must not join again
        requested = len(client._bot.requested)

        for action in (connection.set_mute, connection.set_deaf):
            with pytest.raises(ClientError):
                await action(True)

        assert len(client._bot.requested) == requested

    asyncio.run(run())
