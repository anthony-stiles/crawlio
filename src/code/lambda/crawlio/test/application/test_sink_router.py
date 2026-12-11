from crawlio.adapters.memory.event_sink import RecordingSink
from crawlio.application.sink_router import SinkFilter, SinkRoute, SinkRouter
from crawlio.domain.contract import TableMode
from crawlio.domain.events import (
    EnvelopeFactory,
    EventOrigin,
    EventType,
    LayoutViolation,
    PartitionRemoved,
)
from crawlio.domain.identity import ObjectKey, PartitionRef, TableRef
from crawlio.domain.layout import S3Location
from crawlio.ports.event_sink import PublishResult

from .application_fixtures import (
    BUCKET,
    CORRELATION_ID,
    CRAWLIO_VERSION,
    DATABASE,
    DEPLOYMENT,
    NOW,
)
from .sink_router_fixtures import (
    CallRecordingSink,
    event_type_filter,
    ids_of,
    make_envelope,
)


class TestSinkRouterRouting:
    def test_a_route_without_a_filter_receives_every_envelope(self) -> None:
        sink = RecordingSink("everything")
        router = SinkRouter([SinkRoute(sink)])

        router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
                make_envelope("available-2", origin=EventOrigin.RECONCILE),
            ]
        )

        assert ids_of(sink.published) == ("available-1", "violation-1", "available-2")

    def test_a_route_receives_only_the_envelopes_its_filter_matches(self) -> None:
        partitions = RecordingSink("partitions")
        violations = RecordingSink("violations")
        router = SinkRouter(
            [
                SinkRoute(partitions, event_type_filter(EventType.PARTITION_AVAILABLE)),
                SinkRoute(violations, event_type_filter(EventType.LAYOUT_VIOLATION)),
            ]
        )

        router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
                make_envelope("available-2"),
            ]
        )

        assert ids_of(partitions.published) == ("available-1", "available-2")
        assert ids_of(violations.published) == ("violation-1",)

    def test_a_route_applies_every_dimension_of_its_filter(self) -> None:
        sink = RecordingSink("strict")
        router = SinkRouter(
            [
                SinkRoute(
                    sink,
                    SinkFilter(
                        event_types=frozenset({EventType.PARTITION_AVAILABLE}),
                        origins=frozenset({EventOrigin.RECONCILE}),
                        modes=frozenset({TableMode.SHADOW}),
                    ),
                )
            ]
        )

        router.publish(
            [
                make_envelope(
                    "wrong-type",
                    EventType.SCHEMA_CHANGED,
                    EventOrigin.RECONCILE,
                    TableMode.SHADOW,
                ),
                make_envelope("wrong-origin", mode=TableMode.SHADOW),
                make_envelope("wrong-mode", origin=EventOrigin.RECONCILE),
                make_envelope(
                    "right", origin=EventOrigin.RECONCILE, mode=TableMode.SHADOW
                ),
            ]
        )

        assert ids_of(sink.published) == ("right",)

    def test_an_envelope_matching_several_routes_is_delivered_to_each_of_them(
        self,
    ) -> None:
        everything = RecordingSink("everything")
        partitions = RecordingSink("partitions")
        router = SinkRouter(
            [
                SinkRoute(everything),
                SinkRoute(partitions, event_type_filter(EventType.PARTITION_AVAILABLE)),
            ]
        )

        router.publish([make_envelope("available-1")])

        assert ids_of(everything.published) == ("available-1",)
        assert ids_of(partitions.published) == ("available-1",)

    def test_routes_with_overlapping_filters_each_receive_the_envelopes_they_share(
        self,
    ) -> None:
        shadow = RecordingSink("shadow")
        violations = RecordingSink("violations")
        router = SinkRouter(
            [
                SinkRoute(shadow, SinkFilter(modes=frozenset({TableMode.SHADOW}))),
                SinkRoute(violations, event_type_filter(EventType.LAYOUT_VIOLATION)),
            ]
        )

        router.publish(
            [
                make_envelope("available-shadow", mode=TableMode.SHADOW),
                make_envelope(
                    "violation-shadow",
                    EventType.LAYOUT_VIOLATION,
                    mode=TableMode.SHADOW,
                ),
                make_envelope("violation-active", EventType.LAYOUT_VIOLATION),
                make_envelope("available-active"),
            ]
        )

        assert ids_of(shadow.published) == ("available-shadow", "violation-shadow")
        assert ids_of(violations.published) == ("violation-shadow", "violation-active")

    def test_an_envelope_matching_no_route_is_dropped_without_failure(self) -> None:
        shadow_only = RecordingSink("shadow-only")
        router = SinkRouter(
            [SinkRoute(shadow_only, SinkFilter(modes=frozenset({TableMode.SHADOW})))]
        )

        result = router.publish([make_envelope("active-1", mode=TableMode.ACTIVE)])

        assert shadow_only.published == ()
        assert result == PublishResult()

    def test_a_sink_receives_all_its_matching_envelopes_in_one_call_in_input_order(
        self,
    ) -> None:
        sink = CallRecordingSink("single-call")
        router = SinkRouter([SinkRoute(sink)])

        router.publish([make_envelope("e3"), make_envelope("e1"), make_envelope("e2")])

        assert sink.calls == (("e3", "e1", "e2"),)

    def test_every_route_is_called_once_with_its_own_matching_envelopes(self) -> None:
        partitions = CallRecordingSink("partitions")
        violations = CallRecordingSink("violations")
        router = SinkRouter(
            [
                SinkRoute(partitions, event_type_filter(EventType.PARTITION_AVAILABLE)),
                SinkRoute(violations, event_type_filter(EventType.LAYOUT_VIOLATION)),
            ]
        )

        router.publish(
            [
                make_envelope("available-1"),
                make_envelope("violation-1", EventType.LAYOUT_VIOLATION),
                make_envelope("available-2"),
                make_envelope("violation-2", EventType.LAYOUT_VIOLATION),
            ]
        )

        assert partitions.calls == (("available-1", "available-2"),)
        assert violations.calls == (("violation-1", "violation-2"),)

    def test_a_route_with_no_matching_envelope_is_not_called(self) -> None:
        partitions = CallRecordingSink("partitions")
        violations = CallRecordingSink("violations")
        router = SinkRouter(
            [
                SinkRoute(partitions, event_type_filter(EventType.PARTITION_AVAILABLE)),
                SinkRoute(violations, event_type_filter(EventType.LAYOUT_VIOLATION)),
            ]
        )

        router.publish([make_envelope("available-1")])

        assert partitions.calls == (("available-1",),)
        assert violations.calls == ()

    def test_publishing_nothing_calls_no_sink_and_reports_no_failures(self) -> None:
        sink = CallRecordingSink("idle")
        router = SinkRouter([SinkRoute(sink)])

        result = router.publish([])

        assert sink.calls == ()
        assert result == PublishResult()

    def test_a_router_without_routes_accepts_every_envelope(self) -> None:
        router = SinkRouter([])

        result = router.publish([make_envelope("available-1")])

        assert result == PublishResult()
        assert result.all_accepted

    def test_a_router_keeps_no_memory_between_publishes(self) -> None:
        sink = CallRecordingSink("repeated")
        router = SinkRouter([SinkRoute(sink)])

        router.publish([make_envelope("available-1")])
        router.publish([make_envelope("available-1")])

        assert sink.calls == (("available-1",), ("available-1",))

    def test_routes_real_envelopes_wrapped_from_domain_events(self) -> None:
        factory = EnvelopeFactory(DEPLOYMENT, CRAWLIO_VERSION)
        table = TableRef(DATABASE, "inventory")
        violation = factory.wrap(
            LayoutViolation(
                table, ObjectKey(BUCKET, "lake/inventory/stray.csv"), "stray file", NOW
            ),
            TableMode.ACTIVE,
            EventOrigin.NOTIFICATION,
            CORRELATION_ID,
        )
        removal = factory.wrap(
            PartitionRemoved(
                PartitionRef(table, ("region",), ("west",)),
                S3Location(BUCKET, "lake/inventory/region=west/"),
                "lifecycle expiration",
                NOW,
            ),
            TableMode.SHADOW,
            EventOrigin.RECONCILE,
            CORRELATION_ID,
        )
        violations = RecordingSink("violations")
        shadow = RecordingSink("shadow")
        router = SinkRouter(
            [
                SinkRoute(violations, event_type_filter(EventType.LAYOUT_VIOLATION)),
                SinkRoute(shadow, SinkFilter(modes=frozenset({TableMode.SHADOW}))),
            ]
        )

        router.publish([violation, removal])

        assert violations.published == (violation,)
        assert shadow.published == (removal,)


