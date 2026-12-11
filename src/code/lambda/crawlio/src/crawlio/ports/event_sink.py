from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from crawlio.domain.events import Envelope


@dataclass(frozen=True, slots=True)
class PublishResult:
    failed_ids: frozenset[str] = frozenset()

    @property
    def all_accepted(self) -> bool:
        return not self.failed_ids


class EventSink(Protocol):
    @property
    def name(self) -> str: ...

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult: ...
