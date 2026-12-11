from collections.abc import Sequence

import pytest
from crawlio.adapters.memory.event_sink import FailingSink, RecordingSink
from crawlio.application.event_delivery import (
    DeliveryFailed,
    EventDelivery,
    Provenance,
)
from crawlio.application.partition_repair import RepairPublishFailed
from crawlio.application.sink_router import SinkFilter, SinkRoute, SinkRouter
from crawlio.domain.contract import TableMode
from crawlio.domain.events import (
    DomainEvent,
    Envelope,
    EnvelopeFactory,
    EventOrigin,
    EventType,
    LayoutViolation,
    ObjectRejected,
)
from crawlio.domain.identity import ObjectKey, ObjectVersion, TableRef
from crawlio.domain.reconcile_plan import ReconcileAction
from crawlio.ports.event_sink import EventSink, PublishResult

from .application_fixtures import (
    BUCKET,
    CORRELATION_ID,
    CRAWLIO_VERSION,
    DATABASE,
    DEPLOYMENT,
    MANUAL,
    NOW,
    table_contract,
)
from .ingest_fixtures import ScriptedSink
from .partition_repair_fixtures import (
    ADDITIVE_CONTRACT,
    OutageSink,
    Scene,
    counted,
    envelope_ids,
    inventory_file,
    quantity_file,
)

TABLE_REF = TableRef(DATABASE, "inventory")
REPAIR_CONTRACT = table_contract(evolution=MANUAL)
ENVELOPES = EnvelopeFactory(DEPLOYMENT, CRAWLIO_VERSION)
ACTIVE_RECONCILE = Provenance(TableMode.ACTIVE, EventOrigin.RECONCILE, CORRELATION_ID)

MODES_AND_ORIGINS = [
    pytest.param(mode, origin, id=f"{mode.value}-{origin.value}")
    for mode in TableMode
    for origin in EventOrigin
]
PUBLISH_ORDERS = [(0, 1, 2), (2, 1, 0), (1, 2, 0)]
ROUTING_CASES = [
    pytest.param(
        SinkFilter(origins=frozenset({EventOrigin.RECONCILE})),
        Provenance(TableMode.ACTIVE, EventOrigin.RECONCILE, CORRELATION_ID),
        True,
        id="origin-matches",
    ),
    pytest.param(
        SinkFilter(origins=frozenset({EventOrigin.RECONCILE})),
        Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, CORRELATION_ID),
        False,
        id="origin-differs",
    ),
    pytest.param(
        SinkFilter(modes=frozenset({TableMode.SHADOW})),
        Provenance(TableMode.SHADOW, EventOrigin.NOTIFICATION, CORRELATION_ID),
        True,
        id="shadow-matches",
    ),
    pytest.param(
        SinkFilter(modes=frozenset({TableMode.SHADOW})),
        Provenance(TableMode.ACTIVE, EventOrigin.NOTIFICATION, CORRELATION_ID),
        False,
        id="mode-differs",
    ),
]


class RecordingRouter(SinkRouter):
    def __init__(self, sink: EventSink) -> None:
        super().__init__([SinkRoute(sink)])
        self.calls: list[tuple[Envelope, ...]] = []

    def publish(self, envelopes: Sequence[Envelope]) -> PublishResult:
        self.calls.append(tuple(envelopes))

        return super().publish(envelopes)


def violation(file_name: str) -> LayoutViolation:
    key = ObjectKey(BUCKET, f"lake/inventory/{file_name}")

    return LayoutViolation(TABLE_REF, key, "stray file", NOW)


def rejection(file_name: str) -> ObjectRejected:
    key = ObjectKey(BUCKET, f"lake/inventory/{file_name}")
    version = ObjectVersion(key, 10, "etag-1")

    return ObjectRejected(TABLE_REF, version, "not a parquet file", NOW)


def mixed_events() -> tuple[DomainEvent, ...]:
    return (violation("a.parquet"), rejection("b.parquet"), violation("c.parquet"))


