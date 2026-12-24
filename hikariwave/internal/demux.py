from __future__ import annotations

import struct

from hikariwave.internal.constants import Audio

__all__ = ()


MAX_ELEMENT_SIZE: int = 32 * 1024 * 1024

EBML:              int = 0x1A45DFA3
SEGMENT:           int = 0x18538067
CLUSTER:           int = 0x1F43B675
TRACKS:            int = 0x1654AE6B
TRACK_ENTRY:       int = 0xAE
TRACK_NUMBER:      int = 0xD7
TRACK_TYPE:        int = 0x83
CODEC_ID:          int = 0x86
CODEC_PRIVATE:     int = 0x63A2
CONTENT_ENCODINGS: int = 0x6D80
BLOCK_GROUP:       int = 0xA0
BLOCK:             int = 0xA1
SIMPLE_BLOCK:      int = 0xA3

AUDIO_TRACK: int = 2

CONTAINERS: frozenset[int] = frozenset((SEGMENT, CLUSTER, TRACKS, TRACK_ENTRY, BLOCK_GROUP))
VALUES: frozenset[int] = frozenset((
    TRACK_NUMBER, TRACK_TYPE, CODEC_ID, CODEC_PRIVATE, CONTENT_ENCODINGS, BLOCK, SIMPLE_BLOCK,
))

def _read_head(head: bytes) -> int:
    if len(head) < 19 or not head.startswith(b"OpusHead"):
        error: str = "Not Opus audio"
        raise UnsupportedAudio(error)

    channels: int = head[9]
    gain: int = struct.unpack_from("<h", head, 16)[0]
    mapping: int = head[18]

    if gain or mapping or channels not in (1, 2):
        error: str = f"Opus audio needs decoding (channels={channels}, gain={gain}, mapping={mapping})"
        raise UnsupportedAudio(error)

    return channels

class UnsupportedAudio(Exception):
    """Raised when audio can't be sent to Discord as it is."""

def packet_duration(packet: bytes) -> float:
    """
    Get how much audio an Opus packet contains.

    Parameters
    ----------
    packet : bytes
        The Opus packet.

    Returns
    -------
    float
        The duration of the packet, in milliseconds.
    """

    if not packet:
        return 0

    config: int = packet[0] >> 3
    code: int = packet[0] & 0b11

    if config < 12:
        duration: float = (10, 20, 40, 60)[config % 4]
    elif config < 16:
        duration: float = (10, 20)[config % 2]
    else:
        duration: float = (2.5, 5, 10, 20)[config % 4]

    if code == 0:
        return duration

    if code < 3:
        return duration * 2

    return duration * (packet[1] & 0x3F) if len(packet) > 1 else 0

class OggDemuxer:
    """Reads Opus packets from an Ogg stream."""

    __slots__ = ("channels", "_buffer", "_headers", "_packet", "_serial",)

    def __init__(self) -> None:
        """Create a new Ogg demuxer."""

        self.channels: int | None = None

        self._buffer: bytearray = bytearray()
        self._headers: int = 0
        self._packet: bytearray = bytearray()
        self._serial: int | None = None

    def feed(self, data: bytes) -> list[bytes]:
        """
        Read the packets that are complete after adding more data.

        Parameters
        ----------
        data : bytes
            The next part of the stream.

        Returns
        -------
        list[bytes]
            The Opus packets.

        Raises
        ------
        UnsupportedAudio
            If the stream isn't Opus audio that can be sent as it is.
        """

        self._buffer.extend(data)

        packets: list[bytes] = []
        position: int = 0

        while len(self._buffer) >= position + 27:
            if self._buffer[position:position + 4] != b"OggS":
                error: str = "Invalid Ogg page"
                raise UnsupportedAudio(error)

            flags: int = self._buffer[position + 5]
            serial: int = struct.unpack_from("<I", self._buffer, position + 14)[0]

            body: int = position + 27 + self._buffer[position + 26]
            if len(self._buffer) < body:
                break

            lacing: bytes = bytes(self._buffer[position + 27:body])
            end: int = body + sum(lacing)
            if len(self._buffer) < end:
                break

            if flags & 0x02 and (self._serial is None or self._headers == 2):
                self._serial = serial
                self._headers = 0
                self._packet.clear()

            if serial == self._serial:
                for size in lacing:
                    self._packet.extend(self._buffer[body:body + size])
                    body += size

                    if size == 255:
                        continue

                    packet: bytes = bytes(self._packet)
                    self._packet.clear()

                    if self._headers == 0:
                        self.channels = _read_head(packet)
                        self._headers = 1
                    elif self._headers == 1:
                        self._headers = 2
                    else:
                        packets.append(packet)

            position = end

        del self._buffer[:position]
        return packets

