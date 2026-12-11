from collections.abc import Mapping
from datetime import timedelta
from types import MappingProxyType

from crawlio.ports.message_visibility import MessageHandle, bounded_postponement


class InMemoryMessageVisibility:
    def __init__(self) -> None:
        self._refused: set[MessageHandle] = set()
        self._postponements: dict[MessageHandle, timedelta] = {}

    @property
    def postponements(self) -> Mapping[MessageHandle, timedelta]:
        return MappingProxyType(dict(self._postponements))

    def refuse(self, *handles: MessageHandle) -> None:
        self._refused.update(handles)

    def postpone(
        self, delays: Mapping[MessageHandle, timedelta]
    ) -> frozenset[MessageHandle]:
        bounded = {
            handle: bounded_postponement(delay) for handle, delay in delays.items()
        }
        refused = frozenset(bounded) & self._refused
        self._postponements.update(
            {
                handle: delay
                for handle, delay in bounded.items()
                if handle not in refused
            }
        )

        return refused
