"""Tests for wrapping received audio in an Ogg file."""

from __future__ import annotations

from hikariwave.internal.ogg import opus_to_ogg

import pytest
import shutil
import struct
import subprocess

SILENCE = b"\xF8\xFF\xFE"


def slow_checksum(data: bytes) -> int:
    """The checksum exactly as the Ogg specification describes it."""

    crc = 0

    for byte in data:
        crc ^= byte << 24

        for _ in range(8):
            crc = (crc << 1 ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF

    return crc


def read_ogg(data: bytes) -> tuple[list[bytes], list[tuple[int, int, int]]]:
    """Return the packets, and the flags, position and sequence of each page."""

    packets, pages, packet = [], [], b""

    while data:
        magic, _, flags, position, _, sequence, checksum, count = struct.unpack("<4sBBqIIIB", data[:27])
        sizes = data[27:27 + count]
        end = 27 + count + sum(sizes)

        assert magic == b"OggS"
        assert checksum == slow_checksum(data[:22] + bytes(4) + data[26:end])
        pages.append((flags, position, sequence))

        offset = 27 + count
        for size in sizes:
            packet += data[offset:offset + size]
            offset += size

            if size < 255:
                packets.append(packet)
                packet = b""

        data = data[end:]

    return packets, pages


@pytest.mark.parametrize("sizes", [[1], [254, 255, 256, 510, 1275], [1275] * 100, [3] * 40, [3] * 41])
def test_packets_are_unchanged(sizes):
    packets = [bytes([index % 256]) * size for index, size in enumerate(sizes)]
    (head, tags, *audio), pages = read_ogg(opus_to_ogg(packets))

    assert head.startswith(b"OpusHead")
    assert tags.startswith(b"OpusTags")
    assert audio == packets

    assert [sequence for _, _, sequence in pages] == list(range(len(pages)))
    assert pages[0][0] == 2
    assert [flags for flags, _, _ in pages[1:]] == [0] * (len(pages) - 2) + [4]
    assert pages[-1][1] == len(packets) * 960


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg isn't installed")
def test_ffmpeg_can_read_it(tmp_path):
    path = tmp_path / "speech.ogg"
    path.write_bytes(opus_to_ogg([SILENCE] * 150))

    result = subprocess.run(
        ["ffmpeg", "-v", "warning", "-nostdin", "-xerror", "-i", str(path), "-f", "s16le", "-ac", "1", "-ar", "48000", "-"],
        capture_output=True, check=True,
    )

    assert not result.stderr
    assert len(result.stdout) == 150 * 960 * 2