def expected_envelopes(
    events: Sequence[DomainEvent], provenance: Provenance
) -> tuple[Envelope, ...]:
    return tuple(
        ENVELOPES.wrap(
            event, provenance.mode, provenance.origin, provenance.correlation_id
        )
        for event in events
    )


def delivery_over(router: SinkRouter) -> EventDelivery:
    return EventDelivery(router, ENVELOPES)


class TestWrap:
    def test_wraps_each_event_in_input_order_keeping_its_identity(self) -> None:
        events = mixed_events()
        router = RecordingRouter(RecordingSink())

        envelopes = delivery_over(router).wrap(events, ACTIVE_RECONCILE)

        assert [envelope.id for envelope in envelopes] == [
            event.event_id for event in events
        ]
        assert [envelope.type for envelope in envelopes] == [
            EventType.LAYOUT_VIOLATION,
            EventType.OBJECT_REJECTED,
            EventType.LAYOUT_VIOLATION,
        ]
        assert envelopes == expected_envelopes(events, ACTIVE_RECONCILE)
        assert router.calls == []

    @pytest.mark.parametrize(("mode", "origin"), MODES_AND_ORIGINS)
    def test_stamps_the_provenance_on_every_envelope(
        self, mode: TableMode, origin: EventOrigin
    ) -> None:
        provenance = Provenance(mode=mode, origin=origin, correlation_id="message-9")
        events = mixed_events()

        envelopes = delivery_over(RecordingRouter(RecordingSink())).wrap(
            events, provenance
        )

        assert {
            (envelope.mode, envelope.origin, envelope.correlation_id)
            for envelope in envelopes
        } == {(mode, origin, "message-9")}
        assert [envelope.id for envelope in envelopes] == [
            event.event_id for event in events
        ]
        assert envelopes == expected_envelopes(events, provenance)

    def test_wraps_no_events_into_an_empty_tuple(self) -> None:
        delivery = delivery_over(RecordingRouter(RecordingSink()))

        envelopes = delivery.wrap([], ACTIVE_RECONCILE)

        assert envelopes == ()

    def test_wraps_a_repeated_event_once_per_occurrence(self) -> None:
        event = violation("a.parquet")
        delivery = delivery_over(RecordingRouter(RecordingSink()))

        envelopes = delivery.wrap([event, event], ACTIVE_RECONCILE)

        assert envelopes == expected_envelopes([event, event], ACTIVE_RECONCILE)
        assert len(envelopes) == 2

    def test_wraps_events_supplied_as_a_one_shot_iterable(self) -> None:
        events = mixed_events()
        delivery = delivery_over(RecordingRouter(RecordingSink()))

        envelopes = delivery.wrap((event for event in events), ACTIVE_RECONCILE)

        assert envelopes == expected_envelopes(events, ACTIVE_RECONCILE)


class TestPublish:
    def test_makes_no_router_call_for_no_envelopes(self) -> None:
        sink = RecordingSink()
        router = RecordingRouter(sink)

        result = delivery_over(router).publish([])

        assert result == PublishResult()
        assert router.calls == []
        assert sink.published == ()

    @pytest.mark.parametrize("order", PUBLISH_ORDERS)
    def test_makes_one_router_call_with_the_envelopes_in_the_given_order(
        self, order: tuple[int, ...]
    ) -> None:
        sink = RecordingSink()
        router = RecordingRouter(sink)
        envelopes = expected_envelopes(mixed_events(), ACTIVE_RECONCILE)
        given = [envelopes[index] for index in order]

        result = delivery_over(router).publish(given)

        assert result == PublishResult()
        assert router.calls == [tuple(given)]
        assert sink.published == tuple(given)

    def test_reports_the_failed_ids_without_raising(self) -> None:
        events = mixed_events()
        envelopes = expected_envelopes(events, ACTIVE_RECONCILE)
        sink = FailingSink.failing([events[1].event_id])
        router = RecordingRouter(sink)

        result = delivery_over(router).publish(envelopes)

        assert result == PublishResult(frozenset({events[1].event_id}))
        assert router.calls == [envelopes]
        assert sink.published == (envelopes[0], envelopes[2])


