from collections.abc import Iterable
from datetime import UTC, datetime

import pytest
from crawlio.domain.contract import TableMode
from crawlio.domain.events import (
    Envelope,
    EnvelopeFactory,
    EventOrigin,
    LayoutViolation,
)
from crawlio.domain.identity import ObjectKey, TableRef
from crawlio.ports.event_sink import EventSink, PublishResult

MOMENT = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
INVENTORY = TableRef("example_db", "inventory")
ENVELOPE_FACTORY = EnvelopeFactory("example-deployment", "0.1.0")
EVENTBRIDGE_REQUEST_SIZE = 10
BATCH_BEYOND_ONE_REQUEST = 25


def stray_object_envelope(number: int) -> Envelope:
    stray_key = ObjectKey("example-lake", f"lake/inventory/stray-{number}.tmp")
    violation = LayoutViolation(INVENTORY, stray_key, "outside the layout", MOMENT)

    return ENVELOPE_FACTORY.wrap(
        violation, TableMode.ACTIVE, EventOrigin.NOTIFICATION, "correlation-1"
    )


def stray_object_envelopes(count: int, first_number: int = 0) -> list[Envelope]:
    return [
        stray_object_envelope(number)
        for number in range(first_number, first_number + count)
    ]


def ids_of(envelopes: Iterable[Envelope]) -> list[str]:
    return [envelope.id for envelope in envelopes]


BATCH_SIZES = [
    pytest.param(1, id="one-envelope"),
    pytest.param(EVENTBRIDGE_REQUEST_SIZE, id="exactly-one-request"),
    pytest.param(EVENTBRIDGE_REQUEST_SIZE + 1, id="just-beyond-one-request"),
    pytest.param(BATCH_BEYOND_ONE_REQUEST, id="several-requests"),
]


class EventSinkContract:
    @pytest.fixture
    def event_sink(self) -> EventSink:
        raise NotImplementedError

    def delivered_ids(self, event_sink: EventSink) -> list[str]:
        raise NotImplementedError

    def test_name_is_not_blank(self, event_sink: EventSink) -> None:
        assert event_sink.name.strip()

    def test_publishing_returns_a_publish_result(self, event_sink: EventSink) -> None:
        result = event_sink.publish(stray_object_envelopes(1))

        assert isinstance(result, PublishResult)

    def test_publishing_nothing_reports_no_failures(
        self, event_sink: EventSink
    ) -> None:
        result = event_sink.publish(())

        assert result.all_accepted
        assert result.failed_ids == frozenset()

    def test_publishing_nothing_delivers_nothing(self, event_sink: EventSink) -> None:
        event_sink.publish(())

        assert self.delivered_ids(event_sink) == []

    @pytest.mark.parametrize("batch_size", BATCH_SIZES)
    def test_publishing_a_batch_reports_no_failures(
        self, event_sink: EventSink, batch_size: int
    ) -> None:
        result = event_sink.publish(stray_object_envelopes(batch_size))

        assert result.all_accepted
        assert result.failed_ids == frozenset()

    @pytest.mark.parametrize("batch_size", BATCH_SIZES)
    def test_publishing_a_batch_delivers_every_id_exactly_once(
        self, event_sink: EventSink, batch_size: int
    ) -> None:
        batch = stray_object_envelopes(batch_size)

        event_sink.publish(batch)

        assert sorted(self.delivered_ids(event_sink)) == sorted(ids_of(batch))

    def test_publishing_in_two_calls_reports_no_failures(
        self, event_sink: EventSink
    ) -> None:
        first_result = event_sink.publish(stray_object_envelopes(3))
        second_result = event_sink.publish(stray_object_envelopes(3, first_number=3))

        assert first_result.all_accepted
        assert second_result.all_accepted

    def test_publishing_in_two_calls_delivers_both_batches(
        self, event_sink: EventSink
    ) -> None:
        first_batch = stray_object_envelopes(3)
        second_batch = stray_object_envelopes(3, first_number=3)

        event_sink.publish(first_batch)
        event_sink.publish(second_batch)

        expected = ids_of(first_batch + second_batch)
        assert sorted(self.delivered_ids(event_sink)) == sorted(expected)
