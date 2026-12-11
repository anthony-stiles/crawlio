from datetime import datetime, timedelta

from crawlio.adapters.memory.clock import NO_TIME, require_timezone_aware
from crawlio.ports.clock import Clock


class ClockDeadline:
    def __init__(self, clock: Clock, ends_at: datetime) -> None:
        self._clock = clock
        self._ends_at = require_timezone_aware(ends_at)

    def remaining(self) -> timedelta:
        return max(self._ends_at - self._clock.now(), NO_TIME)
