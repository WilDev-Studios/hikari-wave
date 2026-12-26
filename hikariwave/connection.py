from __future__ import annotations

from collections.abc import (
    Callable,
    Mapping,
)
from enum import IntEnum
from hikariwave.audio.player import AudioPlayer
from hikariwave.config import Config
from hikariwave.event.events.voice import VoiceReconnectEvent
from hikariwave.internal.constants import (
    Constants,
    Opcode,
)
from hikariwave.internal.dev import log_exception
from hikariwave.internal.encrypt import Encrypt
from hikariwave.internal.error import (
    ClientError,
    GatewayError,
    ServerError,
)
from hikariwave.internal.helpers import verify_type
from hikariwave.internal.signal import (
    DisconnectSignal,
    ReconnectSignal,
    ResumeSignal,
)
from hikariwave.networking.gateway import (
    GatewayPayload,
    GatewayReadyPayload,
    GatewaySessionDescriptionPayload,
    VoiceGateway,
)
from hikariwave.networking.server import VoiceServer
from types import MappingProxyType
from typing import TYPE_CHECKING

import asyncio
import contextlib
import hikari
import logging

if TYPE_CHECKING:
    from hikariwave.client import VoiceClient
    from hikariwave.impl.cache import VoiceChannelMetadata

__all__ = (
    "ConnectionState",
    "VoiceConnection",
)


logger: logging.Logger = logging.getLogger("wave.connection")

class ConnectionState(IntEnum):
    """The voice connection's state."""

    CONNECTED     = 0
    """Voice connection has established it's voice gateway and voice server connections."""
    CONNECTING    = 1
    """Voice connection is pending connections with the voice gateway and voice server."""
    DISCONNECTED  = 2
    """Voice connection is not connected to any voice gateway or voice server."""
    DISCONNECTING = 3
    """Voice connection is pending disconnect with the voice gateway and voice server."""

