"""Tests for converting recorded speech."""

from __future__ import annotations

from hikariwave import ClientError, MemberSpeechEvent
from hikariwave.event.events import member

import pytest

SILENCE = b"\xF8\xFF\xFE"


def make_speech(packets) -> MemberSpeechEvent:
    event = object.__new__(MemberSpeechEvent)
    object.__setattr__(event, "opus", packets)
    return event


@pytest.mark.skipif(member.decode is None, reason="Needs hikari-wave-codec")
@pytest.mark.parametrize("settings,size", [({}, 192_000), ({"rate": 16_000, "channels": 1}, 32_000)])
def test_pcm(settings, size):
    assert make_speech([SILENCE] * 50).to_pcm(**settings) == bytes(size)


@pytest.mark.skipif(member.decode is None, reason="Needs hikari-wave-codec")
def test_pcm_refuses_other_rates():
    with pytest.raises(ValueError):
        make_speech([SILENCE]).to_pcm(rate=44_100)


def test_pcm_without_the_codec(monkeypatch):
    monkeypatch.setattr(member, "decode", None)

    with pytest.raises(ClientError):
        make_speech([SILENCE]).to_pcm()
