from datetime import timedelta
from typing import Protocol


class InvocationDeadline(Protocol):
    def remaining(self) -> timedelta: ...
