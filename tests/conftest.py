from fakes import FakeUDP, FakeVoiceServer
from hikariwave.internal import websocket
from hikariwave.networking.server import VoiceServer

import pytest


@pytest.fixture(autouse=True)
def _temporary_directory(tmp_path, monkeypatch):
    """Keep `wavecache/` out of the repository."""

    monkeypatch.chdir(tmp_path)


@pytest.fixture
def server(monkeypatch) -> FakeVoiceServer:
    """Replace Discord's voice server, both the websocket and UDP sides."""

    fake = FakeVoiceServer()

    async def connect_udp(self, *_):
        self._udp = FakeUDP(fake.packets)
        return "127.0.0.1", 1

    monkeypatch.setattr(websocket.websockets, "connect", fake.connect)
    monkeypatch.setattr(VoiceServer, "connect", connect_udp)
    return fake
