from datetime import timedelta
from typing import Final

from crawlio.ports.deadline import InvocationDeadline


class NoDeadline:
    def remaining(self) -> timedelta:
        return timedelta.max


NO_DEADLINE: Final = NoDeadline()


class CurrentDeadline:
    def __init__(self) -> None:
        self._current: InvocationDeadline = NO_DEADLINE

    def begin(self, deadline: InvocationDeadline) -> None:
        self._current = deadline

    def clear(self) -> None:
        self._current = NO_DEADLINE

    def remaining(self) -> timedelta:
        return self._current.remaining()