class TestSinkRouterDeduplication:
    def test_duplicate_envelope_ids_are_delivered_once_in_one_call(self) -> None:
        sink = CallRecordingSink("deduplicated")
        router = SinkRouter([SinkRoute(sink)])

        router.publish([make_envelope("a"), make_envelope("b"), make_envelope("a")])

        assert sink.calls == (("a", "b"),)

    def test_the_first_occurrence_of_a_duplicate_id_is_the_one_delivered(self) -> None:
        sink = RecordingSink("first-wins")
        router = SinkRouter([SinkRoute(sink)])
        first = make_envelope("a", table="inventory")
        later = make_envelope("a", table="rates")

        router.publish([first, later])

        assert sink.published == (first,)

    def test_deduplication_keeps_the_order_of_first_occurrences(self) -> None:
        sink = RecordingSink("ordered")
        router = SinkRouter([SinkRoute(sink)])

        router.publish(
            [
                make_envelope("b"),
                make_envelope("a"),
                make_envelope("b"),
                make_envelope("c"),
                make_envelope("a"),
            ]
        )

        assert ids_of(sink.published) == ("b", "a", "c")

    def test_a_later_duplicate_matching_a_filter_does_not_replace_the_first(
        self,
    ) -> None:
        reconcile_only = RecordingSink("reconcile-only")
        router = SinkRouter(
            [
                SinkRoute(
                    reconcile_only,
                    SinkFilter(origins=frozenset({EventOrigin.RECONCILE})),
                )
            ]
        )

        router.publish(
            [
                make_envelope("a", origin=EventOrigin.NOTIFICATION),
                make_envelope("a", origin=EventOrigin.RECONCILE),
            ]
        )

        assert reconcile_only.published == ()

    def test_every_route_receives_a_duplicated_envelope_once(self) -> None:
        first = CallRecordingSink("first")
        second = CallRecordingSink("second")
        router = SinkRouter([SinkRoute(first), SinkRoute(second)])

        router.publish([make_envelope("a"), make_envelope("a")])

        assert first.calls == (("a",),)
        assert second.calls == (("a",),)


class TestSinkRouterRoutes:
    def test_exposes_the_routes_in_the_order_given(self) -> None:
        first = SinkRoute(RecordingSink("first"))
        second = SinkRoute(
            RecordingSink("second"), event_type_filter(EventType.LAYOUT_VIOLATION)
        )

        router = SinkRouter([first, second])

        assert router.routes == (first, second)

    def test_exposes_no_routes_for_a_router_without_routes(self) -> None:
        router = SinkRouter([])

        assert router.routes == ()

    def test_keeps_the_routes_it_was_built_with_when_the_input_list_changes(
        self,
    ) -> None:
        first = SinkRoute(RecordingSink("first"))
        given_routes = [first]
        router = SinkRouter(given_routes)

        given_routes.append(SinkRoute(RecordingSink("second")))

        assert router.routes == (first,)

    def test_a_route_without_a_filter_has_the_match_everything_filter(self) -> None:
        route = SinkRoute(RecordingSink("everything"))

        assert route.filter == SinkFilter()
