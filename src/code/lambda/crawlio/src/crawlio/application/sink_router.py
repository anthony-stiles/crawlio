from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import chain

from crawlio.domain.contract import TableMode
from crawlio.domain.events import Envelope, EventOrigin, EventType
from crawlio.ports.event_sink import EventSink, PublishResult

SinkFailureListener = Callable[[str, Exception], None]


def ignore_sink_failure(_sink_name: str, _error: Exception) -> None:
    return None


def _admits[Member](allowed: frozenset[Member] | None, member: Member) -> bool:
    return allowed is None or member in allowed


@dataclass(frozen=True, slots=True)
class SinkFilter:
    event_types: frozenset[EventType] | None = None
    origins: frozenset[EventOrigin] | None = None
    modes: frozenset[TableMode] | None = None

    def matches(self, envelope: Envelope) -> bool:
        return (
            _admits(self.event_types, envelope.type)
            and _admits(self.origins, envelope.origin)
            and _admits(self.modes, envelope.mode)
        )


@dataclass(frozen=True, slots=True)
class SinkRoute:
    sink: EventSink
    filter: SinkFilter = SinkFilter()


def _first_occurrences(envelopes: Sequence[Envelope]) -> tuple[Envelope, ...]:
    first_by_id: dict[str, Envelope] = {}
    for envelope in envelopes:
        first_by_id.setdefault(envelope.id, envelope)

    return tuple(first_by_id.values())


def _ids_of(envelopes: Sequence[Envelope]) -> frozenset[str]:
    return frozenset(envelope.id for envelope in envelopes)


@dataclass(frozen=True, slots=True)
class SinkDelivery:
    sink_name: str
    failed_ids: frozenset[str]
    error: Exception | None = None


@dataclass(frozen=True, slots=True)
class RoutedPublish:
    deliveries: tuple[SinkDelivery, ...]

    @property
    def result(self) -> PublishResult:
        failed_ids = chain.from_iterable(item.failed_ids for item in self.deliveries)

        return PublishResult(frozenset(failed_ids))

    def errors_affecting(self, envelope_ids: frozenset[str]) -> list[Exception]:
        return [
            item.error
            for item in self.deliveries
            if item.error is not None and item.failed_ids & envelope_ids
        ]


def _attempt(sink: EventSink, envelopes: Sequence[Envelope]) -> SinkDelivery:
    sent_ids = _ids_of(envelopes)
    try:
        result = sink.publish(envelopes)
    except Exception as error:
        return SinkDelivery(sink.name, sent_ids, error)

    return SinkDelivery(sink.name, result.failed_ids & sent_ids)


def _deliver(route: SinkRoute, envelopes: Sequence[Envelope]) -> SinkDelivery:
    matching = [envelope for envelope in envelopes if route.filter.matches(envelope)]
    if not matching:
        return SinkDelivery(route.sink.name, frozenset())

    return _attempt(route.sink, matching)


class SinkRouter:
    def __init__(
        self,
        routes: Sequence[SinkRoute],
        on_sink_failure: SinkFailureListener = ignore_sink_failure,
    ) -> None:
        self._routes = tuple(routes)
        self._on_sink_failure = on_sink_failure

    @property
    def routes(self) -> tuple[SinkRoute, ...]:
        return self._routes

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        return self.publish_detailed(envelopes).result

    def publish_detailed(self, envelopes: Sequence[Envelope]) -> RoutedPublish:
        distinct_envelopes = _first_occurrences(envelopes)
        deliveries = tuple(
            _deliver(route, distinct_envelopes) for route in self._routes
        )
        self._notify_raised(deliveries)

        return RoutedPublish(deliveries)

    def _notify_raised(self, deliveries: Sequence[SinkDelivery]) -> None:
        for delivery in deliveries:
            if delivery.error is not None:
                self._on_sink_failure(delivery.sink_name, delivery.error)
