from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

__all__ = (
    "Result",
    "ResultReason",
)

class ResultReason(IntEnum):
    """Reasons for a failed result state."""

    EMPTY_HISTORY = 0
    """The audio history was empty."""
    EMPTY_QUEUE   = 1
    """The audio queue was empty."""
    INVALID       = 2
    """The operation is invalid based on current state."""
    NO_TRACK      = 3
    """No audio is currently playing."""
    NOT_FOUND     = 4
    """The requested object could not be found."""
    PAUSED        = 5
    """The player is already paused."""
    PLAYING       = 6
    """The player is already playing."""
    FULL_QUEUE    = 7
    """The audio queue has no more space."""
    DISCONNECTED  = 8
    """The player's voice connection has been closed."""
    NOT_SEEKABLE  = 9
    """The audio is live, so it only has one position."""

@dataclass(frozen=True, slots=True)
class Result:
    """
    The output of a method for UX.

    Can be silently ignored or used for further functionality.
    """

    success: bool
    """If the method succeeded."""
    reason: ResultReason | None
    """The reason for a failed state, if failed."""

    def __bool__(self) -> bool:
        return self.success

    @staticmethod
    def failed(reason: ResultReason) -> Result:
        """Create a `FAILED` result."""
        return Result(False, reason)

    @staticmethod
    def succeeded() -> Result:
        """Create a `SUCCEEDED` result."""
        return Result(True, None)
