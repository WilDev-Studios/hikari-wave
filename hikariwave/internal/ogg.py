from __future__ import annotations

import struct
import zlib

from hikariwave.internal.constants import Audio

__all__ = ()


PACKETS_PER_PAGE: int = 40

_REVERSED_BITS: bytes = bytes(int(f"{value:08b}"[::-1], 2) for value in range(256))

def _checksum(data: bytes) -> int:
    crc: int = zlib.crc32(data.translate(_REVERSED_BITS), 0xFFFFFFFF) ^ 0xFFFFFFFF
    return int.from_bytes(crc.to_bytes(4, "little").translate(_REVERSED_BITS), "big")

def _create_page(packets: list[bytes], *, flags: int, position: int, sequence: int) -> bytes:
    sizes: bytes = b''.join(
        b'\xFF' * (len(packet) // 255) + bytes([len(packet) % 255]) for packet in packets
    )
    header: bytes = struct.pack("<4sBBqII", b"OggS", 0, flags, position, 1, sequence)
    body: bytes = bytes([len(sizes)]) + sizes + b''.join(packets)

    return header + struct.pack("<I", _checksum(header + bytes(4) + body)) + body

def opus_to_ogg(packets: list[bytes]) -> bytes:
    """
    Wrap Opus packets in an Ogg container, without re-encoding them.

    Parameters
    ----------
    packets : list[bytes]
        The Opus packets, each containing one frame of audio.

    Returns
    -------
    bytes
        The contents of a playable `.ogg` file.
    """

    head: bytes = struct.pack("<8sBBHIhB", b"OpusHead", 1, 2, 0, Audio.SAMPLING_RATE, 0, 0)
    tags: bytes = struct.pack("<8sI11sI", b"OpusTags", 11, b"hikari-wave", 0)

    pages: list[bytes] = [
        _create_page([head], flags=0x02, position=0, sequence=0),
        _create_page([tags], flags=0x00, position=0, sequence=1),
    ]

    for start in range(0, len(packets), PACKETS_PER_PAGE):
        end: int = min(start + PACKETS_PER_PAGE, len(packets))
        pages.append(_create_page(
            packets[start:end],
            flags=0x04 if end == len(packets) else 0x00,
            position=end * Audio.SAMPLES_PER_FRAME,
            sequence=len(pages),
        ))

    return b''.join(pages)
