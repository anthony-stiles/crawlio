from collections.abc import Iterable, Sequence

from crawlio.application.sink_router import RoutedPublish, SinkRouter
from crawlio.domain.events import DomainEvent, Envelope, EnvelopeFactory, Provenance
from crawlio.ports.event_sink import PublishResult

__all__ = ["DeliveryFailed", "EventDelivery", "Provenance"]


class DeliveryFailed(Exception):
    def __init__(self, failed_ids: frozenset[str]) -> None:
        super().__init__(
            f"events were not accepted by every sink: {', '.join(sorted(failed_ids))}"
        )
        self.failed_ids = failed_ids


class EventDelivery:
    def __init__(self, router: SinkRouter, envelopes: EnvelopeFactory) -> None:
        self._router = router
        self._envelopes = envelopes

    def wrap(
        self, events: Iterable[DomainEvent], provenance: Provenance
    ) -> tuple[Envelope, ...]:
        return tuple(
            self._envelopes.wrap(
                event, provenance.mode, provenance.origin, provenance.correlation_id
            )
            for event in events
        )

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        if not envelopes:
            return PublishResult()

        return self._router.publish(envelopes)

    def publish_detailed(self, envelopes: Sequence[Envelope]) -> RoutedPublish:
        if not envelopes:
            return RoutedPublish(())

        return self._router.publish_detailed(envelopes)

    def deliver(
        self, events: Iterable[DomainEvent], provenance: Provenance
    ) -> tuple[Envelope, ...]:
        envelopes = self.wrap(events, provenance)
        failed_ids = self.publish(envelopes).failed_ids
        if failed_ids:
            raise DeliveryFailed(failed_ids)

        return envelopes
