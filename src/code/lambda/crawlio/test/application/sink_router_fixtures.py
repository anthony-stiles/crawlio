from collections.abc import Sequence

from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.application.sink_router import SinkFilter
from crawlio.domain.contract import TableMode
from crawlio.domain.events import Envelope, EventOrigin, EventType
from crawlio.ports.event_sink import PublishResult

from .application_fixtures import (
    CORRELATION_ID,
    CRAWLIO_VERSION,
    DATABASE,
    DEPLOYMENT,
    NOW,
)


class BusUnreachable(Exception):
    pass


class ListenerUnavailable(Exception):
    pass


class CallRecordingSink:
    def __init__(self, name: str) -> None:
        self._recording = RecordingSink(name)
        self._calls: list[tuple[str, ...]] = []

    @property
    def name(self) -> str:
        return self._recording.name

    @property
    def calls(self) -> tuple[tuple[str, ...], ...]:
        return tuple(self._calls)

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self._calls.append(tuple(envelope.id for envelope in envelopes))

        return self._recording.publish(envelopes)


class RaisingSink:
    def __init__(self, name: str, error: BaseException) -> None:
        self._name = name
        self._error = error

    @property
    def name(self) -> str:
        return self._name

    def publish(self, _envelopes: Sequence[Envelope]) -> PublishResult:
        raise self._error


class MisreportingSink:
    def __init__(self, name: str, reported_failed_ids: frozenset[str]) -> None:
        self._name = name
        self._reported_failed_ids = reported_failed_ids

    @property
    def name(self) -> str:
        return self._name

    def publish(self, _envelopes: Sequence[Envelope]) -> PublishResult:
        return PublishResult(self._reported_failed_ids)


class FailureLog:
    def __init__(self) -> None:
        self._failures: list[tuple[str, Exception]] = []

    @property
    def failures(self) -> tuple[tuple[str, Exception], ...]:
        return tuple(self._failures)

    def record(self, sink_name: str, error: Exception) -> None:
        self._failures.append((sink_name, error))


class RaisingFailureLog:
    def __init__(self, error: Exception) -> None:
        self._error = error
        self._failures: list[tuple[str, Exception]] = []

    @property
    def failures(self) -> tuple[tuple[str, Exception], ...]:
        return tuple(self._failures)

    def record(self, sink_name: str, error: Exception) -> None:
        self._failures.append((sink_name, error))

        raise self._error


class CountingFailureListener:
    def __init__(self) -> None:
        self._failures: list[tuple[str, Exception]] = []

    def __len__(self) -> int:
        return len(self._failures)

    def __call__(self, sink_name: str, error: Exception) -> None:
        self._failures.append((sink_name, error))

    @property
    def failures(self) -> tuple[tuple[str, Exception], ...]:
        return tuple(self._failures)


class RaisingListener:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def record(self, _sink_name: str, _error: Exception) -> None:
        raise self._error


class Happenings:
    def __init__(self) -> None:
        self._entries: list[str] = []

    @property
    def entries(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def note(self, entry: str) -> None:
        self._entries.append(entry)


class NotingSink:
    def __init__(self, name: str, happenings: Happenings) -> None:
        self._name = name
        self._happenings = happenings

    @property
    def name(self) -> str:
        return self._name

    def publish(self, _envelopes: Sequence[Envelope]) -> PublishResult:
        self._happenings.note(f"attempted {self._name}")

        return PublishResult()


class NotingRaisingSink:
    def __init__(self, name: str, error: Exception, happenings: Happenings) -> None:
        self._name = name
        self._error = error
        self._happenings = happenings

    @property
    def name(self) -> str:
        return self._name

    def publish(self, _envelopes: Sequence[Envelope]) -> PublishResult:
        self._happenings.note(f"attempted {self._name}")

        raise self._error


class NotingFailureListener:
    def __init__(self, happenings: Happenings) -> None:
        self._happenings = happenings
        self._failures: list[tuple[str, Exception]] = []

    @property
    def failures(self) -> tuple[tuple[str, Exception], ...]:
        return tuple(self._failures)

    def record(self, sink_name: str, error: Exception) -> None:
        self._happenings.note(f"notified {sink_name}")
        self._failures.append((sink_name, error))


def make_envelope(
    envelope_id: str,
    event_type: EventType = EventType.PARTITION_AVAILABLE,
    origin: EventOrigin = EventOrigin.NOTIFICATION,
    mode: TableMode = TableMode.ACTIVE,
    table: str = "inventory",
) -> Envelope:
    return Envelope(
        id=envelope_id,
        type=event_type,
        occurred_at=NOW,
        deployment=DEPLOYMENT,
        database=DATABASE,
        table=table,
        crawlio_version=CRAWLIO_VERSION,
        mode=mode,
        origin=origin,
        correlation_id=CORRELATION_ID,
        detail={},
    )


def ids_of(envelopes: Sequence[Envelope]) -> tuple[str, ...]:
    return tuple(envelope.id for envelope in envelopes)


def event_type_filter(*event_types: EventType) -> SinkFilter:
    return SinkFilter(event_types=frozenset(event_types))
