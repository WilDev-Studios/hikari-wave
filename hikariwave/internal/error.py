from __future__ import annotations

__all__ = (
    "ClientError",
    "GatewayError",
    "ServerError",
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
