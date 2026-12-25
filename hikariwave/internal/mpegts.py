from __future__ import annotations

__all__ = ()

PACKET_SIZE: int = 188
SYNC_BYTE: int = 0x47

AUDIO_TYPES: frozenset[int] = frozenset((0x03, 0x04, 0x0F))

class TSDemuxer:
    """Reads the first audio track of an MPEG-TS stream."""

    __slots__ = ("found", "_audio_id", "_buffer", "_table_id",)

    def __init__(self) -> None:
        """Create a new MPEG-TS demuxer."""

        self.found: bool = False

        self._audio_id: int | None = None
        self._buffer: bytearray = bytearray()
        self._table_id: int | None = None

    def feed(self, data: bytes) -> bytes:
        """
        Read the audio that is complete after adding more data.

        Parameters
        ----------
        data : bytes
            The next part of the stream.

        Returns
        -------
        bytes
            The next part of the audio, as an MP3 or AAC file.
        """

        self._buffer.extend(data)

        audio: bytearray = bytearray()
        position: int = 0

        while len(self._buffer) >= position + PACKET_SIZE:
            if self._buffer[position] != SYNC_BYTE:
                position += 1
                continue

            audio += self._read_packet(bytes(self._buffer[position:position + PACKET_SIZE]))
            position += PACKET_SIZE

        del self._buffer[:position]
        return bytes(audio)

    def reset(self) -> None:
        """Prepare for a new part of the stream, which can use different tracks."""

        self._audio_id = None
        self._buffer.clear()
        self._table_id = None

    def _read_packet(self, packet: bytes) -> bytes:
        is_start: bool = bool(packet[1] & 0x40)
        id_: int = (packet[1] & 0x1F) << 8 | packet[2]
        start: int = 4

        if packet[3] & 0x20:
            start += 1 + packet[4]

        if not packet[3] & 0x10 or start >= PACKET_SIZE:
            return b""

        payload: bytes = packet[start:]

        if id_ == 0 and is_start:
            self._read_programs(payload)
        elif id_ == self._table_id and is_start:
            self._read_tracks(payload)
        elif id_ == self._audio_id:
            if is_start and payload.startswith(b"\0\0\1") and len(payload) > 8:
                return payload[9 + payload[8]:]

            return payload

        return b""

    def _read_programs(self, payload: bytes) -> None:
        section: bytes = payload[1 + payload[0]:]

        for start in range(8, self._get_end(section), 4):
            program: int = int.from_bytes(section[start:start + 2], "big")

            if program:
                self._table_id = int.from_bytes(section[start + 2:start + 4], "big") & 0x1FFF
                return

    def _read_tracks(self, payload: bytes) -> None:
        section: bytes = payload[1 + payload[0]:]
        if len(section) < 12:
            return

        start: int = 12 + (int.from_bytes(section[10:12], "big") & 0x0FFF)

        while start + 5 <= self._get_end(section):
            if section[start] in AUDIO_TYPES:
                self._audio_id = int.from_bytes(section[start + 1:start + 3], "big") & 0x1FFF
                self.found = True
                return

            start += 5 + (int.from_bytes(section[start + 3:start + 5], "big") & 0x0FFF)

    def _get_end(self, section: bytes) -> int:
        length: int = int.from_bytes(section[1:3], "big") & 0x0FFF

        return min(3 + length - 4, len(section))