class TestDeliver:
    def test_publishes_the_wrapped_events_in_one_call_and_returns_the_envelopes(
        self,
    ) -> None:
        events = mixed_events()
        sink = RecordingSink()
        router = RecordingRouter(sink)

        envelopes = delivery_over(router).deliver(events, ACTIVE_RECONCILE)

        expected = expected_envelopes(events, ACTIVE_RECONCILE)
        assert envelopes == expected
        assert router.calls == [expected]
        assert sink.published == expected

    @pytest.mark.parametrize(("mode", "origin"), MODES_AND_ORIGINS)
    def test_delivers_envelopes_carrying_the_provenance(
        self, mode: TableMode, origin: EventOrigin
    ) -> None:
        provenance = Provenance(mode, origin, "message-9")
        sink = RecordingSink()

        envelopes = delivery_over(RecordingRouter(sink)).deliver(
            mixed_events(), provenance
        )

        assert sink.published == envelopes
        assert {
            (envelope.mode, envelope.origin, envelope.correlation_id)
            for envelope in sink.published
        } == {(mode, origin, "message-9")}

    def test_makes_no_router_call_and_returns_nothing_for_no_events(self) -> None:
        sink = RecordingSink()
        router = RecordingRouter(sink)

        envelopes = delivery_over(router).deliver([], ACTIVE_RECONCILE)

        assert envelopes == ()
        assert router.calls == []
        assert sink.published == ()

    def test_delivers_events_supplied_as_a_one_shot_iterable(self) -> None:
        events = mixed_events()
        sink = RecordingSink()

        envelopes = delivery_over(RecordingRouter(sink)).deliver(
            (event for event in events), ACTIVE_RECONCILE
        )

        assert envelopes == expected_envelopes(events, ACTIVE_RECONCILE)
        assert sink.published == envelopes

    def test_raises_with_exactly_the_failed_ids_when_the_sink_refuses_some(
        self,
    ) -> None:
        events = mixed_events()
        sink = ScriptedSink()
        sink.rejected_ids = {events[1].event_id}
        delivery = delivery_over(RecordingRouter(sink))

        with pytest.raises(DeliveryFailed) as failure:
            delivery.deliver(events, ACTIVE_RECONCILE)

        expected = expected_envelopes(events, ACTIVE_RECONCILE)
        assert failure.value.failed_ids == frozenset({events[1].event_id})
        assert sink.attempts == [expected]
        assert sink.accepted == [expected[0], expected[2]]

    def test_raises_with_every_id_when_the_sink_refuses_everything(self) -> None:
        events = mixed_events()
        delivery = delivery_over(RecordingRouter(FailingSink.failing_all()))

        with pytest.raises(DeliveryFailed) as failure:
            delivery.deliver(events, ACTIVE_RECONCILE)

        assert failure.value.failed_ids == frozenset(event.event_id for event in events)

    def test_raises_with_every_id_when_the_sink_raises(self) -> None:
        events = mixed_events()
        sink = ScriptedSink()
        sink.raising = True
        delivery = delivery_over(RecordingRouter(sink))

        with pytest.raises(DeliveryFailed) as failure:
            delivery.deliver(events, ACTIVE_RECONCILE)

        assert failure.value.failed_ids == frozenset(event.event_id for event in events)

    def test_raises_with_the_ids_refused_by_any_of_several_sinks(self) -> None:
        events = mixed_events()
        router = SinkRouter(
            [
                SinkRoute(FailingSink.failing([events[0].event_id], name="first")),
                SinkRoute(FailingSink.failing([events[2].event_id], name="second")),
            ]
        )

        with pytest.raises(DeliveryFailed) as failure:
            delivery_over(router).deliver(events, ACTIVE_RECONCILE)

        assert failure.value.failed_ids == frozenset(
            {events[0].event_id, events[2].event_id}
        )

    def test_publishes_once_and_never_retries_a_refused_event(self) -> None:
        events = mixed_events()
        sink = ScriptedSink()
        sink.rejected_types = {EventType.OBJECT_REJECTED}
        router = RecordingRouter(sink)

        with pytest.raises(DeliveryFailed):
            delivery_over(router).deliver(events, ACTIVE_RECONCILE)

        assert len(router.calls) == 1
        assert len(sink.attempts) == 1

    @pytest.mark.parametrize(
        ("route_filter", "provenance", "is_delivered"), ROUTING_CASES
    )
    def test_routes_by_the_origin_and_mode_of_the_provenance(
        self, route_filter: SinkFilter, provenance: Provenance, is_delivered: bool
    ) -> None:
        events = mixed_events()
        sink = RecordingSink()
        delivery = delivery_over(SinkRouter([SinkRoute(sink, route_filter)]))

        envelopes = delivery.deliver(events, provenance)

        assert envelopes == expected_envelopes(events, provenance)
        assert sink.published == (envelopes if is_delivered else ())


