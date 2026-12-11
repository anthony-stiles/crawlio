from datetime import datetime, timedelta

NO_TIME = timedelta(0)


class ClockError(ValueError):
    pass


def require_timezone_aware(moment: datetime) -> datetime:
    if moment.utcoffset() is None:
        raise ClockError(f"moment must be timezone-aware, got {moment.isoformat()}")

    return moment


class ManualClock:
    def __init__(self, start: datetime) -> None:
        self._moment = require_timezone_aware(start)

    def now(self) -> datetime:
        return self._moment

    def advance(self, by: timedelta) -> None:
        if by < NO_TIME:
            raise ClockError(f"cannot advance the clock by a negative duration: {by}")
        self._moment += by

    def set(self, moment: datetime) -> None:
        self._moment = require_timezone_aware(moment)
