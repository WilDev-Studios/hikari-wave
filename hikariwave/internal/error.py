from __future__ import annotations

__all__ = (
    "ClientError",
    "GatewayError",
    "ServerError",
    "SourceError",
    "WaveError",
)

class WaveError(Exception):
    """Base of every error specific to `hikari-wave`."""

class ClientError(WaveError):
    """Raised when an error occurs with a voice client."""

class GatewayError(WaveError):
    """Raised when an error occurs with a voice system gateway."""

class ServerError(WaveError):
    """Raised when an error occurs with a voice system server."""

class SourceError(WaveError):
    """Raised when the audio of a source can't be found or read."""
