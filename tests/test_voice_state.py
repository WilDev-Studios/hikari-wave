"""Tests for muting and deafening the bot, and the details of a connection."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, FakeSource, make_client, until
from hikariwave.config import Config
from hikariwave.connection import ConnectionState
from hikariwave.internal.constants import Audio
from hikariwave.internal.error import ClientError
from test_player import decrypt, with_player

import asyncio
import pytest
import struct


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

def test_nothing_is_heard_while_muted(server):
    async def test(player, bot):
        await player.play(FakeSource())
        await until(lambda: len(server.packets) > 10)
        await player.connection.set_mute(True)
        await asyncio.sleep(0.5)

        # A little silence, so that the last sound doesn't get stuck
        packets = [decrypt(packet) for packet in server.packets]
        assert packets[-5:] == [Audio.SILENCE] * 5
        last = int.from_bytes(packets[-6], "big")

        await asyncio.sleep(0.5)
        assert len(server.packets) == len(packets)

        # It carries on as if it had never stopped
        await player.connection.set_mute(False)
        await until(lambda: len(server.packets) > len(packets) + 5)
        assert int.from_bytes(decrypt(server.packets[len(packets)]), "big") == pytest.approx(last + 50, abs=8)

        before, after = (struct.unpack_from(">I", server.packets[len(packets) + offset], 4)[0] for offset in (-1, 0))
        assert ((after - before) & Audio.BIT_32U) / Audio.SAMPLING_RATE == pytest.approx(0.9, abs=0.15)

    with_player(server, test)
