"""Tests for explaining why the bot can't join a voice channel."""

from __future__ import annotations

from fakes import BOT_ID, CHANNEL_ID, GUILD_ID
from hikari import Permissions
from hikariwave.internal.permissions import explain_refusal
from types import SimpleNamespace

import hikari
import pytest

ROLE_ID = 70
JOINABLE = Permissions.VIEW_CHANNEL | Permissions.CONNECT


def explain(
    *, kind=hikari.GuildVoiceChannel, guild_id=GUILD_ID, owner_id=0, everyone=JOINABLE, role=Permissions.NONE, **overwrites,
):
    channel = object.__new__(type("Channel", (kind,), {
        "guild_id": guild_id,
        "permission_overwrites": {
            {"_everyone": GUILD_ID, "_role": ROLE_ID, "_bot": BOT_ID}[target]: SimpleNamespace(allow=allow, deny=deny)
            for target, (allow, deny) in overwrites.items()
        },
    }))
    roles = {GUILD_ID: SimpleNamespace(permissions=everyone), ROLE_ID: SimpleNamespace(permissions=role)}

    return explain_refusal(SimpleNamespace(
        get_me=lambda: SimpleNamespace(id=BOT_ID),
        cache=SimpleNamespace(
            get_guild_channel=lambda _: channel,
            get_guild=lambda _: SimpleNamespace(owner_id=owner_id),
            get_member=lambda *_: SimpleNamespace(id=BOT_ID, role_ids=[ROLE_ID]),
            get_role=roles.get,
        ),
    ), GUILD_ID, CHANNEL_ID)


ALLOWED = "may be full"
NONE = Permissions.NONE
CONNECT = Permissions.CONNECT


@pytest.mark.parametrize("settings,expected", [
    ({}, ALLOWED),
    ({"kind": hikari.GuildStageChannel}, ALLOWED),
    ({"kind": hikari.GuildTextChannel}, "isn't a voice channel"),
    ({"guild_id": 99}, "another guild"),
    ({"everyone": NONE}, "View Channel"),
    ({"everyone": Permissions.VIEW_CHANNEL}, "Connect"),
    ({"everyone": NONE, "owner_id": BOT_ID}, ALLOWED),
    ({"everyone": NONE, "role": Permissions.ADMINISTRATOR}, ALLOWED),
    ({"_everyone": (NONE, CONNECT)}, "Connect"),
    ({"_everyone": (NONE, CONNECT), "_role": (CONNECT, NONE)}, ALLOWED),
    ({"_role": (NONE, CONNECT)}, "Connect"),
    ({"_role": (NONE, CONNECT), "_bot": (CONNECT, NONE)}, ALLOWED),
])
def test_reasons(settings, expected):
    assert expected in explain(**settings)
