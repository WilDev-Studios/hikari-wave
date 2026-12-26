from __future__ import annotations

import hikari

__all__ = ()


def _get_permissions(
    bot: hikari.GatewayBot,
    channel: hikari.PermissibleGuildChannel,
) -> hikari.Permissions | None:
    guild: hikari.GatewayGuild | None = bot.cache.get_guild(channel.guild_id)
    member: hikari.Member | None = bot.cache.get_member(channel.guild_id, bot.get_me().id)

    if guild is None or member is None:
        return None

    if guild.owner_id == member.id:
        return hikari.Permissions.all_permissions()

    everyone_id: hikari.Snowflake = channel.guild_id
    role_ids: set[hikari.Snowflake] = {everyone_id, *member.role_ids}
    permissions: hikari.Permissions = hikari.Permissions.NONE

    for role_id in role_ids:
        role: hikari.Role | None = bot.cache.get_role(role_id)
        if role is None:
            return None

        permissions |= role.permissions

    if permissions & hikari.Permissions.ADMINISTRATOR:
        return hikari.Permissions.all_permissions()

    for target_ids in ({everyone_id}, role_ids - {everyone_id}, {member.id}):
        overwrites: list[hikari.PermissionOverwrite] = [
            overwrite for target_id, overwrite in channel.permission_overwrites.items() if target_id in target_ids
        ]

        for overwrite in overwrites:
            permissions &= ~overwrite.deny

        for overwrite in overwrites:
            permissions |= overwrite.allow

    return permissions

def explain_refusal(bot: hikari.GatewayBot, guild_id: hikari.Snowflake, channel_id: hikari.Snowflake) -> str:
    """
    Find out why Discord doesn't let the bot into a voice channel, as far as `hikari`'s cache can tell.

    Parameters
    ----------
    bot : hikari.GatewayBot
        The bot that can't join.
    guild_id : hikari.Snowflake
        The ID of the guild.
    channel_id : hikari.Snowflake
        The ID of the voice channel.

    Returns
    -------
    str
        The most likely reason.
    """

    channel: hikari.PermissibleGuildChannel | None = bot.cache.get_guild_channel(channel_id)

    if channel is None:
        return "Check that both IDs are right, and that the bot can see the channel"

    if channel.guild_id != guild_id:
        return "The channel belongs to another guild"

    if not isinstance(channel, (hikari.GuildVoiceChannel, hikari.GuildStageChannel)):
        return "It isn't a voice channel"

    permissions: hikari.Permissions | None = _get_permissions(bot, channel)

    if permissions is not None:
        if not permissions & hikari.Permissions.VIEW_CHANNEL:
            return "The bot needs the `View Channel` permission there"

        if not permissions & hikari.Permissions.CONNECT:
            return "The bot needs the `Connect` permission there"

    return "The channel may be full, or Discord may have a problem"
