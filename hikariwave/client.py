from __future__ import annotations

from collections.abc import (
    Awaitable,
    Callable,
    Mapping,
)
from hikariwave.audio.ffmpeg import FFmpegPool
from hikariwave.config import Config
from hikariwave.connection import VoiceConnection
from hikariwave.event.events.bot import (
    BotJoinEvent,
    BotLeaveEvent,
    BotMoveEvent,
)
from hikariwave.event.factory import EventFactory
from hikariwave.impl.cache import (
    Cache,
    VoiceChannelMetadata,
)
from hikariwave.internal.dev import init_dev
from hikariwave.internal.error import (
    ClientError,
    GatewayError,
)
from hikariwave.internal.helpers import (
    to_snowflake,
    verify_type,
)
from hikariwave.internal.permissions import explain_refusal
from hikariwave.internal.tasks import TaskManager
from types import MappingProxyType
from typing import (
    Any,
    ClassVar,
    TypeAlias,
)

import asyncio
import hikari
import logging
import shutil
import warnings

__all__ = ("VoiceClient",)


ChannelID: TypeAlias = hikari.Snowflake
GuildID:   TypeAlias = hikari.Snowflake

Muted:    TypeAlias = bool
Deafened: TypeAlias = bool

logger: logging.Logger = logging.getLogger("wave.client")

