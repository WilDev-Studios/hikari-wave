"""Tests for speaking in Stage channels."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, make_client
from hikariwave.internal.error import ClientError

import asyncio
import pytest


def test_stage_channels(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        assert not connection.is_suppressed

        await client._bot.send_state(CHANNEL_ID, suppressed=True)
        assert connection.is_suppressed

        await connection.request_to_speak()
        await connection.become_speaker()
        await connection.become_listener()

        where = {"guild": GUILD_ID, "channel": CHANNEL_ID}
        assert client._bot.voice_states[-3:] == [
            {**where, "request_to_speak": True}, {**where, "suppress": False},
            {**where, "suppress": True, "request_to_speak": False},
        ]

        await client._bot.send_state(CHANNEL_ID)
        assert not connection.is_suppressed

        await connection.disconnect()

        for action in (connection.request_to_speak, connection.become_speaker, connection.become_listener):
            with pytest.raises(ClientError):
                await action()

    asyncio.run(run())
