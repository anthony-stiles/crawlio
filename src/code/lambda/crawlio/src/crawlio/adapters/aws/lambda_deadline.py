from datetime import timedelta
from typing import Protocol

NO_TIME = timedelta(0)


class RemainingTimeSource(Protocol):
    def get_remaining_time_in_millis(self) -> int: ...


class LambdaContextDeadline:
    def __init__(self, context: RemainingTimeSource) -> None:
        self._context = context

    def remaining(self) -> timedelta:
        return max(
            timedelta(milliseconds=self._context.get_remaining_time_in_millis()),
            NO_TIME,
        )
