"""Tests for the FFmpeg pool and worker. The ones that need FFmpeg are skipped without it."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, make_client, until
from hikariwave.audio import ffmpeg as ffmpeg_module
from hikariwave.audio.ffmpeg import FFmpegPool, FFmpegWorker
from hikariwave.audio.source import (
    AudioInput,
    AudioSource,
    BufferAudioSource,
    FileAudioSource,
)

import asyncio
import pytest
import shutil
import subprocess
import wave

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg isn't installed")


def test_only_ffmpeg_needs_a_slot(server, monkeypatch):
    started = []

    class FakeProcess:
        async def start(self, args, *, stdin):
            started.append(args)
            await asyncio.Event().wait()

        async def terminate(self):
            pass

    async def transcode(audio, *_):
        return audio.content == b"supported"

    async def pass_through(*_):
        return False

    monkeypatch.setattr(ffmpeg_module, "FFmpegProcess", FakeProcess)
    monkeypatch.setattr(ffmpeg_module, "pass_through", pass_through)
    monkeypatch.setattr(ffmpeg_module, "transcode", transcode)

    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        encoders, store = connection.player._encoders, connection.player._store
        pool = FFmpegPool(1, 1)

        await pool.submit(BufferAudioSource(b"unsupported"), store)
        first = next(iter(encoders))
        await until(lambda: started)

        await pool.submit(BufferAudioSource(b"unsupported"), store)
        await pool.submit(BufferAudioSource(b"supported"), store)
        await until(lambda: len(encoders) == 2)
        assert len(started) == 1

        first.cancel()
        await until(lambda: len(started) == 2)

        for encoder in tuple(encoders):
            encoder.cancel()

        await until(lambda: not encoders)
        assert not pool._slots.locked()
        assert not pool._workers

        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


async def play_file(path):
    return await play_source(FileAudioSource(str(path)))


async def play_source(source):
    client = await make_client()
    client._ffmpeg = FFmpegPool(2, 4)
    connection = await client.connect(GUILD_ID, CHANNEL_ID)
    client._bot.events.clear()

    await connection.player.play(source)
    await until(connection.player._player_task.done, timeout=20)
    await client.disconnect(guild_id=GUILD_ID)

    return [name for name in client._bot.names() if name.startswith("Audio")]


@needs_ffmpeg
def test_file_plays(server, tmp_path):
    path = tmp_path / "audio.wav"

    with wave.open(str(path), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(48000)
        file.writeframes(bytes(48000))

    assert asyncio.run(play_file(path)) == ["AudioBeginEvent", "AudioEndEvent"]
    assert len(server.packets) >= 25


@needs_ffmpeg
def test_broken_file_is_skipped(server, tmp_path):
    path = tmp_path / "broken.mp3"
    path.write_bytes(b"not audio")

    assert asyncio.run(play_file(path)) == ["AudioErrorEvent"]
    assert not server.packets

@needs_ffmpeg
def test_failed_audio_is_retried(server, tmp_path, monkeypatch):
    path = tmp_path / "broken.mp3"
    path.write_bytes(b"not audio")

    attempts = []
    start_encode = FFmpegWorker._encode

    async def encode(self, *args):
        attempts.append(1)
        await start_encode(self, *args)

    monkeypatch.setattr(FFmpegWorker, "_encode", encode)

    asyncio.run(play_file(path))
    assert len(attempts) == 3

def make_audio(path, *options):
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=0.5", *options, str(path)], check=True,
    )


@needs_ffmpeg
def test_custom_source(server, tmp_path):
    good, broken = tmp_path / "good.wav", tmp_path / "broken.wav"
    broken.write_bytes(b"not audio")
    make_audio(good)

    class CustomSource(AudioSource):
        def __init__(self) -> None:
            super().__init__(name="custom")

        async def resolve(self, *, refresh=False):
            return AudioInput(str(good if refresh else broken))

    first, second = CustomSource(), CustomSource()
    assert first == first
    assert first != second
    assert len({first, second}) == 2

    assert asyncio.run(play_source(first)) == ["AudioBeginEvent", "AudioEndEvent"]
    assert asyncio.run(play_source(AudioSource())) == ["AudioErrorEvent"]

@needs_ffmpeg
@pytest.mark.parametrize("name,options", [
    ("audio.mp3", ()),
    ("audio.m4a", ("-c:a", "aac", "-movflags", "faststart")),
    ("audio.aac", ()),
    ("audio.flac", ()),
    ("audio.wav", ()),
    ("opus.ogg", ("-c:a", "libopus")),
    ("vorbis.ogg", ("-c:a", "libvorbis")),
    ("opus.webm", ("-c:a", "libopus")),
    ("vorbis.webm", ("-c:a", "libvorbis")),
])
def test_supported_formats(server, tmp_path, name, options):
    path = tmp_path / name
    make_audio(path, *options)

    for source in (FileAudioSource(str(path)), BufferAudioSource(path.read_bytes())):
        assert asyncio.run(play_source(source)) == ["AudioBeginEvent", "AudioEndEvent"]
