from collections.abc import Callable, Iterable, Sequence

from crawlio.domain.events import Envelope
from crawlio.ports.event_sink import PublishResult

DEFAULT_RECORDING_NAME = "recording"
DEFAULT_FAILING_NAME = "failing"


class RecordingSink:
    def __init__(self, name: str = DEFAULT_RECORDING_NAME) -> None:
        self._name = name
        self._published: list[Envelope] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def published(self) -> tuple[Envelope, ...]:
        return tuple(self._published)

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self._published.extend(envelopes)

        return PublishResult()


def _fails_every_id(_envelope_id: str) -> bool:
    return True


class FailingSink:
    def __init__(self, name: str, fails: Callable[[str], bool]) -> None:
        self._accepted = RecordingSink(name)
        self._fails = fails

    @classmethod
    def failing_all(cls, name: str = DEFAULT_FAILING_NAME) -> FailingSink:
        return cls(name, _fails_every_id)

    @classmethod
    def failing(
        cls, ids: Iterable[str], name: str = DEFAULT_FAILING_NAME
    ) -> FailingSink:
        failing_ids = frozenset(ids)

        return cls(name, lambda envelope_id: envelope_id in failing_ids)

    @property
    def name(self) -> str:
        return self._accepted.name

    @property
    def published(self) -> tuple[Envelope, ...]:
        return self._accepted.published

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        failed_ids = frozenset(
            envelope.id for envelope in envelopes if self._fails(envelope.id)
        )
        self._accepted.publish(
            [envelope for envelope in envelopes if envelope.id not in failed_ids]
        )

        return PublishResult(failed_ids)
