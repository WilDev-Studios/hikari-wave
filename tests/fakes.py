"""A pretend bot and voice server, so nothing here needs Discord, FFmpeg or a network connection."""

from __future__ import annotations

from collections import defaultdict
from hikariwave.audio.source.base import AudioSource
from hikariwave.client import VoiceClient
from hikariwave.internal.constants import Opcode
from types import SimpleNamespace
from websockets.frames import Close

import asyncio
import hikari
import json
import websockets

BOT_ID = hikari.Snowflake(7)
GUILD_ID = hikari.Snowflake(1)
CHANNEL_ID = hikari.Snowflake(2)
OTHER_CHANNEL_ID = hikari.Snowflake(3)
MEMBER_ID = hikari.Snowflake(50)

ENCRYPTION_MODE = "aead_aes256_gcm_rtpsize"
RTP_HEADER_SIZE = 12


async def until(condition, *, timeout: float = 5.0) -> None:
    """Wait for something to become true, failing if it never does."""

    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


def make_state(user_id, channel_id, *, mute=False, deaf=False, session_id="session", suppressed=False):
    return SimpleNamespace(
        user_id=user_id,
        channel_id=channel_id,
        session_id=session_id,
        member=SimpleNamespace(id=user_id, guild_id=GUILD_ID, is_mute=mute, is_deaf=deaf),
        is_guild_muted=False,
        is_self_muted=mute,
        is_guild_deafened=False,
        is_self_deafened=deaf,
        is_suppressed=suppressed,
    )


class FakeSource(AudioSource):
    """Audio that `FakeFFmpeg` turns into the given amount of frames."""

    def __init__(self, frames: int = 100_000) -> None:
        self.frames = frames
        self._volume = None
        self._duration = None


class FakeFFmpeg:
    async def submit(self, source, store) -> None:
        connection = store._connection
        generation = store._generation

        async def encode() -> None:
            for number in range(source.frames):
                if not await store.store_frame(number.to_bytes(4, "big"), generation):
                    return

                if number % 100 == 0:
                    await asyncio.sleep(0)

            await store.store_frame(None, generation)

        task = connection._client._tasks.create(encode(), name="fake-ffmpeg")
        connection._player._encoders.add(task)
        task.add_done_callback(connection._player._encoders.discard)

    async def stop(self) -> None:
        pass


class FakeUDP:
    def __init__(self, sent: list[bytes]) -> None:
        self.sent = sent
        self.closed = False

    def sendto(self, data: bytes, *_) -> None:
        self.sent.append(bytes(data))

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


class FakeSocket:
    """One voice gateway connection, answering like Discord does."""

    def __init__(self, server: FakeVoiceServer) -> None:
        self.server = server
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.dropped: Exception | None = None
        self.say(Opcode.HELLO, {"heartbeat_interval": 10_000})

    def say(self, opcode, data, **extra) -> None:
        self.incoming.put_nowait(json.dumps({"op": int(opcode), "d": data, **extra}))

    def drop(self, code: int | None = None) -> None:
        """Close the connection, or cut it without a close code."""

        self.dropped = websockets.ConnectionClosedError(Close(code, "") if code else None, None)
        self.incoming.put_nowait(self.dropped)

    async def recv(self, *_, **__):
        packet = await self.incoming.get()

        if isinstance(packet, Exception):
            raise packet

        return packet

    async def send(self, data, *_, **__) -> None:
        if self.dropped:
            raise self.dropped

        packet = json.loads(data)
        opcode = packet["op"]
        self.server.received.append((opcode, packet["d"]))

        if opcode == Opcode.IDENTIFY and self.server.ready:
            self.say(Opcode.READY, {"ssrc": 1, "ip": "127.0.0.1", "port": 1, "modes": [ENCRYPTION_MODE]})
        elif opcode == Opcode.SELECT_PROTOCOL:
            self.say(Opcode.SESSION_DESCRIPTION, {
                "mode": ENCRYPTION_MODE, "secret_key": [1] * 32, "dave_protocol_version": 0,
            }, seq=1)
        elif opcode == Opcode.RESUME:
            if self.server.resumable:
                self.say(Opcode.RESUMED, None)
            else:
                self.drop(4006)

    async def close(self, *_, **__) -> None:
        pass