class VoiceConnection:
    """An active connection to a voice channel."""

    __slots__ = (
        "_client", "_guild_id", "_channel_id", "_endpoint", "_session_id", "_token", "_config",
        "_ready", "_failure", "_online", "_new_server", "_moved", "_moving_until", "_mute",
        "_deaf", "_server", "_is_suppressed", "_gateway", "_lock", "_state",
        "_reports", "_report_task",
        "_ssrc", "_encryption_mode", "_decryption_mode", "_secret",
        "_player",
    )

    def __init__(
        self,
        client: VoiceClient,
        guild_id: hikari.Snowflake,
        channel_id: hikari.Snowflake,
        endpoint: str,
        session_id: str,
        token: str,
    ) -> None:
        """
        Create a new voice connection.

        Parameters
        ----------
        client : VoiceClient
            The controlling voice system client managing this connection.
        guild_id : hikari.Snowflake
            The ID of the guild this connection manages.
        channel_id : hikari.Snowflake
            The ID of the voice channel this connection manages.
        endpoint : str
            The voice gateway websocket URI.
        session_id : str
            The voice gateway session ID.
        token : str
            The voice gateway token.
        """

        self._client: VoiceClient = client
        self._guild_id: hikari.Snowflake = guild_id
        self._channel_id: hikari.Snowflake = channel_id
        self._endpoint: str = endpoint
        self._session_id: str = session_id
        self._token: str = token
        self._config: Config = self._client._config

        self._ready: asyncio.Event = asyncio.Event()
        self._failure: Exception | None = None
        self._online: asyncio.Event = asyncio.Event()
        self._new_server: asyncio.Event = asyncio.Event()
        self._moved: asyncio.Event = asyncio.Event()
        self._moving_until: float = 0.0

        self._mute: bool = False
        self._deaf: bool = False
        self._is_suppressed: bool = False
        self._server: VoiceServer = VoiceServer(self)
        self._gateway: VoiceGateway = VoiceGateway(self)
        self._gateway.set_callback(Opcode.READY, self.__gateway_ready)
        self._gateway.set_callback(Opcode.SESSION_DESCRIPTION, self.__gateway_session_description)
        self._gateway.set_callback(Opcode.RESUMED, self.__gateway_resumed)

        self._lock: asyncio.Lock = asyncio.Lock()
        self._state: ConnectionState = ConnectionState.DISCONNECTED

        self._reports: asyncio.Queue[DisconnectSignal | ReconnectSignal | ResumeSignal] = asyncio.Queue()
        self._report_task: asyncio.Task[None] = None

        self._ssrc: int = None
        self._encryption_mode: Callable[[bytes, int, bytes, bytes], bytes] = None
        self._decryption_mode: Callable[[bytes, bytes], bytes] = None
        self._secret: bytes = None

        self._player: AudioPlayer = AudioPlayer(self)

    def __repr__(self) -> str:
        return f"VoiceConnection(guild_id={self._guild_id}, channel_id={self._channel_id}, state={self.state.name})"

    async def __gateway_ready(self, payload: GatewayReadyPayload) -> None:
        self._ssrc = payload.ssrc

        chosen_mode: str = None
        for mode in payload.modes:
            if mode not in Encrypt.SUPPORTED:
                continue

            chosen_mode = mode
            break

        if not chosen_mode:
            error: str = "Discord doesn't offer a supported encryption mode, so hikari-wave may need an update"
            self._failure = ServerError(error)
            self._ready.set()
            return

        try:
            ip, port = await self._server.connect(payload.ip, payload.port, self._ssrc)
        except (OSError, ServerError) as e:
            self._failure = e
            self._ready.set()
            return

        await self._gateway.select_protocol(ip, port, chosen_mode)

    async def __gateway_resumed(self, _: GatewayPayload) -> None:
        self._ready.set()

    async def __gateway_session_description(self, payload: GatewaySessionDescriptionPayload) -> None:
        self._encryption_mode = getattr(Encrypt, f"encrypt_{payload.mode}")
        self._decryption_mode = getattr(Encrypt, f"decrypt_{payload.mode}")
        self._secret = payload.secret

        self._ready.set()

    async def __loop_reports(self) -> None:
        while True:
            signal: DisconnectSignal | ReconnectSignal | ResumeSignal = await self._reports.get()

            if isinstance(signal, DisconnectSignal):
                self._online.clear()

                try:
                    async with asyncio.timeout(5.0):
                        await self._new_server.wait()

                    recovered: bool = await self.__recover(False)
                except TimeoutError:
                    recovered: bool = False
            else:
                recovered: bool = await self.__recover(isinstance(signal, ResumeSignal))

            if recovered:
                continue

            logger.error(f"Voice connection lost: GuildID={self._guild_id}, ChannelID={self._channel_id}")
            await self._client._connection_lost(self)
            return

    async def __open(self, *, resume_from: int | None = None) -> None:
        self._ready.clear()
        self._failure = None

        try:
            async with asyncio.timeout(15.0):
                await self._gateway.connect(f"{self._endpoint}/?v={Constants.GATEWAY_VERSION}", resume_from=resume_from)
                await self._ready.wait()
        except TimeoutError as e:
            error: str = "Voice gateway connection timed out"
            raise GatewayError(error) from e

        if self._failure:
            error: str = "Could not connect to the voice server"
            if str(self._failure):
                error += f": {self._failure}"

            raise GatewayError(error) from self._failure

    async def __recover(self, resume: bool) -> bool:
        ATTEMPTS: int = 5

        self._online.clear()

        async with self._lock:
            self._state = ConnectionState.CONNECTING

            while not self._reports.empty():
                self._reports.get_nowait()

            if asyncio.get_running_loop().time() < self._moving_until:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(3.0):
                        await self._new_server.wait()

            for attempt in range(1, ATTEMPTS + 1):
                self._failure = None

                if self._new_server.is_set():
                    resume = False
                    logger.info("Voice server changed; switching to the new one")
                else:
                    logger.warning(f"Voice connection interrupted; {'resuming' if resume else 'reconnecting'} (attempt {attempt} / {ATTEMPTS})")

                try:
                    sequence: int = self._gateway._sequence
                    await self._gateway.disconnect()

                    if resume:
                        await self.__open(resume_from=sequence)
                    else:
                        await self._server.disconnect()

                        if not self._new_server.is_set():
                            await self._client._refresh_session(self)

                        self._new_server.clear()
                        await self.__open()
                except Exception as e:
                    log_exception(e)

                    if not resume and isinstance(self._failure, DisconnectSignal) and not self._new_server.is_set():
                        return False

                    resume = False

                    if attempt < ATTEMPTS:
                        await asyncio.sleep(min(2 ** (attempt - 1), 8))

                    continue

                self._state = ConnectionState.CONNECTED
                self._moving_until = 0.0

                if self._player.is_playing:
                    await self._gateway.set_speaking(True, self._player._priority)

                self._online.set()

                if self._new_server.is_set():
                    self._reports.put_nowait(ReconnectSignal())

                logger.info("Voice connection recovered")
                self._client._event_factory.emit(
                    VoiceReconnectEvent,
                    channel_id=self._channel_id,
                    guild_id=self._guild_id,
                )

                return True

        return False

    def __require_open(self) -> None:
        if self._client._connections.get(self._guild_id) is not self:
            error: str = "This connection is closed"
            raise ClientError(error)

    async def __update_stage(self, **settings: bool) -> None:
        self.__require_open()
        await self._client._bot.rest.edit_my_voice_state(self._guild_id, self._channel_id, **settings)

    async def __update_voice_state(self, mute: bool, deaf: bool) -> None:
        self.__require_open()

        await self._client._bot.update_voice_state(self._guild_id, self._channel_id, self_mute=mute, self_deaf=deaf)
        self._mute, self._deaf = mute, deaf

    async def _connect(self) -> None:
        async with self._lock:
            if self._state != ConnectionState.DISCONNECTED:
                return

            self._state = ConnectionState.CONNECTING
            self._report_task = self._client._tasks.create(self.__loop_reports(), name="connection-reports")

            await self.__open()

            self._state = ConnectionState.CONNECTED
            self._online.set()

    async def _disconnect(self) -> None:
        report_task: asyncio.Task[None] | None = self._report_task
        self._report_task = None

        if report_task and report_task is not asyncio.current_task():
            report_task.cancel()
            await asyncio.gather(report_task, return_exceptions=True)

        self._player._is_closed = True
        await self._player.stop()

        async with self._lock:
            if self._state not in (ConnectionState.CONNECTED, ConnectionState.CONNECTING):
                return

            self._state = ConnectionState.DISCONNECTING

            if self._server:
                await self._server.disconnect()

            if self._gateway:
                await self._gateway.disconnect()

            self._online.clear()
            self._state = ConnectionState.DISCONNECTED

    def _report(self, signal: DisconnectSignal | ReconnectSignal | ResumeSignal) -> None:
        if self._state is ConnectionState.CONNECTING:
            self._failure = signal
            self._ready.set()
        else:
            self._reports.put_nowait(signal)

    def _update_server(self, endpoint: str, token: str) -> None:
        self._endpoint = endpoint
        self._token = token
        self._new_server.set()

        if self._state is ConnectionState.CONNECTED:
            self._reports.put_nowait(ReconnectSignal())

    async def become_listener(self) -> None:
        """
        Move the bot to the audience of a Stage channel, or withdraw its request to speak.

        Raises
        ------
        ClientError
            If this connection is closed.
        hikari.BadRequestError
            If this isn't a Stage channel.
        """

        await self.__update_stage(suppress=True, request_to_speak=False)

    async def become_speaker(self) -> None:
        """
        Make the bot a speaker in a Stage channel.
        Until then, nobody there hears its audio.
        This needs the `MUTE_MEMBERS` permission.
        Without it, use `request_to_speak()`.

        Raises
        ------
        ClientError
            If this connection is closed.
        hikari.BadRequestError
            If this isn't a Stage channel.
        hikari.ForbiddenError
            If the bot doesn't have permission.
        """

        await self.__update_stage(suppress=False)

    @property
    def channel_id(self) -> hikari.Snowflake:
        """The ID of the voice channel this connection manages."""
        return self._channel_id

    @property
    def client(self) -> VoiceClient:
        """The controlling voice system client managing this connection."""
        return self._client

    @property
    def config(self) -> Config:
        """The configuration of this connection."""
        return self._config

    async def disconnect(self) -> None:
        """
        Disconnect from the current channel.
        """

        await self._client.disconnect(guild_id=self._guild_id)

    @property
    def guild_id(self) -> hikari.Snowflake:
        """The ID of the guild this connection manages."""
        return self._guild_id

    @property
    def is_deaf(self) -> bool:
        """If the bot deafened itself, so it doesn't receive any audio."""
        return self._deaf

    @property
    def is_mute(self) -> bool:
        """If the bot muted itself, so nobody hears its audio."""
        return self._mute

    @property
    def is_suppressed(self) -> bool:
        """If nobody hears the bot, since it's in the audience of a Stage channel or isn't allowed to speak."""
        return self._is_suppressed

    @property
    def latency(self) -> float | None:
        """The heartbeat latency of the voice gateway connection, if connected."""
        return self._gateway._latency

    @property
    def members(self) -> Mapping[hikari.Snowflake, hikari.Member]:
        """A live view of all other members in the voice channel, by their IDs."""

        metadata: VoiceChannelMetadata | None = self._client._cache.get_channel_metadata(self._channel_id)
        return MappingProxyType(metadata.members if metadata else {})

    async def move(
        self,
        channel_id: hikari.SnowflakeishOr[hikari.PartialChannel],
        *,
        mute: bool | None = None,
        deaf: bool | None = None,
    ) -> None:
        """
        Move to another voice channel in the same guild. Audio keeps playing, and the queue stays the same.

        Parameters
        ----------
        channel_id : hikari.SnowflakeishOr[hikari.PartialChannel]
            The ID of/or the voice channel to move to.
        mute : bool | None
            If the bot should be muted. If not provided, this stays the same.
        deaf : bool | None
            If the bot should be deafened. If not provided, this stays the same.

        Raises
        ------
        ClientError
            If this connection is closed, including before the bot is moved.
        GatewayError
            If Discord doesn't move the bot in time, like when it isn't allowed to join the channel.
        TypeError
            - If `channel_id` is not `hikari.Snowflakeish`.
            - If `mute` or `deaf` are not `bool`.
        """

        await self._client.move(channel_id, guild_id=self._guild_id, mute=mute, deaf=deaf)

    @property
    def player(self) -> AudioPlayer:
        """The audio player responsible for managing all audio playback."""
        return self._player

    async def request_to_speak(self) -> None:
        """
        Raise the bot's hand in a Stage channel, so that a moderator can make it a speaker.
        `is_suppressed` becomes `False` once they do.

        Raises
        ------
        ClientError
            If this connection is closed.
        hikari.BadRequestError
            If this isn't a Stage channel.
        hikari.ForbiddenError
            If the bot doesn't have the `REQUEST_TO_SPEAK` permission.
        """

        await self.__update_stage(request_to_speak=True)

    def set_config(self, config: Config) -> None:
        """
        Set this specific connection's configuration.
        Only the volume affects audio that is already playing, and `encoder` can only be set globally.

        Parameters
        ----------
        config : Config
            This connection's configuration.

        Raises
        ------
        TypeError
            If the provided config isn't `Config`.
        """

        verify_type(config, Config, "config")
        self._config = config

    async def set_deaf(self, deaf: bool) -> None:
        """
        Deafen or undeafen the bot.

        Parameters
        ----------
        deaf : bool
            If the bot should be deafened.
            It has to hear others to `record` them.

        Raises
        ------
        ClientError
            If this connection is closed.
        TypeError
            If `deaf` is not `bool`.
        """

        verify_type(deaf, bool, "deaf")
        await self.__update_voice_state(self._mute, deaf)

    async def set_mute(self, mute: bool) -> None:
        """
        Mute or unmute the bot.
        Audio keeps playing while it's muted, but nobody hears it.

        Parameters
        ----------
        mute : bool
            If the bot should be muted.

        Raises
        ------
        ClientError
            If this connection is closed.
        TypeError
            If `mute` is not `bool`.
        """

        verify_type(mute, bool, "mute")
        await self.__update_voice_state(mute, self._deaf)

    @property
    def state(self) -> ConnectionState:
        """The state of this connection, which is `CONNECTING` while it recovers from an interruption."""
        return self._state