class TestDeliveryFailed:
    def test_exposes_the_failed_ids(self) -> None:
        failed_ids = frozenset({"id-b", "id-a"})

        failure = DeliveryFailed(failed_ids)

        assert failure.failed_ids == failed_ids

    def test_names_the_failed_ids_in_sorted_order(self) -> None:
        failure = DeliveryFailed(frozenset({"id-c", "id-a", "id-b"}))

        message = str(failure)

        assert message.index("id-a") < message.index("id-b") < message.index("id-c")


class TestRepairPublishFailed:
    def test_is_a_delivery_failure_exposing_the_failed_ids(self) -> None:
        failed_ids = frozenset({"id-b", "id-a"})

        failure = RepairPublishFailed(failed_ids)

        assert isinstance(failure, DeliveryFailed)
        assert failure.failed_ids == failed_ids

    def test_is_what_a_repair_raises_when_a_sink_refuses_its_events(self) -> None:
        scene = Scene(REPAIR_CONTRACT)
        scene.create_table()
        version = scene.put_data("part-0.parquet", inventory_file(2))
        expected = scene.envelope(scene.available(counted(version, 2)))
        repair = scene.repair_publishing_to(FailingSink.failing_all())

        with pytest.raises(DeliveryFailed) as failure:
            repair.apply(scene.item(ReconcileAction.REGISTER), CORRELATION_ID)

        assert isinstance(failure.value, RepairPublishFailed)
        assert failure.value.failed_ids == frozenset({expected.id})

    @pytest.mark.parametrize(
        "refused_type", [EventType.SCHEMA_CHANGED, EventType.PARTITION_AVAILABLE]
    )
    def test_names_only_the_refused_events_of_a_repair_publishing_several(
        self, refused_type: EventType
    ) -> None:
        scene = Scene(ADDITIVE_CONTRACT)
        before = scene.create_table()
        version = scene.put_data("part-0.parquet", quantity_file(2))
        published = {
            EventType.SCHEMA_CHANGED: scene.envelope(scene.quantity_added(before)),
            EventType.PARTITION_AVAILABLE: scene.envelope(
                scene.available(counted(version, 2))
            ),
        }
        sink = OutageSink(frozenset({refused_type}))

        with pytest.raises(RepairPublishFailed) as failure:
            scene.repair_publishing_to(sink).apply(
                scene.item(ReconcileAction.REGISTER), CORRELATION_ID
            )

        assert envelope_ids(sink.offered[0]) == envelope_ids(tuple(published.values()))
        assert failure.value.failed_ids == frozenset({published[refused_type].id})
