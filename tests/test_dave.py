"""Tests for `DAVEManager`, with a pretend `davey` session that follows its state rules."""

from __future__ import annotations

from fakes import BOT_ID, CHANNEL_ID, GUILD_ID, MEMBER_ID, make_client, until
from hikariwave.internal import dave as dave_module
from hikariwave.internal.constants import Opcode
from hikariwave.internal.dave import DAVEManager
from types import SimpleNamespace

import asyncio
import logging
import pytest
import struct


class FakeSession:
    def __init__(self, *_) -> None:
        self.ready = False
        self.key = None
        self.epoch = 0
        self.packages = 0
        self.pending = {}

    @property
    def can_encrypt(self) -> bool:
        return self.ready and self.key is not None

    def reset(self) -> None:
        self.epoch = 0

    def reinit(self, *_) -> None:
        self.reset()

    def get_serialized_key_package(self) -> bytes:
        self.packages += 1
        return b"package%d" % self.packages

    def set_external_sender(self, _) -> None:
        pass

    def set_passthrough_mode(self, *_) -> None:
        pass

    def process_proposals(self, _, proposals, *__):
        return SimpleNamespace(commit=b"COMMIT", welcome=b"WELCOME" if proposals == b"add" else None)

    def process_welcome(self, welcome) -> None:
        if welcome != b"package%d" % self.packages:
            raise ValueError("no matching key package")

        self.epoch += 1

    def process_commit(self, commit) -> bool:
        if commit == b"ignored":
            return False

        self.epoch += 1
        return True

    def prepare_transition(self, transition_id, version) -> None:
        if version:
            self.ready = True

        self.pending[transition_id] = version

        if transition_id == 0:
            self.execute_transition(0)

    def execute_transition(self, transition_id) -> bool:
        if transition_id not in self.pending:
            return False

        self.key = self.epoch if self.pending.pop(transition_id) else None
        return True

    def encrypt_opus(self, opus) -> bytes:
        return b"E%d:" % self.key + opus


class Harness:
    def __init__(self, members=(5,)) -> None:
        self.sent = []

        async def send(data):
            self.sent.append(data)

        self.dave = DAVEManager(SimpleNamespace(
            _websocket=SimpleNamespace(send_bytes=send, send_json=send),
            _connection=SimpleNamespace(_channel_id=2, _client=SimpleNamespace(
                _bot_id=1, _cache=SimpleNamespace(get_channel_member_ids=lambda _: members),
            )),
        ))

    async def join(self, transition_id: int) -> None:
        await self.dave.initialize_session(1)
        await self.dave.set_external_sender(b"sender")
        await self.welcome(transition_id)

    async def welcome(self, transition_id: int) -> None:
        package = next(data for data in reversed(self.sent) if data[0] == Opcode.DAVE_MLS_KEY_PACKAGE)[1:]
        await self.dave.handle_welcome(struct.pack(">H", transition_id) + package)


@pytest.fixture(autouse=True)
def _fake_session(monkeypatch):
    monkeypatch.setattr(dave_module.davey, "DaveSession", FakeSession)


def test_joining_a_call_encrypts_audio():
    async def run():
        harness = Harness()
        await harness.join(0)

        assert harness.dave.encrypt_opus(b"a") == b"E1:a"
        assert [data[0] for data in harness.sent] == [Opcode.DAVE_MLS_KEY_PACKAGE]

    asyncio.run(run())


def test_keys_change_when_the_transition_is_executed():
    async def run():
        harness = Harness()
        await harness.join(0)
        await harness.dave.handle_commit(struct.pack(">H", 5) + b"commit")

        assert harness.dave.encrypt_opus(b"a") == b"E1:a"
        await harness.dave.handle_execute_transition(5)
        assert harness.dave.encrypt_opus(b"a") == b"E2:a"

    asyncio.run(run())


@pytest.mark.parametrize("proposals,expected", [(b"add", b"COMMITWELCOME"), (b"remove", b"COMMIT")])
def test_commit_has_no_extra_bytes(proposals, expected):
    async def run():
        harness = Harness()
        await harness.join(0)
        await harness.dave.handle_proposals(b"\0" + proposals, [5])
        assert harness.sent[-1] == bytes([Opcode.DAVE_MLS_COMMIT_WELCOME]) + expected

    asyncio.run(run())


def test_failed_welcome_recovers():
    async def run():
        harness = Harness()
        await harness.join(0)
        await harness.dave.handle_welcome(struct.pack(">H", 9) + b"wrong")

        report = next(data for data in harness.sent if isinstance(data, dict))
        assert report == {"op": Opcode.DAVE_MLS_INVALID_COMMIT_WELCOME, 'd': {"transition_id": 9}}
        assert harness.sent[-1][0] == Opcode.DAVE_MLS_KEY_PACKAGE

    asyncio.run(run())


def test_audio_is_never_sent_unencrypted(monkeypatch, caplog):
    async def run():
        harness = Harness()
        await harness.dave.initialize_session(1)

        now = 100.0
        monkeypatch.setattr(dave_module, "time", SimpleNamespace(monotonic=lambda: now))

        with caplog.at_level(logging.WARNING, logger="wave.dave"):
            assert harness.dave.encrypt_opus(b"a") is None
            assert not caplog.records

            now += 5
            assert harness.dave.encrypt_opus(b"a") is None
            assert harness.dave.encrypt_opus(b"a") is None
            assert len(caplog.records) == 1

    asyncio.run(run())


def test_calls_without_dave_are_untouched():
    async def run():
        harness = Harness()
        assert harness.dave.encrypt_opus(b"a") == b"a"

        await harness.join(0)
        await harness.dave.handle_prepare_transition(7, 0)
        assert harness.dave.encrypt_opus(b"a") == b"E1:a"

        await harness.dave.handle_execute_transition(7)
        assert harness.dave.encrypt_opus(b"a") == b"a"

        await harness.dave.handle_prepare_epoch(8, 1, 1)
        assert harness.dave.encrypt_opus(b"a") == b"a"

        await harness.welcome(8)
        await harness.dave.handle_execute_transition(8)
        assert harness.dave.encrypt_opus(b"a") == b"E1:a"

    asyncio.run(run())

def test_discord_says_who_is_in_the_call(server):
    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        expected = []

        async def handle_proposals(_, user_ids):
            expected.append(set(user_ids))

        connection._gateway._dave = SimpleNamespace(handle_proposals=handle_proposals)
        proposals = struct.pack(">HB", 1, Opcode.DAVE_MLS_PROPOSALS)

        server.socket.say(Opcode.CLIENTS_CONNECT, {"user_ids": ["60", "61"]})
        server.socket.incoming.put_nowait(proposals)
        server.socket.say(Opcode.CLIENT_DISCONNECT, {"user_id": "61"})
        server.socket.incoming.put_nowait(proposals)
        await until(lambda: len(expected) == 2)

        assert expected == [{BOT_ID, MEMBER_ID, 60, 61}, {BOT_ID, MEMBER_ID, 60}]
        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())

def test_encrypted_speech_is_never_returned():
    async def run():
        harness = Harness()
        assert harness.dave.decrypt(5, b"opus\xfa\xfa") == b"opus\xfa\xfa"

        await harness.dave.initialize_session(1)
        assert harness.dave.decrypt(5, b"opus\xfa\xfa") is None
        assert harness.dave.decrypt(5, b"opus") == b"opus"

    asyncio.run(run())
