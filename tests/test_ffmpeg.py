"""Tests for the FFmpeg pool and worker. The ones that need FFmpeg are skipped without it."""

from __future__ import annotations

from fakes import CHANNEL_ID, GUILD_ID, make_client, until
from hikariwave.audio.ffmpeg import FFmpegPool, FFmpegWorker
from hikariwave.audio.source import FileAudioSource

import asyncio
import pytest
import shutil
import wave

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg isn't installed")


def test_pool_reuses_slots(server, monkeypatch):
    running = []

    async def encode(self, source, connection, generation):
        running.append(source)
        await asyncio.sleep(0.01)
        running.remove(source)

    monkeypatch.setattr(FFmpegWorker, "encode", encode)

    async def run():
        client = await make_client()
        connection = await client.connect(GUILD_ID, CHANNEL_ID)
        pool = FFmpegPool(1, 1)

        for number in range(4):
            async with asyncio.timeout(1):
                await pool.submit(number, connection)

            await asyncio.sleep(0)
            assert len(running) <= 1

        # Cancelled before it starts
        for encoder in tuple(connection.player._encoders):
            encoder.cancel()

        async with asyncio.timeout(1):
            await pool.submit(5, connection)

        for encoder in tuple(connection.player._encoders):
            encoder.cancel()

        async with asyncio.timeout(1):
            await pool.submit(6, connection)

        await client.disconnect(guild_id=GUILD_ID)

    asyncio.run(run())


async def play_file(path):
    client = await make_client()
    client._ffmpeg = FFmpegPool(2, 4)
    connection = await client.connect(GUILD_ID, CHANNEL_ID)
    client._bot.events.clear()

    await connection.player.play(FileAudioSource(str(path)))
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