class VoiceClient:
    """Voice system implementation for `hikari`-based gateway applications."""

    __slots__ = (
        "_bot", "_bot_id",
        "_accepting", "_config", "_cache",
        "_connections", "_connectionsr", "_connecting",
        "_event_factory", "_ffmpeg", "_tasks", "_listeners",
    )

    __instance: ClassVar[VoiceClient | None] = None

    def __init__(
        self,
        bot: hikari.GatewayBot,
        *,
        config: Config | None = None,
    ) -> None:
        """
        Create a new voice system client.

        Parameters
        ----------
        bot : hikari.GatewayBot
            The `hikari`-based gateway application to link this voice system with.
        config : Config | None
            If provided, the global configuration settings.

        Raises
        ------
        ClientError
            - If a voice client is already active in this process.
            - If `bot` doesn't have the `GUILD_VOICE_STATES` intent.
        TypeError
            - If `bot` is not `hikari.GatewayBot`.
            - If provided, `config` is not `Config`.
        """

        if not bot.intents & hikari.Intents.GUILD_VOICE_STATES:
            error: str = "The bot needs the `GUILD_VOICE_STATES` intent to use voice"
            raise ClientError(error)

        if VoiceClient.__instance is not None:
            error: str = "Only one voice client can be active per process"
            raise ClientError(error)

        verify_type(bot, hikari.GatewayBot, "bot")

        if config is not None:
            verify_type(config, Config, "config")

        VoiceClient.__instance = self
        init_dev()

        async def bot_started(_: hikari.StartedEvent) -> None:
            self.__accept()

        async def bot_stopping(_: hikari.StoppingEvent) -> None:
            await self.close()

        async def server_update(event: hikari.VoiceServerUpdateEvent) -> None:
            connection: VoiceConnection | None = self._connections.get(event.guild_id)

            if not connection or not event.endpoint:
                return

            connection._update_server(event.endpoint, event.token)

        async def state_update(event: hikari.VoiceStateUpdateEvent) -> None:
            if event.state.user_id != self._bot_id:
                return

            connection: VoiceConnection | None = self._connections.get(event.guild_id)
            if not connection:
                return

            if not event.state.channel_id:
                await self.__disconnect(event.guild_id, leave=False)
                return

            connection._session_id = event.state.session_id
            connection._is_suppressed = event.state.is_suppressed

            if event.state.channel_id != connection._channel_id:
                self.__follow(connection, event.state.channel_id)

        self._bot: hikari.GatewayBot = bot
        self._listeners: dict[type[hikari.Event], Callable[[Any], Awaitable[None]]] = {
            hikari.StartedEvent: bot_started,
            hikari.StoppingEvent: bot_stopping,
            hikari.VoiceServerUpdateEvent: server_update,
            hikari.VoiceStateUpdateEvent: state_update,
        }

        for event_type, listener in self._listeners.items():
            self._bot.subscribe(event_type, listener)

        self._bot_id: hikari.Snowflake = None

        self._accepting: bool = False
        self._config: Config = config or Config()
        self._cache: Cache = Cache(self)

        self._connections:  dict[GuildID, VoiceConnection] = {}
        self._connectionsr: dict[ChannelID, GuildID] = {}
        self._connecting:   dict[GuildID, tuple[ChannelID, asyncio.Task[VoiceConnection]]] = {}

        self._event_factory: EventFactory = EventFactory(self)
        self._ffmpeg: FFmpegPool = FFmpegPool(self._config._encoder._max_core, self._config._encoder._max_total)
        self._tasks: TaskManager = TaskManager()

        if bot.is_alive and bot.get_me():
            self.__accept()

    def __repr__(self) -> str:
        return f"VoiceClient(connections={list(self._connections.values())!r})"

    def __accept(self) -> None:
        if self._accepting:
            return

        self._bot_id = self._bot.get_me().id
        shutil.rmtree(f"wavecache/{self._bot_id}", ignore_errors=True)
        self._accepting = True

    async def __connect(
        self,
        guild_id: hikari.Snowflake,
        channel_id: hikari.Snowflake,
        mute: bool,
        deaf: bool,
    ) -> VoiceConnection:
        connection: VoiceConnection | None = None

        try:
            if self._config.record and deaf:
                warning: str = "Voice client set to record audio but `deaf` is `True`; audio cannot be received"
                logger.warning(warning)
                warnings.warn(warning, RuntimeWarning, 1)

            server_update, state_update = await self.__request_session(guild_id, channel_id, mute, deaf)

            self.__track_channel(guild_id, channel_id)

            connection = VoiceConnection(
                self,
                guild_id,
                channel_id,
                server_update.endpoint,
                state_update.state.session_id,
                server_update.token,
            )
            connection._mute, connection._deaf = mute, deaf
            connection._is_suppressed = state_update.state.is_suppressed
            await connection._connect()

            self._connections[guild_id] = connection
            self._connectionsr[channel_id] = guild_id

            self._event_factory.emit(
                BotJoinEvent,
                bot=self._bot,
                channel_id=channel_id,
                guild_id=guild_id,
                is_deaf=deaf,
                is_mute=mute,
            )

            return connection
        except BaseException:
            await self.__teardown(guild_id, channel_id, connection, leave=True)
            raise

    async def __disconnect(
        self,
        guild_id: hikari.Snowflake,
        *,
        leave: bool = True,
    ) -> None:
        if guild_id in self._connecting:
            _, task = self._connecting[guild_id]
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        if guild_id not in self._connections:
            return

        connection: VoiceConnection = self._connections.pop(guild_id)
        connection._moved.set()
        del self._connectionsr[connection.channel_id]

        await self.__teardown(guild_id, connection._channel_id, connection, leave=leave)

        logger.info(f"Disconnected from a voice channel: GuildID={guild_id}, ChannelID={connection._channel_id}")

        self._event_factory.emit(
            BotLeaveEvent,
            bot=self._bot,
            channel_id=connection._channel_id,
            guild_id=guild_id,
        )

    def __follow(self, connection: VoiceConnection, channel_id: hikari.Snowflake) -> None:
        guild_id: hikari.Snowflake = connection._guild_id
        old_channel_id: hikari.Snowflake = connection._channel_id

        self.__untrack_channel(old_channel_id)
        self.__track_channel(guild_id, channel_id)

        del self._connectionsr[old_channel_id]
        self._connectionsr[channel_id] = guild_id
        connection._channel_id = channel_id
        connection._moved.set()

        logger.info(f"Moved to another voice channel: GuildID={guild_id}, NewChannelID={channel_id}, OldChannelID={old_channel_id}")

        self._event_factory.emit(
            BotMoveEvent,
            bot=self._bot,
            channel_id=channel_id,
            guild_id=guild_id,
            old_channel_id=old_channel_id,
        )

    async def __request_session(
        self,
        guild_id: hikari.Snowflake,
        channel_id: hikari.Snowflake,
        mute: bool,
        deaf: bool,
    ) -> tuple[hikari.VoiceServerUpdateEvent, hikari.VoiceStateUpdateEvent]:
        await self._bot.update_voice_state(guild_id, channel_id, self_mute=mute, self_deaf=deaf)

        try:
            return await asyncio.gather(
                self._bot.wait_for(
                    hikari.VoiceServerUpdateEvent, 3.0,
                    lambda e: e.guild_id == guild_id and e.endpoint is not None,
                ),
                self._bot.wait_for(
                    hikari.VoiceStateUpdateEvent, 3.0,
                    lambda e: e.guild_id == guild_id and e.state.channel_id == channel_id and e.state.user_id == self._bot_id,
                ),
            )
        except TimeoutError:
            reason: str = explain_refusal(self._bot, guild_id, channel_id)
            error: str = f"Discord didn't let the bot join the channel. {reason}"

            raise GatewayError(error) from None

    async def __start(
        self,
        guild_id: hikari.Snowflake,
        channel_id: hikari.Snowflake,
        mute: bool,
        deaf: bool,
    ) -> VoiceConnection:
        is_first: bool = guild_id not in self._connecting

        if is_first:
            self._connecting[guild_id] = (channel_id, asyncio.create_task(
                self.__connect(guild_id, channel_id, mute, deaf), name="client-connect",
            ))

        joining_id, task = self._connecting[guild_id]
        if joining_id != channel_id:
            error: str = "The bot is already joining another channel of this guild"
            raise ClientError(error)

        try:
            return await (task if is_first else asyncio.shield(task))
        except asyncio.CancelledError:
            if task.cancelled() and not asyncio.current_task().cancelling():
                error: str = "Disconnected before the connection was ready"
                raise ClientError(error) from None

            raise
        finally:
            if is_first:
                self._connecting.pop(guild_id, None)

    async def __teardown(
        self,
        guild_id: hikari.Snowflake,
        channel_id: hikari.Snowflake,
        connection: VoiceConnection | None,
        *,
        leave: bool,
    ) -> None:
        self.__untrack_channel(channel_id)

        try:
            if connection:
                await connection._disconnect()
        finally:
            if leave:
                try:
                    await self._bot.update_voice_state(guild_id, None)
                except hikari.ComponentStateConflictError:
                    logger.debug(f"Shard not connected; skipped leaving voice channel: GuildID={guild_id}")
                except Exception:
                    logger.exception(f"Failed to leave voice channel: GuildID={guild_id}, ChannelID={channel_id}")

    def __track_channel(self, guild_id: hikari.Snowflake, channel_id: hikari.Snowflake) -> None:
        members: dict[hikari.Snowflake, hikari.Member] = {}

        for state in self._bot.cache.get_voice_states_view_for_channel(guild_id, channel_id).values():
            if state.user_id == self._bot_id:
                continue

            self._cache.set_member_state(
                state.user_id,
                state.is_guild_muted or state.is_self_muted,
                state.is_guild_deafened or state.is_self_deafened,
            )

            members[state.user_id] = state.member
            self._cache.set_member_channel(state.user_id, channel_id)

        self._cache.set_channel_metadata(channel_id, VoiceChannelMetadata(guild_id, channel_id, members))

    def __untrack_channel(self, channel_id: hikari.Snowflake) -> None:
        metadata: VoiceChannelMetadata | None = self._cache.delete_channel_metadata(channel_id)
        if not metadata:
            return

        for member_id in metadata.members.keys():
            self._cache.delete_member(member_id)

    async def _connection_lost(self, connection: VoiceConnection) -> None:
        if self._connections.get(connection._guild_id) is not connection:
            return

        await self.__disconnect(connection._guild_id)

    async def _refresh_session(self, connection: VoiceConnection) -> None:
        await self._bot.update_voice_state(
            connection._guild_id, connection._channel_id,
            self_mute=connection._mute,
            self_deaf=connection._deaf,
        )

        try:
            async with asyncio.timeout(3.0):
                await connection._new_server.wait()
        except TimeoutError as e:
            error: str = "Voice server update timed out"
            raise GatewayError(error) from e

    def __require_started(self) -> None:
        if self._accepting:
            return

        if self._bot_id is None:
            error: str = "The bot hasn't started yet. Connect once it has, like in a `hikari.StartedEvent` listener"
        else:
            error: str = "This voice client is closed"

        raise ClientError(error)

    @property
    def bot(self) -> hikari.GatewayBot:
        """The linked `hikari`-based gateway application."""
        return self._bot

    async def close(self) -> None:
        """
        Disconnect each connection and clean up.
        This client can't be used afterwards, but a new one can be created.
        """

        if VoiceClient.__instance is not self:
            return

        VoiceClient.__instance = None
        self._accepting = False

        logger.info("Voice client signalled to shut down; disconnecting and cleaning up...")

        await asyncio.gather(
            *(self.__disconnect(guild_id) for guild_id in {*self._connections, *self._connecting})
        )

        if self._connectionsr:
            self._connectionsr.clear()

        if self._connections:
            self._connections.clear()

        self._cache.close()

        await self._ffmpeg.stop()

        for event_type, listener in self._listeners.items():
            self._bot.unsubscribe(event_type, listener)

    async def connect(
        self,
        guild_id: hikari.SnowflakeishOr[hikari.PartialGuild],
        channel_id: hikari.SnowflakeishOr[hikari.PartialChannel],
        *,
        mute: bool = False,
        deaf: bool | None = None,
    ) -> VoiceConnection:
        """
        Connect to a voice channel.
        If the bot is already in this channel, or already joining it, you get that same connection.

        Parameters
        ----------
        guild_id : hikari.SnowflakeishOr[hikari.PartialGuild]
            The ID of the guild to connect to.
        channel_id : hikari.SnowflakeishOr[hikari.PartialChannel]
            The ID of the voice channel to connect to.
        mute : bool
            If the bot should be muted upon joining the voice channel.
        deaf : bool | None
            If the bot should be deafened upon joining the voice channel.
            If not provided, the bot is only deafened when it isn't set to `record`.

        Returns
        -------
        VoiceConnection
            Once fully connected, the active voice connection to this guild/channel.

        Raises
        ------
        ClientError
            - If the bot hasn't started yet, or the voice client is closed.
            - If the bot is already in, or joining, another channel of this guild.
        GatewayError
            If Discord doesn't respond in time or the voice server can't be reached.
        TypeError
            - If `guild_id` or `channel_id` are not an ID or `hikari` object.
            - If `mute` or `deaf` are not `bool`.
        """

        self.__require_started()

        guild_id: hikari.Snowflake = to_snowflake(guild_id, "guild_id")
        channel_id: hikari.Snowflake = to_snowflake(channel_id, "channel_id")
        verify_type(mute, bool, "mute")

        if deaf is None:
            deaf = not self._config.record

        verify_type(deaf, bool, "deaf")

        if connection := self._connections.get(guild_id):
            if connection._channel_id == channel_id:
                return connection

            error: str = "The bot is already in another channel of this guild. Use `move()` to change channels"
            raise ClientError(error)

        logger.info(
            f"Connecting to a voice channel: GuildID={guild_id}, ChannelID={channel_id}, Mute={mute}, Deaf={deaf}"
        )

        try:
            return await self.__start(guild_id, channel_id, mute, deaf)
        except GatewayError as e:
            raise e.with_traceback(None) from e.__cause__

    @property
    def connections(self) -> Mapping[GuildID, VoiceConnection]:
        """A live view of all active voice connections."""
        return MappingProxyType(self._connections)

    async def disconnect(
        self,
        *,
        guild_id: hikari.SnowflakeishOr[hikari.PartialGuild] | None = None,
        channel_id: hikari.SnowflakeishOr[hikari.PartialChannel] | None = None,
    ) -> None:
        """
        Disconnect from a voice channel.

        Parameters
        ----------
        guild_id : hikari.SnowflakeishOr[hikari.PartialGuild] | None
            If provided, the ID of the guild that is connected.
        channel_id : hikari.SnowflakeishOr[hikari.PartialChannel] | None
            If provided, the ID of the voice channel that is connected.

        Note
        ----
        Either `guild_id` or `channel_id` must be provided.

        Raises
        ------
        ClientError
            If no active connection to the guild/channel exists.
        TypeError
            If `guild_id` or `channel_id` are not an ID or `hikari` object.
        ValueError
            If neither `guild_id` nor `channel_id` are provided.
        """

        if guild_id is None and channel_id is None:
            error: str = "A guild ID or channel ID must be provided"
            raise ValueError(error)

        if guild_id is not None:
            guild_id = to_snowflake(guild_id, "guild_id")

        if channel_id is not None:
            channel_id = to_snowflake(channel_id, "channel_id")
            guild_id = self._connectionsr.get(channel_id)

            if guild_id is None:
                guild_id = next((guild for guild, (channel, _) in self._connecting.items() if channel == channel_id), None)

        if guild_id not in self._connections and guild_id not in self._connecting:
            error: str = "No active connection to the guild/channel exists"
            raise ClientError(error)

        await self.__disconnect(hikari.Snowflake(guild_id))

    def get_connection(
        self,
        *,
        guild_id: hikari.SnowflakeishOr[hikari.PartialGuild] | None = None,
        channel_id: hikari.SnowflakeishOr[hikari.PartialChannel] | None = None,
    ) -> VoiceConnection | None:
        """
        Get an active voice connection.

        Parameters
        ----------
        guild_id : hikari.SnowflakeishOr[hikari.PartialGuild] | None
            If provided, the ID of the guild that is connected.
        channel_id : hikari.SnowflakeishOr[hikari.PartialChannel] | None
            If provided, the ID of the voice channel that is connected.

        Note
        ----
        Either `guild_id` or `channel_id` must be provided.

        Returns
        -------
        VoiceConnection | None
            If found, the active voice connection to the guild/channel.

        Raises
        ------
        TypeError
            If `guild_id` or `channel_id` are not an ID or `hikari` object.
        ValueError
            If neither `guild_id` nor `channel_id` are provided.
        """

        if guild_id is None and channel_id is None:
            error: str = "A guild ID or channel ID must be provided"
            raise ValueError(error)

        if guild_id is not None:
            guild_id = to_snowflake(guild_id, "guild_id")

        if channel_id is not None:
            guild_id = self._connectionsr.get(to_snowflake(channel_id, "channel_id"))

        return self._connections.get(guild_id)

    async def move(
        self,
        new_channel_id: hikari.SnowflakeishOr[hikari.PartialChannel],
        *,
        guild_id: hikari.SnowflakeishOr[hikari.PartialGuild] | None = None,
        old_channel_id: hikari.SnowflakeishOr[hikari.PartialChannel] | None = None,
        mute: bool | None = None,
        deaf: bool | None = None,
    ) -> VoiceConnection:
        """
        Move to another voice channel.
        Audio keeps playing, and the queue stays the same.

        Parameters
        ----------
        new_channel_id : hikari.SnowflakeishOr[hikari.PartialChannel]
            The ID of the new voice channel to move to (connect).
        guild_id : hikari.SnowflakeishOr[hikari.PartialGuild] | None
            If provided, the ID of the guild of the connection.
        old_channel_id : hikari.SnowflakeishOr[hikari.PartialChannel] | None
            If provided, the ID of the old voice channel to move from (disconnect).
        mute : bool | None
            If the bot should be muted upon moving channels.
            If not provided, this stays the same.
        deaf : bool | None
            If the bot should be deafened upon moving channels.
            If not provided, this stays the same.

        Note
        ----
        Either `guild_id` or `old_channel_id` must be provided.

        Returns
        -------
        VoiceConnection
            The same voice connection, once it's in the new channel.

        Raises
        ------
        ClientError
            - If the bot hasn't started yet, or the voice client is closed.
            - If no active voice connection already exists, or it's closed before the bot is moved.
        GatewayError
            If Discord doesn't move the bot in time, like when it isn't allowed to join the channel.
        TypeError
            - If `new_channel_id`, `guild_id`, or `old_channel_id` are not an ID or `hikari` object.
            - If `mute` or `deaf` are not `bool`.
        ValueError
            If neither of `guild_id` nor `old_channel_id` are provided.
        """

        self.__require_started()

        if guild_id is None and old_channel_id is None:
            error: str = "A guild ID or old channel ID must be provided"
            raise ValueError(error)

        channel_id: hikari.Snowflake = to_snowflake(new_channel_id, "new_channel_id")

        if guild_id is not None:
            guild_id = to_snowflake(guild_id, "guild_id")

        if old_channel_id is not None:
            guild_id = self._connectionsr.get(to_snowflake(old_channel_id, "old_channel_id"))

        if mute is not None:
            verify_type(mute, bool, "mute")

        if deaf is not None:
            verify_type(deaf, bool, "deaf")

        connection: VoiceConnection | None = self._connections.get(guild_id)
        if not connection:
            error: str = "No active connection to the guild/channel exists"
            raise ClientError(error)

        mute = connection._mute if mute is None else mute
        deaf = connection._deaf if deaf is None else deaf

        connection._moved.clear()

        if channel_id != connection._channel_id:
            connection._moving_until = asyncio.get_running_loop().time() + 5.0

        await self._bot.update_voice_state(connection._guild_id, channel_id, self_mute=mute, self_deaf=deaf)

        if channel_id != connection._channel_id:
            try:
                async with asyncio.timeout(3.0):
                    await connection._moved.wait()
            except TimeoutError:
                connection._moving_until = 0.0
                reason: str = explain_refusal(self._bot, connection._guild_id, channel_id)
                error: str = f"Discord didn't move the bot to the channel. {reason}"

                raise GatewayError(error) from None

        if self._connections.get(connection._guild_id) is not connection:
            error: str = "Disconnected before the bot was moved"
            raise ClientError(error)

        connection._mute, connection._deaf = mute, deaf
        return connection
