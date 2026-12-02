"""Back off from ChargePoint while it is answering HTTP 403.

ChargePoint's bot protection answers 403 to requests it has flagged. Home
Assistant retries a failed setup every few seconds (at most ~80s apart), and
hammering the API while flagged tends to keep the block in place. This tracks
an exponential cooldown per config entry; while it runs, setup and coordinator
updates fail fast without sending any request.
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from .python_chargepoint.exceptions import CommunicationError

BACKOFF_INITIAL = 5 * 60
BACKOFF_MAX = 6 * 60 * 60


def is_forbidden(exc: Optional[BaseException]) -> bool:
    """Return True if exc is a ChargePoint CommunicationError for an HTTP 403."""
    if not isinstance(exc, CommunicationError):
        return False
    status = getattr(exc.response, "status", None)
    return isinstance(status, int) and status == 403


class ForbiddenBackoff:
    """Exponential cooldown after HTTP 403 responses."""

    def __init__(
        self,
        initial: float = BACKOFF_INITIAL,
        maximum: float = BACKOFF_MAX,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._initial = initial
        self._maximum = maximum
        self._clock = clock
        self._delay = 0.0
        self._until = 0.0

    def remaining(self) -> float:
        """Seconds left in the current cooldown (0 if none)."""
        return max(0.0, self._until - self._clock())

    def record_forbidden(self) -> float:
        """Register a 403 and return the new cooldown length in seconds."""
        self._delay = min(
            self._maximum, self._delay * 2 if self._delay else self._initial
        )
        self._until = self._clock() + self._delay
        return self._delay

    def reset(self) -> None:
        """Clear the cooldown after a successful request."""
        self._delay = 0.0
        self._until = 0.0


_BACKOFFS: dict[str, ForbiddenBackoff] = {}


def get_backoff(entry_id: str) -> ForbiddenBackoff:
    """Return the cooldown tracker for a config entry.

    Kept at module level, not in hass.data, so it survives the unload/retry
    cycle of a config entry that keeps failing setup.
    """
    return _BACKOFFS.setdefault(entry_id, ForbiddenBackoff())
