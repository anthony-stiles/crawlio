from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

MAXIMUM_POSTPONEMENT = timedelta(hours=12)
NO_DELAY = timedelta(0)


class MessageVisibilityError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class MessageHandle:
    receipt_handle: str
    receive_count: int

    def __post_init__(self) -> None:
        if not self.receipt_handle.strip():
            raise MessageVisibilityError(
                f"receipt handle must not be blank, got {self.receipt_handle!r}"
            )
        if type(self.receive_count) is not int or self.receive_count < 1:
            raise MessageVisibilityError(
                f"receive count must be a positive integer, got {self.receive_count!r}"
            )


def bounded_postponement(delay: timedelta) -> timedelta:
    if delay < NO_DELAY:
        raise MessageVisibilityError(f"postponement must not be negative, got {delay}")

    return min(delay, MAXIMUM_POSTPONEMENT)


class MessageVisibility(Protocol):
    def postpone(
        self, delays: Mapping[MessageHandle, timedelta]
    ) -> frozenset[MessageHandle]: ...