class FakeVoiceServer:
    def __init__(self) -> None:
        self.online = True
        self.ready = True
        self.resumable = True

        self.urls: list[str] = []
        self.received: list[tuple[int, dict]] = []
        self.packets: list[bytes] = []
        self.socket: FakeSocket | None = None

    async def connect(self, url: str, *_, **__) -> FakeSocket:
        if not self.online:
            raise OSError("offline")

        self.urls.append(url)
        self.socket = FakeSocket(self)
        return self.socket

    def count(self, opcode: Opcode) -> int:
        return sum(received == opcode for received, _ in self.received)


class FakeBot(hikari.GatewayBot):
    is_alive = False
    intents = hikari.Intents.ALL_UNPRIVILEGED

    def __init__(self) -> None:
        self.listeners = defaultdict(list)
        self.events: list[hikari.Event] = []
        self.requested: list[int | None] = []
        self.shard_connected = True
        self.allowed = True
        self.voice_states: list[dict] = []
        self.members = {CHANNEL_ID: [MEMBER_ID], OTHER_CHANNEL_ID: []}

    @property
    def cache(self):
        return SimpleNamespace(get_voice_states_view_for_channel=lambda _, channel_id: {
            member_id: make_state(member_id, channel_id) for member_id in self.members.get(channel_id, ())
        }, get_guild_channel=lambda _: None)

    def get_me(self):
        return SimpleNamespace(id=BOT_ID)

    @property
    def rest(self):
        async def edit_my_voice_state(guild, channel, **settings) -> None:
            self.voice_states.append({"guild": guild, "channel": channel, **settings})

        return SimpleNamespace(edit_my_voice_state=edit_my_voice_state)

    def subscribe(self, event_type, callback, **_) -> None:
        self.listeners[event_type].append(callback)

    def unsubscribe(self, event_type, callback) -> None:
        self.listeners[event_type].remove(callback)

    def dispatch(self, event, **_) -> None:
        self.events.append(event)

    async def fire(self, event_type, event=None) -> None:
        for callback in tuple(self.listeners[event_type]):
            await callback(event)

    async def update_voice_state(self, guild, channel, **settings) -> None:
        if not self.shard_connected:
            raise hikari.ComponentStateConflictError("shard is not connected")

        self.requested.append(channel)
        self.voice_states.append(settings)

        async def answer() -> None:
            await self.send_state(channel)
            await self.send_server("wss://refreshed")

        if channel is not None and self.allowed:
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(answer()))

    async def wait_for(self, event_type, *_, **__):
        await asyncio.sleep(0)
        return SimpleNamespace(endpoint="wss://first", token="token", state=make_state(BOT_ID, CHANNEL_ID))

    async def send_state(self, channel_id, *, user_id=BOT_ID, suppressed=False) -> None:
        await self.fire(hikari.VoiceStateUpdateEvent, SimpleNamespace(
            guild_id=GUILD_ID, old_state=None, state=make_state(user_id, channel_id, suppressed=suppressed),
        ))

    async def send_server(self, endpoint) -> None:
        await self.fire(hikari.VoiceServerUpdateEvent, SimpleNamespace(
            guild_id=GUILD_ID, endpoint=endpoint, token="token",
        ))

    def names(self) -> list[str]:
        """Names of the dispatched events, without the one sent every second."""

        return [name for event in self.events if (name := type(event).__name__) != "AudioElapsedEvent"]


async def make_client() -> VoiceClient:
    VoiceClient._VoiceClient__instance = None

    client = VoiceClient(FakeBot())
    client._ffmpeg = FakeFFmpeg()
    await client._bot.fire(hikari.StartedEvent)

    return client