class WebMDemuxer:
    """Reads Opus packets from a WebM (or Matroska) stream."""

    __slots__ = ("channels", "_buffer", "_skip", "_track", "_tracks",)

    def __init__(self) -> None:
        """Create a new WebM demuxer."""

        self.channels: int | None = None

        self._buffer: bytearray = bytearray()
        self._skip: int = 0
        self._track: int | None = None
        self._tracks: list[dict[int, bytes]] = []

    def feed(self, data: bytes) -> list[bytes]:
        """
        Read the packets that are complete after adding more data.

        Parameters
        ----------
        data : bytes
            The next part of the stream.

        Returns
        -------
        list[bytes]
            The Opus packets.

        Raises
        ------
        UnsupportedAudio
            If the stream isn't Opus audio that can be sent as it is.
        """

        self._buffer.extend(data)

        packets: list[bytes] = []
        position: int = 0

        while True:
            if self._skip:
                skipped: int = min(self._skip, len(self._buffer) - position)
                self._skip -= skipped
                position += skipped

                if self._skip:
                    break

            element: tuple[int, int] | None = self._read_number(position, keep_marker=True)
            if not element:
                break

            id_, start = element

            element = self._read_number(start)
            if not element:
                break

            size, start = element

            if id_ in CONTAINERS:
                if id_ == TRACK_ENTRY:
                    self._tracks.append({})
                elif id_ == CLUSTER and self._track is None:
                    self._select_track()

                position = start
                continue

            if size is None:
                error: str = "Invalid WebM element size"
                raise UnsupportedAudio(error)

            if id_ not in VALUES:
                self._skip = size
                position = start
                continue

            if size > MAX_ELEMENT_SIZE:
                error: str = "WebM element is too large"
                raise UnsupportedAudio(error)

            if len(self._buffer) < start + size:
                break

            value: bytes = bytes(self._buffer[start:start + size])
            position = start + size

            if id_ in (BLOCK, SIMPLE_BLOCK):
                if packet := self._read_block(value):
                    packets.append(packet)
            elif self._tracks:
                self._tracks[-1][id_] = value

        del self._buffer[:position]
        return packets

    def _read_block(self, block: bytes) -> bytes | None:
        length: int = 9 - block[0].bit_length() if block else 0

        if len(block) < length + 3 or not 1 <= length <= 8:
            error: str = "Invalid WebM block"
            raise UnsupportedAudio(error)

        track: int = int.from_bytes(block[:length], "big") ^ (1 << 7 * length)
        if track != self._track:
            return None

        if block[length + 2] & 0x06:
            error: str = "WebM blocks with multiple packets aren't supported"
            raise UnsupportedAudio(error)

        return block[length + 3:]

    def _read_number(self, position: int, *, keep_marker: bool = False) -> tuple[int | None, int] | None:
        if len(self._buffer) <= position:
            return None

        length: int = 9 - self._buffer[position].bit_length()
        if length > (4 if keep_marker else 8):
            error: str = "Invalid WebM element"
            raise UnsupportedAudio(error)

        end: int = position + length
        if len(self._buffer) < end:
            return None

        value: int = int.from_bytes(self._buffer[position:end], "big")
        if keep_marker:
            return value, end

        value ^= 1 << 7 * length

        return (None if value == (1 << 7 * length) - 1 else value), end

    def _select_track(self) -> None:
        tracks: list[dict[int, bytes]] = [
            track for track in self._tracks if int.from_bytes(track.get(TRACK_TYPE, b""), "big") == AUDIO_TRACK
        ]

        if len(tracks) != 1 or CONTENT_ENCODINGS in tracks[0]:
            error: str = "WebM file doesn't have exactly one plain audio track"
            raise UnsupportedAudio(error)

        self.channels = _read_head(tracks[0].get(CODEC_PRIVATE, b""))
        self._track = int.from_bytes(tracks[0].get(TRACK_NUMBER, b""), "big")

class OpusDemuxer:
    """Reads Opus packets that can be sent to Discord as they are, from an Ogg or WebM stream."""

    __slots__ = ("_demuxer", "_start", "_started",)

    def __init__(self) -> None:
        """Create a new Opus demuxer."""

        self._demuxer: OggDemuxer | WebMDemuxer | None = None
        self._start: bytes = b""
        self._started: bool = False

    @property
    def channels(self) -> int | None:
        """The amount of channels in the audio, once known."""
        return self._demuxer.channels if self._demuxer else None

    def feed(self, data: bytes) -> list[bytes]:
        """
        Read the packets that are complete after adding more data.

        Parameters
        ----------
        data : bytes
            The next part of the stream.

        Returns
        -------
        list[bytes]
            The Opus packets, each containing 20 milliseconds of audio.

        Raises
        ------
        UnsupportedAudio
            If the stream isn't Opus audio that can be sent as it is.
        """

        if not self._demuxer:
            data = self._start + bytes(data)

            if len(data) < 4:
                self._start = data
                return []

            if data.startswith(b"OggS"):
                self._demuxer = OggDemuxer()
            elif data.startswith(EBML.to_bytes(4, "big")):
                self._demuxer = WebMDemuxer()
            else:
                error: str = "Not an Ogg or WebM file"
                raise UnsupportedAudio(error)

        packets: list[bytes] = []

        for packet in self._demuxer.feed(data):
            if packet_duration(packet) == Audio.FRAME_LENGTH:
                self._started = True
                packets.append(packet)
            elif not self._started:
                error: str = f"Opus packets aren't {Audio.FRAME_LENGTH} milliseconds long"
                raise UnsupportedAudio(error)

        return packets
