from __future__ import annotations

from collections.abc import Callable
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
from typing import TYPE_CHECKING

import asyncio
import hikari
import logging

if TYPE_CHECKING:
    from hikariwave.client import VoiceClient

__all__ = ("VoiceConnection",)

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
        "_ready", "_failure", "_online", "_new_server", "_mute", "_deaf", "_server", "_gateway",
        "_lock", "_state",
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

        self._mute: bool = False
        self._deaf: bool = False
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

    async def __gateway_disconnect(self) -> None:
        logger.debug("Voice gateway requested disconnect")

        async with self._lock:
            if self._state not in (ConnectionState.CONNECTED, ConnectionState.CONNECTING):
                return

            self._state = ConnectionState.DISCONNECTING

            try:
                if self._server:
                    await self._server.disconnect()

                if self._gateway:
                    await self._gateway.disconnect()
            finally:
                self._state = ConnectionState.DISCONNECTED

    async def __gateway_ready(self, payload: GatewayReadyPayload) -> None:
        self._ssrc = payload.ssrc

        chosen_mode: str = None
        for mode in payload.modes:
            if mode not in Encrypt.SUPPORTED:
                continue

            chosen_mode = mode
            break

        if not chosen_mode:
            error: str = "No supported encryption method was found/implemented"
            raise RuntimeError(error)

        try:
            ip, port = await self._server.connect(payload.ip, payload.port, self._ssrc)
        except (OSError, ServerError) as e:
            self._failure = e
            self._ready.set()
            return

        await self._gateway.select_protocol(ip, port, chosen_mode)

    async def __gateway_reconnect(self) -> None:
        logger.warning("Voice gateway requested reconnect")

        async with self._lock:
            if self._state != ConnectionState.CONNECTED:
                return

            self._state = ConnectionState.CONNECTING

            try:
                await self._gateway.disconnect()
                await self._gateway.connect(f"{self._endpoint}/?v={Constants.GATEWAY_VERSION}")
                await self._ready.wait()

                self._state = ConnectionState.CONNECTED
                logger.info("Voice gateway reconnect successful")
            except Exception:
                logger.exception("Voice gateway reconnect failed, tearing down...")
                await self.__gateway_disconnect()

    async def __gateway_resume(self) -> None:
        logger.info("Voice gateway requested resume")

        async with self._lock:
            if self._state != ConnectionState.CONNECTED:
                return

            self._state = ConnectionState.CONNECTING

            try:
                await self._gateway._websocket.send_json({
                    "op": Opcode.RESUME,
                    'd': {
                        "server_id": str(self._guild_id),
                        "session_id": self._session_id,
                        "token": self._token,
                        "seq_ack": self._gateway._sequence,
                    }
                })
                await self._ready.wait()

                self._state = ConnectionState.CONNECTED
                logger.info("Voice gateway resume successful")
            except Exception:
                logger.exception("Voice resume failed, attempting reconnect...")
                await self.__gateway_disconnect()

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
                    await asyncio.wait_for(self._new_server.wait(), 5.0)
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
            raise GatewayError(error) from self._failure

    async def __recover(self, resume: bool) -> bool:
        ATTEMPTS: int = 5

        self._online.clear()

        async with self._lock:
            self._state = ConnectionState.CONNECTING

            while not self._reports.empty():
                self._reports.get_nowait()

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

    @property
    def channel_id(self) -> hikari.Snowflake:
        """The ID of the voice channel this connection manages."""
        return self._channel_id

    @property
    def client(self) -> VoiceClient:
        """The controlling voice system client managing this connection."""
        return self._client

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
    def latency(self) -> float | None:
        """The heartbeat latency of the voice gateway connection, if connected."""

        if not self._gateway._heartbeat_ack:
            return None

        return self._gateway._heartbeat_ack - self._gateway._heartbeat_sent

    @property
    def player(self) -> AudioPlayer:
        """The audio player responsible for managing all audio playback."""
        return self._player

    def set_config(self, config: Config) -> None:
        """
        Set this specific connection's configuration.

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
